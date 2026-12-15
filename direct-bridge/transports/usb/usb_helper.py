#!/usr/bin/env python3
"""Bounded USB reverse HTTP bridge; Python stdlib only, no arbitrary forwarding.

Mac actively opens independent usbmux connections to the foreground iOS listener.
Only USB device records are eligible. By default each authenticated socket serves
one HTTP request. --reuse-control explicitly enables framed control POST reuse;
a long-running media response always has its own socket.
"""
from __future__ import annotations
import argparse
import asyncio
import contextlib
import hashlib
import hmac
import importlib.util
import ipaddress
import itertools
import json
import math
import os
from pathlib import Path
import plistlib
import signal
import socket
import struct
import time

DEVICE_PORT = 49372
HEADER_LIMIT = 16384
BODY_LIMIT = 8192
ALLOWED = {('POST', '/session'), ('POST', '/frame'), ('POST', '/reset'),
           ('GET', '/status'), ('GET', '/native/status'), ('GET', '/native/stream')}

_MEDIA_GENERATIONS = itertools.count(1)
_USB_TCP_READER = None


def usb_tcp_snapshot_reader():
    """Load the existing SDK-checked reader only for an explicitly enabled probe."""
    global _USB_TCP_READER
    if _USB_TCP_READER is None:
        path = Path(__file__).resolve().parents[2] / 'native-host' / 'tcp_diagnostics.py'
        spec = importlib.util.spec_from_file_location('_usb_tcp_diagnostics', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _USB_TCP_READER = module.read_tcp_snapshot
    return _USB_TCP_READER


def apply_media_maxseg_candidate(writer):
    """One opt-in reduction on an already connected, identified USB media socket.

    This limits TCP segmentation inside Apple's tunnel, not physical USB packets.
    A failed/unverified diagnostic must not interrupt the existing media relay.
    """
    value = dict(requested_bytes=8000, old_bytes=None, readback_bytes=None,
        tcp_info_maxseg_bytes=None, tcp_info_available=False, set_attempted=False,
        confirmed_applied=False, result='socket_unavailable', error_errno=None)
    connection = None
    stage = 'socket_lookup'
    try:
        connection = writer.transport.get_extra_info('socket')
        if connection is None: return value
        stage = 'old_read'
        value['old_bytes'] = connection.getsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG)
        if value['old_bytes'] < value['requested_bytes']:
            value['result'] = 'existing_smaller_no_increase'
        else:
            stage = 'set'
            value['set_attempted'] = True
            connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, value['requested_bytes'])
            stage = 'readback'
            value['readback_bytes'] = connection.getsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG)
            value['confirmed_applied'] = value['readback_bytes'] == value['requested_bytes']
            value['result'] = 'applied_readback' if value['confirmed_applied'] else 'readback_mismatch'
    except Exception as error:
        value['result'] = stage + '_failed_unverified'
        value['error_errno'] = getattr(error, 'errno', None)
    if connection is not None:
        try:
            info = usb_tcp_snapshot_reader()(connection)
            value['tcp_info_available'] = info.get('tcp_info_available') is True
            value['tcp_info_maxseg_bytes'] = info.get('tcp_max_segment_bytes') if value['tcp_info_available'] else None
            if value['confirmed_applied'] and value['tcp_info_available']:
                value['confirmed_applied'] = value['tcp_info_maxseg_bytes'] == value['requested_bytes']
                value['result'] = 'applied_confirmed' if value['confirmed_applied'] else 'tcp_info_mismatch'
        except Exception:
            pass
    return value


