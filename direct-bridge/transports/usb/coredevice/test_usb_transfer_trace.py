"""Offline transfer-trace contract tests; no device, credentials or live service."""
import asyncio
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import usb_helper as helper

TOKEN = 'offline_trace_fixture_token_123'
HEADER = b'HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n\r\n'


class PhoneReader:
    def __init__(self, path='/native/stream', method='GET'):
        self.watch_cancelled = False
        self.head = (f'{method} {path} HTTP/1.1\r\nX-Session-Token: {TOKEN}\r\n'
            + ('Content-Type: application/json\r\nContent-Length: 2\r\n' if method == 'POST' else '')
            + '\r\n').encode()

    async def readuntil(self, separator): return self.head
    async def readexactly(self, size): return b'{}' if size else b''
    async def read(self, size):
        try: await asyncio.Event().wait()
        finally: self.watch_cancelled = True


class UpstreamReader:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.reads = 0
    async def read(self, size):
        self.reads += 1
        return self.chunks.pop(0) if self.chunks else b''


class Writer:
    def __init__(self, blocked=False):
        self.parts = []
        self.closed = False
        self.waited_closed = False
        self.blocked = blocked
        self.entered_drain = asyncio.Event()
        self.release_drain = asyncio.Event()
        self.transport = self
    def write(self, data): self.parts.append(bytes(data))
    async def drain(self):
        self.entered_drain.set()
        if self.blocked: await self.release_drain.wait()
    def close(self): self.closed = True
    async def wait_closed(self): self.waited_closed = True
    def get_write_buffer_size(self): return 37 if self.blocked and not self.release_drain.is_set() else 0


class TraceClock:
    def __init__(self): self.value = 1000.0
    def monotonic(self): return self.value
    def time(self): return 1700000000.0 + self.value


