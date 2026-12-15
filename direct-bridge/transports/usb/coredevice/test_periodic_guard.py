"""Production run/worker/forwarder with blocking fake read-only guard; no device."""
import asyncio
import os
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import usb_standby as standby
import usb_helper as helper
import test_usb_transfer_trace as fixtures


class BlockingGuard:
    def __init__(self, loop, *, failure=None):
        self.loop = loop
        self.owner = threading.get_ident()
        self.started = asyncio.Event()
        self.release = threading.Event()
        self.failure = failure
        self.calls = self.active = self.maximum_active = self.sync_calls = 0

    def check(self):
        if threading.get_ident() == self.owner:
            self.sync_calls += 1
            return 'synchronous identity check'
        self.calls += 1; self.active += 1
        self.maximum_active = max(self.maximum_active, self.active)
        self.loop.call_soon_threadsafe(self.started.set)
        try:
            if not self.release.wait(2): raise TimeoutError('fixture release missing')
            if self.failure is not None: raise self.failure
            return 'background identity check'
        finally:
            self.active -= 1


class PeriodicGuardTests(unittest.IsolatedAsyncioTestCase):
    def transport(self, guard):
        metadata = dict(host='127.0.0.1', port=12345, token=fixtures.TOKEN,
                        expires_at=9999999999, pid=os.getpid())
        with patch.dict(os.environ, {'GS_USB_TCP_PROBE':'0', 'GS_USB_MEDIA_MAXSEG':'0',
                                    'GS_USB_TRANSFER_TRACE':'0'}), \
             patch.object(standby.route, 'private_json', return_value=metadata):
            t = standby.StandbyTransport('unused', 'unused', guard, lambda *args: None)
        t.session.stop_reason = lambda: None
        return t

    async def exercise_run(self, mode):
        failure = standby.route.Rejected('fixture_guard_gone') if mode in ('failure','cancel') else None
        guard = BlockingGuard(asyncio.get_running_loop(), failure=failure)
        t = self.transport(guard)
        timing = SimpleNamespace(value={})
        now = time.monotonic()
        t.loop_probe = standby.LoopPhaseProbe(timing, now, now+60, callbacks=[])
        fixture = fixtures.TransferTraceTests.setup_forward(self, [fixtures.HEADER+b'MEDIA'], blocked=True)
        phone, upstream, local, down, _, _, upstream_connect = fixture
        connects = 0
        async def connect():
            nonlocal connects
            connects += 1
            if connects != 1: await asyncio.Event().wait()
            await guard.started.wait()
            t.writers.add(down)
            return phone, down
        t.connect = connect
        self.assertIs(t.forwarder, helper.forward_keepalive)
        with patch.object(helper.asyncio, 'open_connection', upstream_connect):
            task = asyncio.create_task(t.run())
            try:
                await asyncio.wait_for(guard.started.wait(), 1)
                await asyncio.wait_for(down.entered_drain.wait(), 1)
                self.assertEqual(b''.join(down.parts), fixtures.HEADER+b'MEDIA')
                await asyncio.sleep(.22)
                self.assertEqual(guard.calls, 1)
                self.assertEqual(guard.maximum_active, 1)
                self.assertEqual(guard.sync_calls, 1)  # Initial run check unchanged.
                if mode == 'stop': t.stop_now('fixture_stop')
                elif mode == 'cancel':
                    task.cancel(); await asyncio.sleep(.01)
                    task.cancel(); await asyncio.sleep(.01)
                    self.assertFalse(task.done())
                if mode != 'failure': self.assertTrue(down.closed)
                guard.release.set()
                if mode == 'cancel':
                    with self.assertRaises(asyncio.CancelledError): await asyncio.wait_for(task, 1)
                    self.assertTrue(t.stats['cancelled_periodic_guard_failed'])
                else: await asyncio.wait_for(task, 1)
                self.assertTrue(down.closed)
                self.assertFalse(t.writers)
                self.assertEqual(t.stats['active_sockets'], 0)
                self.assertEqual(guard.active, 0)
                self.assertEqual(guard.calls, 1)
                expected = {'failure':'fixture_guard_gone','stop':'fixture_stop','cancel':'cancelled'}[mode]
                self.assertEqual(t.stats['stop_reason'], expected)
                if mode == 'failure':
                    spans=timing.value['loop_phase_probe']['spans']
                    bg=[s for s in spans if s['phase']=='guard_check_background']
                    self.assertEqual(len(bg), 1)
                    self.assertFalse(bg[0]['on_event_loop_thread'])
                    self.assertTrue(bg[0]['failed'])
            finally:
                guard.release.set()
                if not task.done(): task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_blocked_periodic_guard_media_advances_and_failure_stops(self):
        await self.exercise_run('failure')

    async def test_stop_closes_immediately_and_joins_single_query(self):
        await self.exercise_run('stop')

    async def test_repeated_cancel_drains_owned_failure_and_preserves_cancel(self):
        await self.exercise_run('cancel')

    async def test_late_connect_after_stop_never_enters_forwarder(self):
        guard=BlockingGuard(asyncio.get_running_loop()); t=self.transport(guard)
        entered, release=asyncio.Event(), asyncio.Event()
        writer=fixtures.Writer(); forwarded=[]
        async def connect():
            entered.set(); await release.wait()
            t.writers.add(writer)
            return object(),writer
        async def forward(*args): forwarded.append(True)
        t.connect,t.forwarder=connect,forward
        task=asyncio.create_task(t.worker(0))
        await entered.wait();t.stop_now('fixture_stop');release.set()
        await task
        self.assertEqual(forwarded,[])
        self.assertTrue(writer.closed)
        self.assertFalse(t.writers)
        self.assertEqual(t.stats['authenticated_sockets'],0)

    async def test_base_periodic_hook_stays_sync_and_exception_identity_preserved(self):
        failure=standby.route.Rejected('fixture')
        t=self.transport(BlockingGuard(asyncio.get_running_loop()))
        thread=threading.get_ident()
        def check():
            self.assertEqual(threading.get_ident(),thread)
            raise failure
        t.check=check
        with self.assertRaises(standby.route.Rejected) as caught:
            await standby.Candidate.periodic_check(t)
        self.assertIs(caught.exception,failure)


if __name__=='__main__':unittest.main()
