import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
from pathlib import Path
from unittest.mock import patch

from app import QApplication, Player
from bridge import Bridge, Request, activate_existing
from sync import recovery_due

APP = QApplication.instance() or QApplication([])


def pump_until(predicate, timeout=5):
    end = time.perf_counter()+timeout
    while time.perf_counter()<end:
        APP.processEvents()
        if predicate():
            return
        time.sleep(.005)
    raise AssertionError('timed out')


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        settings = Path(self.temp.name)/'settings.json'
        settings.write_text('{"autoUpdate":false}')
        self.player = Player(0, settings)
        self.player.timer.stop()
        self.seq = 0

    def tearDown(self):
        self.player.timer.stop()
        self.player.media.stop()
        self.player.bridge.close()
        self.player.deleteLater()
        APP.processEvents()
        self.temp.cleanup()

    def send(self, session='a', action='state', **fields):
        self.seq += 1
        data = dict(session=session, action=action, seq=self.seq, at=time.perf_counter(), position=2, playing=False, controllable=True)
        data.update(fields)
        request = Request(data)
        self.player.command(request)
        self.assertTrue(request.done.is_set())
        return request.result

    def test_playing_editor_takes_over_idle_editor(self):
        self.send('a')
        self.assertNotIn('error', self.send('b', playing=True))
        self.assertEqual(self.player.owner, 'b')
        self.assertIn('error', self.send('a', playing=True))

    def test_status_does_not_demote_active_owner(self):
        self.send(playing=True)
        self.send(action='status')
        self.assertTrue(self.player.owner_active)
        self.assertIn('error', self.send('b'))

    def test_stale_packets_do_not_replace_playback(self):
        self.send(playing=True)
        message_at = self.player.last_message
        self.send(playing=False, seq=0, controllable=False)
        self.assertTrue(self.player.remote['playing'])
        self.assertTrue(self.player.owner_active)
        self.assertEqual(self.player.last_message,message_at)

    def test_expired_requests_never_apply(self):
        self.send(playing=True)
        r=Request(dict(session='a',action='stop',seq=100))
        r.finish({'error':'player busy'})
        self.player.command(r)
        self.assertTrue(self.player.remote['playing'])

    def test_forward_seek_and_packet_jitter(self):
        self.send(playing=True)
        self.send(playing=True, position=2.05)
        self.assertFalse(self.player.pending_seek)
        self.send(playing=True, position=8)
        self.assertTrue(self.player.pending_seek)

    def test_loop_boundary_not_misclassified_as_user_seek(self):
        now=time.perf_counter()
        self.send(playing=True,position=9.98,at=now-.04,loop=True,endTime=10)
        self.send(playing=True,position=.02,at=now,loop=True,endTime=10)
        self.assertFalse(self.player.pending_seek)

    def test_network_auth_and_malformed_requests(self):
        port=self.player.bridge.server.server_address[1]
        results=[]
        def client():
            opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            url=f'http://127.0.0.1:{port}'
            with opener.open(url+'/hello',timeout=2) as r: hello=json.load(r)
            for body,token,status in [(b'{}','wrong',403),(b'[]',hello['token'],400),(b'{"action":"status","session":"http","seq":1}',hello['token'],200)]:
                req=urllib.request.Request(url+'/command',data=body,headers={'Content-Type':'application/json','X-Eclipse-Token':token})
                try:
                    with opener.open(req,timeout=3) as r: results.append(r.status)
                except urllib.error.HTTPError as e:results.append(e.code)
            results.append(activate_existing(port))
        t=threading.Thread(target=client);t.start()
        pump_until(lambda:not t.is_alive());t.join()
        self.assertEqual(results,[403,400,200,True])

    def test_port_conflict_recovers_without_restart(self):
        blocker=socket.socket()
        blocker.bind(('127.0.0.1',0));blocker.listen()
        port=blocker.getsockname()[1]
        bridge=Bridge(port=port)
        try:
            self.assertIsNone(bridge.server)
            self.assertIn(str(port),bridge.error)
            blocker.close()
            pump_until(lambda:bridge.server is not None,4)
            self.assertEqual(bridge.error,'')
        finally:
            blocker.close();bridge.close()

    def test_small_drift_never_restarts_audio(self):
        since=None
        for n in range(6000):
            recover,since=recovery_due(100 if n%2 else -100,n/100,0,since)
            self.assertFalse(recover)

    def test_lagging_video_cannot_seek_or_change_audio_rate(self):
        class Media:
            seeks = []
            rates = []
            value = 0
            def duration(self): return 120000
            def position(self): return self.value
            def isPlaying(self): return True
            def playbackRate(self): return 1.0
            def setPosition(self, value): self.seeks.append(value)
            def setPlaybackRate(self, value): self.rates.append(value)
        p=self.player
        original=p.media
        media=Media()
        p.media=media
        p.owner='regression';p.prepared=True;p.last_correction=0
        try:
            for n in range(1,1200):
                now=10+n/100
                media.value=n*10
                p.last_message=now
                p.remote=dict(position=n/100,at=now,playing=True,loop=False,endTime=120,controllable=True,fps=60)
                p.frame_ms=media.value-200
                p.frame_received=now
                with patch('app.time.perf_counter',return_value=now):
                    p.step_clock()
            self.assertEqual(media.seeks,[])
            self.assertEqual(media.rates,[])
        finally:
            p.media=original

    def test_sustained_fault_recovers_but_transient_stall_does_not(self):
        self.assertEqual(recovery_due(1000,2,0,None),(False,None))
        self.assertEqual(recovery_due(1000,4,0,None),(False,4))
        self.assertEqual(recovery_due(1000,5,0,4),(False,4))
        self.assertEqual(recovery_due(1000,5.6,0,4),(True,4))
        self.assertEqual(recovery_due(0,5,0,4),(False,None))


if __name__ == '__main__':
    unittest.main()