class MediaTCPProbe:
    """At most 60 seconds of read-only TCP state on this media's USB writer.

    Sampling lateness belongs to the Python event loop, not the kernel TCP RTT.
    Socket pending/send-buffer bytes include in-flight data, not just unsent data.
    """
    INTERVAL = .05
    DURATION = 60.0
    CAPACITY = 1201

    def __init__(self, timing, writer, *, reader=None, clock=None, sleep=None, phase_factory=None):
        self.timing = timing
        self.clock = clock or time.monotonic
        self.sleep = sleep or asyncio.sleep
        self.task = None
        self.phase_probe = None
        started = self.clock()
        self.value = dict(schema=1, sample_interval_s=self.INTERVAL,
            duration_limit_s=self.DURATION, sample_limit=self.CAPACITY,
            started_monotonic_s=started, deadline_monotonic_s=started + self.DURATION,
            ended_monotonic_s=0.0, end_cause='', sample_total=0,
            available_total=0, failed_total=0, dropped_samples=0,
            missed_deadlines=0, max_sample_lateness_ms=0.0,
            coverage_first_monotonic_s=None, coverage_last_monotonic_s=None,
            tx_retransmit_bytes_delta=None, samples=[])
        timing.value['tcp_probe'] = self.value
        self.first_retransmit = None
        try:
            if phase_factory is not None:
                self.phase_probe = phase_factory(timing, started, started + self.DURATION)
            # This is the downstream, non-loopback USB writer, never upstream HTTP.
            self.connection = writer.transport.get_extra_info('socket')
            if self.connection is None:
                self.end('socket_unavailable')
                return
            self.reader = reader or usb_tcp_snapshot_reader()
            self.task = asyncio.create_task(self.run())
        except Exception:
            self.end('diagnostic_error')

    def end(self, cause):
        if not self.value['end_cause']:
            self.value.update(end_cause=cause, ended_monotonic_s=self.clock())
            if self.phase_probe is not None:
                self.phase_probe.stop(cause)

    async def run(self):
        value = self.value
        started, deadline = value['started_monotonic_s'], value['deadline_monotonic_s']
        due = started
        try:
            while value['sample_total'] < self.CAPACITY:
                now = self.clock()
                if now > deadline:
                    break
                if now < due:
                    await self.sleep(min(due, deadline) - now)
                    continue
                late = max(0.0, now - due)
                row = dict(sequence=value['sample_total'] + 1, monotonic_s=now,
                    scheduled_monotonic_s=due, sample_lateness_ms=late * 1000,
                    completed_cycle_sequence=self.timing.value['completed_cycles'],
                    response_read_offset=self.timing.value['read_bytes'],
                    response_drained_offset=self.timing.value['drained_bytes'],
                    in_flight_phase=self.timing.value['in_flight'].get('phase', 0),
                    in_flight_offset=self.timing.value['in_flight'].get('offset_start'))
                try:
                    row.update(self.reader(self.connection))
                except Exception:
                    row['tcp_info_available'] = False
                value['sample_total'] += 1
                available = row.get('tcp_info_available') is True
                value['available_total' if available else 'failed_total'] += 1
                retransmit = row.get('tcp_tx_retransmit_bytes') if available else None
                if type(retransmit) is int:
                    if self.first_retransmit is None: self.first_retransmit = retransmit
                    delta = retransmit - self.first_retransmit
                    value['tx_retransmit_bytes_delta'] = delta if delta >= 0 else None
                value['samples'].append(row)
                del value['samples'][:-self.CAPACITY]
                value['dropped_samples'] = value['sample_total'] - len(value['samples'])
                value['coverage_first_monotonic_s'] = value['samples'][0]['monotonic_s']
                value['coverage_last_monotonic_s'] = now
                value['max_sample_lateness_ms'] = max(value['max_sample_lateness_ms'], late * 1000)
                # Skip missed periods instead of bursting getsockopt calls to catch up.
                next_tick = max(round((due - started) / self.INTERVAL) + 1,
                                math.floor((now - started) / self.INTERVAL) + 1)
                value['missed_deadlines'] += max(0, next_tick - round((due - started) / self.INTERVAL) - 1)
                due = started + next_tick * self.INTERVAL
                if due > deadline: break
            self.end('duration_limit')
        except asyncio.CancelledError:
            raise
        except Exception:
            self.end('diagnostic_error')

    async def stop(self, cause):
        if self.task is not None and not self.task.done():
            self.task.cancel()
        if self.task is not None:
            await asyncio.gather(self.task, return_exceptions=True)
        self.end(cause)


