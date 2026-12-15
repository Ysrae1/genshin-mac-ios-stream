"""Offline tests: no listener, UDP socket, GUI, or input injection is started."""
import io
from contextlib import redirect_stderr
import json
from email.message import Message
from pathlib import Path
import tempfile
import threading
import types
import unittest

import server


def contact(ident=1, phase=1, x=.25, y=.75):
    return dict(id=ident, phase=phase, x=x, y=y)


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.packets = []
        self.relay = server.Relay("correct-token", self.packets.append, 600, lambda: self.now)
        self.owner = "a" * 32
        self.lease = self.relay.start(self.owner)["lease"]

    def frame(self, contacts):
        return self.relay.frame(self.owner, self.lease, {"contacts": contacts})

    def ack(self, seq, contacts, active=1, maximum=2, **extra):
        ack = dict(type="touch_ack", seq=seq, contacts=contacts, active_count=active,
                   max_active=maximum, received_via="WM_TOUCH", selftest=False, **extra)
        return self.relay.receive_ack(json.dumps(ack).encode(), ("127.0.0.1", 55222))

    def test_tb01_two_contacts_and_lifetimes(self):
        self.frame([contact(1), contact(2, x=.8)])
        magic, seq, count = server.HEADER.unpack(self.packets[-1][:12])
        self.assertEqual((magic, seq, count), (b"TB01", 1, 2))
        self.assertEqual(len(self.packets[-1]), 12 + 2 * 16)
        self.frame([contact(1, 2), contact(2, 2)])
        self.frame([contact(1, 3), contact(2, 2)])
        self.frame([contact(2, 3)])
        self.assertEqual(self.relay.active, {})

    def test_single_controller_and_bad_token(self):
        with self.assertRaises(server.Rejected): self.relay.start("b" * 32)
        for token in ("bad", "☃", None):
            with self.assertRaises(server.Rejected): self.relay.auth(token)
        self.relay.auth("correct-token")

    def test_reject_nonfinite_out_of_range_and_duplicate(self):
        for contacts in ([contact(x=float("nan"))], [contact(y=float("inf"))],
                         [contact(x=10 ** 1000)], [contact(x=-.01)], [contact(), contact()]):
            with self.assertRaises(server.Rejected): self.frame(contacts)
        self.assertEqual(self.packets, [])

    def test_reject_capacity_and_bad_lifecycle_atomically(self):
        with self.assertRaises(server.Rejected): self.frame([contact(i) for i in range(1, 12)])
        with self.assertRaises(server.Rejected): self.frame([contact(1, 2)])
        self.frame([contact()])
        with self.assertRaises(server.Rejected): self.frame([contact()])
        self.assertEqual(len(self.packets), 1)

    def test_watchdog_releases_and_revokes_lease(self):
        self.frame([contact()])
        self.now += .81
        self.relay.tick()
        self.assertEqual(server.HEADER.unpack(self.packets[-1]), (b"TB01", 2, 0))
        self.assertIsNone(self.relay.controller)
        with self.assertRaises(server.Rejected): self.frame([contact()])

    def test_heartbeat_preserves_touch_then_empty_releases(self):
        self.frame([contact()])
        for _ in range(8):
            self.now += .18
            self.frame([contact(phase=2)])
            self.relay.tick()
        self.assertEqual(len(self.relay.active), 1)
        self.frame([])
        self.assertFalse(self.relay.active)

    def test_reset_rotates_lease_and_blocks_late_down(self):
        self.frame([contact()])
        result = self.relay.reset(self.owner, self.lease)
        with self.assertRaises(server.Rejected): self.frame([contact(2)])
        self.lease = result["lease"]
        self.frame([contact(2)])

    def test_real_ack_requires_known_sequence_and_actual_phases(self):
        self.frame([contact()])
        self.assertFalse(self.ack(99, [contact()]))
        self.assertFalse(self.ack(1, [contact(2)]))
        self.assertTrue(self.ack(1, [contact()]))
        self.assertFalse(self.relay.ack["selftest"])
        self.assertEqual(self.relay.ack["received_via"], "WM_TOUCH")

    def test_recovery_phase_is_preserved_and_marked(self):
        self.frame([contact()])
        self.frame([contact(phase=2)])
        self.assertTrue(self.ack(2, [contact()]))
        self.assertTrue(self.relay.ack["phase_recovered"])
        self.assertEqual(self.relay.ack["contacts"][0]["phase"], 1)

    def test_timeout_and_shutdown_ack_require_release(self):
        self.frame([contact()])
        for reason in ("timeout", "shutdown"):
            self.assertFalse(self.ack(1, [contact()], reason=reason))
            self.assertTrue(self.ack(1, [contact(phase=3)], active=0, reason=reason))

    def test_simulated_ack_remains_explicit(self):
        self.frame([contact()])
        ack = dict(type="touch_ack", seq=1, contacts=[contact()], active_count=1,
                   max_active=1, received_via="WM_TOUCH", selftest=True)
        self.assertTrue(self.relay.receive_ack(json.dumps(ack).encode(), ("127.0.0.1", 55222)))
        self.assertTrue(self.relay.status()["ack"]["selftest"])

    def test_expiration(self):
        self.now += 601
        with self.assertRaises(server.Rejected) as raised: self.relay.auth("correct-token")
        self.assertEqual(raised.exception.status, 410)

    def test_active_lease_crosses_ten_minutes_and_one_hour(self):
        relay = server.Relay("token", lambda _: None, 600, lambda: self.now,
                             renew_on_activity=True, wall_clock=lambda: 1000)
        lease = relay.start(self.owner)["lease"]
        for _ in range(8000):
            self.now += .5
            relay.auth("token")
            relay.frame(self.owner, lease, {"contacts": []})
            relay.tick()
        self.assertGreater(self.now, 3600)
        self.assertGreater(relay.deadline, self.now)
        self.assertLessEqual(relay.deadline, self.now + 600)
        self.assertEqual(relay.status()["expires_at"], relay.deadline + 990)
        self.assertTrue(relay.status()["renew_on_activity"])

    def test_renewable_disconnect_releases_at_800ms_and_expires_bounded(self):
        relay = server.Relay("token", self.packets.append, 600, lambda: self.now,
                             renew_on_activity=True)
        lease = relay.start(self.owner)["lease"]
        self.now += 300
        relay.frame(self.owner, lease, {"contacts": [contact()]})
        relay.tick()
        renewed = relay.deadline
        self.assertEqual(renewed, self.now + 600)
        self.now += .81
        relay.tick()
        self.assertFalse(relay.active)
        self.assertIsNone(relay.controller)
        self.assertEqual(server.HEADER.unpack(self.packets[-1])[2], 0)
        self.assertEqual(relay.deadline, renewed)
        self.now = renewed
        relay.tick()
        with self.assertRaises(server.Rejected) as raised:
            relay.auth("token")
        self.assertEqual(raised.exception.status, 410)

    def test_polling_start_and_invalid_lease_do_not_renew(self):
        relay = server.Relay("token", lambda _: None, 600, lambda: self.now, renew_on_activity=True)
        original = relay.deadline
        self.now += 301
        relay.start(self.owner)
        relay.auth("token")
        relay.status()
        with self.assertRaises(server.Rejected):
            relay.frame(self.owner, "wrong", {"contacts": []})
        relay.tick()
        self.assertEqual(relay.deadline, original)
        self.now = original + 1
        relay.tick()
        self.assertEqual(relay.deadline, original)

    def test_modes_are_reported_without_automatic_input(self):
        self.assertEqual(self.relay.status()["mode"], "probe")
        packets = []
        relay = server.Relay("mode-test-token", packets.append, 60, mode="game")
        self.assertEqual(relay.status()["mode"], "game")
        self.assertFalse(relay.status()["running"])
        self.assertEqual(relay.start("b" * 32)["mode"], "game")
        self.assertEqual(packets, [])
        with self.assertRaises(ValueError):
            server.Relay("mode-test-token", packets.append, 60, mode="invalid")

    def test_sequence_reservation_survives_restart_and_crash(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sequence.json"
            first = server.SequenceReservation(path, initial=100000)
            relay = server.Relay("token", self.packets.append, 60,
                                 initial_seq=first.initial, reserve_sequence=first.reserve)
            lease = relay.start(self.owner)["lease"]
            relay.frame(self.owner, lease, {"contacts": [contact()]})
            sent = server.HEADER.unpack(self.packets[-1][:12])[1]
            self.assertEqual(sent, 100001)
            second = server.SequenceReservation(path)
            self.assertGreater(second.initial, sent)
            self.assertLess(second.initial - sent, 2 ** 31)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_failed_sequence_reservation_sends_nothing(self):
        def fail(_):
            raise OSError("disk full")
        relay = server.Relay("token", self.packets.append, 60, reserve_sequence=fail)
        lease = relay.start(self.owner)["lease"]
        with self.assertRaises(OSError): relay.frame(self.owner, lease, {"contacts": [contact()]})
        self.assertEqual(self.packets, [])


class HTTPBoundaryTests(unittest.TestCase):
    def handler(self, host="127.0.0.1:55555", origin="http://127.0.0.1:55555", token="test-token"):
        handler = object.__new__(server.Handler)
        handler.headers = Message()
        handler.headers["Host"] = host
        handler.headers["Origin"] = origin
        handler.headers["X-Session-Token"] = token
        handler.connection = types.SimpleNamespace(getsockname=lambda: ("127.0.0.1", 55555))
        handler.server = types.SimpleNamespace(relay=server.Relay("test-token", lambda _: None, 60))
        return handler

    def test_host_origin_and_token_boundaries(self):
        self.handler()._headers(api=True, post=True)
        for handler in (self.handler(host="evil.test:55555"), self.handler(origin="http://evil.test"), self.handler(token="bad")):
            with self.assertRaises(server.Rejected): handler._headers(api=True, post=True)

    def test_post_requires_origin(self):
        handler = self.handler()
        del handler.headers["Origin"]
        with self.assertRaises(server.Rejected): handler._headers(api=True, post=True)

    def test_body_limits_and_json(self):
        handler = self.handler()
        handler.headers["Content-Type"] = "application/json"
        handler.headers["Content-Length"] = "2"
        handler.rfile = io.BytesIO(b"{}")
        self.assertEqual(handler._body(), {})
        handler.headers.replace_header("Content-Length", "9" * 5000)
        with self.assertRaises(server.Rejected): handler._body()

    def test_native_and_webrtc_startup_select_compatible_helpers_and_widths(self):
        common = ["--mode", "game", "--video-window-id", "10618"]
        native = server.parse_args(common + ["--video-width", "2622", "--video-fps", "60"])
        self.assertEqual(native.video_transport, "native")
        self.assertIn("build-native", native.video_capture.parts)
        self.assertEqual(native.video_width, 2622)
        legacy = server.parse_args(common + ["--video-transport", "webrtc"])
        self.assertIn("build", legacy.video_capture.parts)
        override = server.parse_args(common + ["--video-capture", "/explicit/capture"])
        self.assertEqual(override.video_capture, Path("/explicit/capture"))
        with redirect_stderr(io.StringIO()):
            for options in (["--video-width", "3841"],
                            ["--video-transport", "webrtc", "--video-width", "2622"]):
                with self.assertRaises(SystemExit): server.parse_args(common + options)

    def test_native_bitrate_cli_preserves_default_and_allows_quality_profile(self):
        self.assertEqual(server.parse_args([]).video_bitrate, 6_000_000)
        self.assertEqual(server.parse_args(["--video-bitrate", "40000000"]).video_bitrate, 40_000_000)
        self.assertEqual(server.parse_args(["--video-bitrate", "80000000"]).video_bitrate, 80_000_000)
        self.assertEqual(server.parse_args(["--video-bitrate", "160000000"]).video_bitrate, 160_000_000)
        with redirect_stderr(io.StringIO()):
            for options in (["--video-bitrate", "249999"], ["--video-bitrate", "160000001"],
                            ["--video-transport", "webrtc", "--video-bitrate", "40000000"]):
                with self.assertRaises(SystemExit): server.parse_args(options)

    def test_native_send_buffer_is_explicit_single_variable(self):
        self.assertEqual(server.parse_args([]).native_send_buffer, "64k")
        self.assertEqual(server.parse_args(["--native-send-buffer", "system"]).native_send_buffer, "system")
        with redirect_stderr(io.StringIO()):
            for options in (["--native-send-buffer", "huge"],
                            ["--video-transport", "webrtc", "--native-send-buffer", "system"]):
                with self.assertRaises(SystemExit): server.parse_args(options)

    def test_client_rect_cli_validation(self):
        self.assertEqual(server.parse_client_rect("0,0.06,1,0.94"), (0, .06, 1, .94))
        for value in ("0,0,1", "0,0,2,1", "0,nan,1,1", "0,0,0,1", "0,0.1,1,0.9000000005", "oops"):
            with self.assertRaises(server.argparse.ArgumentTypeError): server.parse_client_rect(value)

    def test_metadata_mode_0600(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            server.write_session(path, {"token": "fake-test-token"})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_native_get_allows_no_origin_but_requires_current_owner_and_token(self):
        handler = self.handler()
        del handler.headers["Origin"]
        handler.path = "/native/stream"
        owner = "d" * 32
        lease = handler.server.relay.start(owner)["lease"]
        handler.headers["X-Controller-Id"] = owner
        handler.headers["X-Session-Lease"] = "wrong"
        calls, replies = [], []
        def fake_open(**kwargs):
            calls.append(kwargs)
            raise server.Rejected(503, "offline_capture_not_started")
        handler.server.native_video = types.SimpleNamespace(open=fake_open)
        handler._send = lambda status, body: replies.append((status, body))
        handler.do_GET()
        self.assertEqual(replies[-1], (409, {"error": "session_not_owned"}))
        self.assertEqual(calls, [])
        handler.headers.replace_header("X-Session-Lease", lease)
        handler.headers.replace_header("X-Session-Token", "wrong")
        handler.do_GET()
        self.assertEqual(replies[-1][0], 403)
        self.assertEqual(calls, [])
        handler.headers.replace_header("X-Session-Token", "test-token")
        handler.do_GET()
        self.assertEqual(replies[-1][0], 503)
        self.assertEqual(calls[0]["lease"], lease)
        self.assertIs(calls[0]["owner_generation"], handler.server.relay.owner_generation)
        handler.headers["X-Controller-Id"] = owner
        handler.do_GET()
        self.assertEqual(replies[-1][0], 409)
        self.assertEqual(len(calls), 1)

    def test_native_stream_chunking_and_cleanup_without_socket(self):
        handler = self.handler()
        handler.path = "/native/stream"
        owner = "d" * 32
        lease = handler.server.relay.start(owner)["lease"]
        handler.headers["X-Controller-Id"] = owner
        handler.headers["X-Session-Lease"] = lease
        handler.connection.setsockopt = lambda *args: None
        handler.wfile = io.BytesIO()
        handler.send_response = lambda code: self.assertEqual(code, 200)
        headers = {}
        handler.send_header = lambda key, value: headers.update({key: value})
        handler.end_headers = lambda: None
        peer = types.SimpleNamespace(stopped=threading.Event(),
            buffer=types.SimpleNamespace(pop=lambda timeout: types.SimpleNamespace(wire=lambda: b"GSV1-packet")))
        ended, observed = [], []
        def write_record(current, record, writer):
            self.assertIs(current, peer)
            wire = record.wire()
            writer.write(f"{len(wire):x}\r\n".encode() + wire + b"\r\n")
            peer.stopped.set()
        handler.server.native_video = types.SimpleNamespace(
            open=lambda **kwargs: peer, request_keyframe_if_needed=lambda _: None,
            configure_socket=lambda current, connection: observed.append((current, connection)),
            write_record=write_record, finish=lambda value: ended.append(value))
        handler.do_GET()
        self.assertEqual(headers["Transfer-Encoding"], "chunked")
        self.assertEqual(headers["Connection"], "close")
        self.assertTrue(handler.close_connection)
        self.assertEqual(handler.wfile.getvalue(), b"b\r\nGSV1-packet\r\n0\r\n\r\n")
        self.assertEqual(ended, [peer])
        self.assertEqual(observed, [(peer, handler.connection)])
        self.assertEqual(handler.server.relay.sent_frames, 0)

    def test_codec_requires_single_owner_lease_and_exclusive_body(self):
        handler = self.handler()
        handler.path = "/session"
        relay = handler.server.relay
        owner = "c" * 32
        lease = relay.start(owner)["lease"]
        calls, replies = [], []
        def change(*args):
            calls.append(args)
            return {"codec": args[2]}
        handler.server.native_video = types.SimpleNamespace(
            set_codec=change, status=lambda: {"codec": "hevc", "codec_options": ["h264", "hevc"]})
        handler._body = lambda limit: {"video_codec": "hevc"}
        handler._send = lambda status, reply, **kwargs: replies.append((status, reply))
        handler.headers["X-Controller-Id"] = owner
        handler.headers["X-Session-Lease"] = "old"
        handler.do_POST()
        self.assertEqual(replies[-1][0], 409)
        handler.headers["X-Session-Lease"] = lease
        handler.do_POST()
        self.assertEqual(replies[-1][0], 409)
        del handler.headers["X-Session-Lease"]
        handler.headers["X-Session-Lease"] = lease
        self.assertFalse(calls)
        handler.do_POST()
        self.assertEqual(replies[-1][0], 200)
        self.assertEqual(replies[-1][1]["native_video"]["codec"], "hevc")
        handler._body = lambda limit: {"video_codec": "hevc", "video_bitrate": 40000000}
        handler.do_POST()
        self.assertEqual(replies[-1][0], 400)
        self.assertEqual(calls, [(owner, lease, "hevc")])
        self.assertEqual(relay.lease, lease)
        self.assertEqual(relay.sent_frames, 0)

    def test_hdr_is_explicit_and_preserves_lease_and_rate(self):
        handler = self.handler()
        handler.path = "/session"
        relay = handler.server.relay
        owner = "c" * 32
        lease = relay.start(owner)["lease"]
        calls, replies = [], []
        status = {"codec": "h264", "codec_options": ["h264", "hevc", "hevc_hdr"],
                  "bitrate": 80000000}
        def change(controller, current, requested):
            calls.append((controller, current, requested))
            status["codec"] = requested
            return {"codec": requested}
        handler.server.native_video = types.SimpleNamespace(set_codec=change, status=status.copy)
        handler._body = lambda limit: {"video_codec": "hevc_hdr"}
        handler._send = lambda code, reply, **kwargs: replies.append((code, reply))
        handler.headers["X-Controller-Id"] = owner
        handler.headers["X-Session-Lease"] = lease
        handler.do_POST()
        self.assertEqual(calls, [(owner, lease, "hevc_hdr")])
        self.assertEqual(replies[-1][0], 200)
        self.assertEqual(replies[-1][1]["codec"], "hevc_hdr")
        self.assertEqual(replies[-1][1]["native_video"], status)
        self.assertEqual(relay.lease, lease)
        self.assertEqual(relay.sent_frames, 0)

    def test_exposure_uses_one_current_lease_and_one_control(self):
        handler = self.handler()
        handler.path = "/session"
        relay = handler.server.relay
        owner = "c" * 32
        lease = relay.start(owner)["lease"]
        calls, replies = [], []
        status = {"codec": "hevc_hdr", "exposure_ev100": 0}
        def change(controller, current, value):
            calls.append((controller, current, value))
            status["exposure_ev100"] = value
            return {"exposure_ev100": value}
        handler.server.native_video = types.SimpleNamespace(set_exposure=change, status=status.copy)
        handler._body = lambda limit: {"video_exposure_ev100": -133}
        handler._send = lambda code, reply, **kwargs: replies.append((code, reply))
        handler.headers["X-Controller-Id"] = owner
        handler.headers["X-Session-Lease"] = "expired"
        handler.do_POST()
        self.assertEqual(replies[-1][0], 409)
        handler.headers.replace_header("X-Session-Lease", lease)
        handler.do_POST()
        self.assertEqual(replies[-1][0], 200)
        self.assertEqual(replies[-1][1]["exposure_ev100"], -133)
        self.assertEqual(replies[-1][1]["native_video"], status)
        handler._body = lambda limit: {"video_exposure_ev100": 0, "video_codec": "hevc"}
        handler.do_POST()
        self.assertEqual(replies[-1][0], 400)
        self.assertEqual(calls, [(owner, lease, -133)])
        self.assertEqual(relay.lease, lease)
        self.assertEqual(relay.sent_frames, 0)

    def test_bitrate_does_not_claim_or_replace_a_session(self):
        handler = self.handler()
        handler.path = "/session"
        relay = handler.server.relay
        owner = "c" * 32
        lease = relay.start(owner)["lease"]
        calls, replies = [], []
        def change(*args):
            calls.append(args)
            return {"bitrate": args[2]}
        handler.server.native_video = types.SimpleNamespace(
            set_bitrate=change, status=lambda: {"bitrate": 40000000})
        handler._body = lambda limit: {"video_bitrate": 40000000}
        handler._send = lambda status, reply, **kwargs: replies.append((status, reply))
        handler.headers["X-Controller-Id"] = owner
        handler.headers["X-Session-Lease"] = "old"
        handler.do_POST()
        self.assertEqual(replies[-1][0], 409)
        self.assertEqual(calls, [])
        handler.headers.replace_header("X-Session-Lease", lease)
        handler.do_POST()
        self.assertEqual(calls, [(owner, lease, 40000000)])
        self.assertEqual(replies[-1][0], 200)
        self.assertEqual(replies[-1][1]["native_video"]["bitrate"], 40000000)
        self.assertEqual(relay.lease, lease)
        self.assertEqual(relay.sent_frames, 0)

    def test_reset_false_rotates_lease_but_only_stop_ends_native_stream(self):
        handler = self.handler()
        handler.path = "/reset"
        owner = "d" * 32
        relay = handler.server.relay
        lease = relay.start(owner)["lease"]
        generation = relay.owner_generation
        handler.headers["X-Controller-Id"] = owner
        handler.headers["X-Session-Lease"] = lease
        stopped = []
        handler.server.native_video = types.SimpleNamespace(
            stop=lambda **kwargs: stopped.append(kwargs), status=lambda: {"available": True})
        handler._send = lambda *args, **kwargs: None
        handler._body = lambda limit: {"stop": False}
        handler.do_POST()
        self.assertIs(relay.owner_generation, generation)
        self.assertNotEqual(relay.lease, lease)
        self.assertEqual(stopped, [])
        handler.headers.replace_header("X-Session-Lease", relay.lease)
        handler._body = lambda limit: {"stop": True}
        handler.do_POST()
        self.assertEqual(len(stopped), 1)
        self.assertIsNone(relay.owner_generation)
        self.assertIsNone(relay.controller)

    def test_video_offer_is_owner_bound_and_separate_from_touch(self):
        handler = self.handler()
        relay = handler.server.relay
        owner = "c" * 32
        lease = relay.start(owner)["lease"]
        calls = []
        handler.server.video = types.SimpleNamespace(
            offer=lambda body, **kw: calls.append((body, kw)) or {"type": "answer", "sdp": "answer"},
            status=lambda: {"available": True})
        handler.path = "/video/offer"
        handler.headers["X-Controller-Id"] = owner
        handler.headers["X-Session-Lease"] = "wrong"
        handler._body = lambda limit: {"type": "offer", "sdp": "sdp"}
        replies = []
        handler._send = lambda status, body, **kwargs: replies.append((status, body))
        handler.do_POST()
        self.assertEqual(replies[-1][0], 409)
        self.assertEqual(calls, [])
        handler.headers.replace_header("X-Session-Lease", lease)
        handler.do_POST()
        self.assertEqual(replies[-1][0], 200)
        self.assertEqual(calls[0][1], {"controller": owner, "lease": lease})
        self.assertEqual(relay.sent_frames, 0)


if __name__ == "__main__":
    unittest.main()
