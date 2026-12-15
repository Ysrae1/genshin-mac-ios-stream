import asyncio
import ipaddress
import os
import time
import unittest
from unittest.mock import patch
import stream_candidate as s

TOKEN = 'offline_candidate_token_123'


class EndpointTests(unittest.TestCase):
    def test_reject_non120s_or_invalid_endpoint(self):
        now = time.time()
        value = dict(candidate=True, tcp_ready=False, wired_preflight=True, rsd_opened=False,
                     owner_pid=os.getpid(), created_unix_s=now, expires_unix_s=now + 30,
                     tunnelIPAddress='fd12:3456:789a:1::1')
        with patch.object(s.route, 'private_json', return_value=value):
            with self.assertRaises(s.route.Rejected): s.EndpointGuard('fixture')
        value['expires_unix_s'] = now + 120; value['wired_preflight'] = False
        with patch.object(s.route, 'private_json', return_value=value):
            with self.assertRaises(s.route.Rejected): s.EndpointGuard('fixture')

    def test_changed_endpoint_stops(self):
        now = time.time()
        value = dict(candidate=True, tcp_ready=False, wired_preflight=True, rsd_opened=False,
                     owner_pid=os.getpid(), created_unix_s=now, expires_unix_s=now + 120,
                     tunnelIPAddress='fd12:3456:789a:1::1')
        with patch.object(s.route, 'private_json', return_value=value) as read, \
             patch.object(s.route, 'interfaces', return_value=[('fixture', 9, 0x41, 'fd12:3456:789a:1::2')]):
            guard = s.EndpointGuard('fixture')
            read.return_value = {**value, 'expires_unix_s': now + 119}
            with self.assertRaises(s.route.Rejected): guard.check()


class ForwardingTests(unittest.IsolatedAsyncioTestCase):
    async def test_guard_failure_closes_six_blocked_connections(self):
        class Guard:
            failed = False
            def check(self):
                if self.failed: raise s.route.Rejected('fixture_endpoint_gone')
                return None
        guard = Guard()
        metadata = dict(host='127.0.0.1', port=12345, token=TOKEN, expires_at=time.time() + 60, pid=os.getpid())
        with patch.object(s.route, 'private_json', return_value=metadata):
            candidate = s.Candidate('unused', 'unused', endpoint_guard=guard)
        candidate.session.stop_reason = lambda: None
        connected, closed = 0, 0
        ready = asyncio.Event(); gone = asyncio.Event()
        async def peer(reader, writer):
            nonlocal connected, closed
            connected += 1
            if connected == 6: ready.set()
            try: self.assertEqual(await reader.read(), b'')
            finally:
                writer.close(); await writer.wait_closed(); closed += 1
                if closed == 6: gone.set()
        server = await asyncio.start_server(peer, '127.0.0.1', 0)
        async def fixture_connect():
            reader, writer = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
            candidate.writers.add(writer)
            return reader, writer
        candidate.connect = fixture_connect
        task = asyncio.create_task(candidate.run())
        try:
            await asyncio.wait_for(ready.wait(), 2)
            guard.failed = True
            result = await asyncio.wait_for(task, 2)
            await asyncio.wait_for(gone.wait(), 2)
            self.assertEqual(result['stop_reason'], 'fixture_endpoint_gone')
            self.assertEqual(result['active_sockets'], 0)
            self.assertFalse(candidate.writers)
        finally:
            if not task.done(): task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            server.close(); await server.wait_closed()

    async def test_production_forwarder_does_not_replay_post_after_lost_response(self):
        requests = []
        async def upstream(reader, writer):
            try:
                requests.append(await reader.readuntil(b'\r\n\r\n') + await reader.readexactly(2))
            finally: writer.close(); await writer.wait_closed()
        server = await asyncio.start_server(upstream, '127.0.0.1', 0)
        service_class, forwarder = s.forwarding_for(True)
        service = service_class(dict(host='127.0.0.1', port=server.sockets[0].getsockname()[1], token=TOKEN))
        reader = asyncio.StreamReader()
        reader.feed_data((f'POST /frame HTTP/1.1\r\nX-Session-Token: {TOKEN}\r\n'
            'Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}').encode())
        class Writer:
            def write(self, data): raise AssertionError('incomplete response was forwarded')
            async def drain(self): pass
        try:
            with self.assertRaises(asyncio.IncompleteReadError):
                await forwarder(reader, Writer(), service, dict(requests=0, response_bytes=0))
            self.assertEqual(len(requests), 1)
        finally: server.close(); await server.wait_closed()


if __name__ == '__main__': unittest.main()
