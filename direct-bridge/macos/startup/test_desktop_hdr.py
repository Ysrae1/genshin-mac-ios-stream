"""No live Wine, game or registry access."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import desktop_hdr as hdr
import desktop_menu as menu


class DesktopHDRTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.runtime = Mock(runtime_directory=Path(folder.name))
        self.runtime.game_processes.side_effect = [[], [], [(100, "game")]]
        self.current = 0
        self.commands = []
        guard = patch.object(hdr, "preflight")
        guard.start()
        self.addCleanup(guard.stop)
        runner = patch.object(subprocess, "run", side_effect=self.simulate)
        runner.start()
        self.addCleanup(runner.stop)

    def simulate(self, args, **kwargs):
        self.commands.append(args)
        if args[0] == "/usr/bin/open":
            self.assertEqual(args, ["/usr/bin/open", str(hdr.APP)])
            self.assertEqual(self.current, 1)
            return
        self.assertEqual(args[:5], hdr.engines.ARM_REG)
        self.assertEqual(args[6:9], [hdr.engines.HDR_KEY, "/v", hdr.engines.HDR_VALUE])
        if args[5] == "query":
            return Mock(stdout=f"    {hdr.engines.HDR_VALUE}    REG_DWORD    0x{self.current}\r\n".encode())
        self.assertEqual(args[5], "add")
        self.current = int(args[-2])

    def test_restore_each_start(self):
        hdr.start(self.runtime)
        self.assertEqual([cmd[5] for cmd in self.commands[:-1]], ["query", "add", "query"])
        self.assertEqual(self.commands[-1][0], "/usr/bin/open")

    def test_enabled_unchanged(self):
        self.current = 1
        hdr.start(self.runtime)
        self.assertEqual(len(self.commands), 2)

    def test_no_process_rolls_back(self):
        self.runtime.game_processes.side_effect = [[], [], [], [], []]
        with self.assertRaises(ValueError):
            hdr.start(self.runtime, timeout=0)
        self.assertEqual(self.current, 0)

    def test_running_game_untouched(self):
        self.runtime.game_processes.side_effect = [[(1, "game")]]
        with self.assertRaises(ValueError):
            hdr.start(self.runtime)
        self.assertEqual(self.commands, [])

    def test_unrecognized_value_untouched(self):
        self.current = 2
        with self.assertRaises(ValueError):
            hdr.start(self.runtime)
        self.assertEqual(len(self.commands), 1)

    def test_menu_skips_when_parent_holds_lock(self):
        lock = self.runtime.runtime_directory / "startup.lock"
        with hdr.launch.startup_lock(lock, lambda _: None), patch.object(
                hdr.launch, "StartupRuntime", return_value=self.runtime):
            hdr.prepare_menu(hdr.launch.backend.arm_identity.ARM_MENU)
        self.assertEqual(self.commands, [])

    def test_menu_skips_other_game(self):
        self.runtime.processes.return_value = [(123, "YuanShen.exe")]
        self.assertTrue(hdr.menu_busy(self.runtime, hdr.launch.backend.arm_identity.ARM_MENU))

    def test_game_started_during_query(self):
        hdr.engines.enable_arm_hdr(Mock(side_effect=[False, True]))
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(self.current, 0)

    def test_menu_roundtrip_and_foreign_change(self):
        path = self.runtime.runtime_directory / "YuanShen.lnk"
        backup = path.with_suffix(".bak")
        path.write_bytes(menu.ORIGINAL)
        path.chmod(0o755)
        for _ in range(2):
            menu.change(path, backup, True)
            self.assertEqual(path.read_bytes(), menu.PATCHED)
            self.assertEqual(path.stat().st_mode & 0o777, 0o755)
            self.assertTrue(path.read_bytes().endswith(menu.ORIGINAL[len(menu.HEAD):]))
            self.assertEqual(backup.read_bytes(), menu.ORIGINAL)
        menu.change(path, backup, False)
        self.assertEqual(path.read_bytes(), menu.ORIGINAL)
        path.write_bytes(b"external")
        with self.assertRaises(ValueError):
            menu.change(path, backup, True)
        self.assertEqual(path.read_bytes(), b"external")