class MediaTransferTrace:
    """Optional, bounded observation of the existing media read/write cycle.

    Offsets count raw HTTP response bytes (headers and chunk framing included),
    starting after GSUSB authentication. drain completion is local flow control,
    NOT acknowledgment that the phone received these bytes. Times are Mac
    monotonic seconds; generation is local to this helper process only.
    """
    FIELDS = ['sequence', 'offset_start', 'chunk_bytes', 'read_start_s',
              'read_end_s', 'write_start_s', 'drain_start_s', 'drain_end_s',
              'buffer_after_write_bytes', 'buffer_after_drain_bytes']

    def __init__(self, stats, slot):
        root = stats.setdefault('usb_transfer_trace', dict(schema=1,
            cycle_fields=self.FIELDS, stream_limit=2, cycle_limit=1024,
            anomaly_limit=64, total_streams=0, dropped_streams=0, streams=[]))
        self.value = dict(generation=next(_MEDIA_GENERATIONS), slot=slot,
            started_monotonic_s=time.monotonic(), ended_monotonic_s=0.0,
            outcome=0, completed_cycles=0, read_bytes=0, drained_bytes=0,
            response_header_bytes=-1, header_scan_limited=False,
            cycles=[], anomalies=[], in_flight={}, coverage_first_sequence=0,
            coverage_last_sequence=0, dropped_cycles=0, total_anomalies=0,
            max_read_ms=0.0, max_drain_ms=0.0)
        root['streams'].append(self.value)
        del root['streams'][:-2]
        root['total_streams'] += 1
        root['dropped_streams'] = root['total_streams'] - len(root['streams'])
        self.header_match = 0
        self.current = None

    @staticmethod
    def buffered(writer):
        # Public asyncio transport API; this is only the user-space write queue.
        # Missing support does not change the transfer or imply zero buffering.
        try: return writer.transport.get_write_buffer_size()
        except (AttributeError, OSError): return -1

    def begin_read(self):
        value = self.value
        self.current = [value['completed_cycles'] + 1, value['read_bytes'], 0,
                        time.monotonic(), 0.0, 0.0, 0.0, 0.0, -1, -1]
        value['in_flight'] = dict(phase=1, sequence=self.current[0],
            offset_start=self.current[1], chunk_bytes=0,
            read_start_s=self.current[3], read_end_s=0.0,
            write_start_s=0.0, drain_start_s=0.0)

    def end_read(self, data):
        row = self.current
        row[2], row[4] = len(data), time.monotonic()
        self.value['read_bytes'] += len(data)
        self.value['max_read_ms'] = max(self.value['max_read_ms'], (row[4] - row[3]) * 1000)
        self.value['in_flight'].update(chunk_bytes=row[2], read_end_s=row[4])
        # Find only the response header boundary, never retain/log its contents.
        # At most HEADER_LIMIT bytes are inspected; unknown framing stays -1.
        if self.value['response_header_bytes'] < 0 and not self.value['header_scan_limited']:
            delimiter = b'\r\n\r\n'
            scanned = delimiter[:self.header_match] + data[:max(0, HEADER_LIMIT - row[1])]
            index = scanned.find(delimiter)
            if index >= 0:
                self.value['response_header_bytes'] = row[1] - self.header_match + index + 4
                self.header_match = 0
            elif self.value['read_bytes'] >= HEADER_LIMIT:
                self.value['header_scan_limited'] = True
                self.header_match = 0
            else:
                self.header_match = next((n for n in (3, 2, 1) if scanned.endswith(delimiter[:n])), 0)

    def begin_write(self):
        self.current[5] = time.monotonic()
        self.value['in_flight'].update(phase=2, write_start_s=self.current[5])

    def begin_drain(self, writer):
        self.current[8] = self.buffered(writer)
        self.current[6] = time.monotonic()
        self.value['in_flight'].update(phase=3, drain_start_s=self.current[6])

    def anomaly(self, row, ended, completed, outcome):
        read_end = row[4] or ended
        drain_ms = (ended - row[6]) * 1000 if row[6] else 0.0
        if (read_end - row[3]) * 1000 >= 50 or drain_ms >= 50:
            self.value['total_anomalies'] += 1
            self.value['anomalies'].append(dict(cycle=list(row), completed=completed,
                finished_monotonic_s=ended, outcome=outcome))
            del self.value['anomalies'][:-64]

    def end_drain(self, writer):
        row = self.current
        row[7] = time.monotonic()
        row[9] = self.buffered(writer)
        value = self.value
        value['max_drain_ms'] = max(value['max_drain_ms'], (row[7] - row[6]) * 1000)
        value['drained_bytes'] += row[2]
        value['completed_cycles'] += 1
        value['cycles'].append(row)
        del value['cycles'][:-1024]
        value['coverage_first_sequence'] = value['cycles'][0][0]
        value['coverage_last_sequence'] = row[0]
        value['dropped_cycles'] = value['completed_cycles'] - len(value['cycles'])
        self.anomaly(row, row[7], True, 0)
        self.current = None
        value['in_flight'] = {}

    def finish(self, outcome):
        ended = time.monotonic()
        self.value.update(ended_monotonic_s=ended, outcome=outcome)
        if self.current is not None:
            self.anomaly(self.current, ended, False, outcome)
        # Keep a numeric final incomplete cycle for cancellation/error diagnosis.
        self.value['last_incomplete_cycle'] = list(self.current) if self.current is not None else []
        self.current = None
        self.value['in_flight'] = {}

class Rejected(Exception):
    pass

