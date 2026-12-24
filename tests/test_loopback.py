import http.client
import json
import unittest
from test_transport import APP, Bridge
from sync import target_ms


class LoopbackTests(unittest.TestCase):
    def test_dual_loopback(self):
        bridge = Bridge(port=0)
        try:
            self.assertEqual(bridge.server.server_address[0], '127.0.0.1')
            self.assertEqual(bridge.server6.server_address[0], '::1')
            for host in ('localhost', '127.0.0.1', '::1'):
                connection = http.client.HTTPConnection(host, bridge.server.server_port, timeout=1)
                connection.request("GET", "/hello")
                res = connection.getresponse()
                self.assertEqual(res.status, 200)
                self.assertEqual(json.loads(res.read())['token'], bridge.token)
                connection.request("GET", "/hello", headers={'Origin': 'null'})
                self.assertEqual(connection.getresponse().status, 403)
                connection.close()
        finally:
            bridge.close()

    def test_loop_time(self):
        state = dict(position=7.9, playing=True, loop=True, startTime=2, endTime=8, at=1)
        self.assertAlmostEqual(target_ms(state, 1.2), 2100)
        self.assertAlmostEqual(target_ms(state, 1.2, 2, -25), 4175)
        self.assertAlmostEqual(target_ms(dict(state,startTime=0), 1.2),100)
