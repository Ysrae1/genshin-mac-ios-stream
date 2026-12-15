#!/usr/bin/env python3
"""Explicit streaming-session gate. Authenticated GET /status to a verified local listener.

Never prints session metadata, headers, URLs, response payloads or exceptions.
This file is not imported or executed by the build. At most one status timeout
retry fits inside the previous, unchanged lease; other failures stop immediately.
"""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import stat
import subprocess
import tempfile
import time

TTL_MS = 800
POLL_SECONDS = 0.25
REQUEST_SECONDS = 0.25
MAX_BODY = 65536


class StopGate(Exception):
    pass


def read_private_session(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise StopGate("session_not_private")
        data = os.read(fd, 8193)
    finally:
        os.close(fd)
    if len(data) > 8192:
        raise StopGate("session_too_large")
    session = json.loads(data)
    if not isinstance(session, dict):
        raise StopGate("invalid_session")
    return session


def load_private_session(path):
    session = read_private_session(path)
    port, token, pid = session.get("port"), session.get("token"), session.get("pid")
    if type(port) is not int or not 1 <= port <= 65535 or type(pid) is not int or pid <= 0:
        raise StopGate("invalid_session")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{24,1024}", token):
        raise StopGate("invalid_session")
    host = session.get("host")
    try:
        address = ipaddress.IPv4Address(host)
    except (ValueError, TypeError):
        raise StopGate("session_host_not_literal_ipv4") from None
    if not isinstance(host, str) or str(address) != host or address.is_unspecified or address.is_multicast:
        raise StopGate("session_host_not_specific_ipv4")
    verify_local_listener(host, port, pid, path.resolve().parent / "server.py")
    return host, port, token


class ServerSessionIdentity:
    """Keep the verified private server session; never print its token/endpoint."""
    def __init__(self, path, endpoint):
        self.path = path
        session = read_private_session(path)
        self.identity = tuple(session.get(key) for key in ("pid", "host", "port", "token"))
        if self.identity[1:] != endpoint or type(self.identity[0]) is not int or self.identity[0] <= 0:
            raise StopGate("server_session_changed")
        self.check()

    def check(self):
        session = read_private_session(self.path)
        if tuple(session.get(key) for key in ("pid", "host", "port", "token")) != self.identity:
            raise StopGate("server_session_changed")
        try:
            os.kill(self.identity[0], 0)
        except ProcessLookupError:
            raise StopGate("server_process_gone") from None


def verify_local_listener(host, port, pid, expected_script):
    """Read only this PID's identity/listeners; no global interfaces or settings."""
    def command(arguments):
        try:
            return subprocess.check_output(arguments, text=True, stderr=subprocess.DEVNULL,
                                           timeout=2).strip()
        except (OSError, subprocess.SubprocessError):
            raise StopGate("local_listener_verification_failed") from None
    identity = command(["/bin/ps", "-p", str(pid), "-o", "uid=", "-o", "comm="])
    uid, separator, executable = identity.partition(" ")
    if not separator or not uid.isdecimal() or int(uid) != os.getuid():
        raise StopGate("listener_process_owner_mismatch")
    if not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", Path(executable.strip()).name.lower()):
        raise StopGate("listener_process_not_python")
    args_command = ["/bin/ps", "-p", str(pid), "-o", "args="]
    arguments = command(args_command)
    script = str(expected_script)
    before, found, after = arguments.partition(script)
    if (not found or (after and not after[0].isspace())
            or not re.search(r"(?:^|/)python(?:\d+(?:\.\d+)*)?(?:\s+-[A-Za-z]+)*\s+$", before, re.IGNORECASE)):
        raise StopGate("listener_script_mismatch")
    listeners = command(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid),
                         "-iTCP", "-sTCP:LISTEN", "-F", "pufn"])
    current_pid, current_uid, matched = None, None, False
    for line in listeners.splitlines():
        if line.startswith("p"):
            current_pid, current_uid = line[1:], None
        elif line.startswith("u"):
            current_uid = line[1:]
        elif line == f"n{host}:{port}" and current_pid == str(pid) and current_uid == str(os.getuid()):
            matched = True
    if not matched:
        raise StopGate("session_endpoint_not_bound_by_owner")
    if command(args_command) != arguments:
        raise StopGate("listener_process_changed")