def record_event(stats, kind, **fields):
    # Fixed enums, counts, and errno only. No device handles, addresses, tokens,
    # exception messages, headers, or request bodies enter this bounded ring.
    stats['event_sequence'] = stats.get('event_sequence', 0) + 1
    event = {'sequence': stats['event_sequence'], 'kind': kind,
             'monotonic_s': time.monotonic(), 'wall_s': time.time(), **fields}
    events = stats.setdefault('events', [])
    events.append(event)
    del events[:-32]
    if kind == 'socket_error':
        stats.update(last_failure_stage=fields.get('phase'),
                     last_failure_errno=fields.get('errno'),
                     last_failure_type=fields.get('error_type'),
                     last_failure_monotonic_s=event['monotonic_s'])

class SessionGuard:
    """Follow activity-renewed expiry without following a replacement session."""
    def __init__(self, path, initial):
        self.path = Path(path)
        self.identity = {key: initial.get(key) for key in ('host', 'port', 'token', 'pid')}

    def stop_reason(self, now=None):
        try:
            current = json.loads(self.path.read_text())
            if any(current.get(key) != value for key, value in self.identity.items()):
                return 'session_changed'
            expiry, pid = current.get('expires_at'), current.get('pid')
            if not isinstance(expiry, (int, float)) or not math.isfinite(expiry):
                return 'invalid_session_expiry'
            if expiry <= (time.time() if now is None else now):
                return 'session_expired'
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
                return 'invalid_session_pid'
            os.kill(pid, 0)  # Existence check only; never signals/stops the host.
        except ProcessLookupError:
            return 'session_process_gone'
        except (OSError, ValueError, TypeError):
            return 'session_unavailable'
        return None

async def close(writer):
    writer.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(writer.wait_closed(), .5)

async def mux_request(reader, writer, message):
    payload = plistlib.dumps({'ClientVersionString': 'GenshinStream-USB-1',
                             'ProgName': 'GenshinStreamUSB', 'kLibUSBMuxVersion': 3,
                             **message}, fmt=plistlib.FMT_XML)
    writer.write(struct.pack('<IIII', len(payload) + 16, 1, 8, 1) + payload)
    await writer.drain()
    length, version, kind, tag = struct.unpack('<IIII', await reader.readexactly(16))
    if version != 1 or kind != 8 or tag != 1 or not 16 <= length <= 1024 * 1024:
        raise Rejected('invalid_mux_reply')
    reply = plistlib.loads(await reader.readexactly(length - 16))
    if not isinstance(reply, dict):
        raise Rejected('invalid_mux_payload')
    return reply

async def usb_devices(mux_path='/var/run/usbmuxd'):
    reader, writer = await asyncio.open_unix_connection(mux_path)
    try:
        result = await asyncio.wait_for(mux_request(reader, writer, {'MessageType': 'ListDevices'}), 3)
        return [x for x in result.get('DeviceList', [])
                if x.get('Properties', {}).get('ConnectionType') == 'USB']
    finally:
        await close(writer)

async def connect_usb(device_id, port, mux_path='/var/run/usbmuxd'):
    reader, writer = await asyncio.open_unix_connection(mux_path, limit=HEADER_LIMIT + 4096)
    try:
        reply = await asyncio.wait_for(mux_request(reader, writer, {
            'MessageType': 'Connect', 'DeviceID': device_id,
            'PortNumber': socket.htons(port)}), 3)
        if reply.get('MessageType') != 'Result' or reply.get('Number') != 0:
            raise Rejected('device_port_unavailable')
        return reader, writer
    except BaseException:
        await close(writer)
        raise

async def authenticate(reader, writer, token):
    greeting = await asyncio.wait_for(reader.readline(), 3)
    parts = greeting.rstrip(b'\n').split(b' ')
    if len(parts) != 2 or parts[0] != b'GSUSB1' or len(parts[1]) != 64:
        raise Rejected('invalid_usb_greeting')
    try:
        challenge = bytes.fromhex(parts[1].decode('ascii'))
    except ValueError:
        raise Rejected('invalid_usb_challenge') from None
    digest = hmac.new(token.encode('ascii'), b'GSUSB1:' + challenge, hashlib.sha256).hexdigest()
    writer.write(b'AUTH ' + digest.encode('ascii') + b'\n')
    await writer.drain()
    if await asyncio.wait_for(reader.readline(), 3) != b'OK\n':
        raise Rejected('usb_authentication_failed')

