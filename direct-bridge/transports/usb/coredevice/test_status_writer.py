import asyncio
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import usb_standby as standby
import usb_helper as helper
import test_usb_transfer_trace as fixtures
from status_writer import StatusWriter


class StatusWriterTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_writer_allows_real_forward_and_latest_terminal_wins(self):
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        written, threads = [], []
        def write(path, encoded):
            threads.append(threading.get_ident())
            if not written:
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(2): raise TimeoutError('fixture writer not released')
            written.append(json.loads(encoded))
        writer = StatusWriter('unused', write)
        writer.submit('{"state":"first"}', diagnostic=True)
        await asyncio.wait_for(entered.wait(), 1)
        close = None
        try:
            fixture = fixtures.TransferTraceTests.setup_forward(self, [fixtures.HEADER, b'MEDIA'])
            phone, upstream, local, down, service, stats, connect = fixture
            with patch.object(helper.asyncio, 'open_connection', connect):
                await asyncio.wait_for(helper.forward_keepalive(phone, down, service, stats), .5)
            self.assertEqual(b''.join(down.parts), fixtures.HEADER + b'MEDIA')
            for n in range(30): writer.submit(json.dumps({'state': 'pending', 'n': n}))
            self.assertIsInstance(writer.pending[0], str)
            writer.submit('{"state":"stopped"}', terminal=True)
            self.assertFalse(writer.submit('{"state":"stale"}'))
            close = asyncio.create_task(writer.close())
            await asyncio.sleep(.01)
            self.assertFalse(close.done())
            release.set(); await asyncio.wait_for(close, 1)
            self.assertEqual(written, [{'state': 'first'}, {'state': 'stopped'}])
            self.assertEqual(len(set(threads)), 1)
            self.assertNotEqual(threads[0], threading.get_ident())
            self.assertFalse(writer.thread.is_alive())
            self.assertEqual(writer.snapshot_metrics()['overwritten_pending'], 30)
            self.assertFalse(writer.snapshot_metrics()['on_event_loop_thread'])
        finally:
            release.set()
            await writer.close()

    async def test_publish_freezes_nested_snapshot_and_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'status'
            supervisor = standby.Supervisor('unused', path)
            data = {'rows': [[1, 2]], 'active_sockets': 2}
            supervisor.publish('transmitting', stats=data, force=True)
            data['rows'][0][1] = 999
            data['rows'].append([3])
            await supervisor.status_writer.flush()
            self.assertEqual(json.loads(path.read_text())['rows'], [[1, 2]])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            supervisor.publish('stopped', force=True)
            await supervisor.status_writer.close()
            self.assertEqual(json.loads(path.read_text())['state'], 'stopped')
            self.assertEqual(list(Path(directory).glob('*.tmp')), [])

    async def test_io_error_is_contained_until_drain_and_worker_reclaimed(self):
        failure = OSError(5, 'fixture')
        def fail(path, encoded): raise failure
        writer = StatusWriter('unused', fail)
        self.assertTrue(writer.submit('{}', terminal=True))
        await asyncio.sleep(0)
        with self.assertRaises(OSError) as caught: await writer.close()
        self.assertIs(caught.exception, failure)
        self.assertEqual(writer.snapshot_metrics()['failures'], 1)
        self.assertFalse(writer.thread.is_alive())

    async def test_failed_intermediate_write_can_publish_final_stopped(self):
        written = []
        def write(path, encoded):
            if not written:
                written.append('failure'); raise OSError(5, 'fixture')
            written.append(json.loads(encoded)['state'])
        writer = StatusWriter('unused', write)
        writer.submit('{"state":"first"}')
        with self.assertRaises(OSError): await writer.flush()
        writer.submit('{"state":"stopped"}', terminal=True)
        await writer.close()
        self.assertEqual(written, ['failure', 'stopped'])
        self.assertEqual(writer.snapshot_metrics()['failures'], 1)

    async def test_supervisor_run_flushes_final_stopped_on_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'status'
            supervisor = standby.Supervisor('unused', path)
            supervisor.stop.set()
            await supervisor.run()
            self.assertEqual(json.loads(path.read_text())['state'], 'stopped')
            self.assertFalse(supervisor.status_writer.thread.is_alive())

    async def test_cleanup_failure_still_reclaims_started_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor = standby.Supervisor('unused', Path(directory) / 'status')
            supervisor.publish('standby', force=True)
            supervisor.stop.set()
            failure = RuntimeError('fixture cleanup')
            async def fail(): raise failure
            supervisor.stop_child = fail
            with self.assertRaises(RuntimeError) as caught: await supervisor.run()
            self.assertIs(caught.exception, failure)
            self.assertFalse(supervisor.status_writer.thread.is_alive())


if __name__ == '__main__': unittest.main()
