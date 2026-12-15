"""Offline phase timings with fake clocks and callback lists; no real GC/USB."""
import asyncio
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import usb_standby as standby
import usb_helper as helper
from test_usb_tcp_probe import VirtualClock, Writer
import test_usb_transfer_trace as transfer_fixtures


class LoopPhaseTests(unittest.TestCase):
    def phase(self):
        clock = VirtualClock()
        other = lambda *args: None
        callbacks = [other]
        timing = SimpleNamespace(value={})
        probe = standby.LoopPhaseProbe(timing, 1000.0, 1060.0,
                                       clock=clock, callbacks=callbacks)
        return probe, clock, callbacks, other

    def transport(self, flag='1'):
        metadata = dict(host='127.0.0.1', port=12345, token='fixture_loop_token_123',
                        expires_at=9999999999, pid=os.getpid())
        with patch.dict(os.environ, {'GS_USB_TCP_PROBE': flag}), \
             patch.object(standby.route, 'private_json', return_value=metadata):
            return standby.StandbyTransport('unused', 'unused', object(), lambda *args: None)

    def test_off_has_no_factory_callback_or_diagnostic_clock(self):
        with patch.object(standby, 'LoopPhaseProbe', side_effect=AssertionError('disabled')):
            transport = self.transport('0')
            self.assertIsNone(transport.loop_probe)
            self.assertFalse(hasattr(transport.service, 'usb_loop_phase_factory'))
            with patch.object(standby.Candidate, 'check', return_value='unchanged'):
                self.assertEqual(transport.check(), 'unchanged')
            transport.stop_now('fixture')

    def test_threshold_counts_ring_and_numeric_gc_generation(self):
        probe, clock, callbacks, other = self.phase()
        for _ in range(70):
            start = probe.begin(); clock.now += .025
            probe.record('guard_check', start)
        start = probe.begin(); clock.now += .001; probe.record('atomic_status', start)
        probe.callback('start', {'generation': 2}); clock.now += .030
        probe.callback('stop', {'generation': 2, 'collected': 10})
        self.assertEqual(probe.value['counts'], {'guard_check': 70, 'atomic_status': 1,
            'guard_check_background': 0, 'status_snapshot_encode': 0, 'gc': 1})
        self.assertEqual(len(probe.value['spans']), 64)
        self.assertEqual(probe.value['dropped_spans'], 7)
        self.assertEqual(probe.value['spans'][-1]['generation'], 2)
        self.assertEqual(probe.value['spans'][-1]['phase'], 'gc')
        probe.stop('fixture')
        self.assertEqual(callbacks, [other])

    def test_window_expiry_removes_only_owned_callback_and_stops_clock(self):
        probe, clock, callbacks, other = self.phase()
        clock.now = 1060.0
        self.assertIsNone(probe.begin())
        self.assertEqual(probe.value['end_cause'], 'duration_limit')
        self.assertEqual(callbacks, [other])
        probe.clock = lambda: self.fail('ended probe must not read clock')
        probe.callback('start', {'generation': 0})
        self.assertIsNone(probe.begin())
        probe.stop('second stop')

    def test_crossing_deadline_records_span_then_cleans_up(self):
        probe, clock, callbacks, other = self.phase()
        clock.now = 1059.99; started = probe.begin(); clock.now = 1060.03
        probe.record('guard_check', started)
        self.assertTrue(probe.value['spans'][-1]['crosses_deadline'])
        self.assertEqual(probe.value['end_cause'], 'duration_limit')
        self.assertEqual(callbacks, [other])

    def test_guard_result_and_exception_unchanged_with_span(self):
        transport = self.transport(); probe, clock, callbacks, other = self.phase()
        transport.loop_probe = probe
        def check(_): clock.now += .025; return 'original result'
        with patch.object(standby.Candidate, 'check', check):
            self.assertEqual(transport.check(), 'original result')
        failure = standby.route.Rejected('fixture')
        def failed(_): clock.now += .030; raise failure
        with patch.object(standby.Candidate, 'check', failed):
            with self.assertRaises(standby.route.Rejected) as caught: transport.check()
        self.assertIs(caught.exception, failure)
        self.assertTrue(probe.value['spans'][-1]['failed'])
        transport.stop_now('fixture')
        self.assertEqual(callbacks, [other])

    def test_snapshot_encode_is_loop_phase_and_error_is_preserved(self):
        supervisor = standby.Supervisor('unused', 'unused')
        probe, clock, callbacks, other = self.phase()
        supervisor.transport = SimpleNamespace(loop_probe=probe)
        def encode(data):
            self.assertEqual(data['state'], 'transmitting')
            clock.now += .030
            return 'immutable json'
        with patch.object(standby.json, 'dumps', encode), \
             patch.object(supervisor.status_writer, 'submit') as submit:
            supervisor.publish('transmitting', force=True)
        submit.assert_called_once_with('immutable json', terminal=False, diagnostic=True)
        self.assertEqual(probe.value['counts']['status_snapshot_encode'], 1)
        self.assertEqual(probe.value['counts']['atomic_status'], 0)
        failure = OSError('fixture')
        def fail(*args): clock.now += .022; raise failure
        with patch.object(standby.json, 'dumps', fail):
            with self.assertRaises(OSError) as caught: supervisor.publish('stopped', force=True)
        self.assertIs(caught.exception, failure)
        self.assertTrue(probe.value['spans'][-1]['failed'])
        probe.stop('fixture'); self.assertEqual(callbacks, [other])


class LoopPhaseLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_standby_keepalive_media_preserves_real_phase_factory(self):
        fixture = transfer_fixtures.TransferTraceTests.setup_forward(
            self, [transfer_fixtures.HEADER + b'MEDIA'], blocked=True)
        phone, upstream, local_writer, usb_writer, _, _, connect = fixture
        metadata = dict(host='127.0.0.1', port=12345, token=transfer_fixtures.TOKEN,
                        expires_at=9999999999, pid=os.getpid())
        callbacks, sampled = [], asyncio.Event()
        phase_class = standby.LoopPhaseProbe
        def phase(*args): return phase_class(*args, callbacks=callbacks)
        def read(sock): sampled.set(); return {'tcp_info_available': False}
        usb_writer.get_extra_info = lambda name: object()
        with patch.dict(os.environ, {'GS_USB_TCP_PROBE': '1'}), \
             patch.object(standby.route, 'private_json', return_value=metadata), \
             patch.object(standby, 'LoopPhaseProbe', side_effect=phase), \
             patch.object(helper, 'usb_tcp_snapshot_reader', return_value=read), \
             patch.object(helper.asyncio, 'open_connection', connect):
            transport = standby.StandbyTransport('unused', 'unused',
                SimpleNamespace(check=lambda: 'original guard result'), lambda *args: None)
            transport.session.stop_reason = lambda: None
            self.assertIs(transport.forwarder, helper.forward_keepalive)
            task = asyncio.create_task(transport.forwarder(phone, usb_writer,
                transport.service, transport.stats))
            try:
                await asyncio.wait_for(sampled.wait(), 1)
                stream = transport.stats['usb_transfer_trace']['streams'][-1]
                self.assertIs(stream['loop_phase_probe'], transport.loop_probe.value)
                self.assertEqual(transport.check(), 'original guard result')
                supervisor = standby.Supervisor('unused', 'unused')
                supervisor.transport = transport
                with patch.object(supervisor.status_writer, 'submit'):
                    supervisor.publish('transmitting', stats=transport.stats, force=True)
                self.assertEqual(stream['loop_phase_probe']['counts']['guard_check'], 1)
                self.assertEqual(stream['loop_phase_probe']['counts']['status_snapshot_encode'], 1)
                usb_writer.release_drain.set()
                await asyncio.wait_for(task, 1)
                self.assertEqual(stream['loop_phase_probe']['end_cause'], 'stream_eof')
                self.assertEqual(callbacks, [])
                self.assertEqual(b''.join(usb_writer.parts), transfer_fixtures.HEADER + b'MEDIA')
            finally:
                task.cancel(); await asyncio.gather(task, return_exceptions=True)

    async def test_tcp_duration_and_stream_stop_both_remove_gc_callback(self):
        for finish_early in (False, True):
            clock = VirtualClock(); callbacks = [lambda *args: None]
            other = callbacks[0]
            timing = helper.MediaTransferTrace({}, 0)
            writer = Writer(); writer.get_extra_info = lambda name: object()
            def factory(timing, started, deadline):
                return standby.LoopPhaseProbe(timing, started, deadline,
                    clock=clock, callbacks=callbacks)
            probe = helper.MediaTCPProbe(timing, writer,
                reader=lambda sock: {'tcp_info_available': False},
                clock=clock, sleep=clock.sleep, phase_factory=factory)
            self.assertEqual(len(callbacks), 2)
            if finish_early: await probe.stop('stream_cancelled')
            else: await asyncio.wait_for(probe.task, 1)
            self.assertEqual(callbacks, [other])
            self.assertEqual(timing.value['loop_phase_probe']['end_cause'],
                             'stream_cancelled' if finish_early else 'duration_limit')

    async def test_missing_socket_cleans_callback_without_timer(self):
        clock = VirtualClock(); callbacks = []
        timing = helper.MediaTransferTrace({}, 0)
        writer = Writer(); writer.get_extra_info = lambda name: None
        probe = helper.MediaTCPProbe(timing, writer, clock=clock,
            phase_factory=lambda timing, started, deadline: standby.LoopPhaseProbe(
                timing, started, deadline, clock=clock, callbacks=callbacks))
        self.assertIsNone(probe.task)
        self.assertEqual(callbacks, [])
        self.assertEqual(timing.value['loop_phase_probe']['end_cause'], 'socket_unavailable')


if __name__ == '__main__': unittest.main()