def fetch_status(host, port, token, remaining):
    deadline = time.monotonic() + min(REQUEST_SECONDS, remaining)
    request = (f"GET /status HTTP/1.1\r\nHost: {host}:{port}\r\n"
               f"X-Session-Token: {token}\r\nConnection: close\r\n\r\n").encode("ascii")
    data = bytearray()
    body_start, body_size = None, None
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        def timeout():
            left = deadline - time.monotonic()
            if left <= 0:
                raise StopGate("status_timeout")
            sock.settimeout(left)
        timeout()
        sock.connect((host, port))
        timeout()
        sock.sendall(request)
        while True:
            timeout()
            chunk = sock.recv(8192)
            if not chunk:
                raise StopGate("status_truncated")
            data.extend(chunk)
            if len(data) > MAX_BODY + 8192:
                raise StopGate("status_too_large")
            if body_start is None:
                split = data.find(b"\r\n\r\n")
                if split < 0:
                    if len(data) > 8192:
                        raise StopGate("status_headers_too_large")
                    continue
                if split > 8192:
                    raise StopGate("status_headers_too_large")
                lines = bytes(data[:split]).decode("ascii").split("\r\n")
                if not re.fullmatch(r"HTTP/1\.[01] 200(?: .*)?", lines[0]):
                    raise StopGate("status_http_error")
                headers = {}
                for line in lines[1:]:
                    key, sep, value = line.partition(":")
                    key = key.strip().lower()
                    if not sep or key in headers:
                        raise StopGate("status_invalid_headers")
                    headers[key] = value.strip()
                length = headers.get("content-length", "")
                if not length.isdecimal() or "transfer-encoding" in headers:
                    raise StopGate("status_invalid_framing")
                body_size = int(length)
                if body_size > MAX_BODY:
                    raise StopGate("status_too_large")
                body_start = split + 4
            if len(data) >= body_start + body_size:
                if len(data) != body_start + body_size:
                    raise StopGate("status_extra_data")
                if time.monotonic() >= deadline:
                    raise StopGate("status_timeout")
                return json.loads(data[body_start:])


def active_identity(status):
    if not isinstance(status, dict) or status.get("running") is not True or status.get("input_suspended") is not False:
        raise StopGate("session_inactive")
    native = status.get("native_video")
    if not isinstance(native, dict) or native.get("active") is not True or native.get("state") != "streaming":
        raise StopGate("native_stream_inactive")
    pid, window, frames = native.get("capture_pid"), native.get("window_id"), native.get("frames_sent")
    if type(pid) is not int or pid <= 0 or type(window) is not int or window <= 0 or type(frames) is not int or frames <= 0:
        raise StopGate("native_stream_identity_missing")
    metrics = native.get("metrics", {})
    generation = metrics.get("av_path_started_uptime_s") if isinstance(metrics, dict) else None
    if type(generation) not in (int, float) or not 0 < generation < 1e12:
        raise StopGate("native_stream_generation_missing")
    return (pid, window, int(generation * 1000)), frames


class StreamContinuity:
    """Only construct after initial active identity + foreground admission.

    The initial capture tuple stays in TBFF3 for the existing DLL. Subsequent
    media identities are observed honestly, but same-window rebuilds keep focus
    suppression. The startup worker owns actual game/server lifetime guarding.
    """
    def __init__(self, identity, frames):
        self.initial = self.observed = identity
        self.frames = frames
        self.connected = True

    def observe(self, status):
        if not isinstance(status, dict) or type(status.get("running")) is not bool or type(status.get("input_suspended")) is not bool:
            raise StopGate("invalid_continuity_status")
        native = status.get("native_video")
        if not isinstance(native, dict) or native.get("window_id") != self.initial[1]:
            raise StopGate("game_window_changed")
        ready = (status["running"] and not status["input_suspended"] and native.get("active") is True
                 and native.get("state") == "streaming" and type(native.get("frames_sent")) is int
                 and native["frames_sent"] > 0)
        if not ready:
            changed = self.connected
            self.connected = False
            return {"event": "RECONNECT_WAIT", "lease_capture_identity": self.initial} if changed else None
        identity, frames = active_identity(status)
        if identity == self.observed and frames < self.frames:
            raise StopGate("stream_counter_regressed")
        changed = identity != self.observed
        event = "CAPTURE_REBUILT" if changed else "RECONNECTED"
        notify = changed or not self.connected
        self.observed, self.frames, self.connected = identity, frames, True
        return ({"event": event, "lease_capture_identity": self.initial,
                 "observed_capture_identity": identity, "same_capture": identity == self.initial}
                if notify else None)


def installation_confirmed(path, nonce, windows_pid):
    if path is None:
        return False
    try:
        record = read_private_session(path)
    except FileNotFoundError:
        return False
    if record != {"nonce": nonce, "windows_pid": windows_pid, "installed": True}:
        raise StopGate("installation_confirmation_mismatch")
    return True


def bounded_status(host, port, token, hard_deadline, previous_expiry=None):
    """Never publish here. A retry must finish before the old lease expires."""
    limit = min(hard_deadline, previous_expiry) if previous_expiry is not None else hard_deadline
    for attempt in range(2):
        started = time.monotonic()
        wall_ms = int(time.time() * 1000)
        if started >= limit:
            raise StopGate("previous_lease_expired")
        try:
            status = fetch_status(host, port, token, limit - started)
            if time.monotonic() >= limit:
                raise StopGate("previous_lease_expired")
            return status, wall_ms, started
        except (StopGate, TimeoutError) as error:
            timeout = isinstance(error, TimeoutError) or str(error) == "status_timeout"
            if not timeout or attempt or previous_expiry is None or time.monotonic() >= limit:
                if isinstance(error, TimeoutError):
                    raise StopGate("status_timeout") from None
                raise
    raise StopGate("status_timeout")