class USBDevicePool:
    """USB hotplug selection and one shared, bounded handshake retry gate."""
    def __init__(self, port, mux_path, token, wanted, stats):
        self.port, self.mux_path, self.token, self.wanted = port, mux_path, token, wanted
        self.stats = stats
        self.device_id = None
        self.available = asyncio.Event()
        self.dial_lock = asyncio.Lock()
        self.retry_after = 0
        self.writers = set()

    async def refresh(self):
        try:
            records = await usb_devices(self.mux_path)
            records = [r for r in records if r.get('Properties', {}).get('ConnectionType') == 'USB'
                       and (not self.wanted or r.get('Properties', {}).get('SerialNumber') == self.wanted)]
            candidate_count = len(records)
            selected = records[0]['DeviceID'] if len(records) == 1 else None
            state = 'selected' if selected is not None else ('ambiguous' if records else 'waiting')
        except (OSError, EOFError, ValueError, TimeoutError, Rejected) as error:
            record_event(self.stats, 'socket_error', phase='enumeration',
                         error_type=type(error).__name__, errno=getattr(error, 'errno', None))
            selected, state, candidate_count = None, 'enumeration_failed', -1
        if (selected != self.device_id or state != self.stats.get('usb_device_state')
                or candidate_count != self.stats.get('usb_candidate_count')):
            record_event(self.stats, 'enumeration_transition', state=state,
                         previous_selected=self.device_id is not None,
                         selected=selected is not None, candidate_count=candidate_count,
                         handle_changed=(selected is not None and self.device_id is not None
                                         and selected != self.device_id), writers=len(self.writers))
        self.stats['usb_candidate_count'] = candidate_count
        if selected != self.device_id:
            record_event(self.stats, 'close_requested', reason='selection_change', writers=len(self.writers))
            # Cancel only this helper's old tunnels; never carry a socket across
            # detach, changed device handle, or ambiguous device selection.
            for writer in tuple(self.writers): writer.close()
            self.device_id = selected
        self.stats['usb_device_state'] = state
        if selected is None: self.available.clear()
        else: self.available.set()

    async def connect(self):
        while True:
            await self.available.wait()
            async with self.dial_lock:
                delay = self.retry_after - asyncio.get_running_loop().time()
                if delay > 0: await asyncio.sleep(delay)
                device_id = self.device_id
                if device_id is None: continue
                writer = None
                phase = 'mux_connect'
                try:
                    reader, writer = await connect_usb(device_id, self.port, self.mux_path)
                    self.writers.add(writer)
                    phase = 'authenticate'
                    await authenticate(reader, writer, self.token)
                    if self.device_id != device_id: raise Rejected('usb_device_changed')
                    return reader, writer
                except BaseException as error:
                    if not isinstance(error, asyncio.CancelledError):
                        record_event(self.stats, 'socket_error', phase=phase,
                                     error_type=type(error).__name__, errno=getattr(error, 'errno', None))
                    # Six idle workers share this gate. A closed app/listener
                    # causes at most one failed handshake attempt per 1.5 s.
                    self.retry_after = asyncio.get_running_loop().time() + 1.5
                    if writer: await self.release(writer)
                    raise

    async def release(self, writer):
        self.writers.discard(writer)
        await close(writer)

class Service:
    def __init__(self, metadata):
        host, port, token = metadata['host'], metadata['port'], metadata['token']
        # Never accept hostnames, remote routes, or arbitrary upstreams from USB.
        address = ipaddress.ip_address(host)
        if address.version != 4 or not (address.is_private or address.is_loopback) or address.is_unspecified:
            raise Rejected('invalid_session_host')
        if not isinstance(port, int) or not 1 <= port <= 65535:
            raise Rejected('invalid_session_port')
        if not isinstance(token, str) or not 16 <= len(token) <= 256 or not all(c.isascii() and (c.isalnum() or c in '-_') for c in token):
            raise Rejected('invalid_session_token')
        # Uses the host's private session metadata; no CLI credentials or arbitrary
        # target field in the tunnel protocol. Bind address may be a local LAN IP.
        self.host, self.port, self.token = host, port, token
        self.authority = f'{host}:{port}'

    def request_head(self, data):
        if len(data) > HEADER_LIMIT or not data.endswith(b'\r\n\r\n'):
            raise Rejected('invalid_request_header')
        try:
            lines = data[:-4].decode('ascii').split('\r\n')
            method, path, version = lines[0].split(' ')
        except (ValueError, UnicodeError):
            raise Rejected('invalid_request_line') from None
        if version != 'HTTP/1.1' or (method, path) not in ALLOWED:
            raise Rejected('forbidden_request')
        headers = {}
        for line in lines[1:]:
            if ':' not in line or line[0] in ' \t':
                raise Rejected('invalid_header')
            key, value = line.split(':', 1)
            key, value = key.lower(), value.strip()
            if key in headers or not key or not all(c.isalnum() or c == '-' for c in key):
                raise Rejected('duplicate_or_invalid_header')
            if any(ord(c) < 32 or ord(c) == 127 for c in value):
                raise Rejected('invalid_header_value')
            headers[key] = value
        if 'transfer-encoding' in headers or 'upgrade' in headers or 'expect' in headers:
            raise Rejected('unsupported_request_framing')
        if not hmac.compare_digest(headers.get('x-session-token', ''), self.token):
            raise Rejected('invalid_session_token')
        length = headers.get('content-length', '0')
        if not length.isascii() or not length.isdigit() or len(length) > 5 or int(length) > BODY_LIMIT:
            raise Rejected('invalid_body_length')
        if method == 'GET' and int(length) != 0:
            raise Rejected('get_body_rejected')
        if method == 'POST' and ('content-length' not in headers or headers.get('content-type', '').split(';')[0] != 'application/json'):
            raise Rejected('json_required')
        headers.update({'host': self.authority, 'origin': 'http://' + self.authority, 'connection': 'close'})
        # Fixed endpoint and fixed application headers: no proxy routing directives.
        permitted = ('host', 'origin', 'connection', 'content-length', 'content-type',
                     'x-session-token', 'x-controller-id', 'x-session-lease')
        head = f'{method} {path} HTTP/1.1\r\n' + ''.join(f'{k}: {headers[k]}\r\n' for k in permitted if k in headers) + '\r\n'
        return head.encode('ascii'), int(length), path

