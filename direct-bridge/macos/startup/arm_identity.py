"""Read-only identity checks for an already selected, current-user game PID."""
from pathlib import Path
import re
import subprocess

BOTTLES = Path.home() / "Library/Application Support/CrossOver/Bottles"
ARM_BOTTLE = BOTTLES / "Genshin-CX25-arm"
GAME = ARM_BOTTLE / "dosdevices/d:/Genshin Impact Game/YuanShen.exe"
GAME_LOG = ARM_BOTTLE / "drive_c/users/crossover/AppData/LocalLow/miHoYo/原神/output_log.txt"
STREAM_COMMAND = "YuanShen.exe -screen-width 2622 -screen-height 1206 -screen-fullscreen 0 -popupwindow"
PREVIEW = Path("/Applications/CrossOver Preview 20261211.app/Contents/SharedSupport/CrossOver")
LIBRARY = PREVIEW / "lib/apple_crossarchitecture/wine/aarch64-unix/libcrossarchitecture.so"
MENUS = Path.home() / "Applications/CrossOver"
ARM_MENU = MENUS / "YuanShen (Genshin-CX25-arm).app/Contents/MacOS/Menu Helper arm64"
STREAM_MENU = MENUS / "原神串流 ARM.app/Contents/MacOS/Menu Helper arm64"
OLD_MENU = MENUS / "YuanShen (Genshin-CX25).app/Contents/MacOS/Menu Helper"
WINE_PATHS = (PREVIEW / "bin/wine", PREVIEW / "lib/wine/aarch64-unix/wine.app/Contents/MacOS/wine")
_GAME_NAME = re.compile(r"""(?:^|[/\\\s"'])YuanShen[.]exe(?:[\s"']|$)""", re.I)


def _starts_with(command, path):
    for name in (str(path), f'"{path}"', f"'{path}'"):
        if command.startswith(name) and (len(command) == len(name) or command[len(name)].isspace()):
            return True
    return False


def is_candidate(command):
    """Conservative duplicate-launch guard for both editions, never proof of ownership."""
    return isinstance(command, str) and bool(
        _GAME_NAME.search(command) or any(_starts_with(command, menu) for menu in (ARM_MENU, STREAM_MENU, OLD_MENU))
    )


def _matches_files(pid, output, game, dll, command):
    lines = output.split("\n")
    if lines[0] != f"p{pid}":
        return False
    bottle_file = library_file = game_file = game_log = False
    dll_file = dll is None
    for line in lines[1:]:
        if line.startswith("p"):
            return False  # Never combine file evidence across processes.
        if not line.startswith("n/"):
            continue
        path = Path(line[1:])
        if ".." in path.parts:
            return False
        if BOTTLES in path.parents:
            if ARM_BOTTLE not in path.parents:
                return False
            bottle_file = True
        if path.name == LIBRARY.name:
            if path != LIBRARY:
                return False
            library_file = True
        if path == game:
            game_file = True
        elif path.name.casefold() == "yuanshen.exe":
            return False
        if path == GAME_LOG:
            game_log = True
        if path == dll:
            dll_file = True
    # After Unity starts, the EXE can disappear from lsof. Require the exact
    # streaming command, bottle-specific open player log and mapped bridge.
    stream_process = command.strip() == STREAM_COMMAND or _starts_with(command, STREAM_MENU)
    live_stream = dll is not None and stream_process and game_log
    return bottle_file and library_file and dll_file and (game_file or live_stream)


def is_arm_game(pid, rows, *, run=None):
    """Require one matching ps row and all three paths from a single bounded lsof."""
    return _check_game(pid, rows, None, run)


def has_touch_bridge(pid, rows, expected_dll, *, run=None):
    """An exact DLL mapping in the same snapshot does not establish initialization."""
    try:
        dll = Path(expected_dll).resolve(strict=True)
        if dll.suffix.lower() != ".dll" or not dll.is_file():
            return False
    except (OSError, RuntimeError, TypeError, ValueError):
        return False
    return _check_game(pid, rows, dll, run)


def _check_game(pid, rows, dll, run):
    if type(pid) is not int or pid <= 0:
        return False
    commands = [cmd for row_pid, cmd in rows if type(row_pid) is int and row_pid == pid]
    if len(commands) != 1 or not isinstance(commands[0], str):
        return False
    command = commands[0]
    if _starts_with(command, OLD_MENU) or not (
        is_candidate(command) or any(_starts_with(command, wine) for wine in WINE_PATHS)
    ):
        return False
    try:
        game = GAME.resolve(strict=True)
        if not game.is_file():
            return False
        result = (run or subprocess.run)(
            ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-Fn"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", timeout=2, check=False,
        )
        return result.returncode == 0 and _matches_files(pid, result.stdout, game, dll, command)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False
