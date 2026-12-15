#!/usr/bin/env python3
"""Session-owned USB standby using the existing Apple wired tunnel only.

GS_USB_TRANSFER_TRACE=1 opts into bounded media read/drain timing in the existing
private status file. Disabled by default; no payloads, addresses or credentials.
GS_USB_TCP_PROBE=1 adds one bounded 60-second, 20Hz TCP state probe per media.
GS_USB_MEDIA_MAXSEG=8000 opts into one per-media-socket TCP segment-size trial.
"""
import argparse
import asyncio
import contextlib
import gc
import ipaddress
import json
import math
import os
from pathlib import Path
import signal
import threading
import time

import hmac_probe as route
from stream_candidate import Candidate, SessionGuard, forwarding_for, Rejected
from status_writer import StatusWriter


class EndpointGuard:
    def __init__(self, path, owner_pid, parent_pid):
        self.path, self.owner_pid, self.parent_pid = Path(path), owner_pid, parent_pid
        self.address = self.read()
        self.interface = route.select_interface(self.address, route.interfaces())

    def read(self):
        value = route.private_json(self.path)
        now = time.time()
        if (value.get('production') is not True or value.get('attached_physically') is not True or
                value.get('owner_pid') != self.owner_pid or value.get('parent_pid') != self.parent_pid):
            raise route.Rejected('assertion_identity_invalid')
        created, updated = value.get('created_unix_s'), value.get('updated_unix_s')
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
               for v in (created, updated)):
            raise route.Rejected('assertion_time_invalid')
        if created > now + 1 or updated < created or updated > now + 1 or now - updated > 3:
            raise route.Rejected('assertion_heartbeat_stale')
        os.kill(self.owner_pid, 0)
        try: address = ipaddress.IPv6Address(value['tunnelIPAddress'])
        except (KeyError, ValueError, TypeError): raise route.Rejected('assertion_address_invalid') from None
        if address.packed[0] & 0xfe != 0xfc or int(address) & ((1 << 64) - 1) != 1:
            raise route.Rejected('assertion_address_rejected')
        return address

    def check(self):
        address = self.read()
        if address != self.address or route.select_interface(address, route.interfaces()) != self.interface:
            raise route.Rejected('assertion_interface_changed')
        return address, self.interface


def atomic_status(path, encoded):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f'.{os.getpid()}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as f: f.write(encoded)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError): tmp.unlink()


class LoopPhaseProbe:
    """Numeric synchronous spans sharing the media TCP probe's 60s window.

    gc.callbacks start/stop are observations only. Never change global GC knobs,
    collect objects, enable asyncio debug, or add another periodic timer.
    """
    def __init__(self, timing, started, deadline, *, clock=None, callbacks=None):
        self.clock = clock or time.monotonic
        self.callbacks = gc.callbacks if callbacks is None else callbacks
        self.active = True
        self.loop_thread = threading.get_ident()
        self.gc_started = None
        self.gc_generation = -1
        self.value = dict(schema=1, started_monotonic_s=started,
            deadline_monotonic_s=deadline, ended_monotonic_s=0.0, end_cause='',
            span_threshold_ms=20.0, span_limit=64, span_total=0,
            dropped_spans=0, spans=[], counts={'guard_check': 0, 'atomic_status': 0,
                'guard_check_background': 0, 'status_snapshot_encode': 0, 'gc': 0},
            max_ms={'guard_check': 0.0, 'atomic_status': 0.0,
                'guard_check_background': 0.0, 'status_snapshot_encode': 0.0, 'gc': 0.0})
        timing.value['loop_phase_probe'] = self.value
        self.callback = self.gc_event
        self.callbacks.append(self.callback)

    def begin(self):
        if not self.active: return None
        now = self.clock()
        if now >= self.value['deadline_monotonic_s']:
            self.stop('duration_limit', now=now)
            return None
        return now

    def record(self, phase, started, *, failed=False, generation=-1,
               ended=None, on_event_loop_thread=None):
        if started is None or not self.active: return
        ended = self.clock() if ended is None else ended
        duration = max(0.0, (ended - started) * 1000)
        value = self.value
        value['counts'][phase] += 1
        value['max_ms'][phase] = max(value['max_ms'][phase], duration)
        if duration >= value['span_threshold_ms']:
            value['span_total'] += 1
            value['spans'].append(dict(sequence=value['span_total'], phase=phase,
                started_monotonic_s=started, ended_monotonic_s=ended,
                duration_ms=duration, failed=bool(failed), generation=generation,
                on_event_loop_thread=(threading.get_ident() == self.loop_thread
                    if on_event_loop_thread is None else on_event_loop_thread),
                crosses_deadline=ended > value['deadline_monotonic_s']))
            del value['spans'][:-value['span_limit']]
            value['dropped_spans'] = value['span_total'] - len(value['spans'])
        if ended >= value['deadline_monotonic_s']:
            self.stop('duration_limit', now=ended)

    def gc_event(self, phase, info):
        # Callback may run on the allocating thread; mark that without storing its ID.
        if not self.active: return
        try:
            if phase == 'start':
                self.gc_started = self.begin()
                generation = info.get('generation', -1)
                self.gc_generation = generation if type(generation) is int else -1
            elif phase == 'stop' and self.gc_started is not None:
                started, self.gc_started = self.gc_started, None
                self.record('gc', started, generation=self.gc_generation)
        except Exception:
            self.stop('diagnostic_error')

    def stop(self, cause, *, now=None):
        if not self.active: return
        self.active = False
        self.value.update(ended_monotonic_s=self.clock() if now is None else now, end_cause=cause)
        self.gc_started = None
        # Remove exactly this registration; never clear or replace others' callbacks.
        for i, callback in enumerate(self.callbacks):
            if callback is self.callback:
                del self.callbacks[i]
                break


