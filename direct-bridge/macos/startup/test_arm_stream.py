"""ARM regression tests. Only simulated games, windows and subprocesses."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import launch as s
from test_launch import FakeRuntime, WORKSPACE, WINDOW


class ArmTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name).resolve()
        self.runtime = FakeRuntime(t.name, game=False)
        self.runtime.engine = "arm"
        self.runtime.verified_arm_pid = lambda pid: pid == 100
        self.cal = dict(self.runtime.values["macos/runtime/calibration.json"],engine="arm",windows_pid=567)
        self.runtime.values["macos/runtime/calibration-arm.json"] = self.cal

    def test_cold_start_without_toolbox_or_ax(self):
        with patch.object(s, "load_helper", side_effect=AssertionError("never load AX")):
            s.run_preflight(WORKSPACE, runtime=self.runtime)
            result = s.run_startup(WORKSPACE, runtime=self.runtime)
        self.assertFalse(result["game_reused"])
        self.assertEqual(self.runtime.actions, ["preflight", "preflight", "open_crossover",
                                               "launch_game", "spawn", "record_ready"])

    def test_mac_menu_helper_requires_real_bridge_pid(self):
        self.runtime.window_list = [dict(WINDOW, application="Menu Helper arm64")]
        self.assertEqual(s.backend.game_window(self.runtime)["pid"], 100)
        self.runtime.verified_arm_pid = lambda pid: False
        with self.assertRaises(s.backend.Invalid):
            s.backend.game_window(self.runtime)
        self.runtime.engine = "cx25"
        self.assertIsNone(s.backend.game_window(self.runtime))

    def test_arm_not_allowed_to_use_cx25_geometry(self):
        del self.runtime.values["macos/runtime/calibration-arm.json"]
        self.assertEqual(s.backend.previous_calibration(self.runtime), {"host":"127.0.0.1"})

    def test_arm_preflight_and_switch_both_ways_without_game_or_service(self):
        bridge = self.tmp/"direct-bridge"
        (bridge/"session").mkdir(parents=True)
        (bridge/"session/prepare.py").touch()
        self.assertEqual(s.engines.selected(bridge),"cx25")
        with patch.object(s.StartupRuntime, "processes", return_value=[]) as ps, \
             patch.object(s.StartupRuntime, "preflight"), patch.object(s.subprocess,"Popen") as spawn:
            s.select_engine(self.tmp,"arm")
            self.assertEqual(s.engines.selected(bridge),"arm")
            for cmd in [str(s.backend.arm_identity.ARM_MENU),str(s.backend.arm_identity.OLD_MENU),
                        "python3 " + str(bridge/"session/prepare.py") + " --seconds 100"]:
                ps.return_value=[(7,cmd)]
                with self.assertRaises(s.StartupError):
                    s.select_engine(self.tmp,"cx25")
                self.assertEqual(s.engines.selected(bridge),"arm")
            ps.return_value=[]
            s.select_engine(self.tmp,"cx25")
            self.assertEqual(s.engines.selected(bridge),"cx25")
            spawn.assert_not_called()

    def test_arm_wine_and_session_are_pinned(self):
        r = s.StartupRuntime(WORKSPACE, engine="arm")
        r.runtime_directory = self.tmp
        r.game_processes = lambda: []
        r.verified_arm_pid = Mock(return_value=True)
        with patch.object(s.engines, "enable_arm_hdr") as hdr, \
                patch.object(s.backend.arm_identity, "STREAM_MENU", self.tmp / "absent"), \
                patch.object(s.subprocess,"Popen") as spawn, patch.object(s.background_touch,"verified_command",return_value=self.tmp/"game.cmd"):
            r.launch_game()
            hdr.assert_called_once_with(r.game_processes)
            cmd=spawn.call_args.args[0]
            self.assertEqual(spawn.call_args.kwargs["env"]["GS_STREAM_ENGINE"], "arm")
            self.assertTrue(s.LAUNCHER_PATTERN.search('/folder/FPSUnlocker-touchbridge-arm.exe -Genshin'))
            self.assertEqual(cmd[:3],[str(s.engines.wine_path("arm")),"--bottle","Genshin-CX25-arm"])
            r.spawn(self.cal, "127.0.0.1", 60)
            self.assertEqual(spawn.call_args.args[0][-2:],["--arm-pid","100"])
            r.verified_arm_pid.return_value=False
            with self.assertRaises(s.backend.Invalid):
                r.spawn(self.cal, "127.0.0.1", 60)
            self.assertEqual(spawn.call_count,2)

    def test_dock_entry_owns_arm_launch(self):
        runtime = s.StartupRuntime(WORKSPACE, engine="arm")
        runtime.game_processes = lambda: []
        helper = self.tmp / "Menu Helper arm64"
        helper.touch()
        with patch.object(s.engines, "enable_arm_hdr") as hdr, \
                patch.object(s.backend.arm_identity, "STREAM_MENU", helper), \
                patch.object(s.background_touch, "verified_command", return_value=self.tmp/"game.cmd"), \
                patch.object(s.subprocess, "Popen") as spawn:
            self.assertTrue(runtime.launch_game())
            hdr.assert_called_once_with(runtime.game_processes)
            self.assertEqual(spawn.call_args.args[0], [str(helper)])

    def test_other_engine_cannot_claim_session(self):
        r=s.StartupRuntime(WORKSPACE,engine="arm")
        r.read=Mock(return_value={"schema":1,"engine":"cx25"})
        r.prepare_identity=Mock()
        self.assertIsNone(r.owned_session())
        r.prepare_identity.assert_not_called()
