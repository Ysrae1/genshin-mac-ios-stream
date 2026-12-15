#!/usr/bin/env python3
"""Short-lived iPhone touch relay. Fixed files and loopback TB01 only."""

import argparse
from collections import OrderedDict
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import struct
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent
# Also support the existing peer fixture that loads this module by file path.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from motion import MotionState, capability as motion_capability, parse_motion

WEB = ROOT / "web"
SESSION_FILE = ROOT / "session.json"
TARGET = ("127.0.0.1", 43997)
ACK_BIND = ("127.0.0.1", 43998)
MAX_BODY = 8192
MAX_SDP_BODY = 65536
MAX_CONTACTS = 10
WATCHDOG = 0.8
HEADER = struct.Struct("<4sII")
CONTACT = struct.Struct("<IIff")
CONTROLLER = re.compile(r"[0-9a-f]{32}\Z")
FILES = {"/": ("index.html", "text/html; charset=utf-8"),
         "/app.js": ("app.js", "text/javascript; charset=utf-8"),
         "/geometry.js": ("geometry.js", "text/javascript; charset=utf-8"),
         "/style.css": ("style.css", "text/css; charset=utf-8")}


class Rejected(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def parse_client_rect(value):
    try:
        rect = tuple(float(part) for part in value.split(","))
        if (len(rect) != 4 or not all(math.isfinite(number) for number in rect)
                or not (0 <= rect[0] < 1 and 0 <= rect[1] < 1 and 0 < rect[2] <= 1 and 0 < rect[3] <= 1)
                or rect[0] + rect[2] > 1 or rect[1] + rect[3] > 1):
            raise ValueError()
        return rect
    except ValueError:
        raise argparse.ArgumentTypeError("client rect must be normalized x,y,width,height inside [0,1]") from None


def parse_contacts(value):
    if not isinstance(value, list) or len(value) > MAX_CONTACTS:
        raise Rejected(400, "invalid_contacts")
    contacts, seen = [], set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {"id", "phase", "x", "y"}:
            raise Rejected(400, "invalid_contact")
        ident, phase, x, y = item["id"], item["phase"], item["x"], item["y"]
        if not integer(ident, 1, 0xffffffff) or ident in seen or not integer(phase, 1, 3):
            raise Rejected(400, "invalid_identity_or_phase")
        if any(type(v) not in (int, float) or not 0 <= v <= 1 or not math.isfinite(v)
               for v in (x, y)):
            raise Rejected(400, "invalid_coordinate")
        contacts.append({"id": ident, "phase": phase, "x": float(x), "y": float(y)})
        seen.add(ident)
    return contacts


class Relay:
    """State is guarded by one lock; tests inject a non-network packet sink."""
    def __init__(self, token, send, seconds, clock=time.monotonic, mode="probe", initial_seq=0,
                 reserve_sequence=None, renew_on_activity=False, wall_clock=time.time, motion_enabled=True):
        if mode not in ("probe", "game"):
            raise ValueError("invalid relay mode")
        self.mode = mode
        self.token, self.send, self.clock = token, send, clock
        self.deadline = clock() + seconds
        self.seconds, self.renew_on_activity = seconds, renew_on_activity
        self.wall_offset = wall_clock() - clock()
        self.last_activity = None
        self.lock = threading.RLock()
        self.controller = self.lease = None
        self.owner_generation = None
        self.input_suspended = False
        self.media_owner_alive = None
        self.last_frame = clock()
        self.active = {}
        if not integer(initial_seq, 0, 0xfffffffe):
            raise ValueError("invalid initial sequence")
        self.seq = initial_seq
        self.reserve_sequence = reserve_sequence
        self.history = OrderedDict()
        self.ack = None
        self.ack_at = None
        self.last_event = "ready"
        self.sent_frames = self.rejected_acks = 0
        self.motion = MotionState(clock)
        self.motion_enabled = motion_enabled

    def auth(self, token):
        if not isinstance(token, str) or not token.isascii() or not hmac.compare_digest(token, self.token):
            raise Rejected(403, "invalid_token")
        if self.clock() >= self.deadline:
            raise Rejected(410, "expired")

    def _owned(self, controller, lease):
        if not self.controller or controller != self.controller or not lease or lease != self.lease:
            raise Rejected(409, "session_not_owned")

    def start(self, controller):
        with self.lock:
            if not CONTROLLER.fullmatch(controller or ""):
                raise Rejected(400, "invalid_controller")
            if self.controller and controller != self.controller:
                raise Rejected(409, "controller_busy")
            if not self.controller:
                self.motion.clear(reset_sequence=True)
                self.controller, self.lease = controller, secrets.token_hex(16)
                self.owner_generation = object()
                self.input_suspended = False
                self.last_frame = self.clock()
                self.last_event = "started"
            return {"lease": self.lease, **self.status()}

    def _media_alive(self):
        return bool(self.controller and self.owner_generation is not None and self.media_owner_alive
                    and self.media_owner_alive(self.controller, self.owner_generation))

    def _suspend_input(self, reason):
        try:
            self.reset(stop=False, reason=reason, internal=True)
        finally:
            # Even a failed release send revokes the old input lease; Windows has
            # its independent safety watchdog. Do not repeatedly rotate this lease.
            self.input_suspended = True

    def resume(self, controller):
        with self.lock:
            # Resume never acquires an owner, replaces media, or bypasses another
            # controller. Rotate even before watchdog expiry to reject a late POST.
            if not self.controller or controller != self.controller or not self._media_alive():
                raise Rejected(409, "session_not_owned")
            self._suspend_input("input_resync")
            return {"lease": self.lease, "resumed": True, **self.status()}

    def _emit(self, contacts, after):
        if self.seq >= 0xfffffffe:
            raise Rejected(503, "sequence_exhausted")
        if self.reserve_sequence:
            self.reserve_sequence(self.seq + 1)
        self.seq += 1
        packet = HEADER.pack(b"TB01", self.seq, len(contacts)) + b"".join(
            CONTACT.pack(c["id"], c["phase"], c["x"], c["y"]) for c in contacts)
        try:
            self.send(packet)
        except OSError:
            raise Rejected(503, "udp_send_failed") from None
        expected = contacts or [dict(c, phase=3) for c in self.active.values()]
        self.history[self.seq] = {"contacts": expected, "after": set(after)}
        while len(self.history) > 128:
            self.history.popitem(last=False)
        self.sent_frames += 1
        return self.seq

    def frame(self, controller, lease, body):
        with self.lock:
            self._owned(controller, lease)
            if (not isinstance(body, dict) or "contacts" not in body
                    or set(body) - {"contacts", "motion"}):
                raise Rejected(400, "invalid_frame")
            contacts = parse_contacts(body["contacts"])
            if "motion" in body and not self.motion_enabled:
                raise Rejected(400, "motion_disabled")
            # Validate the whole optional payload before any touch side effect.
            try:
                motion = parse_motion(body["motion"]) if "motion" in body else None
            except ValueError:
                raise Rejected(400, "invalid_motion") from None
            if self.input_suspended and contacts:
                raise Rejected(409, "input_resync_required")
            next_active = dict(self.active)
            if not contacts:
                next_active.clear()
            for c in contacts:
                ident, phase = c["id"], c["phase"]
                if (phase == 1 and ident in next_active) or (phase != 1 and ident not in next_active):
                    raise Rejected(409, "invalid_lifecycle")
                if phase == 3:
                    del next_active[ident]
                else:
                    next_active[ident] = dict(c, phase=2)
            if len(next_active) > MAX_CONTACTS:
                raise Rejected(400, "too_many_active")
            seq = self._emit(contacts, next_active)
            self.active = next_active
            self.input_suspended = False
            self.last_frame = self.clock()
            self.last_activity = self.last_frame
            self.last_event = "frame"
            if "motion" in body:
                self.motion.accept(motion)
            return {"seq": seq, **self.status()}

    def reset(self, controller=None, lease=None, stop=False, reason="released", internal=False):
        with self.lock:
            if not internal:
                self._owned(controller, lease)
            try:
                self._emit([], {})
            finally:
                self.active.clear()
                self.motion.clear(reset_sequence=True)
                self.input_suspended = False
                self.lease = None if stop else secrets.token_hex(16)
                if stop:
                    self.controller = None
                    self.owner_generation = None
                    self.last_activity = None
                self.last_frame = self.clock()
                self.last_event = reason
            return {"lease": self.lease, **self.status()}

    def tick(self):
        with self.lock:
            if self.controller:
                if self.input_suspended:
                    if not self._media_alive():
                        self.reset(stop=True, reason="client_timeout", internal=True)
                elif self.clock() - self.last_frame >= WATCHDOG:
                    if self._media_alive():
                        self._suspend_input("input_timeout")
                    else:
                        self.reset(stop=True, reason="client_timeout", internal=True)
            # Renew a finite lease only after a successful owner heartbeat. Half-
            # lease renewal avoids filesystem writes on the latency-sensitive path.
            # Without further heartbeats the listener expires within `seconds`.
            now = self.clock()
            if (self.renew_on_activity and self.controller and self.owner_generation is not None
                    and self.last_activity is not None and now - self.last_activity < WATCHDOG
                    and 0 < self.deadline - now <= self.seconds / 2):
                self.deadline = now + self.seconds

    def status(self):
        with self.lock:
            return {"mode": self.mode, "running": self.controller is not None, "relay_active": len(self.active),
                    "input_suspended": self.input_suspended,
                    "last_seq": self.seq, "sent_frames": self.sent_frames,
                    "last_event": self.last_event,
                    "remaining_seconds": max(0, round(self.deadline - self.clock(), 1)),
                    "expires_at": self.wall_offset + self.deadline,
                    "renew_on_activity": self.renew_on_activity,
                    "idle_timeout_seconds": self.seconds if self.renew_on_activity else None,
                    "ack": self.ack,
                    "ack_age_ms": None if self.ack_at is None else round((self.clock() - self.ack_at) * 1000),
                    "rejected_acks": self.rejected_acks,
                    "capabilities": {"motion": motion_capability()} if self.motion_enabled else {},
                    "motion": self.motion.status()}

    def receive_ack(self, data, source):
        with self.lock:
            try:
                if source[0] != "127.0.0.1" or len(data) > MAX_BODY:
                    raise ValueError()
                ack = json.loads(data)
                if not isinstance(ack, dict) or ack.get("type") != "touch_ack" or ack.get("received_via") != "WM_TOUCH":
                    raise ValueError()
                seq = ack.get("seq")
                if not integer(seq, 1, 0xffffffff) or seq not in self.history:
                    raise ValueError()
                reason = ack.get("reason", "frame")
                if reason not in ("frame", "timeout", "shutdown"):
                    raise ValueError()
                contacts = parse_contacts(ack.get("contacts"))
                active, maximum = ack.get("active_count"), ack.get("max_active")
                if not integer(active, 0, 10) or not integer(maximum, active, 10):
                    raise ValueError()
                selftest = ack.get("selftest", False)
                if type(selftest) is not bool:
                    raise ValueError()
                record = self.history[seq]
                actual = {(c["id"], c["phase"]) for c in contacts}
                recovered = False
                if reason == "frame":
                    expected = {(c["id"], c["phase"]) for c in record["contacts"]}
                    # The Windows adapter recovers a dropped DOWN as DOWN on MOVE,
                    # and duplicate DOWN as MOVE. Preserve the actual observed phase.
                    expected_by_id = dict(expected)
                    if ({ident for ident, _ in actual} != set(expected_by_id)
                            or any(phase != expected_by_id[ident] and {phase, expected_by_id[ident]} != {1, 2}
                                   for ident, phase in actual)
                            or active != len(record["after"])):
                        raise ValueError()
                    recovered = actual != expected
                elif active != 0 or actual != {(ident, 3) for ident in record["after"]}:
                    raise ValueError()
                if self.ack and seq < self.ack["seq"]:
                    return False
                self.ack = {"type": "touch_ack", "seq": seq, "contacts": contacts,
                            "active_count": active, "max_active": maximum,
                            "received_via": "WM_TOUCH", "reason": reason,
                            "selftest": selftest, "phase_recovered": recovered,
                            "adapter": str(ack.get("adapter", ""))[:80]}
                self.ack_at = self.clock()
                return True
            except (ValueError, TypeError, UnicodeError, Rejected):
                self.rejected_acks += 1
                return False


class RelayHTTP(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 16

    def __init__(self, address, relay, video=None, native_video=None):
        self.relay = relay
        self.video = video
        self.native_video = native_video
        self.slots = threading.BoundedSemaphore(16)
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TouchRelay"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(2)

    def log_message(self, *args):
        pass  # Never log URL/header contents, including credentials.

    def _send(self, status, data, content_type="application/json; charset=utf-8", *, keep_alive=False):
        if not isinstance(data, bytes):
            data = json.dumps(data, separators=(",", ":"), allow_nan=False).encode()
        # Opt in only after a successful authenticated POST consumed its body.
        # RFC 9112 section 9.3 requires complete request/response framing before
        # reuse; errors, GETs and the native stream still close after responding.
        connection_options = {option.strip().lower()
                              for value in self.headers.get_all("Connection", [])
                              for option in value.split(",")}
        self.close_connection = (not keep_alive or not 200 <= status < 300
                                 or self.close_connection
                                 or self.request_version != "HTTP/1.1"
                                 or "close" in connection_options)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; media-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _headers(self, api=False, post=False):
        hosts = self.headers.get_all("Host", [])
        local_ip, local_port = self.connection.getsockname()[:2]
        if len(hosts) != 1 or hosts[0] != f"{local_ip}:{local_port}":
            raise Rejected(403, "invalid_host")
        origins = self.headers.get_all("Origin", [])
        if (post and len(origins) != 1) or (origins and origins != [f"http://{hosts[0]}"]):
            raise Rejected(403, "invalid_origin")
        if api:
            tokens = self.headers.get_all("X-Session-Token", [])
            if len(tokens) != 1:
                raise Rejected(403, "invalid_token")
            self.server.relay.auth(tokens[0])

    def _body(self, limit=MAX_BODY):
        if self.headers.get_all("Transfer-Encoding"):
            raise Rejected(400, "transfer_encoding_rejected")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isdigit():
            raise Rejected(411, "length_required")
        if len(lengths[0]) > 5:
            raise Rejected(413, "body_too_large")
        length = int(lengths[0])
        if length > limit:
            raise Rejected(413, "body_too_large")
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            raise Rejected(415, "json_required")
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError()
            return json.loads(raw)
        except (ValueError, UnicodeError):
            raise Rejected(400, "invalid_json") from None

    def do_GET(self):
        try:
            self._headers(api=self.path in ("/status", "/video/status", "/native/status", "/native/stream"))
            if self.path in FILES:
                name, mime = FILES[self.path]
                self._send(200, (WEB / name).read_bytes(), mime)
            elif self.path == "/status":
                self._send(200, self._status())
            elif self.path == "/video/status":
                self._send(200, self._video_status())
            elif self.path == "/native/status":
                self._send(200, self._native_status())
            elif self.path == "/native/stream":
                self._native_stream()
            else:
                raise Rejected(404, "not_found")
        except Rejected as err:
            self._send(err.status, {"error": err.code})
        except (TimeoutError, ConnectionError, OSError):
            self.close_connection = True
        except Exception as err:
            if getattr(self, "_native_response_started", False):
                self.close_connection = True
            elif hasattr(err, "status") and hasattr(err, "code"):
                self._send(err.status, {"error": err.code})
            else:
                self._send(503, {"error": "native_service_failed"})

    def _native_status(self):
        native = getattr(self.server, "native_video", None)
        return native.status() if native else {"available": False}

    def _native_stream(self):
        native = getattr(self.server, "native_video", None)
        relay = self.server.relay
        controllers = self.headers.get_all("X-Controller-Id", [])
        leases = self.headers.get_all("X-Session-Lease", [])
        if len(controllers) != 1 or len(leases) != 1:
            raise Rejected(409, "session_not_owned")
        with relay.lock:
            relay._owned(controllers[0], leases[0])
            if not native:
                raise Rejected(409, "native_unavailable")
            peer = native.open(controller=controllers[0], lease=leases[0],
                               owner_generation=relay.owner_generation)
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            native.configure_socket(peer, self.connection)
            self._native_response_started = True
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            while not peer.stopped.is_set():
                record = peer.buffer.pop(timeout=.1)
                native.request_keyframe_if_needed(peer)
                if record is None:
                    continue
                native.write_record(peer, record, self.wfile)
            self.wfile.write(b"0\r\n\r\n")
        except (OSError, ValueError):
            self.close_connection = True
        finally:
            native.finish(peer)

    def _video_status(self):
        video = getattr(self.server, "video", None)
        return video.status() if video else {"available": False}

    def _status(self):
        return {**self.server.relay.status(), "video": self._video_status(),
                "native_video": self._native_status()}

    def do_POST(self):
        try:
            self._headers(api=True, post=True)
            if self.path not in ("/session", "/frame", "/reset", "/video/offer", "/video/stop"):
                raise Rejected(404, "not_found")
            body = self._body(MAX_SDP_BODY if self.path == "/video/offer" else MAX_BODY)
            controller = self.headers.get("X-Controller-Id", "")
            lease = self.headers.get("X-Session-Lease", "")
            relay = self.server.relay
            video = getattr(self.server, "video", None)
            if self.path == "/session":
                if body == {}:
                    result = relay.start(controller)
                elif isinstance(body, dict) and set(body) == {"resume"} and body["resume"] is True:
                    result = relay.resume(controller)
                elif isinstance(body, dict) and set(body) in ({"video_bitrate"}, {"video_codec"}, {"video_exposure_ev100"}):
                    if (len(self.headers.get_all("X-Controller-Id", [])) != 1
                            or len(self.headers.get_all("X-Session-Lease", [])) != 1):
                        raise Rejected(409, "session_not_owned")
                    with relay.lock:
                        relay._owned(controller, lease)
                        native = getattr(self.server, "native_video", None)
                        if not native:
                            raise Rejected(409, "native_unavailable")
                    if "video_codec" in body:
                        result = native.set_codec(controller, lease, body["video_codec"])
                    elif "video_exposure_ev100" in body:
                        result = native.set_exposure(controller, lease, body["video_exposure_ev100"])
                    else:
                        result = native.set_bitrate(controller, lease, body["video_bitrate"])
                else:
                    raise Rejected(400, "invalid_session")
            elif self.path == "/frame":
                result = relay.frame(controller, lease, body)
            elif self.path == "/reset":
                if not isinstance(body, dict) or set(body) != {"stop"} or type(body["stop"]) is not bool:
                    raise Rejected(400, "invalid_reset")
                with relay.lock:
                    result = relay.reset(controller, lease, stop=body["stop"],
                                         reason="stopped" if body["stop"] else "released")
                    if body["stop"]:
                        native = getattr(self.server, "native_video", None)
                        if native:
                            native.stop(controller=controller, lease=lease)
                if body["stop"] and video:
                    video.stop(controller=controller, lease=lease)
            else:
                with relay.lock:
                    relay._owned(controller, lease)
                if not video:
                    raise Rejected(409, "video_unavailable")
                if self.path == "/video/offer":
                    result = video.offer(body, controller=controller, lease=lease)
                else:
                    if body != {}:
                        raise Rejected(400, "invalid_video_stop")
                    video.stop(controller=controller, lease=lease)
                    result = self._video_status()
            if self.path in ("/session", "/frame", "/reset"):
                result["video"] = self._video_status()
                result["native_video"] = self._native_status()
            self._send(200, result, keep_alive=self.path in ("/session", "/frame", "/reset"))
        except Rejected as err:
            self._send(err.status, {"error": err.code})
        except (TimeoutError, ConnectionError):
            self.close_connection = True
        except Exception as err:
            # VideoService exposes typed HTTP errors; never send exception text,
            # capture paths or SDP/credentials to the page.
            if hasattr(err, "status") and hasattr(err, "code"):
                self._send(err.status, {"error": err.code})
            else:
                self._send(503, {"error": "video_service_failed"})


def write_session(path, value):
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(6)}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(value, file, indent=2)
            file.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


class SequenceReservation:
    """Reserve unused ranges before sending, so relay restarts cannot replay seq.

    The game remains running between phone sessions. Reserve-ahead also handles
    abnormal relay exit without requiring any change inside the live game.
    """
    def __init__(self, path, initial=0):
        self.path = path
        prior = 0
        if path.exists():
            saved = json.loads(path.read_text())
            prior = saved.get("reserved_through")
            if not integer(prior, 0, 0xfffffffe):
                raise ValueError("invalid saved sequence")
        self.initial = self.limit = max(prior, initial)

    def reserve(self, sequence):
        if sequence > self.limit:
            limit = min(0xfffffffe, sequence + 4095)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_session(self.path, {"reserved_through": limit})
            self.limit = limit


def parse_args(argv=None):
    """Validate startup options before opening sockets or constructing capture."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0", help="IPv4 listen address; default 0.0.0.0")
    parser.add_argument("--port", type=int, default=0, help="HTTP port; default temporary port")
    parser.add_argument("--seconds", type=float, default=600,
                        help="Finite lifetime / activity lease, 1–3600 seconds; default 600")
    parser.add_argument("--renew-on-activity", action="store_true",
                        help="Renew the finite lease on valid owner heartbeats; idle expiry remains bounded by --seconds")
    parser.add_argument("--mode", choices=("probe", "game"), default="probe", help="UI mode; default probe")
    parser.add_argument("--view-only", action="store_true",
                        help="Native window viewer. No touch datagrams; print the temporary LAN link locally.")
    parser.add_argument("--initial-seq", type=int, default=0, help="Minimum sequence for an already-running game")
    parser.add_argument("--video-window-id", type=int, help="Capture only this explicit Mac game window")
    parser.add_argument("--video-transport", choices=("native", "webrtc"), default="native")
    parser.add_argument("--client-rect", type=parse_client_rect, help="Static native client area: normalized x,y,width,height")
    parser.add_argument("--video-width", type=int, default=1280)
    parser.add_argument("--video-fps", type=int, choices=(30, 60), default=30)
    parser.add_argument("--video-bitrate", type=int, default=6_000_000, help="Native H264 target bits/s: 250000..160000000; default6000000, high-quality40000000")
    parser.add_argument("--native-send-buffer", choices=("64k", "system"), default="64k",
                        help="Native send buffer experiment: fixed64KiB baseline or untouched system default")
    parser.add_argument("--video-capture", type=Path, help="Capture executable override; defaults to build-native for native, build for WebRTC")
    args = parser.parse_args(argv)
    maximum_width = 3840 if args.video_transport == "native" else 1280
    if args.video_capture is None:
        build = "build-native" if args.video_transport == "native" else "build"
        args.video_capture = ROOT.parent / "video/capture" / build / "GameStreamCapture.app/Contents/MacOS/GameStreamCapture"
    try:
        address = ipaddress.IPv4Address(args.host)
        if args.view_only:
            networks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8")
            if not any(address in ipaddress.IPv4Network(net) for net in networks):
                parser.error("--view-only requires a specific local IPv4 address")
            if args.video_window_id is None or args.video_transport != "native":
                parser.error("--view-only requires --video-window-id and native transport")
            args.mode = "game"
            args.client_rect = (0, 0, 1, 1)
        if not 0 <= args.port <= 65535 or not math.isfinite(args.seconds) or not 1 <= args.seconds <= 3600:
            raise ValueError()
        if not integer(args.initial_seq, 0, 0xfffffffe):
            raise ValueError()
        if not 250_000 <= args.video_bitrate <= 160_000_000:
            raise ValueError()
        if args.video_transport != "native" and args.video_bitrate != 6_000_000:
            parser.error("--video-bitrate applies only to native transport")
        if args.video_transport != "native" and args.native_send_buffer != "64k":
            parser.error("--native-send-buffer applies only to native transport")
        if args.video_window_id is not None and (args.mode != "game" or not 1 <= args.video_window_id <= 0xffffffff or not 320 <= args.video_width <= maximum_width):
            raise ValueError()
    except ValueError:
        parser.error(f"需要 IPv4 地址、0–65535 端口、1–3600 秒时限；游戏窗口串流宽度须为 320–{maximum_width}")
    return args


def main():
    args = parse_args()
    udp = None if args.view_only else socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ack_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server = None
    video = None
    native_video = None
    stop = threading.Event()
    relay = None
    try:
        ack_socket.bind(ACK_BIND)
        ack_socket.settimeout(0.1)
        # ACK socket is the single-process lock before reserving sequence ranges.
        sequences = SequenceReservation(ROOT.parent / "runtime/phone-sequence.json", args.initial_seq)
        send_input = (lambda _: None) if udp is None else (lambda data: udp.sendto(data, TARGET))
        relay = Relay(secrets.token_urlsafe(24), send_input, args.seconds, mode=args.mode,
                      initial_seq=sequences.initial, reserve_sequence=sequences.reserve,
                      renew_on_activity=args.renew_on_activity,
                      motion_enabled=not args.view_only and os.environ.get("GS_DISABLE_MOTION") != "1")
        if args.video_window_id is not None:
            def owner_is_current(controller, lease):
                with relay.lock:
                    return (relay.controller == controller and relay.lease == lease and relay.clock() < relay.deadline)
            if args.video_transport == "native":
                sys.path.insert(0, str(ROOT.parent / "native-host"))
                from native_stream import NativeStreamService
                def owner_is_alive(controller, generation):
                    with relay.lock:
                        return (relay.controller == controller and relay.owner_generation is generation
                                and relay.clock() < relay.deadline)
                def release_owner(controller, generation):
                    with relay.lock:
                        if relay.controller == controller and relay.owner_generation is generation:
                            relay.reset(stop=True, reason="native_disconnected", internal=True)
                native_video = NativeStreamService(capture_command=[str(args.video_capture)],
                    window_id=args.video_window_id, width=args.video_width, fps=args.video_fps,
                    bitrate=args.video_bitrate, send_buffer_mode=args.native_send_buffer,
                    client_rect=args.client_rect, lock=relay.lock, owner_is_current=owner_is_current,
                    owner_is_alive=owner_is_alive, release_owner=release_owner)
                relay.media_owner_alive = native_video.has_active_owner
            else:
                sys.path.insert(0, str(ROOT.parent / "video"))
                from video_service import VideoService
                video = VideoService(capture_command=[str(args.video_capture)], window_id=args.video_window_id,
                                     width=args.video_width, fps=args.video_fps, owner_is_current=owner_is_current)
        server = RelayHTTP((args.host, args.port), relay, video, native_video)
        metadata = {"token": relay.token, "host": args.host,
                      "port": server.server_port, "pid": os.getpid(), "mode": args.mode,
                      "expires_at": relay.status()["expires_at"],
                      "renew_on_activity": args.renew_on_activity,
                      "idle_timeout_seconds": args.seconds if args.renew_on_activity else None}
        write_session(SESSION_FILE, metadata)
        policy = "activity lease; idle expiry within" if args.renew_on_activity else "expires in"
        print(f"Touch relay listening on port {server.server_port}; {policy} {args.seconds:g}s.", flush=True)
        print(f"Private session metadata: {SESSION_FILE}", flush=True)
        if args.view_only and sys.stdout.isatty():
            print("仅限本次连接，请勿分享或截图：", flush=True)
            print(f"http://{args.host}:{server.server_port}/#token={relay.token}", flush=True)

        def maintain():
            while not stop.is_set() and relay.clock() < relay.deadline:
                try:
                    relay.tick()
                    expires_at = relay.status()["expires_at"]
                    if expires_at != metadata["expires_at"]:
                        metadata["expires_at"] = expires_at
                        write_session(SESSION_FILE, metadata)
                    if native_video:
                        native_video.tick()
                    if video and not relay.status()["running"]:
                        video.stop()
                except Rejected:
                    pass
                except OSError:
                    # Never leave a live renewable listener with stale private
                    # expiry metadata if publishing the new lease fails.
                    stop.set()
                stop.wait(0.04)
            server.shutdown()

        def receive():
            while not stop.is_set():
                try:
                    data, source = ack_socket.recvfrom(MAX_BODY + 1)
                    relay.receive_ack(data, source)
                except socket.timeout:
                    pass
                except OSError:
                    return

        def halt(_sig, _frame):
            stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, halt)
        threading.Thread(target=maintain, daemon=True, name="relay-watchdog").start()
        threading.Thread(target=receive, daemon=True, name="windows-ack").start()
        server.serve_forever(poll_interval=0.05)
    except OSError as error:
        print(f"Relay could not start/run: {error}", flush=True)
        return 1
    finally:
        if relay and relay.sent_frames:
            try:
                relay.reset(stop=True, reason="server_shutdown", internal=True)
            except Rejected:
                pass
        stop.set()
        if native_video:
            native_video.close()
        if video:
            video.close()
        if server:
            server.server_close()
        ack_socket.close()
        if udp is not None:
            udp.close()
        # Remove only our own metadata, so an independently started process is safe.
        try:
            if json.loads(SESSION_FILE.read_text()).get("pid") == os.getpid():
                SESSION_FILE.unlink()
        except (OSError, ValueError):
            pass
    print("Session stopped.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
