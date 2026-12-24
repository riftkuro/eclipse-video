import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_transport import APP, Player, Request


class ClockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'prefs.json'
        path.write_text(json.dumps(dict(autoUpdate=False, volume=0)))
        self.p = p = Player(0, path)
        p.timer.stop()
        self.seq = 0

    def tearDown(self):
        p = self.p
        p.timer.stop()
        p.bridge.close()
        p.media.stop()
        p.deleteLater()
        APP.processEvents()

    def send(self, action, **extra):
        self.seq += 1
        r = Request(dict(session='editor', seq=self.seq, at=time.perf_counter(), action=action, **extra))
        self.p.command(r)
        return r

    def test_detached_local_playback(self):
        self.p.sync.setChecked(False)
        with patch.object(self.p.media, 'pause') as pause:
            self.send('state', position=1)
            self.send('stop', position=1)
            self.send('disconnect')
            pause.assert_not_called()

    def test_delay_during_playback(self):
        self.send('state', playing=True, position=12)
        self.p.offset.setValue(120)
        self.assertTrue(self.p.pending_seek)

    def test_pending_arm_stop(self):
        self.send('state')
        self.p.arm_request = r = Request({})
        self.send('stop')
        self.assertTrue(r.done.is_set())
        self.assertIsNone(self.p.arm_request)

    def test_short_loop(self):
        self.send('state', position=3.01, playing=True, loop=True, startTime=3, endTime=3.12)
        p = self.p
        p.last_target = 3110
        p.prepared = True
        with patch.object(p.media, 'isPlaying', return_value=True), patch.object(p.media, 'duration', return_value=8000), patch.object(p.media, 'setPosition') as seek:
            p.step_clock()
            seek.assert_called_once()
            self.assertTrue(3000 <= seek.call_args.args[0] < 3120)

    def test_mute_restore(self):
        self.p.volume.setValue(37)
        self.p.mute.setChecked(True)
        self.assertTrue(self.p.audio.isMuted())
        self.p.mute.setChecked(False)
        self.assertEqual(self.p.volume.value(), 37)
        self.assertFalse(self.p.audio.isMuted())

    def test_rejected_file_change(self):
        p = self.p
        p.open_video(Path(self.p.settings_path).parent / 'missing.mp4')
        self.assertFalse(p.prepared)

    def test_variable_frame_duration(self):
        p = self.p
        p.frame_ms, p.frame_end_ms = 7950, 8005
        p.arm_until = time.perf_counter() + 1
        p.arm_request = request = Request({})
        with patch.object(p.media, 'hasVideo', return_value=True):
            p.arm_target = 8006
            p.finish_arm(time.perf_counter())
            self.assertFalse(request.done.is_set())
            p.arm_target = 8000
            p.finish_arm(time.perf_counter())
            self.assertTrue(request.done.is_set())
            self.assertTrue(request.result['ready'])

    def test_rate_follows_sustained_clock_error(self):
        p = self.p
        p.speed.setValue(1.5)
        p.sync.setChecked(True)
        with patch.object(p.media, 'setPlaybackRate') as rate, patch.object(p.media, 'setPosition') as seek:
            for i in range(180):
                p.last_drift = -120 if i % 2 else 120
                p.track_rate(10+i/100, 1.5)
            rate.assert_not_called()
            for i in range(230):
                p.last_drift = -120
                p.track_rate(12+i/100, 1.5)
            rate.assert_called_once_with(1.5 * .99)
            self.assertEqual(p.speed.value(), 1.5)
            p.sync.setChecked(False)
            rate.assert_called_with(1.5)
            seek.assert_not_called()

    def test_rate_returns_to_normal(self):
        p = self.p
        with patch.object(p.media, 'setPlaybackRate') as rate:
            for i in range(110):
                p.last_drift = 90
                p.track_rate(20+i/100, 1)
            rate.assert_called_once_with(1.01)
            for i in range(220):
                p.last_drift = 5
                p.track_rate(22+i/100, 1)
            rate.assert_called_with(1)
            self.assertEqual(rate.call_count, 2)
