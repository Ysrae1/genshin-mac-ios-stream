#!/usr/bin/env python3
"""Bounded CoreDevice media candidate; not integrated with prepare.py or Mac GUI."""
import argparse
import asyncio
import contextlib
import json
import os
from pathlib import Path
import signal
import socket
import sys
import time

import hmac_probe as route
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from usb_helper import SessionGuard, forwarding_for, authenticate, close, Rejected


class EndpointGuard:
    def __init__(self, path):
        self.path = Path(path)
        self.initial = route.private_json(self.path)
        # This experiment is explicitly bounded by the root-owned 120-second assertion.
        route.endpoint(self.initial, time.time())
        if self.initial['expires_unix_s'] - self.initial['created_unix_s'] != 120:
            raise route.Rejected('explicit_120s_assertion_required')
        self.address = route.endpoint(self.initial, time.time())
        self.interface = route.select_interface(self.address, route.interfaces())
        self.check()

    def check(self):
        if route.private_json(self.path) != self.initial:
            raise route.Rejected('assertion_changed')
        address = route.endpoint(self.initial, time.time())
        os.kill(self.initial['owner_pid'], 0)
        if address != self.address or route.select_interface(address, route.interfaces()) != self.interface:
            raise route.Rejected('assertion_interface_changed')
        return address, self.interface


class Candidate:
    def __init__(self, endpoint_file, session_file, status_file=None, *, endpoint_guard=None):
        self.endpoint = endpoint_guard or EndpointGuard(endpoint_file)
        metadata = route.private_json(session_file)
        service_class, self.forwarder = forwarding_for(True)
        self.service = service_class(metadata)
        self.session = SessionGuard(session_file, metadata)
        self.status_file = Path(status_file) if status_file else None
        self.stop = asyncio.Event()
        self.writers = set()
        self.sockets = set()
        self.stats = dict(candidate=True, transport='coredevice-interface-bound', reuse_control=True,
            authenticated_sockets=0, active_sockets=0, requests=0, response_bytes=0,
            stream_bytes=0, control_reused_requests=0, connection_failures=0)

    def check(self):
        if reason := self.session.stop_reason():
            raise route.Rejected(reason)
        return self.endpoint.check()

    async def periodic_check(self):
        # Experimental transports retain their synchronous behavior. Production
        # may override only this periodic hook; connection checks stay synchronous.
        return self.check()

    def stop_now(self, reason):
        self.stats.setdefault('stop_reason', reason)
        self.stop.set()
        # Close immediately, before waiting for any blocked read/forwarder task.
        for sock in tuple(self.sockets): sock.close()
        for writer in tuple(self.writers): writer.close()

    async def connect(self):
        address, (_name, index, local) = self.check()
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        self.sockets.add(sock)
        writer = None
        try:
            try: sock.setsockopt(socket.IPPROTO_IPV6, route.IPV6_BOUND_IF, index)
            except OSError: raise route.Rejected('interface_binding_failed') from None
            if sock.getsockopt(socket.IPPROTO_IPV6, route.IPV6_BOUND_IF) != index:
                raise route.Rejected('interface_binding_unconfirmed')
            sock.bind((str(local), 0, 0, index))
            sock.setblocking(False)
            self.check()
            await asyncio.wait_for(asyncio.get_running_loop().sock_connect(
                sock, (str(address), route.PORT, 0, index)), 3)
            self.check()
            if route.ipaddress.IPv6Address(sock.getsockname()[0].split('%')[0]) != local:
                raise route.Rejected('local_endpoint_changed')
            reader, writer = await asyncio.open_connection(sock=sock)
            self.sockets.discard(sock)  # ownership transferred to StreamWriter
            self.writers.add(writer)
            await asyncio.wait_for(authenticate(reader, writer, self.service.token), 3)
            self.check()
            return reader, writer
        except BaseException:
            if writer is not None:
                self.writers.discard(writer)
                await close(writer)
            else:
                self.sockets.discard(sock); sock.close()
            raise

    async def worker(self, slot):
        while not self.stop.is_set():
            writer = None
            active = False
            try:
                reader, writer = await self.connect()
                if self.stop.is_set():
                    break  # A connect completed after stop; never start its forwarder.
                self.stats['authenticated_sockets'] += 1
                self.stats['active_sockets'] += 1; active = True
                # Exactly the production framed control/media forwarder. Failed POSTs
                # are never queued, cached or resubmitted by this candidate.
                await self.forwarder(reader, writer, self.service, self.stats, {'slot': slot})
            except route.Rejected as error:
                self.stop_now(str(error))
            except (OSError, EOFError, asyncio.IncompleteReadError, asyncio.LimitOverrunError,
                    TimeoutError, Rejected):
                self.stats['connection_failures'] += 1
                try: self.check()
                except (OSError, ValueError, TypeError, route.Rejected):
                    self.stop_now('guard_failed_after_socket_error')
                if not self.stop.is_set():
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.stop.wait(), 1.5)
            except Exception:
                self.stop_now('unexpected_worker_failure')
            finally:
                if active: self.stats['active_sockets'] -= 1
                if writer is not None:
                    self.writers.discard(writer); await close(writer)

    def write_stats(self):
        if self.status_file is None: return
        output = {**self.stats, 'updated_at': time.time(), 'candidate_pid': os.getpid()}
        # No endpoint, token, device identifier, request payload or exception text.
        tmp = self.status_file.with_name(self.status_file.name + f'.{os.getpid()}.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'w') as f: json.dump(output, f)
            os.replace(tmp, self.status_file)
        finally:
            with contextlib.suppress(FileNotFoundError): tmp.unlink()

    async def run(self):
        self.check()
        workers = [asyncio.create_task(self.worker(i)) for i in range(6)]
        try:
            while not self.stop.is_set():
                try: await self.periodic_check()
                except route.Rejected as error: self.stop_now(str(error))
                except (OSError, ValueError, TypeError): self.stop_now('guard_unavailable')
                self.write_stats()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.stop.wait(), .2)
        finally:
            self.stop_now('cancelled')
            for task in workers: task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            self.write_stats()
        return self.stats


async def main(args):
    candidate = Candidate(args.endpoint_file, args.session_file, args.status_file)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(sig, candidate.stop_now, 'signal')
    result = await candidate.run()
    print(json.dumps(result))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint-file', required=True)
    parser.add_argument('--session-file', required=True)
    parser.add_argument('--status-file', required=True)
    args = parser.parse_args()
    try: asyncio.run(main(args))
    except (route.Rejected, Rejected) as error:
        print(json.dumps({'status': str(error)})); raise SystemExit(1)
    except (OSError, ValueError, TypeError):
        print(json.dumps({'status': 'candidate_unavailable'})); raise SystemExit(1)
