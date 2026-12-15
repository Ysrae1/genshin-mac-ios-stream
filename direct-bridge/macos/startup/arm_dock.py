"""CrossOver menu entry for the ARM stream. The game owns the Mac Dock tile."""
import os
from pathlib import Path
import shlex
import subprocess
import sys

import background_touch
import engine
import desktop_hdr

BRIDGE = Path(__file__).resolve().parents[2]
NAME = "原神串流 ARM"
LAUNCHER = "FPSUnlocker-touchbridge-arm"
WINE = engine.wine_path("arm")
BOTTLE = engine.bottle("arm")


def install():
    """Use CrossOver's own menu generator and reserve its tile for the game."""
    icon = BRIDGE / "ios/GenshinStream/Assets.xcassets/AppIcon.appiconset/AppIcon-1024.png"
    if not icon.is_file():
        raise FileNotFoundError(icon)
    # Only skip the intermediate launcher when choosing which window owns the icon.
    subprocess.run([WINE, "--bottle", BOTTLE, "--no-update", "reg.exe", "add",
                    r"HKCU\Software\CrossOver\SuppressAltLoader", "/v", LAUNCHER,
                    "/t", "REG_DWORD", "/d", "0", "/f"], check=True, timeout=20)
    command = shlex.join([sys.executable, "-B", str(Path(__file__).resolve())])
    subprocess.run([WINE.with_name("cxmenu"), "--bottle", BOTTLE,
                    "--create", "StartMenu/" + NAME, "--type", "raw", "--command", command,
                    "--icon", icon, "--install"], check=True, timeout=20)


def windows_path(path):
    return "Z:" + str(path).replace("/", "\\")


def launch():
    engine.arm_preflight()
    focus = background_touch.verified_command(BRIDGE.parent).parent
    try:
        desktop_hdr.prepare_menu(desktop_hdr.launch.backend.arm_identity.STREAM_MENU)
    except (OSError, ValueError, subprocess.SubprocessError, desktop_hdr.launch.StartupError):
        print("无法确认串流 HDR 开关，沿用游戏当前配置。", file=sys.stderr)
    directory = BRIDGE / "launcher"
    env = dict(os.environ, WINEDEBUG="-all",
               TOUCH_BRIDGE_GAME_LOG=windows_path(focus / "focus-filter.private.log"),
               TB_FOCUS_FILTER_CONTROL_FILE=windows_path(focus / "focus-filter.arm"))
    args = [str(WINE), "--bottle", BOTTLE, "--no-update", "--enable-alt-loader", "macdrv",
            "--workdir", str(directory), str(directory / (LAUNCHER + ".exe")),
            "-Genshin", "-EnableMobileUI", "-loadlib", windows_path(focus / "build/TouchBridgeGame.dll"),
            "YuanShen.exe", "-screen-width", "2622", "-screen-height", "1206",
            "-screen-fullscreen", "0", "-popupwindow"]
    os.chdir(directory)
    os.execve(WINE, args, env)


if __name__ == "__main__":
    if sys.argv[1:] == ["--install"]:
        install()
    elif len(sys.argv) == 1:
        launch()
    else:
        raise SystemExit("usage: arm_dock.py [--install]")