class ArmFile:
    def __init__(self, path):
        self.path = path
        self.lock_path = path.with_name(path.name + ".lock")
        self.lock_fd = None
        self.lock_inode = None
        self.inode = None

    def acquire(self):
        self.lock_fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.lock_inode = os.fstat(self.lock_fd).st_ino
        if self.path.exists() or self.path.is_symlink():
            raise StopGate("arm_file_already_exists")

    def publish(self, nonce, windows_pid, identity, heartbeat_expiry):
        try:
            current = self.path.lstat()
            if self.inode is None or current.st_ino != self.inode:
                raise StopGate("arm_file_replaced")
        except FileNotFoundError:
            if self.inode is not None:
                raise StopGate("arm_file_revoked") from None
        fd, temporary = tempfile.mkstemp(prefix=".focus-gate-", dir=self.path.parent)
        try:
            os.fchmod(fd, 0o600)
            payload = f"TBFF3 {nonce} {windows_pid} {identity[0]} {identity[1]} {identity[2]} {heartbeat_expiry}\n".encode("ascii")
            with os.fdopen(fd, "wb") as target:
                target.write(payload)
            os.replace(temporary, self.path)
            self.inode = self.path.stat().st_ino
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def close(self):
        if self.inode is not None:
            try:
                if self.path.lstat().st_ino == self.inode:
                    self.path.unlink()
            except FileNotFoundError:
                pass
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None
            try:
                if self.lock_path.lstat().st_ino == self.lock_inode:
                    self.lock_path.unlink()
            except FileNotFoundError:
                pass


def main():
    parser = argparse.ArgumentParser(description="Explicit authenticated streaming-session gate; no game launching")
    parser.add_argument("--session-file", type=Path, required=True)
    parser.add_argument("--arm-file", type=Path, default=Path(__file__).with_name("focus-filter.arm"))
    parser.add_argument("--windows-pid", type=int, required=True)
    parser.add_argument("--expected-capture", type=int, nargs=3)
    parser.add_argument("--installation-confirmation", type=Path)
    parser.add_argument("--session-nonce")
    args = parser.parse_args()
    if not 0 < args.windows_pid <= 0xffffffff:
        parser.error("current positive Windows game PID required")
    if bool(args.installation_confirmation) != bool(args.session_nonce) or (args.session_nonce and not re.fullmatch(r"[0-9a-f]{32}", args.session_nonce)):
        parser.error("installation confirmation requires a matching fresh session nonce")
    arm = ArmFile(args.arm_file)
    reason, polls, armed_once = "stopped", 0, False
    nonce = args.session_nonce or secrets.token_hex(16)
    began = time.monotonic()
    deadline = float("inf")
    continuity, previous_expiry, installed = None, None, False
    def stop(_signum, _frame):
        raise StopGate("interrupted")
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        arm.acquire()
        host, port, token = load_private_session(args.session_file)
        server_identity = ServerSessionIdentity(args.session_file, (host, port, token))
        while True:
            iteration = time.monotonic()
            server_identity.check()
            status, request_wall_ms, request_tick = bounded_status(host, port, token, deadline, previous_expiry)
            server_identity.check()
            if not installed:
                installed = installation_confirmed(args.installation_confirmation, nonce, args.windows_pid)
            if continuity is None:
                identity, frames = active_identity(status)
                if args.expected_capture is not None and tuple(args.expected_capture) != identity:
                    raise StopGate("expected_capture_changed")
                continuity = StreamContinuity(identity, frames)
            elif not installed:
                identity, frames = active_identity(status)
                if identity != continuity.initial:
                    raise StopGate("capture_changed_before_install")
                continuity.frames = frames
            else:
                transition = continuity.observe(status)
                if transition is not None:
                    print(json.dumps({**transition, "time": time.time()}), flush=True)
            now = int(time.time() * 1000)
            heartbeat_expiry = request_wall_ms + TTL_MS
            if heartbeat_expiry <= now:
                raise StopGate("status_stale")
            if previous_expiry is not None and time.monotonic() >= previous_expiry:
                raise StopGate("previous_lease_expired")
            arm.publish(nonce, args.windows_pid, continuity.initial, heartbeat_expiry)
            previous_expiry = request_tick + TTL_MS / 1000
            armed_once = True
            polls += 1
            time.sleep(max(0, min(deadline - time.monotonic(), POLL_SECONDS - (time.monotonic() - iteration))))
    except StopGate as error:
        reason = str(error)  # Only fixed local reason codes are allowed above.
    except Exception:
        reason = "session_read_or_io_failed"  # Never print response/credentials/exception text.
    finally:
        try:
            arm.close()
        except Exception:
            reason = "arm_cleanup_failed"  # The last issued TTL still expires independently.
    print(json.dumps({"armed": armed_once, "stopped": True, "reason": reason, "polls": polls,
                      "elapsed_seconds": round(time.monotonic() - began, 3), "ttl_ms": TTL_MS}))
    return 0 if reason in ("interrupted", "session_inactive", "native_stream_inactive") else 2


if __name__ == "__main__":
    raise SystemExit(main())