class TransferTraceTests(unittest.IsolatedAsyncioTestCase):
    def setup_forward(self, chunks, *, enabled=None, path='/native/stream', method='GET', blocked=False):
        phone = PhoneReader(path, method)
        upstream, upstream_writer, downstream = UpstreamReader(chunks), Writer(), Writer(blocked)
        service = helper.Service(dict(host='127.0.0.1', port=12345, token=TOKEN))
        stats = dict(requests=0, response_bytes=0, stream_bytes=0)
        if enabled is not None: stats['usb_transfer_trace_enabled'] = enabled
        async def connect(*args, **kwargs): return upstream, upstream_writer
        return phone, upstream, upstream_writer, downstream, service, stats, connect

    async def complete(self, fixture):
        phone, upstream, upstream_writer, downstream, service, stats, connect = fixture
        with patch.object(helper.asyncio, 'open_connection', connect):
            await helper.forward_one(phone, downstream, service, stats, {'slot': 4})
        self.assertTrue(upstream_writer.closed)
        self.assertTrue(upstream_writer.waited_closed)
        self.assertTrue(phone.watch_cancelled)
        return stats

    async def test_default_disabled_and_nontrue_do_not_output_trace(self):
        for flag in (None, False, 1, 'true'):
            stats = await self.complete(self.setup_forward([HEADER + b'MEDIA'], enabled=flag))
            self.assertNotIn('usb_transfer_trace', stats)

    async def test_control_post_not_traced_or_replayed(self):
        fixture = self.setup_forward([b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}'],
            enabled=True, path='/frame', method='POST')
        stats = await self.complete(fixture)
        self.assertNotIn('usb_transfer_trace', stats)
        self.assertEqual(stats['requests'], 1)
        self.assertEqual(len(fixture[2].parts), 1)
        self.assertTrue(fixture[2].parts[0].endswith(b'{}'))

    async def test_media_offsets_include_split_http_header_and_framing(self):
        chunks = [HEADER[:-3], HEADER[-3:] + b'FRAME0001', b'FRAME0002']
        stats = await self.complete(self.setup_forward(chunks, enabled=True))
        trace = stats['usb_transfer_trace']; self.assertEqual(trace['schema'], 1)
        self.assertEqual(trace['stream_limit'], 2)
        self.assertEqual(trace['cycle_limit'], 1024)
        self.assertEqual(trace['anomaly_limit'], 64)
        stream = trace['streams'][-1]
        self.assertEqual(stream['response_header_bytes'], len(HEADER))
        self.assertFalse(stream['header_scan_limited'])
        self.assertEqual(stream['read_bytes'], sum(map(len, chunks)))
        self.assertEqual(stream['drained_bytes'], sum(map(len, chunks)))
        self.assertEqual(stream['outcome'], 1)
        columns = {name: index for index, name in enumerate(trace['cycle_fields'])}
        rows = [row for row in stream['cycles'] if row[columns['chunk_bytes']] > 0]
        self.assertEqual(len(rows), 3)
        offset = 0
        for row, data in zip(rows, chunks):
            self.assertEqual(row[columns['offset_start']], offset)
            self.assertEqual(row[columns['chunk_bytes']], len(data))
            timing = [row[columns[key]] for key in ('read_start_s', 'read_end_s',
                'write_start_s', 'drain_start_s', 'drain_end_s')]
            self.assertEqual(timing, sorted(timing))
            offset += len(data)
        # Diagnostics contain timing/counts only, never the request token or content.
        encoded = json.dumps(trace)
        self.assertNotIn(TOKEN, encoded)
        self.assertNotIn('FRAME0001', encoded)
        self.assertNotIn('HTTP/1.1', encoded)

    async def test_drain_backpressure_prevents_next_upstream_read(self):
        chunks = [HEADER + b'A', b'B']
        phone, upstream, upwriter, down, service, stats, connect = self.setup_forward(
            chunks, enabled=True, blocked=True)
        with patch.object(helper.asyncio, 'open_connection', connect):
            task = asyncio.create_task(helper.forward_one(phone, down, service, stats))
            try:
                await asyncio.wait_for(down.entered_drain.wait(), 1)
                await asyncio.sleep(0)
                self.assertEqual(upstream.reads, 1)
                self.assertEqual(len(down.parts), 1)
                in_flight = stats['usb_transfer_trace']['streams'][-1]['in_flight']
                self.assertEqual(in_flight['phase'], 3)
                self.assertEqual(in_flight['offset_start'], 0)
                self.assertEqual(in_flight['chunk_bytes'], len(chunks[0]))
                down.release_drain.set()
                await asyncio.wait_for(task, 1)
            finally:
                if not task.done(): task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        trace = stats['usb_transfer_trace']; columns = dict(zip(trace['cycle_fields'], range(10)))
        rows = trace['streams'][-1]['cycles']
        self.assertLessEqual(rows[0][columns['drain_end_s']], rows[1][columns['read_start_s']])
        self.assertEqual(b''.join(down.parts), b''.join(chunks))
        self.assertTrue(upwriter.closed)

    async def test_cancelled_drain_keeps_partial_evidence_and_closes_upstream(self):
        phone, upstream, upwriter, down, service, stats, connect = self.setup_forward(
            [HEADER + b'MEDIA'], enabled=True, blocked=True)
        with patch.object(helper.asyncio, 'open_connection', connect):
            task = asyncio.create_task(helper.forward_one(phone, down, service, stats))
            await asyncio.wait_for(down.entered_drain.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
        self.assertTrue(phone.watch_cancelled)
        self.assertTrue(upwriter.closed)
        self.assertTrue(upwriter.waited_closed)
        stream = stats['usb_transfer_trace']['streams'][-1]
        self.assertEqual(stream['outcome'], 2)
        self.assertEqual(stream['drained_bytes'], 0)
        self.assertEqual(stream['read_bytes'], len(HEADER + b'MEDIA'))
        columns = {name: index for index, name in enumerate(stats['usb_transfer_trace']['cycle_fields'])}
        row = stream['last_incomplete_cycle']
        self.assertEqual(row[columns['offset_start']], 0)
        self.assertEqual(row[columns['chunk_bytes']], len(HEADER + b'MEDIA'))
        self.assertGreater(row[columns['drain_start_s']], 0)
        self.assertEqual(row[columns['drain_end_s']], 0)
        self.assertEqual(stream['in_flight'], {})

    async def test_cycle_and_stream_histories_remain_bounded(self):
        chunks = [HEADER] + [b'x'] * 1099
        fixture = self.setup_forward(chunks, enabled=True)
        stats = await self.complete(fixture)
        trace = stats['usb_transfer_trace']; stream = trace['streams'][-1]
        self.assertLessEqual(len(stream['cycles']), 1024)
        self.assertEqual(stream['dropped_cycles'], 76)
        self.assertEqual(stream['drained_bytes'], len(HEADER) + 1099)
        self.assertGreater(stream['coverage_first_sequence'], 0)
        first_generation = stream['generation']
        for _ in range(2):
            fresh = list(self.setup_forward([HEADER + b'next'], enabled=True))
            fresh[5] = stats
            await self.complete(fresh)
        self.assertEqual(len(stats['usb_transfer_trace']['streams']), 2)
        generations = [item['generation'] for item in stats['usb_transfer_trace']['streams']]
        self.assertEqual(len(set(generations)), 2)
        self.assertNotIn(first_generation, generations)

    async def test_one_hundred_slow_drains_keep_only_sixty_four_anomalies(self):
        clock = TraceClock()
        fixture = self.setup_forward([HEADER] + [b'x'] * 99, enabled=True)
        async def delayed_drain(): clock.value += .075
        fixture[3].drain = delayed_drain
        # Replace this module's clock only, never asyncio's actual monotonic clock.
        with patch.object(helper, 'time', clock): stats = await self.complete(fixture)
        stream = stats['usb_transfer_trace']['streams'][-1]
        self.assertEqual(stream['total_anomalies'], 100)
        self.assertEqual(len(stream['anomalies']), 64)
        self.assertTrue(all(item['completed'] for item in stream['anomalies']))
        self.assertEqual(stream['completed_cycles'], 100)


if __name__ == '__main__': unittest.main()
