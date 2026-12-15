"""Offline workflow checks. No actual GUI, Wine, socket or service operations."""
import copy
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import launch as s

WORKSPACE = Path(__file__).resolve().parents[3]
WINDOW = {"window_id": 77, "pid": 100, "frame_points": {"x": 0, "y": 0, "width": 2622, "height": 1206},
          "application": "YuanShen.exe", "title": "原神", "on_screen": True}
TOKEN = "offline_secret_0123456789"


class FakeRuntime:
    def __init__(self, directory, game=True, host=False):
        self.runtime_directory = Path(directory)
        self.actions = []
        self.window_list = [copy.deepcopy(WINDOW)] if game else []
        self.game = game
        self.conflict = False
        self.now = time.time()
        calibration = {"window_id": 77, "pid": 100, "frame_points": WINDOW["frame_points"],
                       "client_rect": [0, 0, 1, 1], "client_width": 2622, "client_height": 1206,
                       "measured_at": self.now - 20, "host": "127.0.0.1"}
        self.values = {"macos/runtime/calibration.json": calibration}
        self.identities = {}
        self.process = Mock(pid=200)
        self.process.poll.return_value = None
        self.response = {"mode": "game", "running": False,
                         "native_video": {"window_id": 77, "client_rect_source": "configured",
                                          "client_rect_normalized": dict(zip(s.backend.FRAME_KEYS, [0, 0, 1, 1])),
                                          "active": False, "state": "ready", "frames_received": 0}}
        if host:
            self.publish(parent=50)

    def game_processes(self): return [(100, "game")] if self.game else []
    def windows(self): return copy.deepcopy(self.window_list)
    def launch_host(self, address, *, auto_rebind): return address
    def read(self, key): return copy.deepcopy(self.values.get(key))
    def identity(self, pid): return self.identities.get(pid)
    def status(self, *args): return copy.deepcopy(self.response)
    def channels(self, *args): return {}
    def owned_session(self): return None
    def preflight(self): self.actions.append("preflight")
    def record_ready(self, *args): self.actions.append("record_ready")
    def open_crossover(self): self.actions.append("open_crossover")
    def assert_no_session_conflict(self):
        if self.conflict:
            raise s.StartupError("unverified_service_running", "existing helper")
    def launch_game(self):
        self.actions.append("launch_game")
        self.game = True
        self.window_list = [copy.deepcopy(WINDOW)]
        return True
    def spawn(self, calibration, host, seconds):
        self.actions.append("spawn")
        self.publish(parent=200)
        return self.process
    def stop(self, *args): self.actions.append("stop")
    def publish(self, parent):
        self.identities[300] = (300, parent, 300, "birth", "python /server.py")
        self.values["phone/session.json"] = {"pid": 300, "host": "127.0.0.1", "mode": "game",
                                            "port": 8000, "expires_at": self.now + 600, "token": TOKEN}
        self.values["session/connection.private.json"] = {"pid": 300,
            "url": f"http://127.0.0.1:8000/#token={TOKEN}"}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.events = []

    def runtime(self, **kwargs): return FakeRuntime(self.temporary.name, **kwargs)

    def run_startup(self, runtime, **kwargs):
        return s.run_startup(WORKSPACE, self.events.append, runtime=runtime, **kwargs)

    def test_existing_host_is_authenticated_and_reused_without_actions(self):
        runtime = self.runtime(host=True)
        result = self.run_startup(runtime)
        self.assertTrue(result["host_reused"])
        self.assertTrue(result["game_reused"])
        self.assertEqual(runtime.actions, ["record_ready"])
        self.assertNotIn(TOKEN, json.dumps([result, self.events]))

    def test_reconnect_retires_only_owned_host_with_a_missing_address(self):
        runtime = self.runtime(host=True)
        record = {"server": [300]}
        runtime.owned_session = Mock(return_value=record)
        runtime.launch_host = Mock(return_value="127.0.0.1")
        def retire(runtime, _record, *_args):
            runtime.values.pop("phone/session.json")
            runtime.identities.pop(300)
        with patch.object(s.backend, "bindable_host", return_value=False), \
                patch.object(s, "stop_owned_session", side_effect=retire) as stop:
            result = self.run_startup(runtime)
        stop.assert_called_once()
        self.assertIs(stop.call_args.args[1], record)
        self.assertFalse(result["host_reused"])
        self.assertTrue(result["game_reused"])

    def test_missing_address_without_replacement_keeps_owned_host(self):
        runtime = self.runtime(host=True)
        runtime.owned_session = Mock(return_value={"server": [300]})
        runtime.launch_host = Mock(side_effect=s.backend.Invalid("No replacement address"))
        with patch.object(s.backend, "bindable_host", return_value=False), \
                patch.object(s, "stop_owned_session") as stop:
            with self.assertRaisesRegex(s.StartupError, "No replacement address"):
                self.run_startup(runtime)
        stop.assert_not_called()

    def test_credentials_only_in_explicit_in_memory_result(self):
        result = self.run_startup(self.runtime(host=True), include_connection=True)
        self.assertEqual(result["connection"]["token"], TOKEN)
        self.assertNotIn(TOKEN, json.dumps(self.events))
        self.assertNotIn(TOKEN, json.dumps(s.safe_snapshot(result)))

    def test_existing_game_only_spawns_one_host(self):
        runtime = self.runtime()
        result = self.run_startup(runtime)
        self.assertTrue(result["game_reused"])
        self.assertFalse(result["host_reused"])
        self.assertEqual(runtime.actions, ["preflight", "spawn", "record_ready"])
        result = self.run_startup(runtime)
        self.assertTrue(result["host_reused"])
        self.assertEqual(runtime.actions.count("spawn"), 1)

    def test_cold_start_orders_helper_before_game_and_restores(self):
        runtime = self.runtime(game=False)
        helper = Mock()
        for name in ("preflight", "begin", "wait_restored"):
            getattr(helper, name).side_effect = lambda *args, name=name, **kwargs: runtime.actions.append("helper_" + name)
        result = self.run_startup(runtime, helper=helper)
        self.assertFalse(result["game_reused"])
        self.assertEqual(runtime.actions, ["preflight", "helper_preflight", "open_crossover", "helper_begin",
                                          "launch_game", "helper_wait_restored", "spawn", "record_ready"])

    def test_partial_helper_failure_still_uses_original_restore(self):
        runtime = self.runtime(game=False)
        helper = Mock()
        helper.begin.side_effect = RuntimeError("private detail")
        with self.assertRaises(s.StartupError) as caught:
            self.run_startup(runtime, helper=helper)
        self.assertNotIn("private detail", str(caught.exception))
        helper.wait_restored.assert_called_once_with(timeout=30)
        self.assertNotIn("launch_game", runtime.actions)
        self.assertNotIn("spawn", runtime.actions)

    def test_unverified_external_service_never_replaced(self):
        runtime = self.runtime(host=True)
        runtime.response["native_video"]["window_id"] = 88
        with self.assertRaises(s.StartupError): self.run_startup(runtime)
        self.assertEqual(runtime.actions, [])

    def test_orphan_usb_helper_stops_cold_path_before_gui(self):
        runtime = self.runtime(game=False)
        runtime.conflict = True
        with self.assertRaises(s.StartupError) as caught: self.run_startup(runtime)
        self.assertEqual(caught.exception.code, "unverified_service_running")
        self.assertEqual(runtime.actions, [])

    def test_wrong_game_dimensions_preserve_existing_game(self):
        runtime = self.runtime()
        runtime.values["macos/runtime/calibration.json"]["client_width"] = 1920
        with self.assertRaises(s.StartupError) as caught: self.run_startup(runtime)
        self.assertEqual(caught.exception.code, "game_geometry_mismatch")
        self.assertNotIn("spawn", runtime.actions)
        self.assertNotIn("stop", runtime.actions)

    def test_failed_new_host_stops_only_own_prepare(self):
        runtime = self.runtime()
        runtime.response["native_video"]["window_id"] = 88
        with self.assertRaises(s.StartupError): self.run_startup(runtime)
        self.assertEqual(runtime.actions, ["preflight", "spawn", "stop"])

    def test_status_does_not_measure_launch_or_stop(self):
        runtime = self.runtime(host=True)
        runtime.windows = Mock(side_effect=AssertionError("passive status must not enumerate windows"))
        result = s.run_status(WORKSPACE, include_connection=True, runtime=runtime)
        self.assertEqual(result["state"], "pairing")
        self.assertEqual(runtime.actions, [])
        runtime.values.pop("macos/runtime/calibration.json")
        result = s.run_status(WORKSPACE, runtime=runtime)
        self.assertEqual(result["state"], "needs_calibration")
        runtime.windows.assert_not_called()

    def test_background_status_tracks_live_session_without_capture_permission(self):
        runtime = self.runtime(host=True)
        runtime.windows = Mock(side_effect=AssertionError("ScreenCaptureKit must not run"))
        runtime.response["running"] = True
        runtime.response["native_video"].update(active=True, frames_received=8)
        result = s.run_status(WORKSPACE, runtime=runtime)
        self.assertEqual(result["state"], "connected")
        self.assertNotIn(TOKEN, json.dumps(result))
        runtime.game = False
        result = s.run_status(WORKSPACE, include_connection=True, runtime=runtime)
        self.assertEqual(result["state"], "waiting_game")
        self.assertNotIn("connection", result)
        self.assertNotIn("game_title", result)
        runtime.windows.assert_not_called()
        self.assertEqual(runtime.actions, [])

    def test_preflight_does_not_open_or_spawn(self):
        runtime, helper = self.runtime(), Mock()
        s.run_preflight(WORKSPACE, runtime=runtime, helper=helper)
        self.assertEqual(runtime.actions, ["preflight"])
        helper.preflight.assert_called_once()
        helper.begin.assert_not_called()

    def test_spawn_preserves_frozen_parameters_and_disables_candidate_motion(self):
        runtime = s.StartupRuntime(WORKSPACE, engine="cx25")
        calibration = self.runtime().values["macos/runtime/calibration.json"]
        with patch.object(s.subprocess, "Popen") as popen:
            runtime.spawn(calibration, "127.0.0.1", 3600)
        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("--video-bitrate") + 1], "160000000")
        self.assertIn("--capture-metrics", command)
        self.assertEqual(popen.call_args.kwargs["env"]["GS_USB_MEDIA_MAXSEG"], "8000")
        self.assertEqual(popen.call_args.kwargs["env"]["GS_DISABLE_MOTION"], "1")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_duplicate_coordinator_cannot_enter_held_lock(self):
        path = Path(self.temporary.name) / "test.lock"
        with s.startup_lock(path, self.events.append):
            with self.assertRaises(s.StartupError) as caught:
                with s.startup_lock(path, self.events.append, timeout=0): pass
        self.assertEqual(caught.exception.code, "startup_busy")

    def test_game_detection_matches_quoted_windows_paths_only(self):
        self.assertTrue(s.GAME_PATTERN.search('"C:\\Program Files\\YuanShen.exe"'))
        self.assertTrue(s.LAUNCHER_PATTERN.search('/folder/FPSUnlocker-touchbridge.exe -Genshin'))
        self.assertFalse(s.GAME_PATTERN.search('/folder/NotYuanShen.exe'))

    def test_cold_launch_selects_verified_background_candidate_without_running_it(self):
        runtime = s.StartupRuntime(WORKSPACE, engine="cx25")
        runtime.runtime_directory = Path(self.temporary.name)
        runtime.game_processes = Mock(return_value=[])
        candidate = WORKSPACE / "direct-bridge/research/background-input/focus-filter/run-game-focus-filter.cmd"
        with patch.object(s.background_touch, "verified_command", return_value=candidate) as verified, \
                patch.object(s.subprocess, "Popen") as popen:
            self.assertTrue(runtime.launch_game())
        verified.assert_called_once_with(WORKSPACE)
        args = popen.call_args.args[0]
        self.assertEqual(popen.call_args.kwargs["env"]["GS_STREAM_ENGINE"], "cx25")
        self.assertEqual(args[-1], "Z:" + str(candidate).replace("/", "\\"))
        self.assertEqual(popen.call_args.kwargs["cwd"], candidate.parent)
        self.assertNotIn("run-game-iphone-2622x1206.cmd", " ".join(args))

    def test_racing_existing_game_never_launches_candidate_again(self):
        runtime = s.StartupRuntime(WORKSPACE, engine="cx25")
        runtime.game_processes = Mock(return_value=[(100, "game")])
        with patch.object(s.background_touch, "verified_command") as verified, \
                patch.object(s.subprocess, "Popen") as popen:
            self.assertFalse(runtime.launch_game())
        verified.assert_not_called(); popen.assert_not_called()


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.runtime = s.StartupRuntime(WORKSPACE, engine="cx25")
        self.runtime.runtime_directory = Path(self.temporary.name)
        self.prepare = {"pid": 200, "pgid": 200, "birth": "Fri Nov 7 12:00:00 2026",
                        "command": "python3 " + str(self.runtime.prepare) + " --window-id 77"}
        self.server = [300, 200, 300, "Fri Nov 7 12:00:01 2026", "python3 " + str(self.runtime.server) + " --mode game"]
        self.record = {"schema": 1, "created_at": 1000, "prepare": self.prepare, "server": self.server}
        self.values = {"macos/startup/runtime/session-owner.private.json": self.record,
                       "phone/session.json": {"pid": 300}}
        self.runtime.read = lambda path: copy.deepcopy(self.values.get(path))
        self.runtime.prepare_identity = Mock(return_value=copy.deepcopy(self.prepare))
        self.runtime.identity = Mock(return_value=tuple(self.server))
        self.runtime.process_present = Mock(return_value=False)
        self.runtime.clear_ownership = Mock()

    def test_exact_generation_and_relationship_are_required(self):
        self.assertEqual(self.runtime.owned_session(), self.record)
        for changed in ({"pid": 201}, {"pgid": 201}, {"birth": "reused PID"}, {"command": "other command"}):
            self.runtime.prepare_identity.return_value = {**self.prepare, **changed}
            self.assertIsNone(self.runtime.owned_session())
        self.runtime.prepare_identity.return_value = self.prepare
        for index, value in ((0, 301), (1, 201), (2, 301), (3, "reused PID"), (4, "other server")):
            changed = list(self.server)
            changed[index] = value
            self.runtime.identity.return_value = tuple(changed)
            self.assertIsNone(self.runtime.owned_session())

    def test_external_session_or_stale_metadata_never_owned(self):
        self.values["phone/session.json"] = {"pid": 900}
        self.assertIsNone(self.runtime.owned_session())
        self.values.pop("macos/startup/runtime/session-owner.private.json")
        self.assertIsNone(self.runtime.owned_session())
        with patch.object(s.os, "kill") as kill:
            with self.assertRaises(s.StartupError) as caught:
                s.run_stop(WORKSPACE, runtime=self.runtime)
        self.assertEqual(caught.exception.code, "stop_not_owned")
        kill.assert_not_called()

    def test_stop_sends_only_sigterm_to_owned_prepare(self):
        def terminate(pid, signal):
            self.assertEqual(pid, 200)
            self.assertEqual(signal, s.signal.SIGTERM)
            self.runtime.prepare_identity.return_value = None
            self.runtime.identity.return_value = None
        with patch.object(s.os, "kill", side_effect=terminate) as kill:
            result = s.run_stop(WORKSPACE, runtime=self.runtime)
        kill.assert_called_once_with(200, s.signal.SIGTERM)
        self.assertEqual(result["state"], "stopped")
        self.assertFalse(result["startup_owned"])
        self.runtime.clear_ownership.assert_called_once_with(self.record)

    def test_pid_reuse_between_check_and_signal_refuses_stop(self):
        self.runtime.prepare_identity.side_effect = [self.prepare, {**self.prepare, "birth": "new process"}]
        with patch.object(s.os, "kill") as kill:
            with self.assertRaises(s.StartupError) as caught:
                s.run_stop(WORKSPACE, runtime=self.runtime)
        self.assertEqual(caught.exception.code, "ownership_changed")
        kill.assert_not_called()

    def test_timeout_does_not_force_kill_or_drop_record(self):
        with patch.object(s.os, "kill") as kill:
            with self.assertRaises(s.StartupError) as caught:
                s.run_stop(WORKSPACE, runtime=self.runtime, timeout=0)
        self.assertEqual(caught.exception.code, "stop_incomplete")
        kill.assert_called_once_with(200, s.signal.SIGTERM)
        self.runtime.clear_ownership.assert_not_called()

    def test_unreadable_still_present_process_is_not_reported_stopped(self):
        self.runtime.prepare_identity.return_value = None
        self.runtime.identity.return_value = None
        self.runtime.process_present.return_value = True
        self.assertTrue(self.runtime.owned_processes_remain(self.record))

    def test_recording_reused_host_cannot_acquire_ownership(self):
        controller = Mock(process=None, external=tuple(self.server), owned_server=None,
                          last={"state": "pairing"})
        with patch.object(s, "private_write") as write:
            self.runtime.record_ready(controller, True, True)
        self.assertEqual(write.call_count, 1)
        self.assertEqual(write.call_args.args[0].name, "last-startup.json")

    def test_recording_new_host_persists_verified_identities(self):
        controller = Mock(process=Mock(pid=200), external=None, owned_server=tuple(self.server),
                          last={"state": "pairing"})
        with patch.object(s, "private_write") as write:
            self.runtime.record_ready(controller, True, False)
        path, record = write.call_args_list[0].args
        self.assertEqual(path.name, "session-owner.private.json")
        self.assertEqual(record["prepare"], self.prepare)
        self.assertEqual(record["server"], self.server)

    def test_status_reports_ownership_without_signals(self):
        fake = FakeRuntime(self.temporary.name, host=True)
        fake.owned_session = lambda: self.record
        with patch.object(s.os, "kill") as kill:
            result = s.run_status(WORKSPACE, runtime=fake)
        self.assertTrue(result["startup_owned"])
        kill.assert_not_called()


if __name__ == "__main__": unittest.main()
