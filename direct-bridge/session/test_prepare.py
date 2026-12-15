"""Offline safety checks: no Wine, GUI, server, capture, sockets or input."""
import contextlib
import copy
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch, Mock

import prepare


WINDOW = {"window_id": 77, "pid": 123, "application": "YuanShen.exe", "title": "原神",
          "on_screen": True, "frame_points": {"x": 50, "y": 40, "width": 900, "height": 500}}
ARGS = ["--window-id", "77", "--client-rect", "0,0.06,1,0.94"]


class PreparationTests(unittest.TestCase):
    def test_arm_capture_requires_same_pid_and_bridge(self):
        import sys
        with patch.object(sys, "path", [str(prepare.BRIDGE / "macos"), *sys.path]):
            from startup import arm_identity, engine
        windows = [dict(WINDOW, application="Menu Helper arm64")]
        with patch.object(engine, "user_processes", return_value=[]), \
                patch.object(arm_identity, "has_touch_bridge", return_value=True) as check:
            self.assertEqual(prepare.select_window(windows, 77, 123)["pid"], 123)
            for pid in (None, 124):
                with self.assertRaises(prepare.PreparationError):
                    prepare.select_window(windows, 77, pid)
            check.return_value = False
            with self.assertRaises(prepare.PreparationError):
                prepare.select_window(windows, 77, 123)

    def test_unique_exact_identity(self):
        unrelated = dict(WINDOW, application="Other.exe")
        result = prepare.select_window([unrelated, WINDOW], 77)
        self.assertEqual(result["window_id"], 77)

    def test_reject_missing_multiple_stale_offscreen(self):
        for windows, wanted in (([], 77), ([WINDOW, WINDOW], 77), ([WINDOW], 88),
                                ([dict(WINDOW, on_screen=False)], 77),
                                ([dict(WINDOW, title="其他窗口")], 77)):
            with self.subTest(windows=windows, wanted=wanted), self.assertRaises(prepare.PreparationError):
                prepare.select_window(windows, wanted)

    def test_invalid_geometry_rejected(self):
        for value in (float("nan"), float("inf"), 0, -4, "500"):
            window = copy.deepcopy(WINDOW)
            window["frame_points"]["height"] = value
            with self.subTest(value=value), self.assertRaises(prepare.PreparationError):
                prepare.select_window([window], 77)

    def test_invalid_crop_rejected(self):
        for value in ("0,0,0,1", "0,0,1,1.1", "0,nan,1,1", "0,0,1", "0,.1,1,1"):
            with self.subTest(value=value), self.assertRaises(Exception):
                prepare.client_rect(value)

    def test_loopback_defaults_and_bound_lifetime(self):
        args = prepare.parse_args(ARGS)
        self.assertEqual((args.host, args.seconds), ("127.0.0.1", 600))
        self.assertIn("--renew-on-activity", prepare.build_command(args))
        self.assertNotIn("--renew-on-activity", prepare.build_command(prepare.parse_args(ARGS + ["--fixed-lifetime"])))
        for seconds in ("0", "3601", "nan"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                prepare.parse_args(ARGS + ["--seconds", seconds])

    def test_bitrate_default_override_and_limits(self):
        self.assertEqual(prepare.parse_args(ARGS).video_bitrate, 6000000)
        for bitrate in (250000, 40000000, 80000000, 160000000):
            args = prepare.parse_args(ARGS + ["--video-bitrate", str(bitrate)])
            command = prepare.build_command(args)
            self.assertEqual(command[command.index("--video-bitrate") + 1], str(bitrate))
        for bitrate in (249999, 160000001):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                prepare.parse_args(ARGS + ["--video-bitrate", str(bitrate)])

    def test_capture_metrics_preserves_codec_settings_and_requires_wrapper(self):
        baseline = prepare.build_command(prepare.parse_args(ARGS))
        args = prepare.parse_args(ARGS + ["--capture-metrics"])
        with patch.object(prepare.os, "access", return_value=False), self.assertRaises(prepare.PreparationError):
            prepare.build_command(args)
        with patch.object(Path, "is_file", return_value=True), patch.object(prepare.os, "access", return_value=True):
            measured = prepare.build_command(args)
        differences = [(a, b) for a, b in zip(baseline, measured) if a != b]
        self.assertEqual(differences, [(str(prepare.CAPTURE), str(prepare.BRIDGE / "runtime/capture-with-metrics.command"))])

    def test_reject_wildcard_public_and_hostname(self):
        for host in ("0.0.0.0", "8.8.8.8", "localhost", "::1"):
            with self.subTest(host=host), self.assertRaises(Exception):
                prepare.local_ipv4(host)

    def test_offline_evidence_cannot_launch(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            prepare.parse_args(ARGS + ["--windows-json", "fixture.json"])

    def test_dry_run_reads_no_session_or_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / "windows.json"
            fixture.write_text(json.dumps([WINDOW]))
            output = io.StringIO()
            with patch.object(prepare.subprocess, "Popen", side_effect=AssertionError("spawn forbidden")), \
                    patch.object(prepare, "supervise", side_effect=AssertionError("server forbidden")), \
                    contextlib.redirect_stdout(output):
                self.assertEqual(prepare.main(ARGS + ["--dry-run", "--windows-json", str(fixture)]), 0)
            result = json.loads(output.getvalue())
            self.assertFalse(result["geometry_verified_by_launcher"])
            self.assertNotIn("token", output.getvalue())
            self.assertIn("--video-transport native", result["command"])
            self.assertIn("--host 127.0.0.1", result["command"])

    def test_dry_run_bad_identity_exits_before_launch(self):
        with patch.object(prepare, "read_windows", return_value=[]), \
                patch.object(prepare, "supervise", side_effect=AssertionError("server forbidden")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(prepare.main(ARGS + ["--dry-run"]), 1)

    def test_session_link_only_from_our_server(self):
        args = prepare.parse_args(ARGS)
        meta = {"pid": 4321, "host": args.host, "mode": "game", "port": 8000,
                "expires_at": 2000, "token": "a" * 32}
        with patch.object(prepare.time, "time", return_value=1000):
            self.assertIsNone(prepare.private_connection(meta, args, 4322))
            self.assertIsNone(prepare.private_connection(dict(meta, host="192.168.1.1"), args, 4321))
            self.assertIsNone(prepare.private_connection(dict(meta, expires_at=999), args, 4321))
            self.assertEqual(prepare.private_connection(meta, args, 4321)["pid"], 4321)

    def test_private_expiry_follows_owned_renewal_without_changing_credentials(self):
        args = prepare.parse_args(ARGS)
        with tempfile.TemporaryDirectory() as directory, patch.object(prepare.time, "time", return_value=1500), \
                patch.object(prepare, "SESSION", Path(directory) / "session.json"), \
                patch.object(prepare, "CONNECTION", Path(directory) / "connection.json"):
            meta = {"pid": 4321, "host": args.host, "mode": "game", "port": 8000,
                    "expires_at": 1600, "token": "a" * 32}
            current = prepare.private_connection(meta, args, 4321)
            prepare.write_connection(current)
            meta["expires_at"] = 2100
            prepare.SESSION.write_text(json.dumps(meta))
            updated = prepare.refresh_connection(args, 4321, current)
            self.assertEqual(updated["expires_at"], 2100)
            self.assertEqual(json.loads(prepare.CONNECTION.read_text()), updated)
            self.assertEqual(prepare.CONNECTION.stat().st_mode & 0o777, 0o600)
            meta["token"] = "b" * 32
            prepare.SESSION.write_text(json.dumps(meta))
            self.assertEqual(prepare.refresh_connection(args, 4321, updated), updated)

    def test_only_owned_group_terminated(self):
        process = Mock(pid=4321)
        with patch.object(prepare.os, "killpg", side_effect=[None, ProcessLookupError()]) as kill:
            prepare.stop_owned_group(process)
            self.assertEqual([call.args[0] for call in kill.call_args_list], [4321, 4321])
            process.wait.assert_called_once_with(timeout=5)

    def test_channels_follow_private_session_without_fixed_ttl_or_credentials(self):
        args = prepare.parse_args(ARGS)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(prepare, "CHANNEL_RUNTIME", Path(directory)), \
                patch.object(prepare.subprocess, "Popen") as spawn:
            channels = prepare.start_channels(args)
            self.assertEqual([name for name, _ in channels], ["nearby", "usb"])
            for call in spawn.call_args_list:
                command = call.args[0]
                self.assertIn("--session-file", command)
                self.assertNotIn("--seconds", command)
                self.assertTrue(call.kwargs["start_new_session"])
                self.assertNotIn("token", " ".join(command))
            usb_command = spawn.call_args_list[1].args[0]
            self.assertEqual(usb_command[1], str(prepare.BRIDGE / "transports/usb/coredevice/usb_standby.py"))
            self.assertNotIn("--follow-session", usb_command)
            self.assertNotIn("--seconds", usb_command)

    def test_unavailable_channel_does_not_block_other_route(self):
        args = prepare.parse_args(ARGS)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(prepare, "CHANNEL_RUNTIME", Path(directory)), \
                patch.object(prepare.subprocess, "Popen", side_effect=[FileNotFoundError(), Mock()]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual([name for name, _ in prepare.start_channels(args)], ["usb"])

    def test_lan_only_starts_no_helper(self):
        with patch.object(prepare.subprocess, "Popen", side_effect=AssertionError("spawn forbidden")):
            self.assertEqual(prepare.start_channels(prepare.parse_args(ARGS + ["--lan-only"])), [])

    def test_legacy_usb_reuse_flag_keeps_same_production_standby(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(prepare, "CHANNEL_RUNTIME", Path(directory)), \
                patch.object(prepare.subprocess, "Popen") as spawn:
            prepare.start_channels(prepare.parse_args(ARGS))
            baseline = [call.args[0] for call in spawn.call_args_list]
            spawn.reset_mock()
            prepare.start_channels(prepare.parse_args(ARGS + ["--usb-reuse-control"]))
            candidate = [call.args[0] for call in spawn.call_args_list]
            self.assertEqual(candidate[0], baseline[0])
            self.assertEqual(candidate[1], baseline[1])

    def test_stuck_owned_group_is_bounded(self):
        process = Mock(pid=4321)
        process.wait.side_effect = [subprocess.TimeoutExpired("server", 5), 0]
        with patch.object(prepare.os, "killpg", side_effect=[None, None, ProcessLookupError()]) as kill:
            prepare.stop_owned_group(process)
            self.assertEqual([call.args[0] for call in kill.call_args_list], [4321, 4321, 4321])
            self.assertEqual(process.wait.call_count, 2)


if __name__ == "__main__":
    unittest.main()