async def forward_one(reader, writer, service, stats, trace=None):
    trace = trace if trace is not None else {}
    trace['phase'] = 'request_header'
    head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 45)
    outbound, length, path = service.request_head(head)
    trace['phase'] = 'request_body'
    body = await asyncio.wait_for(reader.readexactly(length), 3)
    trace['phase'] = 'upstream_connect'
    upstream_reader, upstream_writer = await asyncio.wait_for(asyncio.open_connection(service.host, service.port), 3)
    stats['requests'] += 1
    try:
        trace['phase'] = 'upstream_request_write'
        upstream_writer.write(outbound + body)
        await upstream_writer.drain()
        # Observe device EOF even when a stream is blocked waiting for new media.
        async def watch_device():
            try:
                tail = await reader.read(1)
            except (OSError, EOFError) as error:
                trace['recorded_error'] = True
                record_event(stats, 'socket_error', phase='usb_peer_read', slot=trace.get('slot', -1),
                             error_type=type(error).__name__, errno=getattr(error, 'errno', None))
                raise
            if path == '/native/stream':
                record_event(stats, 'tunnel_peer_eof' if not tail else 'tunnel_unexpected_tail',
                             slot=trace.get('slot', -1))
        async def response():
            maxseg_enabled = (path == '/native/stream' and
                stats.get('usb_media_maxseg_candidate_enabled') is True and
                stats.get('transport') == 'coredevice-usb')
            probe_enabled = (path == '/native/stream' and
                stats.get('usb_tcp_probe_enabled') is True and
                stats.get('transport') == 'coredevice-usb')
            timing = (MediaTransferTrace(stats, trace.get('slot', -1))
                      if path == '/native/stream' and
                      (stats.get('usb_transfer_trace_enabled') is True or probe_enabled or maxseg_enabled) else None)
            if maxseg_enabled:
                timing.value['media_maxseg_candidate'] = apply_media_maxseg_candidate(writer)
            probe = MediaTCPProbe(timing, writer,
                phase_factory=getattr(service, 'usb_loop_phase_factory', None)) if probe_enabled else None
            outcome = 3
            try:
                while True:
                    if timing: timing.begin_read()
                    data = await upstream_reader.read(65536)
                    if timing: timing.end_read(data)
                    if not data: break
                    trace['phase'] = 'usb_response_write'
                    if timing: timing.begin_write()
                    writer.write(data)
                    if timing: timing.begin_drain(writer)
                    await writer.drain()
                    if timing: timing.end_drain(writer)
                    stats['response_bytes'] += len(data)
                    if path == '/native/stream':
                        stats['stream_bytes'] += len(data)
                    trace['phase'] = 'upstream_response_read'
                outcome = 1
                if path == '/native/stream':
                    record_event(stats, 'native_upstream_eof', slot=trace.get('slot', -1))
            except asyncio.CancelledError:
                outcome = 2
                raise
            finally:
                if probe:
                    await probe.stop({1: 'stream_eof', 2: 'stream_cancelled', 3: 'stream_error'}[outcome])
                if timing: timing.finish(outcome)
        trace['phase'] = 'upstream_response_read'
        watcher, relay = asyncio.create_task(watch_device()), asyncio.create_task(response())
        try:
            done, pending = await asyncio.wait((watcher, relay), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            watcher.cancel(); relay.cancel()
            await asyncio.gather(watcher, relay, return_exceptions=True)
    finally:
        await close(upstream_writer)

MAX_CONTROL_RESPONSE = 1024 * 1024

class KeepaliveService(Service):
    def request_head(self, data):
        outbound, length, path = super().request_head(data)
        # Honor explicit client close; use only already validated application paths.
        connection_close = any(line.lower().startswith(b'connection:') and
                               b'close' in [part.strip().lower() for part in line.split(b':', 1)[1].split(b',')]
                               for line in data.split(b'\r\n'))
        if data.startswith(b'POST ') and path in ('/session', '/frame', '/reset') and not connection_close:
            outbound = outbound.replace(b'connection: close\r\n', b'connection: keep-alive\r\n')
        return outbound, length, path

class PrefixReader:
    """Replay just the already-read stream request head to unchanged stream code."""
    def __init__(self, head, reader): self.head, self.reader = head, reader
    async def readuntil(self, separator):
        if self.head is not None:
            value, self.head = self.head, None
            return value
        return await self.reader.readuntil(separator)
    async def readexactly(self, count): return await self.reader.readexactly(count)
    async def read(self, count): return await self.reader.read(count)

def response_length_and_reuse(head):
    if len(head) > HEADER_LIMIT or not head.endswith(b'\r\n\r\n'):
        raise Rejected('invalid_upstream_header')
    try:
        lines = head[:-4].decode('ascii').split('\r\n')
        version, code, _ = lines[0].split(' ', 2)
        status = int(code)
    except (ValueError, UnicodeError):
        raise Rejected('invalid_upstream_status') from None
    if version != 'HTTP/1.1' or not 200 <= status <= 599:
        raise Rejected('unsupported_upstream_status')
    headers = {}
    for line in lines[1:]:
        if ':' not in line or line[0] in ' \t': raise Rejected('invalid_upstream_header')
        key, value = line.split(':', 1)
        key, value = key.lower(), value.strip()
        if key in headers: raise Rejected('duplicate_upstream_header')
        headers[key] = value
    length = headers.get('content-length', '')
    if 'transfer-encoding' in headers or not length.isascii() or not length.isdigit() or len(length) > 7:
        raise Rejected('ambiguous_upstream_framing')
    length = int(length)
    if length > MAX_CONTROL_RESPONSE: raise Rejected('upstream_body_too_large')
    close = 'close' in {s.strip().lower() for s in headers.get('connection', '').split(',')}
    return length, 200 <= status < 300 and not close

async def forward_keepalive(reader, writer, service, stats, trace=None):
    trace = trace if trace is not None else {}
    upstream_reader = upstream_writer = None
    served = 0
    try:
        while True:
            trace['phase'] = 'request_header'
            try:
                head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 45)
            except asyncio.IncompleteReadError as error:
                if not error.partial: return  # Normal client close after complete response.
                raise
            outbound, length, path = service.request_head(head)
            if path == '/native/stream':
                # NativeStream uses a separate URLSession/HTTP socket. Keeping this
                # route unchanged makes AV transfer and disconnect checks identical.
                if upstream_writer is not None:
                    await close(upstream_writer); upstream_writer = None
                media_service = Service({'host': service.host, 'port': service.port, 'token': service.token})
                phase_factory = getattr(service, 'usb_loop_phase_factory', None)
                if phase_factory is not None:
                    media_service.usb_loop_phase_factory = phase_factory
                return await forward_one(PrefixReader(head, reader), writer, media_service, stats, trace)
            trace['phase'] = 'request_body'
            body = await asyncio.wait_for(reader.readexactly(length), 3)
            if upstream_writer is None:
                trace['phase'] = 'upstream_connect'
                upstream_reader, upstream_writer = await asyncio.wait_for(asyncio.open_connection(service.host, service.port), 3)
            stats['requests'] += 1
            if served: stats['control_reused_requests'] = stats.get('control_reused_requests', 0) + 1
            trace['phase'] = 'upstream_request_write'
            upstream_writer.write(outbound + body); await upstream_writer.drain()
            trace['phase'] = 'upstream_response_read'
            response_head = await upstream_reader.readuntil(b'\r\n\r\n')
            response_length, reusable = response_length_and_reuse(response_head)
            # Frame the complete bounded response before allowing the next request.
            # This prevents request/response confusion and never replays a POST.
            response_body = await upstream_reader.readexactly(response_length)
            trace['phase'] = 'usb_response_write'
            writer.write(response_head + response_body); await writer.drain()
            stats['response_bytes'] += len(response_head) + len(response_body)
            served += 1
            if not reusable or b'connection: close\r\n' in outbound: return
    finally:
        if upstream_writer is not None: await close(upstream_writer)


