"""Pure fixtures for later low-load checking. No network or game calls."""
import unittest
import tempfile
from unittest.mock import patch
from pathlib import Path
from session_gate import (StopGate, active_identity, verify_local_listener, bounded_status, ArmFile,
                          ServerSessionIdentity, StreamContinuity, installation_confirmed)
from run_when_foreground import is_fresh_foreground, installed_line, require_expected_capture, waiting_identity


class GateTests(unittest.TestCase):
    def test_waiting_allows_capture_rebuild_but_never_another_window(self):
        status = self.status()
        original, _ = active_identity(status)
        self.assertEqual(waiting_identity(status, None, 456, True), original)
        status["running"] = False
        self.assertIsNone(waiting_identity(status, None, 456, True))
        with self.assertRaises(StopGate):
            waiting_identity(status, None, 456, False)
        status["running"] = True
        status["native_video"]["capture_pid"] = 999
        self.assertEqual(waiting_identity(status, None, 456, True)[0], 999)
        with self.assertRaisesRegex(StopGate, "expected_capture_changed"):
            waiting_identity(status, original, 456, True)
        status["running"] = False
        with self.assertRaisesRegex(StopGate, "game_window_changed"):
            waiting_identity(status, None, 457, True)

    def test_media_reconnect_preserves_initial_wire_capture(self):
        original, frames = active_identity(self.status())
        continuity = StreamContinuity(original, frames)
        inactive = self.status()
        inactive["running"] = False
        inactive["native_video"].update(active=False, state="ready", capture_pid=None, frames_sent=0)
        self.assertEqual(continuity.observe(inactive)["event"], "RECONNECT_WAIT")
        self.assertIsNone(continuity.observe(inactive))
        rebuilt = self.status()
        rebuilt["native_video"]["capture_pid"] = 999
        rebuilt["native_video"]["metrics"]["av_path_started_uptime_s"] = 7.0
        event = continuity.observe(rebuilt)
        self.assertEqual(event["event"], "CAPTURE_REBUILT")
        self.assertFalse(event["same_capture"])
        self.assertEqual(continuity.initial, original)
        self.assertEqual(continuity.observed, (999, 456, 7000))

    def test_reconnect_cannot_change_game_window(self):
        original, frames = active_identity(self.status())
        continuity = StreamContinuity(original, frames)
        changed = self.status()
        changed["running"] = False
        changed["native_video"]["window_id"] = 457
        with self.assertRaisesRegex(StopGate, "game_window_changed"):
            continuity.observe(changed)

    @patch("session_gate.os.kill")
    @patch("session_gate.read_private_session")
    def test_server_session_change_or_exit_revokes(self, read, kill):
        record = {"pid": 123, "host": "127.0.0.1", "port": 1234, "token": "fixture"}
        read.return_value = record
        proof = ServerSessionIdentity(Path("/fixture"), ("127.0.0.1", 1234, "fixture"))
        for key, value in (("pid", 124), ("token", "changed"), ("port", 1235)):
            read.return_value = {**record, key: value}
            with self.assertRaisesRegex(StopGate, "server_session_changed"):
                proof.check()
        read.return_value = record
        kill.side_effect = ProcessLookupError()
        with self.assertRaisesRegex(StopGate, "server_process_gone"):
            proof.check()

    @patch("session_gate.read_private_session")
    def test_reconnect_permission_requires_actual_install_confirmation(self, read):
        nonce = "1" * 32
        self.assertFalse(installation_confirmed(None, nonce, 236))
        read.side_effect = FileNotFoundError()
        self.assertFalse(installation_confirmed(Path("/fixture"), nonce, 236))
        read.side_effect = None
        read.return_value = {"nonce": nonce, "windows_pid": 236, "installed": True}
        self.assertTrue(installation_confirmed(Path("/fixture"), nonce, 236))
        with self.assertRaisesRegex(StopGate, "confirmation_mismatch"):
            installation_confirmed(Path("/fixture"), "2" * 32, 236)

    def test_expected_capture_guard_before_gate_start(self):
        identity = (123, 456, 5000)
        require_expected_capture(identity, None)
        require_expected_capture(identity, [123, 456, 5000])
        for changed in ([124, 456, 5000], [123, 457, 5000], [123, 456, 5001]):
            with self.assertRaisesRegex(StopGate, "expected_capture_changed"):
                require_expected_capture(identity, changed)

    def test_wire_nonce_capture_binding_and_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixture-lease"
            arm = ArmFile(path)
            arm.acquire()
            arm.publish("1" * 32, 236, (123, 456, 5000), 1800)
            self.assertEqual(path.read_text(), "TBFF3 " + "1" * 32 + " 236 123 456 5000 1800\n")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            arm.close()
            self.assertFalse(path.exists())
            self.assertFalse(arm.lock_path.exists())

    def test_capture_generation_is_part_of_session_identity(self):
        first = active_identity(self.status())[0]
        changed = self.status()
        changed["native_video"]["metrics"]["av_path_started_uptime_s"] = 6.0
        self.assertNotEqual(first, active_identity(changed)[0])
        del changed["native_video"]["metrics"]
        with self.assertRaisesRegex(StopGate, "generation_missing"):
            active_identity(changed)

    @patch("session_gate.time.time", return_value=1000)
    @patch("session_gate.time.monotonic")
    @patch("session_gate.fetch_status")
    def test_retry_only_inside_unchanged_previous_lease(self, fetch, clock, _wall):
        tick = [1.0]
        clock.side_effect = lambda: tick[0]
        def request(_host, _port, _token, remaining):
            if fetch.call_count == 1:
                tick[0] = 1.08
                raise StopGate("status_timeout")
            self.assertAlmostEqual(remaining, .02)
            tick[0] = 1.09
            return self.status()
        fetch.side_effect = request
        status, _wall_ms, started = bounded_status("fixture", 1, "private", 20, 1.1)
        self.assertEqual(status, self.status())
        self.assertEqual(fetch.call_count, 2)
        self.assertAlmostEqual(started, 1.08)

    @patch("session_gate.time.time", return_value=1000)
    @patch("session_gate.time.monotonic", return_value=1)
    @patch("session_gate.fetch_status")
    def test_no_first_publish_retry_and_no_other_error_retry(self, fetch, _clock, _wall):
        for previous, error in [(None, "status_timeout"), (1.2, "status_http_error"),
                                (1.2, "status_invalid_framing")]:
            fetch.reset_mock()
            fetch.side_effect = StopGate(error)
            with self.assertRaisesRegex(StopGate, error):
                bounded_status("fixture", 1, "private", 20, previous)
            self.assertEqual(fetch.call_count, 1)

    @patch("session_gate.time.time", return_value=1000)
    @patch("session_gate.time.monotonic", return_value=1)
    @patch("session_gate.fetch_status", side_effect=StopGate("status_timeout"))
    def test_at_most_one_retry(self, fetch, _clock, _wall):
        with self.assertRaisesRegex(StopGate, "status_timeout"):
            bounded_status("fixture", 1, "private", 20, 1.2)
        self.assertEqual(fetch.call_count, 2)

    @patch("session_gate.time.time", return_value=1000)
    @patch("session_gate.time.monotonic")
    @patch("session_gate.fetch_status")
    def test_late_success_cannot_renew_expired_lease(self, fetch, clock, _wall):
        clock.side_effect = [1, 1.2]
        fetch.return_value = self.status()
        with self.assertRaisesRegex(StopGate, "previous_lease_expired"):
            bounded_status("fixture", 1, "private", 20, 1.2)
        self.assertEqual(fetch.call_count, 1)

    def test_foreground_must_be_fresh_owned_and_installed_pid_exact(self):
        sample = {"utc": "1970-01-01T00:16:40.000Z", "target_pid": 236,
                  "target_foreground": True, "target_gui_valid": True,
                  "target_owner_mismatch": False}
        self.assertTrue(is_fresh_foreground(sample, 10, 236, 1000.1, 10.1))
        self.assertFalse(is_fresh_foreground(sample, 10, 236, 1001, 10.1))
        self.assertFalse(is_fresh_foreground(sample, 10, 236, 1000.1, 10.4))
        self.assertFalse(is_fresh_foreground(sample, 10, 237, 1000.1, 10.1))
        sample["target_foreground"] = False
        self.assertFalse(is_fresh_foreground(sample, 10, 236, 1000.1, 10.1))
        self.assertTrue(installed_line("TB_GAME tick=1 pid=236 tid=240 FOCUS_FILTER_INSTALLED type=83", 236))
        self.assertFalse(installed_line("TB_GAME tick=1 pid=1236 tid=240 FOCUS_FILTER_INSTALLED type=83", 236))

    def status(self):
        return {"running": True, "input_suspended": False,
                "native_video": {"active": True, "state": "streaming", "capture_pid": 123,
                                 "window_id": 456, "frames_sent": 1, "metrics": {"av_path_started_uptime_s": 5.0}}}

    def test_current_stream(self):
        self.assertEqual(active_identity(self.status()), ((123, 456, 5000), 1))

    def test_inactive_or_suspended(self):
        for field, value in [("running", False), ("running", 1), ("input_suspended", True)]:
            status = self.status()
            status[field] = value
            with self.assertRaises(StopGate):
                active_identity(status)

    def test_no_historical_ready_claim(self):
        for field, value in [("active", False), ("state", "ready"), ("capture_pid", None),
                             ("frames_sent", 0), ("window_id", -1)]:
            status = self.status()
            status["native_video"][field] = value
            with self.assertRaises(StopGate):
                active_identity(status)

    def listener_outputs(self, uid=501, endpoint="10.1.2.3:60506", script="/fixture project/phone/server.py"):
        args = f"/opt/bin/python3.14 -u {script} --port 60506"
        return [f"{uid} /opt/bin/python3.14", args,
                f"p123\nu{uid}\nf12\nn{endpoint}\n", args]

    @patch("session_gate.os.getuid", return_value=501)
    @patch("session_gate.subprocess.check_output")
    def test_exact_same_user_local_listener(self, output, _uid):
        output.side_effect = self.listener_outputs()
        verify_local_listener("10.1.2.3", 60506, 123, Path("/fixture project/phone/server.py"))
        self.assertEqual(output.call_count, 4)

    @patch("session_gate.os.getuid", return_value=501)
    @patch("session_gate.subprocess.check_output")
    def test_reject_other_process_owner(self, output, _uid):
        output.side_effect = self.listener_outputs(uid=502)
        with self.assertRaisesRegex(StopGate, "owner_mismatch"):
            verify_local_listener("10.1.2.3", 60506, 123, Path("/fixture project/phone/server.py"))

    @patch("session_gate.os.getuid", return_value=501)
    @patch("session_gate.subprocess.check_output")
    def test_reject_external_or_wildcard_endpoint(self, output, _uid):
        for endpoint in ["10.9.9.9:60506", "*:60506", "10.1.2.3:60507"]:
            output.side_effect = self.listener_outputs(endpoint=endpoint)
            with self.assertRaisesRegex(StopGate, "not_bound"):
                verify_local_listener("10.1.2.3", 60506, 123, Path("/fixture project/phone/server.py"))

    @patch("session_gate.os.getuid", return_value=501)
    @patch("session_gate.subprocess.check_output")
    def test_reject_other_script_and_process_replacement(self, output, _uid):
        output.side_effect = self.listener_outputs(script="/elsewhere/server.py")
        with self.assertRaisesRegex(StopGate, "script_mismatch"):
            verify_local_listener("10.1.2.3", 60506, 123, Path("/fixture project/phone/server.py"))
        values = self.listener_outputs()
        values[-1] = "/opt/bin/python3.14 /elsewhere/server.py"
        output.side_effect = values
        with self.assertRaisesRegex(StopGate, "process_changed"):
            verify_local_listener("10.1.2.3", 60506, 123, Path("/fixture project/phone/server.py"))


if __name__ == "__main__":
    unittest.main()