class StandbyTransport(Candidate):
    def __init__(self, endpoint_file, session_file, endpoint_guard, publish):
        super().__init__(endpoint_file, session_file, endpoint_guard=endpoint_guard)
        self.stats.pop('candidate', None)
        self.stats.update(production=True, transport='coredevice-usb')
        self.stats['usb_transfer_trace_enabled'] = os.environ.get('GS_USB_TRANSFER_TRACE') == '1'
        self.stats['usb_tcp_probe_enabled'] = os.environ.get('GS_USB_TCP_PROBE') == '1'
        self.stats['usb_media_maxseg_candidate_enabled'] = os.environ.get('GS_USB_MEDIA_MAXSEG') == '8000'
        self.loop_probe = None
        if self.stats['usb_tcp_probe_enabled']:
            self.service.usb_loop_phase_factory = self.start_loop_probe
        self.publish = publish
        self.gate = asyncio.Lock()
        self.next_attempt = 0.0
        self.previous_bytes = 0
        self.last_data = 0.0

    def start_loop_probe(self, timing, started, deadline):
        if self.loop_probe is not None: self.loop_probe.stop('media_replaced')
        self.loop_probe = LoopPhaseProbe(timing, started, deadline)
        return self.loop_probe

    def check(self):
        probe = self.loop_probe
        if probe is None or not probe.active:
            return super().check()
        started = probe.begin()
        failed = True
        try:
            result = super().check()
            failed = False
            return result
        finally:
            probe.record('guard_check', started, failed=failed)

    def stop_now(self, reason):
        super().stop_now(reason)
        if self.loop_probe is not None: self.loop_probe.stop('transport_stopped')

    async def periodic_check(self):
        # Session/endpoint identities are immutable; each file/interface query owns
        # its descriptors/getifaddrs storage. No socket or safety state is mutated
        # in this worker. The run loop awaits exactly one query before its .2s wait.
        probe = self.loop_probe
        clock = probe.clock if probe is not None and probe.active else None
        def read_only():
            started = clock() if clock is not None else None
            result, failure = None, None
            try:
                result = Candidate.check(self)
            except Exception as error:
                failure = error
            ended = clock() if clock is not None else None
            return result, failure, started, ended
        # Keep an executor Future, not a child Task: global task cancellation
        # must not cancel the wrapper and lose ownership of the running thread.
        query = asyncio.get_running_loop().run_in_executor(None, read_only)
        try:
            result, failure, started, ended = await asyncio.shield(query)
        except asyncio.CancelledError:
            # Python cannot cancel an in-flight thread. Close streams immediately,
            # then own/drain its read-only result before propagating cancellation.
            self.stop_now('cancelled')
            while True:
                try:
                    result, failure, started, ended = await asyncio.shield(query)
                    break
                except asyncio.CancelledError:
                    # Repeated cancellation must not orphan the owned query.
                    continue
            if failure is not None:
                self.stats['cancelled_periodic_guard_failed'] = True
            raise
        if probe is not None and started is not None:
            probe.record('guard_check_background', started, ended=ended,
                         failed=failure is not None, on_event_loop_thread=False)
        if failure is not None:
            raise failure
        return result

    async def connect(self):
        # A failure gates the whole pool, not six independent retry loops.
        async with self.gate:
            delay = self.next_attempt - asyncio.get_running_loop().time()
            if delay > 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.stop.wait(), delay)
            if self.stop.is_set(): raise asyncio.CancelledError
            try: return await super().connect()
            except BaseException:
                self.next_attempt = asyncio.get_running_loop().time() + 1.5
                raise

    def write_stats(self):
        now = time.monotonic()
        if self.stats['stream_bytes'] > self.previous_bytes: self.last_data = now
        self.previous_bytes = self.stats['stream_bytes']
        active = self.stats['active_sockets'] > 0
        state = 'transmitting' if active and now - self.last_data < 1.5 else 'connected' if active else 'waiting_phone'
        self.publish(state, '', self.stats)


