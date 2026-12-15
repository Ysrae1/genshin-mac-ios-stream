"""Local, closed set of CrossOver installations. No client-provided paths."""
import json
import os
from pathlib import Path
import re
import subprocess

APPS = {"cx25": Path("/Applications/CrossOver 25 for Genshin Impact.app"),
        "arm": Path("/Applications/CrossOver Preview 20261211.app")}
BOTTLES = {"cx25": "Genshin-CX25", "arm": "Genshin-CX25-arm"}
PREFERENCE = "macos/runtime/stream-engine.json"


def wine_path(engine):
    return APPS[engine] / "Contents/SharedSupport/CrossOver/bin/wine"


def bottle(engine):
    return BOTTLES[engine]


ARM_REG = [str(wine_path("arm")), "--bottle", bottle("arm"), "--no-update", "reg.exe"]
HDR_KEY = r"HKCU\Software\miHoYo\原神"
HDR_VALUE = "WINDOWS_HDR_ON_h3132281285"


def read_hdr():
    result = subprocess.run(ARM_REG + ["query", HDR_KEY, "/v", HDR_VALUE], capture_output=True,
                            timeout=10, check=True)
    matches = re.findall(rb"(?im)^\s*" + HDR_VALUE.encode() + rb"\s+REG_DWORD\s+0x0*([01])\s*$",
                         result.stdout)
    if len(matches) != 1:
        raise ValueError("无法确认原神的 HDR 开关。")
    return int(matches[0])


def write_hdr(value):
    subprocess.run(ARM_REG + ["add", HDR_KEY, "/v", HDR_VALUE, "/t", "REG_DWORD", "/d", str(value), "/f"],
                   capture_output=True, timeout=10, check=True)
    if read_hdr() != value:
        raise ValueError("HDR 开关读回不一致。")


def enable_arm_hdr(busy):
    """Cold starts only. Do not edit GENERAL_DATA or touch a game that raced the query."""
    if not busy() and read_hdr() == 0 and not busy():
        write_hdr(1)


def selected(bridge):
    try:
        raw = (bridge / PREFERENCE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return "cx25"
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get("engine") not in tuple(APPS):
        raise ValueError("invalid engine")
    return value["engine"]


def arm_preflight():
    directory = Path.home() / "Library/Application Support/CrossOver/Bottles" / bottle("arm")
    config = (directory / "cxbottle.conf").read_text(encoding="utf-8")
    for key, value in (("WineArch", "arm64"), ("CX_X86_EMULATOR", "crossarch")):
        if re.findall(rf'(?m)^"{key}"\s*=\s*"([^"]+)"', config) != [value]:
            raise ValueError("ARM 容器须设为 arm64 和 CrossArch。")
    if not (directory / "dosdevices/d:/Genshin Impact Game/YuanShen.exe").is_file():
        raise ValueError("ARM 容器无法访问 D 盘上的原神，请确认游戏盘已挂载。")


def user_processes():
    result = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,uid=,command="],
                            capture_output=True, text=True, errors="replace", timeout=2,
                            check=True, env={**os.environ, "LC_ALL": "en_US.UTF-8"})
    rows = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) == 3 and int(fields[1]) == os.getuid():
            rows.append((int(fields[0]), fields[2]))
    return rows
