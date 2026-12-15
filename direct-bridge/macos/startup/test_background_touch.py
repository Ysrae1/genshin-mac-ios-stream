"""Offline lifecycle fixtures: no Wine, sockets, input or real process signals."""
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import background_touch as b


class GateStop(Exception):
    pass


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.runtime = SimpleNamespace(workspace=self.root,
            bridge=self.root / "direct-bridge", runtime_directory=self.root / "runtime",
            owned_session=Mock(return_value={"server": [300, 200, 300, "birth", "python server"]}))
        self.runtime.runtime_directory.mkdir()
        self.game = {"pid": 100, "birth": "game birth", "command": '"D:\\Genshin Impact Game\\YuanShen.exe" -popupwindow'}
        self.worker = {"pid": 400, "birth": "worker birth", "command": "python " + str(b.BASE / "background_touch.py")}
        self.calibration = {"pid": 100, "windows_pid": 236, "window_id": 77}
        self.identities = {100: self.game, 400: self.worker,
                           b.os.getpid(): {**self.worker, "pid": b.os.getpid()}}
        self.identity_patch = patch.object(b, "process_identity", side_effect=lambda pid:self.identities.get(pid))
        self.identity_patch.start(); self.addCleanup(self.identity_patch.stop)
        self.popen_patch = patch.object(b.subprocess, "Popen", return_value=Mock(pid=400))
        self.popen = self.popen_patch.start(); self.addCleanup(self.popen_patch.stop)
        def spawn(args, **kwargs):
            if "--request" in args:
                request = Path(args[args.index("--request") + 1])
                b.private_write(request.parent / "ready.private.json", {"schema":1,"worker":self.worker})
            return self.popen.return_value
        self.popen.side_effect = spawn

    def note_game(self):
        self.assertTrue(b.note_loaded_game(self.runtime, self.calibration))

    def record_worker(self, server=None):
        value = {"schema": 1, "worker": self.worker,
                 "server": server or self.runtime.owned_session()["server"]}
        b.private_write(b.runtime_paths(self.runtime)[1], value)
        return value

    def test_only_verified_candidate_is_selected(self):
        base, dll, command = b.candidate_paths(self.root)
        for file in (dll, command, base / "session_gate.py", base / "run_when_foreground.py",
                     base.parents[1] / "game-startup-observation/focus-watch.exe"):
            file.parent.mkdir(parents=True, exist_ok=True); file.write_bytes(b"fixture")
        with patch.object(b, "VERIFIED_DLL_SHA256", hashlib.sha256(b"fixture").hexdigest()):
            self.assertEqual(b.verified_command(self.root), command)
            dll.write_bytes(b"different candidate")
            with self.assertRaises(ValueError): b.verified_command(self.root)

    def test_game_witness_rejects_pid_reuse_and_other_windows_pid(self):
        self.note_game()
        self.assertEqual(b.loaded_game(self.runtime, self.calibration)["windows_pid"], 236)
        self.assertIsNone(b.loaded_game(self.runtime, {"pid":100,"windows_pid":237}))
        self.identities[100] = {**self.game, "birth":"reused PID"}
        self.assertIsNone(b.loaded_game(self.runtime, self.calibration))

    def test_mac_pid_is_never_used_as_windows_pid(self):
        self.assertFalse(b.note_loaded_game(self.runtime, {"pid":100}))
        self.assertEqual(b.ensure_worker(self.runtime, {"pid":100,"window_id":77}, game_reused=True), "game_reload_required")
        self.popen.assert_not_called()

    def test_legacy_witness_and_active_worker_belong_to_cx25_only(self):
        self.note_game()
        game_file, _ = b.runtime_paths(self.runtime)
        legacy = b.read_json(game_file)
        del legacy["engine"]
        b.private_write(game_file, legacy)
        self.runtime.engine = "cx25"
        self.assertEqual(b.loaded_game(self.runtime, self.calibration), legacy)
        self.record_worker()
        self.runtime.engine = "arm"
        self.runtime.verified_arm_pid = Mock(return_value=True)
        self.assertIsNone(b.loaded_game(self.runtime, self.calibration))
        self.assertEqual(b.ensure_worker(self.runtime, self.calibration, game_reused=True),
                         "other_worker_preserved")
        with patch.object(b.os, "kill") as kill:
            self.assertFalse(b.stop_worker(self.runtime, self.runtime.owned_session()))
            kill.assert_not_called()
        self.runtime.engine = "cx25"
        self.assertIsNone(b.loaded_game(self.runtime, self.calibration))
        self.popen.assert_not_called()

    def test_reused_arm_requires_fresh_verification_even_with_record(self):
        self.runtime.engine = "arm"
        self.runtime.verified_arm_pid = Mock(return_value=True)
        self.note_game()
        self.runtime.verified_arm_pid.return_value = False
        self.assertEqual(b.ensure_worker(self.runtime, self.calibration, game_reused=True),
                         "game_reload_required")
        self.runtime.verified_arm_pid.return_value = True
        self.assertFalse(b.note_loaded_game(self.runtime, {"pid": 100}))
        self.assertIsNone(b.loaded_game(self.runtime, {**self.calibration, "windows_pid": 237}))
        self.identities[100] = {**self.game, "birth": "reused"}
        self.assertIsNone(b.loaded_game(self.runtime, self.calibration))
        self.popen.assert_not_called()

    def test_reused_arm_passes_engine_to_worker_and_coordinator(self):
        self.runtime.engine = "arm"
        self.runtime.verified_arm_pid = Mock(return_value=True)
        self.identities[100] = {**self.game, "command": "ARM runtime"}
        with patch.object(b, "verified_command"):
            self.assertEqual(b.ensure_worker(self.runtime, self.calibration, game_reused=True),
                             "waiting_for_phone_and_foreground")
        self.runtime.verified_arm_pid.assert_called_once_with(100)
        worker = b.current_worker(self.runtime)
        self.assertEqual(worker["engine"], "arm")
        request = Path(worker["request"])
        self.assertEqual(b.read_json(request)["engine"], "arm")
        self.popen.return_value.poll.return_value = 0
        launch = SimpleNamespace(StartupRuntime=Mock(return_value=self.runtime))
        with patch.dict(b.sys.modules, launch=launch), patch.object(b.signal, "signal"):
            self.assertEqual(b.run_worker(self.root, request, gate=self.gate()), 0)
        launch.StartupRuntime.assert_called_once_with(self.root, engine="arm")
        args = self.popen.call_args.args[0]
        self.assertEqual(args[args.index("--engine") + 1], "arm")
        self.assertEqual(args[args.index("--windows-pid") + 1], "236")

    def test_worker_rejects_unrecognized_and_mismatched_engine(self):
        request = self.worker_request()
        for engine in ("/tmp/wine", None, "arm"):
            b.private_write(request, {**b.read_json(request), "engine": engine})
            self.assertEqual(b.run_worker(self.root, request, runtime=self.runtime, gate=self.gate()), 2)
        self.popen.assert_not_called()

    def test_watcher_resolves_only_fixed_engine_configuration(self):
        base, _, _ = b.candidate_paths(b.BASE.parents[2])
        spec = b.importlib.util.spec_from_file_location("test_watcher", base / "run_when_foreground.py")
        watcher = b.importlib.util.module_from_spec(spec)
        with patch.dict(b.sys.modules, session_gate=Mock()):
            spec.loader.exec_module(watcher)
        config = SimpleNamespace(wine_path=lambda engine: Path("/fixture") / engine / "wine",
                                 bottle=lambda engine: "fixture-" + engine)
        with patch.object(b.importlib.util, "spec_from_file_location") as source, \
                patch.object(b.importlib.util, "module_from_spec", return_value=config):
            for engine in ("arm", "cx25"):
                self.assertEqual(watcher.watcher_command(engine, 236, True),
                                 [f"/fixture/{engine}/wine", "--bottle", f"fixture-{engine}",
                                  "--no-update", str(watcher.WATCH), "236", "--continuous"])
                self.assertEqual(source.call_args.args[1], b.BASE / "engine.py")
            with self.assertRaises(ValueError):
                watcher.watcher_command("/tmp/wine", 236, True)
        self.popen.assert_not_called()

    def test_external_host_or_existing_manual_arm_preserved(self):
        self.runtime.owned_session.return_value = None
        self.assertEqual(b.ensure_worker(self.runtime, self.calibration, game_reused=True), "external_host_preserved")
        self.runtime.owned_session.return_value = {"server":[300,200,300,"birth","python server"]}
        base, _, _ = b.candidate_paths(self.root); base.mkdir(parents=True)
        (base / "focus-filter.arm.lock").touch()
        self.assertEqual(b.ensure_worker(self.runtime, self.calibration, game_reused=True), "existing_filter_preserved")
        self.popen.assert_not_called()

    def test_duplicate_start_reuses_only_same_host_worker(self):
        self.note_game(); self.record_worker()
        self.assertEqual(b.ensure_worker(self.runtime, self.calibration, game_reused=True), "waiting_or_active")
        self.record_worker([301,201,301,"other","python other"])
        self.assertEqual(b.ensure_worker(self.runtime, self.calibration, game_reused=True), "other_worker_preserved")
        self.popen.assert_not_called()

    def test_new_worker_is_private_and_exactly_recorded(self):
        with patch.object(b, "verified_command"):
            result = b.ensure_worker(self.runtime, self.calibration, game_reused=False)
        self.assertEqual(result, "waiting_for_phone_and_foreground")
        self.popen.assert_called_once()
        command = self.popen.call_args.args[0]
        request = Path(command[command.index("--request") + 1])
        data = json.loads(request.read_text())
        self.assertEqual(data["windows_pid"], 236)
        self.assertEqual(data["window_id"], 77)
        self.assertEqual(request.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("token", request.read_text())
        self.assertEqual(b.current_worker(self.runtime)["worker"], self.worker)

    def test_calibration_window_must_be_positive_integer(self):
        for value in (None, 0, -1, True, "77", 77.0):
            with self.subTest(window=value):
                self.assertEqual(b.ensure_worker(self.runtime, {**self.calibration,"window_id":value},
                                                game_reused=False), "calibration_window_invalid")
        self.popen.assert_not_called()

    def test_ready_wait_ignores_launcher_identity_until_child_handshake(self):
        request = self.root / "request.private.json"
        process = Mock(pid=400); process.poll.return_value = None
        launcher = {**self.worker,"command":"/opt/homebrew/bin/python3 " + str(b.BASE / "background_touch.py")}
        self.identities[400] = launcher
        def finish_exec(_):
            self.identities[400] = self.worker
            b.private_write(request.parent / "ready.private.json", {"schema":1,"worker":self.worker})
        self.assertEqual(b.ready_worker(process, request, sleep=finish_exec), self.worker)

    def test_ready_handshake_rejects_reused_pid_and_wrong_pid(self):
        request = self.root / "request.private.json"
        process = Mock(pid=400)
        for identity in ({**self.worker,"birth":"reused"}, {**self.worker,"pid":401}):
            b.private_write(request.parent / "ready.private.json", {"schema":1,"worker":identity})
            self.assertIsNone(b.ready_worker(process, request))

    def test_ready_timeout_never_signals_unverified_pid(self):
        request = self.root / "request.private.json"
        process = Mock(pid=400); process.poll.return_value = None
        with patch.object(b.os, "kill") as kill:
            self.assertIsNone(b.ready_worker(process, request, timeout=0))
            kill.assert_not_called()

    def test_stop_only_signals_matching_recorded_worker(self):
        self.record_worker()
        with patch.object(b.os, "kill") as kill:
            self.assertFalse(b.stop_worker(self.runtime, {"server":[999]*5}))
            self.assertTrue(b.stop_worker(self.runtime, self.runtime.owned_session()))
            kill.assert_called_once_with(400, b.signal.SIGTERM)
        self.identities[400] = {**self.worker, "birth":"reused"}
        with patch.object(b.os, "kill") as kill:
            self.assertFalse(b.stop_worker(self.runtime, self.runtime.owned_session()))
            kill.assert_not_called()

    def worker_request(self):
        request = self.root / "request.private.json"
        b.private_write(request, {"schema":1,"server":self.runtime.owned_session()["server"],
                                 "game":self.game,"windows_pid":236,"window_id":77})
        return request

    def gate(self):
        return SimpleNamespace(StopGate=GateStop, load_private_session=Mock(return_value=("host",1,"private-token")),
            fetch_status=Mock(return_value={}), active_identity=Mock(return_value=((700,88,999),10)))

    def test_coordinator_waits_for_foreground_with_calibrated_window(self):
        request = self.worker_request(); gate = self.gate()
        self.popen.return_value.poll.return_value = 0
        with patch.object(b.signal, "signal"):
            b.run_worker(self.root, request, runtime=self.runtime, gate=gate, sleep=lambda _:None)
        self.popen.assert_called_once()
        args = self.popen.call_args.args[0]
        self.assertIn("--wait-until-foreground", args)
        self.assertEqual(args[args.index("--engine")+1], "cx25")
        self.assertEqual(args[args.index("--expected-window")+1], "77")
        self.assertNotIn("--expected-capture", args)
        self.assertEqual(args[args.index("--windows-pid")+1], "236")
        self.assertNotIn("private-token", json.dumps(args))

    def test_worker_leaves_media_reconnections_to_existing_gate(self):
        request = self.worker_request(); gate = self.gate()
        self.popen.return_value.poll.side_effect = [None, 0, 0, 0]
        with patch.object(b.signal, "signal"):
            b.run_worker(self.root, request, runtime=self.runtime, gate=gate, sleep=lambda _:None)
        gate.fetch_status.assert_called_once()
        gate.active_identity.assert_called_once()
        self.popen.assert_called_once()
        self.popen.return_value.terminate.assert_not_called()

    def test_wait_for_first_phone_does_not_spawn_or_retry_after_host_end(self):
        request = self.worker_request(); gate = self.gate()
        gate.active_identity.side_effect = GateStop("native_stream_inactive")
        self.runtime.owned_session.side_effect = [{"server":[300,200,300,"birth","python server"]}]*2+[None]
        with patch.object(b.signal, "signal"):
            b.run_worker(self.root, request, runtime=self.runtime, gate=gate, sleep=lambda _:None)
        self.popen.assert_not_called()

    def test_host_change_terminates_own_coordinator_once(self):
        request = self.worker_request(); gate = self.gate()
        self.runtime.owned_session.side_effect = [{"server":[300,200,300,"birth","python server"]}]*2+[None]
        self.popen.return_value.poll.return_value = None
        with patch.object(b.signal, "signal"):
            b.run_worker(self.root, request, runtime=self.runtime, gate=gate, sleep=lambda _:None)
        self.popen.return_value.terminate.assert_called_once()
        self.popen.return_value.wait.assert_called_once_with(timeout=4)


if __name__ == "__main__":
    unittest.main()
