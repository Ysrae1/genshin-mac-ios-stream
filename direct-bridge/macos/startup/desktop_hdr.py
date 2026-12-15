"""Cold-start ARM menus. Leave stream settings and game calibration alone."""
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time

import launch

WORKSPACE = Path(__file__).resolve().parents[3]
APP = Path.home() / "Applications/CrossOver/YuanShen (Genshin-CX25-arm).app"
BOTTLE = launch.engines.bottle("arm")
engines = launch.engines


def preflight():
    launch.engines.arm_preflight()
    info = plistlib.loads((APP / "Contents/Info.plist").read_bytes())
    if (info.get("CXHelperAppBottleName") != BOTTLE or info.get("CXOriginalMenuName") != "YuanShen"
            or not info.get("CrossOverHelperMenuPath", "").endswith("/YuanShen.lnk")):
        raise ValueError("未找到匹配的 ARM 桌面原神快捷方式。")


def menu_busy(runtime, menu):
    # CrossOver's own menu process may be our parent. Only exempt that ancestor.
    candidates = [(pid, cmd) for pid, cmd in runtime.processes()
                  if launch.backend.arm_identity.is_candidate(cmd) or launch.LAUNCHER_PATTERN.search(cmd)]
    if not candidates:
        return False
    if len(candidates) != 1 or not launch.backend.arm_identity._starts_with(candidates[0][1], menu):
        return True
    pid = os.getppid()
    for _ in range(5):
        if pid == candidates[0][0]:
            return False
        if pid <= 1:
            break
        pid = int(subprocess.check_output(["/bin/ps", "-p", str(pid), "-o", "ppid="], timeout=1))
    return True


def prepare_menu(menu):
    runtime = launch.StartupRuntime(WORKSPACE, engine="arm")
    try:
        # The host and the standalone command already prepare HDR under this lock.
        with launch.startup_lock(runtime.runtime_directory / "startup.lock", lambda _: None, timeout=0):
            engines.arm_preflight()
            engines.enable_arm_hdr(lambda: menu_busy(runtime, menu))
    except launch.StartupError as exc:
        if exc.code != "startup_busy":
            raise


def start(runtime, timeout=15):
    with launch.startup_lock(runtime.runtime_directory / "startup.lock", lambda _: None, timeout=0):
        if runtime.game_processes():
            raise ValueError("原神已在运行或正在启动。保留现有窗口，请退出游戏后再用桌面 HDR 入口。")
        preflight()
        previous = engines.read_hdr()
        if runtime.game_processes():
            raise ValueError("检测到其他启动流程，已保留现有游戏。")
        try:
            if previous == 0:
                engines.write_hdr(1)
            subprocess.run(["/usr/bin/open", str(APP)], check=True, timeout=10)
            # Keep the stream launcher from racing a second game into the same bottle.
            deadline = time.monotonic() + timeout
            while not runtime.game_processes():
                if time.monotonic() >= deadline:
                    raise ValueError("桌面快捷方式已打开，但尚未检测到游戏进程。")
                time.sleep(0.3)
        except (OSError, ValueError, subprocess.SubprocessError, launch.StartupError):
            if previous == 0 and not runtime.game_processes() and engines.read_hdr() == 1 and not runtime.game_processes():
                engines.write_hdr(0)
            raise


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--prepare-menu"]:
            prepare_menu(launch.backend.arm_identity.ARM_MENU)
            sys.exit(0)
        if len(sys.argv) != 1:
            sys.exit("未知参数。")
        start(launch.StartupRuntime(WORKSPACE, engine="arm"))
    except (OSError, ValueError, subprocess.SubprocessError, launch.StartupError,
            plistlib.InvalidFileException) as error:
        sys.exit(f"桌面 HDR 启动未确认，请检查 ARM 快捷方式、游戏盘和 HDR 开关。{error}")
    print("已在启动前确认 HDR 开关并调用桌面原神。实际 HDR 输出请在游戏内确认。")