class Supervisor:
    def __init__(self, session_file, status_file):
        self.session_file, self.status_file = Path(session_file), Path(status_file)
        self.endpoint_file = self.status_file.with_name(self.status_file.name + f'.{os.getpid()}.endpoint.json')
        self.assertion_binary = Path(__file__).with_name('AssertionOwner')
        self.stop = asyncio.Event()
        self.child = None
        self.owner_reader = None
        self.owner_state = ''
        self.last_concrete_status = ''
        self.last_concrete_error = ''
        self.child_exit_code = None
        self.transport = None
        self.session_pid = None
        self.last_status = 0.0
        self.last_state = None
        self.stats = {}
        self.status_writer = StatusWriter(self.status_file, atomic_status)

    def publish(self, state, error='', stats=None, force=False):
        if self.last_concrete_error and error in {'', 'discovering_wired_device',
                'waiting_for_wired_device_or_phone', 'wired_assertion_unavailable',
                'session_or_assertion_unavailable'}:
            error = self.last_concrete_error
        now = time.monotonic()
        signature = (state, error)
        if not force and signature == self.last_state and now - self.last_status < 1:
            return
        probe = self.transport.loop_probe if self.transport is not None else None
        diagnostic = probe is not None and probe.active
        started = probe.begin() if diagnostic else None
        self.last_state, self.last_status = signature, now
        if stats is not None: self.stats = dict(stats)
        data = {**self.stats, 'production': True, 'transport': 'coredevice-usb',
                'state': state, 'error': error, 'pid': os.getpid(), 'helper_pid': os.getpid(),
                'session_pid': self.session_pid, 'updated_at': time.time(),
                'last_concrete_status': self.last_concrete_status,
                'last_concrete_error': self.last_concrete_error,
                'child_exit_code': self.child_exit_code}
        if state in {'waiting_phone', 'standby', 'stopped'}:
            data['active_sockets'] = 0
        # One C encoder pass freezes nested diagnostics without deepcopy. Only
        # immutable text crosses the thread boundary; later mutations are safe.
        if diagnostic:
            probe.value['status_writer_io'] = self.status_writer.snapshot_metrics()
        failed = True
        try:
            encoded = json.dumps(data)
            failed = False
        finally:
            if diagnostic:
                probe.record('status_snapshot_encode', started, failed=failed)
        self.status_writer.submit(encoded, terminal=state == 'stopped', diagnostic=diagnostic)

    def signal_stop(self):
        self.stop.set()
        if self.transport: self.transport.stop_now('signal')

    def read_session(self):
        metadata = route.private_json(self.session_file)
        service, _ = forwarding_for(True)
        service(metadata)  # Existing upstream/token whitelist validation.
        guard = SessionGuard(self.session_file, metadata)
        if reason := guard.stop_reason(): raise route.Rejected(reason)
        return metadata, guard

    async def pause(self, seconds):
        deadline = asyncio.get_running_loop().time() + seconds
        while not self.stop.is_set() and asyncio.get_running_loop().time() < deadline:
            self.publish(self.last_state[0] if self.last_state else 'standby',
                         self.last_state[1] if self.last_state else '')
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), min(.5, deadline - asyncio.get_running_loop().time()))

    async def stop_child(self):
        child, self.child = self.child, None
        if child is None: return
        if child.returncode is None:
            child.terminate()
            # Media/control sockets are already closed. Allow a pending bounded
            # CreateAssertion (5s) plus ReleaseAssertion (2s) to finish safely.
            try: await asyncio.wait_for(child.wait(), 8)
            except TimeoutError:
                child.kill(); await child.wait()
        self.child_exit_code = child.returncode
        await self.finish_owner_output()
        # Only unlink a private endpoint provably produced by this owned child.
        try:
            value = route.private_json(self.endpoint_file)
            if value.get('owner_pid') == child.pid and value.get('parent_pid') == os.getpid():
                self.endpoint_file.unlink()
        except (OSError, ValueError, TypeError, route.Rejected): pass

    async def finish_owner_output(self):
        if self.owner_reader is None: return
        try: await asyncio.wait_for(asyncio.shield(self.owner_reader), .5)
        except TimeoutError:
            self.owner_reader.cancel()
            await asyncio.gather(self.owner_reader, return_exceptions=True)
        self.owner_reader = None

    def accept_owner_line(self, line):
        allowed = {'waiting_device', 'ambiguous_wired_devices', 'waiting_authenticated_wired_device',
                   'browse_unavailable', 'assertion_held', 'device_state_changed',
                   'physical_device_detached', 'endpoint_write_failed', 'parent_or_signal',
                   'assertion_response_rejected', 'local_exception', 'parent_mismatch',
                   'endpoint_file_unavailable', 'assertion_release_replied', 'assertion_release_unconfirmed'}
        if len(line) > 1024: return
        try: value = json.loads(line)
        except (ValueError, TypeError): return
        state = value.get('status') if isinstance(value, dict) else None
        if not isinstance(state, str) or state not in allowed: return
        self.owner_state = self.last_concrete_status = state
        if state not in {'assertion_held', 'assertion_release_replied', 'parent_or_signal'}:
            self.last_concrete_error = state

    async def read_owner_status(self, child):
        buffer, discarding = b'', False
        try:
            while chunk := await child.stdout.read(4096):
                buffer += chunk
                while b'\n' in buffer:
                    line, buffer = buffer.split(b'\n', 1)
                    if not discarding: self.accept_owner_line(line)
                    discarding = False
                if len(buffer) > 1024:
                    buffer = b''; discarding = True
            if buffer and not discarding: self.accept_owner_line(buffer)
        except (OSError, ValueError): pass

    async def epoch(self, metadata, session):
        if self.endpoint_file.exists(): raise route.Rejected('endpoint_file_conflict')
        self.owner_state = ''
        self.child_exit_code = None
        self.child = await asyncio.create_subprocess_exec(str(self.assertion_binary),
            str(self.endpoint_file), str(os.getpid()), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        self.owner_reader = asyncio.create_task(self.read_owner_status(self.child))
        self.publish('standby', 'discovering_wired_device', force=True)
        deadline = asyncio.get_running_loop().time() + 10
        endpoint = None
        while not self.stop.is_set() and self.child.returncode is None:
            if reason := session.stop_reason(): raise route.Rejected(reason)
            try:
                endpoint = EndpointGuard(self.endpoint_file, self.child.pid, os.getpid())
                break
            except (OSError, ValueError, TypeError, route.Rejected): pass
            if asyncio.get_running_loop().time() >= deadline: break
            await self.pause(.2)
        if self.stop.is_set(): return
        if endpoint is None:
            if self.child.returncode is not None:
                self.child_exit_code = self.child.returncode
                await self.finish_owner_output()
            raise route.Rejected(self.last_concrete_error or self.owner_state or 'wired_assertion_unavailable')
        self.transport = StandbyTransport(self.endpoint_file, self.session_file, endpoint, self.publish)
        if self.transport.session.identity != session.identity:
            raise route.Rejected('session_changed')
        # A fresh, validated physical assertion is now genuinely ready to wait
        # for the phone app. Only success clears a prior concrete failure.
        self.last_concrete_error = ''
        self.publish('waiting_phone', '', force=True)
        transport_task = asyncio.create_task(self.transport.run())
        try:
            while not self.stop.is_set() and not transport_task.done():
                if self.child.returncode is not None:
                    self.transport.stop_now('assertion_owner_exited'); break
                await self.pause(.2)
        finally:
            self.transport.stop_now('signal' if self.stop.is_set() else 'epoch_ended')
            await asyncio.gather(transport_task, return_exceptions=True)
            self.stats = dict(self.transport.stats)
            self.transport = None

    async def run(self):
        try:
            while not self.stop.is_set():
                try:
                    metadata, session = self.read_session()
                    self.session_pid = metadata['pid']
                    self.stats = {}
                    await self.epoch(metadata, session)
                except (route.Rejected, Rejected) as error:
                    self.publish('waiting_phone', str(error), force=True)
                except (OSError, ValueError, KeyError, TypeError):
                    self.publish('standby', 'session_or_assertion_unavailable', force=True)
                finally:
                    if self.transport:
                        self.transport.stop_now('epoch_cleanup'); self.transport = None
                    await self.stop_child()
                if not self.stop.is_set():
                    self.publish('waiting_phone', 'waiting_for_wired_device_or_phone')
                    await self.pause(2)
        finally:
            try:
                if self.transport: self.transport.stop_now('supervisor_stopped')
                await self.stop_child()
                self.publish('stopped', '', force=True)
            finally:
                await self.status_writer.close()


async def main(args):
    supervisor = Supervisor(args.session_file, args.status_file)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(sig, supervisor.signal_stop)
    await supervisor.run()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session-file', required=True)
    parser.add_argument('--status-file', required=True)
    args = parser.parse_args()
    try: asyncio.run(main(args))
    except (OSError, ValueError, TypeError):
        print('{"status":"usb_standby_unavailable"}'); raise SystemExit(1)
