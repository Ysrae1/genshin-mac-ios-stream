import asyncio
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import usb_standby as s


def snapshot():
    return dict(production=True, owner_pid=os.getpid(), parent_pid=os.getpid(),
                created_unix_s=time.time() - 10000, updated_unix_s=time.time(),
                tunnelIPAddress='fd12:3456:789a:1::1', attached_physically=True)


class GuardTests(unittest.IsolatedAsyncioTestCase):
    def test_transfer_trace_requires_explicit_environment_opt_in(self):
        metadata = dict(host='127.0.0.1', port=12345, token='fixture_session_token_123',
                        expires_at=time.time() + 30, pid=os.getpid())
        for value, enabled in [('', False), ('true', False), ('0', False), ('1', True)]:
            with patch.dict(os.environ, {'GS_USB_TRANSFER_TRACE': value}), \
                 patch.object(s.route, 'private_json', return_value=metadata):
                transport = s.StandbyTransport('unused', 'unused', object(), lambda *v: None)
                self.assertIs(transport.stats['usb_transfer_trace_enabled'], enabled)
                self.assertNotIn('usb_transfer_trace', transport.stats)

    def test_tcp_probe_requires_explicit_environment_opt_in(self):
        metadata = dict(host='127.0.0.1', port=12345, token='fixture_session_token_123',
                        expires_at=time.time() + 30, pid=os.getpid())
        for value, enabled in [('', False), ('true', False), ('0', False), ('1', True)]:
            with patch.dict(os.environ, {'GS_USB_TCP_PROBE': value}), \
                 patch.object(s.route, 'private_json', return_value=metadata):
                transport = s.StandbyTransport('unused', 'unused', object(), lambda *v: None)
                self.assertIs(transport.stats['usb_tcp_probe_enabled'], enabled)
                self.assertNotIn('usb_transfer_trace', transport.stats)

    async def test_concrete_owner_error_survives_generic_waiting(self):
        with tempfile.TemporaryDirectory() as directory:
            status = Path(directory) / 'status.json'
            supervisor = s.Supervisor(Path(directory) / 'session.json', status)
            supervisor.accept_owner_line(b'{"status":"assertion_response_rejected"}')
            supervisor.child_exit_code = 1
            supervisor.publish('waiting_phone', 'waiting_for_wired_device_or_phone', force=True)
            await supervisor.status_writer.close()
            value = json.loads(status.read_text())
            self.assertEqual(value['error'], 'assertion_response_rejected')
            self.assertEqual(value['last_concrete_error'], 'assertion_response_rejected')
            self.assertEqual(value['child_exit_code'], 1)
            supervisor.accept_owner_line(b'{"status":"private-text-not-allowed","token":"private"}')
            self.assertEqual(supervisor.last_concrete_error, 'assertion_response_rejected')

    async def test_waiting_and_stopped_status_clear_old_active_count(self):
        with tempfile.TemporaryDirectory() as directory:
            status = Path(directory) / 'status.json'
            supervisor = s.Supervisor(Path(directory) / 'session.json', status)
            for state in ['standby', 'waiting_phone', 'stopped']:
                supervisor.publish(state, stats={'active_sockets': 6}, force=True)
                await supervisor.status_writer.flush()
                self.assertEqual(json.loads(status.read_text())['active_sockets'], 0)
            await supervisor.status_writer.close()

    def test_refresh_heartbeat_does_not_change_identity(self):
        value = snapshot()
        with patch.object(s.route, 'private_json', return_value=value) as read, \
             patch.object(s.route, 'interfaces', return_value=[('fixture', 9, 0x41, 'fd12:3456:789a:1::2')]):
            guard = s.EndpointGuard('fixture', os.getpid(), os.getpid())
            read.return_value = {**value, 'updated_unix_s': time.time()}
            self.assertEqual(str(guard.check()[0]), value['tunnelIPAddress'])

    def test_stale_identity_or_physical_state_rejected(self):
        original = snapshot()
        for changed in [dict(updated_unix_s=time.time() - 4), dict(attached_physically=False),
                        dict(owner_pid=os.getpid() + 1), dict(parent_pid=os.getpid() + 1),
                        dict(production=False), dict(tunnelIPAddress='2001:db8::1')]:
            with patch.object(s.route, 'private_json', return_value={**original, **changed}):
                with self.assertRaises(s.route.Rejected):
                    s.EndpointGuard('fixture', os.getpid(), os.getpid())

    def test_interface_change_rejected(self):
        with patch.object(s.route, 'private_json', return_value=snapshot()), \
             patch.object(s.route, 'interfaces', return_value=[('fixture', 9, 0x41, 'fd12:3456:789a:1::2')]) as interfaces:
            guard = s.EndpointGuard('fixture', os.getpid(), os.getpid())
            interfaces.return_value = [('fixture', 10, 0x41, 'fd12:3456:789a:1::2')]
            with self.assertRaises(s.route.Rejected): guard.check()

    def test_normal_session_expiry_renewal_continues(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            value = dict(host='127.0.0.1', port=12345, token='fixture_session_token_123',
                         pid=os.getpid(), expires_at=time.time() + 20)
            path.write_text(json.dumps(value)); path.chmod(0o600)
            guard = s.SessionGuard(path, value)
            self.assertIsNone(guard.stop_reason())
            path.write_text(json.dumps({**value, 'expires_at': time.time() + 4000}))
            self.assertIsNone(guard.stop_reason())
            path.write_text(json.dumps({**value, 'token': 'another_fixture_token_123'}))
            self.assertEqual(guard.stop_reason(), 'session_changed')


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_output_drains_long_unknown_lines_without_logging_them(self):
        class Child: pass
        child = Child(); child.stdout = asyncio.StreamReader()
        child.stdout.feed_data(b'x' * 100000 + b'\n')
        child.stdout.feed_data(b'{"status":"physical_device_detached"}\n')
        child.stdout.feed_eof()
        with tempfile.TemporaryDirectory() as directory:
            supervisor = s.Supervisor(Path(directory) / 'session', Path(directory) / 'status')
            await supervisor.read_owner_status(child)
            self.assertEqual(supervisor.last_concrete_status, 'physical_device_detached')
            self.assertEqual(supervisor.last_concrete_error, 'physical_device_detached')

    async def test_six_blocked_writers_close_when_assertion_dies(self):
        class Guard:
            failed = False
            def check(self):
                if self.failed: raise s.route.Rejected('fixture_owner_gone')
                return None
        guard = Guard()
        metadata = dict(host='127.0.0.1', port=12345, token='fixture_session_token_123',
                        expires_at=time.time() + 30, pid=os.getpid())
        states = []
        with patch.object(s.route, 'private_json', return_value=metadata):
            transport = s.StandbyTransport('unused', 'unused', guard, lambda *v: states.append(v[0]))
        transport.session.stop_reason = lambda: None
        connected = closed = 0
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
        async def connect():
            r, w = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
            transport.writers.add(w); return r, w
        transport.connect = connect
        task = asyncio.create_task(transport.run())
        try:
            await asyncio.wait_for(ready.wait(), 2)
            guard.failed = True
            await asyncio.wait_for(task, 2); await asyncio.wait_for(gone.wait(), 2)
            self.assertFalse(transport.writers)
            self.assertEqual(transport.stats['active_sockets'], 0)
            self.assertEqual(transport.stats['stop_reason'], 'fixture_owner_gone')
        finally:
            if not task.done(): task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            server.close(); await server.wait_closed()

    async def test_failed_connect_shared_gate_and_stop(self):
        class Guard:
            def check(self): return None
        metadata = dict(host='127.0.0.1', port=12345, token='fixture_session_token_123',
                        expires_at=time.time() + 30, pid=os.getpid())
        with patch.object(s.route, 'private_json', return_value=metadata):
            transport = s.StandbyTransport('unused', 'unused', Guard(), lambda *v: None)
        attempts = []
        async def failed(_):
            attempts.append(time.monotonic()); raise ConnectionRefusedError
        with patch.object(s.Candidate, 'connect', failed):
            tasks = [asyncio.create_task(transport.connect()) for _ in range(6)]
            await asyncio.sleep(.1)
            self.assertEqual(len(attempts), 1)
            transport.stop_now('fixture_stop')
            await asyncio.gather(*tasks, return_exceptions=True)
            self.assertEqual(len(attempts), 1)


if __name__ == '__main__': unittest.main()
