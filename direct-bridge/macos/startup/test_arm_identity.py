"""Offline process and file snapshots only. No Wine or process inspection."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import arm_identity as arm


class ArmIdentityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.game = root.resolve() / "Games/Genshin Impact Game/YuanShen.exe"
        self.game.parent.mkdir(parents=True)
        self.game.touch()
        drive = root / "dosdevices/d:"
        drive.parent.mkdir()
        drive.symlink_to(self.game.parents[1], target_is_directory=True)
        game_path = patch.object(arm, "GAME", drive / "Genshin Impact Game/YuanShen.exe")
        game_path.start()
        self.addCleanup(game_path.stop)
        self.files = [f"n{arm.ARM_BOTTLE}/user.reg", f"n{arm.LIBRARY}", f"n{self.game}"]
        self.rows = [(72, str(arm.ARM_MENU)), (73, str(arm.OLD_MENU))]
        self.run = Mock(return_value=subprocess.CompletedProcess([], 0, "p72\n" + "\n".join(self.files) + "\n"))

    def test_candidate_guard_includes_both_editions(self):
        for command in [str(arm.ARM_MENU), f'"{arm.OLD_MENU}" -arg', 'YuanShen.exe',
                        r'wine "D:\Genshin Impact Game\YuanShen.exe"', '/game/yuanshen.EXE']:
            self.assertTrue(arm.is_candidate(command))
        for command in ["NotYuanShen.exe", "YuanShen.exe.old", str(arm.ARM_MENU) + "copy",
                        "/other/Menu Helper arm64", str(arm.WINE_PATHS[0])]:
            self.assertFalse(arm.is_candidate(command))

    def test_target_pid_with_resolved_drive(self):
        self.assertTrue(arm.is_arm_game(72, self.rows, run=self.run))
        self.assertEqual(self.run.call_args.args[0], ["/usr/sbin/lsof", "-nP", "-a", "-p", "72", "-Fn"])
        self.assertLessEqual(self.run.call_args.kwargs["timeout"], 2)
        for command in ["YuanShen.exe", r'wine D:\Genshin Impact Game\YuanShen.exe',
                        str(arm.WINE_PATHS[1])]:
            self.assertTrue(arm.is_arm_game(72, [(72, command)], run=self.run))

    def test_skip_unrelated_or_ambiguous_process(self):
        for pid, rows in [(True, self.rows), (0, self.rows), (73, self.rows), (74, self.rows),
                          (72, self.rows * 2), (72, [(72, "/other/app")])]:
            self.assertFalse(arm.is_arm_game(pid, rows, run=self.run))
        self.game.unlink()
        self.assertFalse(arm.is_arm_game(72, self.rows, run=self.run))
        self.run.assert_not_called()

    def test_incomplete_or_conflicting_evidence(self):
        bottle, library, game = self.files
        old = f"n{arm.BOTTLES}/Genshin-CX25/user.reg"
        for lines in [
            ["p72", library, game], ["p72", bottle, game], ["p72", bottle, library],
            ["p73", *self.files], [*self.files], ["p72", bottle, "p73", library, game],
            ["p72", old, *self.files], ["p72", f"n{arm.ARM_BOTTLE}-clone/user.reg", library, game],
            ["p72", bottle, "n/other/libcrossarchitecture.so", game],
            ["p72", bottle, library, f"n{arm.GAME}"], ["p72", bottle, library, game + ".old"],
        ]:
            self.run.return_value.stdout = "\n".join(lines)
            self.assertFalse(arm.is_arm_game(72, self.rows, run=self.run))

    def test_touch_dll_must_be_in_same_snapshot(self):
        dll = self.game.parent / "TouchBridgeGame.dll"
        dll.touch()
        alias = dll.parent / "alias.dll"
        alias.symlink_to(dll)
        snapshot = self.run.return_value.stdout
        self.run.return_value.stdout = snapshot + f"n{dll}\n"
        self.assertTrue(arm.has_touch_bridge(72, self.rows, alias, run=self.run))
        self.run.assert_called_once()
        for files in [snapshot, snapshot + f"p73\nn{dll}\n", snapshot + f"n/other/{dll.name}\n",
                      f"p72\nn{dll}\n"]:
            self.run.return_value.stdout = files
            self.assertFalse(arm.has_touch_bridge(72, self.rows, dll, run=self.run))
        self.assertFalse(arm.has_touch_bridge(72, self.rows, None, run=self.run))

    def test_running_stream_after_exe_mapping_disappears(self):
        dll = self.game.parent / "TouchBridgeGame.dll"
        dll.touch()
        rows = [(72, arm.STREAM_COMMAND)]
        files = ["p72", *self.files[:2], f"n{arm.GAME_LOG}", f"n{dll}"]
        self.run.return_value.stdout = "\n".join(files)
        self.assertTrue(arm.has_touch_bridge(72, rows, dll, run=self.run))
        self.assertTrue(arm.has_touch_bridge(72, [(72, str(arm.STREAM_MENU))], dll, run=self.run))
        self.assertFalse(arm.is_arm_game(72, rows, run=self.run))
        self.assertFalse(arm.has_touch_bridge(72, [(72, "YuanShen.exe")], dll, run=self.run))
        for bad in [files[:-1], files[:-2] + files[-1:], files + ["n/other/YuanShen.exe"]]:
            self.run.return_value.stdout = "\n".join(bad)
            self.assertFalse(arm.has_touch_bridge(72, rows, dll, run=self.run))

    def test_failed_or_timed_out_query(self):
        self.run.return_value.returncode = 1
        self.assertFalse(arm.is_arm_game(72, self.rows, run=self.run))
        for error in [OSError(), subprocess.TimeoutExpired("lsof", 2)]:
            self.run.side_effect = error
            self.assertFalse(arm.is_arm_game(72, self.rows, run=self.run))


if __name__ == "__main__":
    unittest.main()
