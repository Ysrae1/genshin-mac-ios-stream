"""Install/remove one pre-launch check in CrossOver's external ARM shell menu."""
import os
from pathlib import Path
import plistlib
import shlex
import sys
import tempfile

import desktop_hdr as hdr

DIRECTORY = Path.home() / "Library/Application Support/CrossOver/Bottles" / hdr.BOTTLE / "desktopdata/cxmenu"
MENU = DIRECTORY / "StartMenu.C^5E3A_users_crossover_AppData_Roaming_Microsoft_Windows_Start^2BMenu/YuanShen.lnk"
BACKUP = Path(__file__).resolve().parent / "runtime/desktop-hdr-original.sh"
HEAD = b"#!/bin/sh\n"
ORIGINAL = HEAD + (f'exec "{hdr.engines.wine_path("arm")}" --bottle "{hdr.BOTTLE}" --check --wait-children '
                   '--start "C:/users/crossover/AppData/Roaming/Microsoft/Windows/Start Menu/YuanShen.lnk" "$@"\n').encode()
CALL = shlex.join(["/opt/homebrew/bin/python3", "-B", str(Path(hdr.__file__).resolve()), "--prepare-menu"])
PATCHED = HEAD + (CALL + " || echo 'HDR 检查失败，沿用原设置。' >&2\n").encode() + ORIGINAL[len(HEAD):]


def change(path, backup, enable):
    if path.is_symlink() or not path.is_file() or path.stat().st_uid != os.getuid():
        raise ValueError("菜单路径不符合预期。")
    current = path.read_bytes()
    if current not in (ORIGINAL, PATCHED):
        raise ValueError("菜单内容已变化，保留现有文件。")
    if enable and current == ORIGINAL and not backup.exists():
        backup.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        with backup.open("xb") as output:
            output.write(current)
    if not enable and current == ORIGINAL:
        return
    if backup.is_symlink() or backup.read_bytes() != ORIGINAL:
        raise ValueError("原始菜单备份不匹配。")
    desired = PATCHED if enable else ORIGINAL
    if current == desired:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
        output.write(desired)
        os.fchmod(output.fileno(), path.stat().st_mode & 0o777)
    try:
        if path.is_symlink() or path.read_bytes() != current:
            raise ValueError("菜单已被其他进程修改。")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.argv[1:] not in (["--install-menu"], ["--remove-menu"]):
        sys.exit("desktop_menu.py --install-menu | --remove-menu")
    info = plistlib.loads((hdr.APP / "Contents/Info.plist").read_bytes())
    if (shlex.split(info["CrossOverHelperCommand"]) != [str(MENU)] or MENU.resolve() != MENU
            or info["CXHelperAppBottleName"] != hdr.BOTTLE):
        sys.exit("快捷方式未指向已验证的 ARM 桌面菜单。")
    change(MENU, BACKUP, sys.argv[1] == "--install-menu")