def forwarding_for(reuse_control=False):
    return (KeepaliveService, forward_keepalive) if reuse_control else (Service, forward_one)

async def run(args):
    # Read once per helper lifetime. Rotate sessions by restarting this owned helper.
    metadata = json.loads(Path(args.session_file).read_text())
    reuse_control = bool(getattr(args, 'reuse_control', False))
    service_class, forwarder = forwarding_for(reuse_control)
    service = service_class(metadata)
    guard = SessionGuard(args.session_file, metadata)
    if reason := guard.stop_reason():
        raise Rejected(reason)
    wanted = Path(args.device_id_file).read_text().strip() if args.device_id_file else None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    stats = {'transport': 'usbmux-USB', 'authenticated_sockets': 0, 'active_sockets': 0,
             'requests': 0, 'response_bytes': 0, 'stream_bytes': 0, 'connection_failures': 0,
             'reuse_control': reuse_control, 'control_reused_requests': 0}
    pool = USBDevicePool(args.device_port, args.mux_socket, service.token, wanted, stats)
    await pool.refresh()
    if pool.device_id is None and not args.follow_session:
        raise Rejected('need_exactly_one_selected_usb_device')
    async def worker(slot):
        while not stop.is_set():
            writer = None
            active = False
            trace = {'phase': 'pool_connect', 'slot': slot}
            try:
                reader, writer = await pool.connect()
                stats['authenticated_sockets'] += 1; stats['active_sockets'] += 1; active = True
                await forwarder(reader, writer, service, stats, trace)
            except (OSError, EOFError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, Rejected) as error:
                stats['connection_failures'] += 1
                if active and not trace.get('recorded_error'):
                    record_event(stats, 'socket_error', phase=trace['phase'], slot=slot,
                                 error_type=type(error).__name__, errno=getattr(error, 'errno', None))
                try:
                    await asyncio.wait_for(stop.wait(), 1.5)
                except TimeoutError:
                    pass
            finally:
                if active: stats['active_sockets'] -= 1
                if writer: await pool.release(writer)
    workers = [asyncio.create_task(worker(slot)) for slot in range(args.connections)]
    async def track_devices():
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), 2)
            except TimeoutError:
                await pool.refresh()
    workers.append(asyncio.create_task(track_devices()))
    async def write_stats():
        if args.status_file:
            path = Path(args.status_file)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix('.tmp')
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w') as f:
                json.dump({**stats, 'updated_at': time.time()}, f)
            os.replace(tmp, path)
    print('USB helper started; only USB device records are eligible.', flush=True)
    deadline = float('inf') if args.follow_session else loop.time() + args.seconds
    try:
        while not stop.is_set() and loop.time() < deadline:
            if reason := guard.stop_reason():
                stats['stop_reason'] = reason
                break
            await write_stats()
            try:
                await asyncio.wait_for(stop.wait(), 1)
            except TimeoutError:
                pass
    finally:
        stats.setdefault('stop_reason', 'signal' if stop.is_set() else 'time_limit')
        record_event(stats, 'close_requested', reason=stats['stop_reason'], writers=len(pool.writers))
        stop.set()
        for task in workers: task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        await write_stats()
        print(json.dumps(stats), flush=True)

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session-file', required=True)
    parser.add_argument('--device-id-file', help='Optional private file containing the USB serial; never logged')
    parser.add_argument('--device-port', type=int, default=DEVICE_PORT)
    parser.add_argument('--connections', type=int, choices=range(3, 9), default=6)
    parser.add_argument('--reuse-control', action='store_true',
                        help='Experimental: reuse framed control POST sockets; default is one HTTP request per USB socket')
    lifetime = parser.add_mutually_exclusive_group()
    lifetime.add_argument('--seconds', type=float, help='Finite run, 1–3600 seconds; default 600')
    lifetime.add_argument('--follow-session', action='store_true',
                          help='Follow current PID/token/expiry, including activity renewal; no fixed time limit')
    parser.add_argument('--status-file', help='Private JSON counters, no credentials or identifiers')
    parser.add_argument('--mux-socket', default='/var/run/usbmuxd')
    args = parser.parse_args()
    if args.seconds is None: args.seconds = 600
    if not 1 <= args.device_port <= 65535 or not 1 <= args.seconds <= 3600:
        parser.error('device port or finite lifetime out of range')
    try:
        asyncio.run(run(args))
    except (Rejected, OSError, ValueError, KeyError) as error:
        # Do not print exception contents: OS errors can contain private paths.
        print(json.dumps({'error': str(error) if isinstance(error, Rejected) else type(error).__name__}), flush=True)
        raise SystemExit(1)
