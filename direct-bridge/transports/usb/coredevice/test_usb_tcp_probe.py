"""Offline fake-writer/clock tests; no network, device or real getsockopt calls."""
import asyncio
import json
import unittest
from unittest.mock import patch

import test_usb_transfer_trace as fixtures
import usb_helper as helper

Writer, HEADER, TOKEN = fixtures.Writer, fixtures.HEADER, fixtures.TOKEN


class VirtualClock:
    def __init__(self, late_once=0.0):
        self.now = 1000.0
        self.late_once = late_once

    def __call__(self): return self.now

    async def sleep(self, delay):
        self.now += delay + self.late_once
        self.late_once = 0.0
        await asyncio.sleep(0)


class USBTCPProbeTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self, **kwargs):
        return fixtures.TransferTraceTests.setup_forward(self, [HEADER + b'PAYLOAD'], **kwargs)

    async def complete(self, fixture):
        return await fixtures.TransferTraceTests.complete(self, fixture)

    async def test_default_off_does_not_create_probe_or_read_socket(self):
        with patch.object(helper, 'MediaTCPProbe', side_effect=AssertionError('must remain off')):
            for flag in (None, False, 1, '1'):
                fixture = self.fixture()
                fixture[5].update(transport='coredevice-usb', usb_tcp_probe_enabled=flag)
                result = await self.complete(fixture)
                self.assertNotIn('usb_transfer_trace', result)

    async def test_non_native_or_non_media_never_samples(self):
        with patch.object(helper, 'MediaTCPProbe', side_effect=AssertionError('wrong flow')):
            for transport, path in [('usbmux', '/native/stream'), ('coredevice-usb', '/status')]:
                fixture = self.fixture(path=path)
                fixture[5].update(transport=transport, usb_tcp_probe_enabled=True)
                await self.complete(fixture)

    async def test_usb_writer_selection_and_finish_cancel(self):
        fixture = self.fixture(blocked=True)
        phone, upstream, local_writer, usb_writer, service, stats, connect = fixture
        stats.update(transport='coredevice-usb', usb_tcp_probe_enabled=True)
        usb_socket, wrong_socket = object(), object()
        usb_writer.get_extra_info = lambda name: usb_socket if name == 'socket' else None
        local_writer.get_extra_info = lambda name: wrong_socket
        sampled, ready = [], asyncio.Event()
        def read(connection):
            sampled.append(connection); ready.set()
            return dict(tcp_info_available=True, tcp_tx_retransmit_bytes=100,
                        tcp_retransmit_timeout_ms=230, tcp_send_buffer_used_bytes=8000)
        with patch.object(helper, 'usb_tcp_snapshot_reader', return_value=read), \
             patch.object(helper.asyncio, 'open_connection', connect):
            task = asyncio.create_task(helper.forward_one(phone, usb_writer, service, stats))
            await asyncio.wait_for(ready.wait(), 1)
            usb_writer.release_drain.set()
            await asyncio.wait_for(task, 1)
            probe = stats['usb_transfer_trace']['streams'][-1]['tcp_probe']
            count = len(sampled)
            await asyncio.sleep(0)
            self.assertEqual(len(sampled), count)
        self.assertEqual(set(sampled), {usb_socket})
        self.assertEqual(probe['end_cause'], 'stream_eof')
        self.assertGreater(probe['available_total'], 0)
        self.assertEqual(b''.join(usb_writer.parts), HEADER + b'PAYLOAD')
        self.assertTrue(local_writer.closed)
        text = json.dumps(probe)
        for secret in (TOKEN, 'PAYLOAD', '127.0.0.1'):
            self.assertNotIn(secret, text)

    async def test_cancelled_forward_stops_sampler(self):
        fixture = self.fixture(blocked=True)
        phone, upstream, local_writer, usb_writer, service, stats, connect = fixture
        stats.update(transport='coredevice-usb', usb_tcp_probe_enabled=True)
        usb_writer.get_extra_info = lambda name: object()
        read = lambda connection: dict(tcp_info_available=False)
        with patch.object(helper, 'usb_tcp_snapshot_reader', return_value=read), \
             patch.object(helper.asyncio, 'open_connection', connect):
            task = asyncio.create_task(helper.forward_one(phone, usb_writer, service, stats))
            await asyncio.wait_for(usb_writer.entered_drain.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
        stream = stats['usb_transfer_trace']['streams'][-1]
        self.assertEqual(stream['tcp_probe']['end_cause'], 'stream_cancelled')
        self.assertEqual(stream['outcome'], 2)
        self.assertTrue(local_writer.closed)

    async def test_sixty_second_limit_no_rearming_and_bounded_samples(self):
        clock = VirtualClock()
        writer = Writer(); writer.get_extra_info = lambda name: object()
        timing = helper.MediaTransferTrace({}, 0)
        timing.value.update(read_bytes=1234, drained_bytes=1000, completed_cycles=7)
        calls = []
        def read(connection):
            calls.append(clock())
            return dict(tcp_info_available=True, tcp_tx_retransmit_bytes=len(calls) * 10)
        probe = helper.MediaTCPProbe(timing, writer, reader=read, clock=clock, sleep=clock.sleep)
        await asyncio.wait_for(probe.task, 1)
        self.assertEqual(probe.value['end_cause'], 'duration_limit')
        self.assertLessEqual(len(calls), 1201)
        self.assertGreaterEqual(len(calls), 1199)
        self.assertLessEqual(max(calls), 1060.0)
        self.assertGreaterEqual(min(calls), 1000.0)
        self.assertTrue(all(b > a for a, b in zip(calls, calls[1:])))
        self.assertEqual(probe.value['samples'][-1]['response_drained_offset'], 1000)
        self.assertEqual(probe.value['tx_retransmit_bytes_delta'], (len(calls) - 1) * 10)
        await probe.stop('stream_eof')
        self.assertEqual(probe.value['end_cause'], 'duration_limit')

    async def test_loop_lateness_is_separate_and_skips_catchup(self):
        clock = VirtualClock(late_once=.2)
        writer = Writer(); writer.get_extra_info = lambda name: object()
        timing = helper.MediaTransferTrace({}, 0)
        probe = helper.MediaTCPProbe(timing, writer, reader=lambda connection: dict(
            tcp_info_available=True, tcp_retransmit_timeout_ms=230,
            tcp_rtt_smoothed_ms=2), clock=clock, sleep=clock.sleep)
        await asyncio.wait_for(probe.task, 1)
        self.assertGreaterEqual(probe.value['max_sample_lateness_ms'], 199)
        self.assertGreaterEqual(probe.value['missed_deadlines'], 3)
        self.assertEqual(probe.value['samples'][1]['tcp_rtt_smoothed_ms'], 2)

    async def test_diagnostic_failure_does_not_change_forwarded_bytes(self):
        fixture = self.fixture(blocked=True)
        phone, upstream, local_writer, usb_writer, service, stats, connect = fixture
        stats.update(transport='coredevice-usb', usb_tcp_probe_enabled=True)
        usb_writer.get_extra_info = lambda name: object()
        ready = asyncio.Event()
        def broken(connection):
            ready.set(); raise OSError('private error must not be logged')
        with patch.object(helper, 'usb_tcp_snapshot_reader', return_value=broken), \
             patch.object(helper.asyncio, 'open_connection', connect):
            task = asyncio.create_task(helper.forward_one(phone, usb_writer, service, stats))
            await asyncio.wait_for(ready.wait(), 1)
            usb_writer.release_drain.set()
            await asyncio.wait_for(task, 1)
        probe = stats['usb_transfer_trace']['streams'][-1]['tcp_probe']
        self.assertGreater(probe['failed_total'], 0)
        self.assertEqual(b''.join(usb_writer.parts), HEADER + b'PAYLOAD')
        self.assertNotIn('private error', json.dumps(probe))


if __name__ == '__main__': unittest.main()
