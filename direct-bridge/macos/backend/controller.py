#!/usr/bin/env python3
"""Native host JSONL controller. No game, input, display or network configuration changes."""
import argparse
import ctypes
import datetime
import errno
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import queue
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from startup import arm_identity, engine as engines
sys.path.pop(0)

STATES = {"waiting_game", "needs_calibration", "ready", "starting", "pairing", "connected", "error", "stopped"}
FRAME_KEYS = ("x", "y", "width", "height")
PRIVATE_LAN = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
ALLOWED_HOSTS = PRIVATE_LAN + tuple(map(ipaddress.IPv4Network, ("169.254.0.0/16", "127.0.0.0/8")))


class Invalid(Exception):
    pass


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def timestamp(value):
    if number(value):
        return float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.timestamp()
        except ValueError:
            pass
    raise Invalid("校准时间无效，请重新测量当前窗口。")


def host_address(value):
    try:
        address = ipaddress.IPv4Address(value)
        if any(address in network for network in ALLOWED_HOSTS):
            return str(address)
    except (ValueError, TypeError):
        pass
    raise Invalid("请在校准配置中提供已有的 Mac 局域网 IPv4。")


def bindable_host(host):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        try:
            listener.bind((host, 0))
        except OSError as error:
            if error.errno == errno.EADDRNOTAVAIL:
                return False
            raise Invalid("无法验证 Mac 的串流监听地址。") from None
    return True


def private_lan_interfaces(output):
    for block in re.split(r"(?m)(?=^\S+: flags=)", output):
        header, _, details = block.partition("\n")
        match = re.match(r"en\d+: flags=[0-9a-fA-F]+<([^>]+)>", header)
        if not match or "UP" not in match[1].split(",") or re.search(r"(?m)^\s+status: inactive$", details):
            continue
        for address, mask in re.findall(r"(?m)^\s+inet (\S+) netmask (0x[0-9a-fA-F]+)\b", details):
            interface = ipaddress.IPv4Interface((address, str(ipaddress.IPv4Address(int(mask, 16)))))
            if any(interface.ip in network for network in PRIVATE_LAN):
                yield interface


def frame(value):
    if (not isinstance(value, dict) or any(not number(value.get(k)) for k in FRAME_KEYS)
            or value["width"] <= 0 or value["height"] <= 0):
        raise Invalid("窗口外框数据无效，请重新校准。")
    return {k: value[k] for k in FRAME_KEYS}


def select_window(windows, *, arm_pid=None):
    if not isinstance(windows, list):
        raise Invalid("无法读取当前游戏窗口。")
    matches = [w for w in windows if isinstance(w, dict) and w.get("title") == "原神"
               and (w.get("application") == "YuanShen.exe" if arm_pid is None else w.get("pid") == arm_pid)]
    if not matches:
        return None
    if len(matches) != 1:
        raise Invalid("发现多个原神窗口，请保留一个窗口后刷新。")
    window = matches[0]
    if window.get("on_screen") is not True:
        return None
    if any(type(window.get(k)) is not int or window[k] <= 0 for k in ("window_id", "pid")):
        raise Invalid("无法确认原神窗口身份。")
    return {"window_id": window["window_id"], "pid": window["pid"], "frame_points": frame(window.get("frame_points"))}


def same_window_geometry(expected, current):
    """Window-relative crop and per-frame Win32 origins survive translation."""
    if not isinstance(expected, dict) or not isinstance(current, dict):
        return False
    if any(type(expected.get(k)) is not int or type(current.get(k)) is not int
           or expected[k] != current[k] for k in ("window_id", "pid")):
        return False
    before, after = frame(expected.get("frame_points")), frame(current.get("frame_points"))
    return all(before[k] == after[k] for k in ("width", "height"))


def validate_calibration(calibration, window, now, fresh=True):
    if not isinstance(calibration, dict):
        raise Invalid("当前窗口尚未校准，请完成客户区测量后刷新。")
    if not same_window_geometry(calibration, window):
        raise Invalid("原神窗口身份或尺寸已改变，请重新校准。")
    measured = timestamp(calibration.get("measured_at"))
    # Age cannot establish whether this same window's client geometry changed.
    # Keep the original measurement as provenance; never renew it on refresh.
    # Accept the former fresh argument for existing diagnostic callers.
    if measured <= 0 or measured > now + 5:
        raise Invalid("校准时间无效，请重新测量当前窗口。")
    rect = calibration.get("client_rect")
    if isinstance(rect, dict):
        rect = [rect.get(k) for k in FRAME_KEYS]
    if (not isinstance(rect, (list, tuple)) or len(rect) != 4 or not all(number(v) for v in rect)
            or not (0 <= rect[0] < 1 and 0 <= rect[1] < 1 and 0 < rect[2] <= 1 and 0 < rect[3] <= 1)
            or rect[0] + rect[2] > 1 or rect[1] + rect[3] > 1):
        raise Invalid("客户区裁切无效，请重新校准。")
    if any(type(calibration.get(k)) is not int or not 1 <= calibration[k] <= 16384
           for k in ("client_width", "client_height")):
        raise Invalid("客户区像素尺寸无效，请重新校准。")
    return {**calibration, "client_rect": list(rect), "measured_at": measured}


def measured_borderless_calibration(window, measured, previous, now):
    """Accept a whole-window crop only after independent Win32 client measurement.

    Codex, 2026-11-07: a new -popupwindow launch has no title-bar inset. Never
    infer this from the launch argument or from a Mac window's size alone.
    """
    if not isinstance(measured, dict) or not isinstance(previous, dict):
        raise Invalid("无边框客户区测量不可用。")
    if (measured.get("schema") != 1 or measured.get("matches") != 1
            or measured.get("image_basename") != "YuanShen.exe"
            or measured.get("class_name") != "UnityWndClass"
            or measured.get("visible") is not True or measured.get("minimized") is not False
            or type(measured.get("pid")) is not int or measured["pid"] <= 0):
        raise Invalid("不能唯一确认无边框游戏窗口。")
    style, exstyle = measured.get("style"), measured.get("exstyle")
    # WS_CAPTION/THICKFRAME/CHILD and all nonclient edge styles must be absent.
    if (type(style) is not int or type(exstyle) is not int
            or style & (0x00c00000 | 0x00040000 | 0x40000000)
            or exstyle & (0x00000001 | 0x00000100 | 0x00000200 | 0x00020000)):
        raise Invalid("游戏窗口仍有标题栏或边框。")
    outer, client, origin = (measured.get(k) for k in ("frame", "client", "client_origin"))
    for values, count in ((outer, 4), (client, 4), (origin, 2)):
        if (not isinstance(values, list) or len(values) != count
                or any(type(v) is not int for v in values)):
            raise Invalid("Windows 客户区测量格式无效。")
    width, height = client[2:]
    if (client[:2] != [0, 0] or not 1 <= width <= 16384 or not 1 <= height <= 16384
            or outer != [origin[0], origin[1], origin[0] + width, origin[1] + height]):
        raise Invalid("窗口外框与客户区不重合。")
    mac = frame(window.get("frame_points"))
    # Match dimensions AND origin across the two APIs; no title-based identity
    # guess, arbitrary scale fit, or stale geometry reuse. Unsupported mappings
    # remain explicitly uncalibrated.
    if not any(all(abs(a - b * scale) <= 1 for a, b in zip(
            [origin[0], origin[1], width, height],
            [mac["x"], mac["y"], mac["width"], mac["height"]])) for scale in (1, 2)):
        raise Invalid("Mac 与 Windows 的无边框窗口位置或尺寸不一致。")
    result = {**window, "client_rect": [0, 0, 1, 1], "client_width": width,
              "client_height": height, "measured_at": now,
              "host": host_address(previous.get("host")),
              "measurement": "win32_borderless_client_and_mac_frame",
              "windows_pid": measured["pid"], "windows_hwnd": measured.get("hwnd")}
    return validate_calibration(result, window, now)


def safe_capture_stderr(stderr):
    """Classify helper failures without retaining arbitrary diagnostic text."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    if not isinstance(stderr, str) or not stderr.strip():
        return "stderr_empty"
    text = stderr[-16384:]
    messages = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("event") == "error" and isinstance(item.get("message"), str):
            messages.append(item["message"])
    for message in messages:
        if message.startswith("Screen Recording permission missing; use --request-permission explicitly"):
            return "screen_recording_preflight_false"
    # NSError descriptions may contain filenames, devices and userInfo. Retain
    # only known framework domains plus their numeric codes, never that text.
    domains = {"com.apple.ScreenCaptureKit.SCStreamErrorDomain", "SCStreamErrorDomain",
               "NSCocoaErrorDomain", "NSPOSIXErrorDomain", "NSOSStatusErrorDomain", "NSMachErrorDomain"}
    for message in messages:
        match = re.search(r"(?:Error )?Domain=([^\s]+)\s+Code=(-?[0-9]{1,10})(?:\s|$)", message)
        if match and match[1] in domains:
            return f"{match[1]} Code={int(match[2])}"
    for marker, summary in (("Library not loaded:", "dynamic_library_load_failed"),
                            ("Symbol not found:", "dynamic_symbol_missing"),
                            ("code signature invalid", "code_signature_invalid"),
                            ("Library Validation", "library_validation_error"),
                            ("Operation not permitted", "operation_not_permitted")):
        if marker in text:
            return summary
    return "helper_error_details_redacted" if messages else "unrecognized_stderr_redacted"


def game_window(runtime):
    windows = runtime.windows()
    if getattr(runtime, "engine", "cx25") != "arm":
        return select_window(windows)
    # Menu Helper arm64 may own the window. Verify the actual process before
    # accepting an alternate ScreenCaptureKit owner name.
    if not isinstance(windows, list):
        raise Invalid("无法读取当前游戏窗口。")
    targets = [w for w in windows if isinstance(w, dict) and w.get("title") == "原神"]
    if not targets:
        return None
    if len(targets) != 1 or not runtime.verified_arm_pid(targets[0].get("pid")):
        raise Invalid("未确认唯一的 ARM 原神与触控组件。请退出手动打开的游戏，再从串流主机启动。")
    return select_window(windows, arm_pid=targets[0]["pid"])


def previous_calibration(runtime):
    if getattr(runtime, "engine", "cx25") == "arm":
        saved = runtime.read("macos/runtime/calibration-arm.json")
        if isinstance(saved, dict) and saved.get("engine") == "arm":
            return saved
        # Share the address only. A CX25 window is never an ARM calibration.
        old = runtime.read("macos/runtime/calibration.json")
        return {"host": old.get("host")} if isinstance(old, dict) else None
    return runtime.read("macos/runtime/calibration.json")


class Runtime:
    def __init__(self, workspace, engine=None):
        self.workspace = workspace
        self.bridge = workspace / "direct-bridge"
        self._engine = engine
        self.prepare = self.bridge / "session/prepare.py"
        self.server = self.bridge / "phone/server.py"
        self.capture = self.bridge / "video/capture/build-native/GameStreamCapture.app/Contents/MacOS/GameStreamCapture"
        self.screen_capture_preflight = None
        self.usb_progress = None

    @property
    def engine(self):
        try:
            return self._engine if self._engine is not None else engines.selected(self.bridge)
        except (OSError, ValueError):
            raise Invalid("串流版本配置损坏，请重新选择 ARM 或 CX25。") from None

    def verified_arm_pid(self, pid):
        dll = self.bridge / "research/background-input/focus-filter/build/TouchBridgeGame.dll"
        try:
            return arm_identity.has_touch_bridge(pid, engines.user_processes(), dll)
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    def launch_host(self, address, *, auto_rebind):
        if bindable_host(address):
            return address
        previous = ipaddress.IPv4Address(address)
        if not auto_rebind or previous.is_loopback or previous.is_link_local:
            raise Invalid("指定的串流监听地址已不在这台 Mac 上。")
        try:
            output = subprocess.check_output(["/sbin/ifconfig", "-a"], text=True, timeout=2)
            candidates = [item for item in private_lan_interfaces(output) if bindable_host(str(item.ip))]
        except (OSError, ValueError, subprocess.SubprocessError):
            raise Invalid("无法读取 Mac 当前的局域网地址。") from None
        preferred = {item.ip for item in candidates if previous in item.network}
        addresses = preferred or {item.ip for item in candidates}
        if len(addresses) == 1:
            return str(next(iter(addresses)))
        if not addresses:
            raise Invalid("之前的串流地址已失效，Mac 当前没有可用的局域网 IPv4。")
        raise Invalid("之前的串流地址已失效，Mac 有多个可用的局域网地址，请确认要使用的网络。")

    def record_screen_capture_preflight(self, ui_sample=None, *, ui_source="ui_refresh_command"):
        """Compare existing access in each process; never request, list or capture."""
        # A refresh must carry a fresh UI sample. Missing/invalid data is unknown,
        # never the stale launch environment and never permission for this process.
        comparison = {"ui": ui_sample if type(ui_sample) is bool else None,
                      "ui_source": ui_source,
                      "controller": None, "helper": None}
        try:
            core_graphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            preflight = core_graphics.CGPreflightScreenCaptureAccess
            preflight.argtypes = []
            preflight.restype = ctypes.c_bool
            comparison["controller"] = bool(preflight())
        except (OSError, AttributeError):
            comparison["controller_error"] = "coregraphics_preflight_unavailable"
        try:
            result = subprocess.run([str(self.capture), "--preflight"], capture_output=True,
                                    timeout=4, check=False, text=True)
            value = json.loads(result.stdout)
            granted = value.get("screen_recording") if isinstance(value, dict) else None
            if type(granted) is bool and result.returncode == (0 if granted else 77):
                comparison["helper"] = granted
            else:
                comparison["helper_error"] = "unexpected_preflight_result"
        except subprocess.TimeoutExpired:
            comparison["helper_error"] = "preflight_timeout"
        except OSError:
            comparison["helper_error"] = "preflight_launch_failed"
        except ValueError:
            comparison["helper_error"] = "invalid_preflight_json"
        self.screen_capture_preflight = comparison
        self.write_private_diagnostic("last-window-enumeration-error.json",
            {"type": "ScreenCapturePreflightComparison", "code": None, "stderr_summary": "preflight_only"})

    def windows(self):
        try:
            result = subprocess.run([str(self.capture), "--list-windows"], capture_output=True,
                                    timeout=4, check=False, text=True)
        except subprocess.TimeoutExpired as error:
            self.write_private_diagnostic("last-window-enumeration-error.json",
                {"type": "TimeoutExpired", "code": None, "stderr_summary": safe_capture_stderr(error.stderr)})
            raise Invalid("窗口枚举超过 4 秒，已保存脱敏诊断；尚未确认原因。") from None
        except OSError as error:
            code = error.errno if type(error.errno) is int else None
            self.write_private_diagnostic("last-window-enumeration-error.json",
                {"type": type(error).__name__, "code": code, "stderr_summary": "helper_launch_failed"})
            raise Invalid("窗口枚举器未能启动，已保存脱敏诊断；尚未确认原因。") from None
        if result.returncode:
            self.write_private_diagnostic("last-window-enumeration-error.json",
                {"type": "CaptureHelperExit", "code": result.returncode,
                 "stderr_summary": safe_capture_stderr(result.stderr)})
            raise Invalid("窗口枚举失败，已保存脱敏诊断；尚未确认是权限、加载还是系统错误。")
        try:
            value = json.loads(result.stdout)
        except ValueError as error:
            self.write_private_diagnostic("last-window-enumeration-error.json",
                {"type": type(error).__name__, "code": None, "stderr_summary": "window_list_invalid_json"})
            raise Invalid("窗口枚举结果格式错误，已保存脱敏诊断。") from None
        return value

    def read(self, relative):
        try:
            path = self.bridge / relative
            if path.stat().st_size > 65536:
                return None
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return None

    def game_processes(self):
        """Read process existence only; never enumerate capturable windows."""
        try:
            if self.engine == "arm":
                return [(pid, "game") for pid, command in engines.user_processes()
                        if arm_identity.is_candidate(command)]
            result = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,uid=,command="],
                                    capture_output=True, text=True, timeout=2, check=False,
                                    env={**os.environ, "LC_ALL": "en_US.UTF-8"})
            if result.returncode:
                raise ValueError()
            games = []
            for line in result.stdout.splitlines():
                parts = line.strip().split(None, 2)
                if (len(parts) == 3 and int(parts[1]) == os.getuid()
                        and re.search(r"(?:^|[/\\\s])YuanShen[.]exe(?:[\s\"']|$)", parts[2], re.I)):
                    games.append((int(parts[0]), "game"))
            return games
        except (OSError, ValueError, subprocess.SubprocessError):
            raise Invalid("游戏进程状态暂不可确认；未请求屏幕录制权限。") from None

    def measure_borderless(self, window, previous, now):
        """Read-only fallback for a newly created, independently measured window."""
        probe = self.bridge / "launcher/window-geometry/window-geometry.exe"
        engine = self.engine
        wine = engines.wine_path(engine)
        if not probe.is_file() or not wine.is_file():
            raise Invalid("无边框客户区测量工具不可用。")
        try:
            result = subprocess.run([str(wine), "--bottle", engines.bottle(engine), "--no-update", str(probe)],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
                env={**os.environ, "WINEDEBUG": "-all"})
            if result.returncode:
                raise Invalid("未测到唯一的无边框游戏窗口。")
            measured = json.loads(result.stdout)
            current = game_window(self)
            if current != window or self.engine != engine:
                raise Invalid("测量期间窗口发生变化，请刷新。")
            calibration = measured_borderless_calibration(current, measured, previous, now)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise Invalid("无边框客户区测量失败；保留原校准记录。") from None
        if engine == "arm":
            calibration["engine"] = "arm"
        self.write_private_diagnostic("calibration-arm.json" if engine == "arm" else "calibration.json", calibration)
        return calibration

    def spawn(self, calibration, host, seconds):
        rect = ",".join(format(v, ".17g") for v in calibration["client_rect"])
        command = [sys.executable, str(self.prepare), "--window-id", str(calibration["window_id"]),
                   "--client-rect", rect, "--host", host, "--seconds", str(seconds),
                   "--width", str(min(3840, max(320, calibration["client_width"]))), "--fps", "60",
                   "--video-bitrate", "40000000"]
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)

    def identity(self, pid):
        if type(pid) is not int or pid <= 0:
            return None
        try:
            result = subprocess.run(["/bin/ps", "-ww", "-p", str(pid), "-o", "ppid=,pgid=,lstart=,command="],
                                    capture_output=True, text=True, timeout=1, check=False,
                                    env={**os.environ, "LC_ALL": "en_US.UTF-8"})
            parts = result.stdout.strip().split(None, 7)
            if result.returncode or len(parts) != 8:
                return None
            parent, group = int(parts[0]), int(parts[1])
            birth, command = " ".join(parts[2:7]), parts[7]
            executable, separator, arguments = command.partition(" ")
            if (not separator or not re.fullmatch(r"(?:Python|python(?:[0-9]+(?:\.[0-9]+)?)?)", Path(executable).name)
                    or not arguments.startswith(str(self.server) + " ")):
                return None
            return (pid, parent, group, birth, command)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None

    def status(self, host, port, token):
        connection = http.client.HTTPConnection(host, port, timeout=1)
        try:
            connection.request("GET", "/status", headers={"X-Session-Token": token})
            response = connection.getresponse()
            body = response.read(65537)
            if response.status != 200 or len(body) > 65536:
                raise Invalid("主机状态暂不可用。")
            value = json.loads(body)
            if not isinstance(value, dict):
                raise Invalid("主机状态格式无效。")
            return value
        except (OSError, ValueError, http.client.HTTPException) as error:
            self.record_status_error(error)
            raise Invalid("主机暂未响应，可能受到系统本地网络访问权限限制；请查看系统授权提示后刷新。原因尚未确认。") from None
        finally:
            connection.close()

    def channel_processes(self):
        """Read process provenance only; never publish commands or identifiers."""
        try:
            # Keep English start dates and literal Unicode workspace paths. The
            # plain C locale makes macOS ps escape those paths, breaking identity.
            result = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,ppid=,lstart=,command="],
                                    capture_output=True, text=True, timeout=1, check=False,
                                    env={**os.environ, "LC_ALL": "en_US.UTF-8"})
            if result.returncode:
                return {}
            processes = {}
            for line in result.stdout.splitlines():
                parts = line.strip().split(None, 7)
                if len(parts) != 8:
                    continue
                try:
                    birth = datetime.datetime.strptime(" ".join(parts[2:7]), "%a %b %d %H:%M:%S %Y").timestamp()
                    processes[int(parts[0])] = (int(parts[1]), birth, parts[7])
                except ValueError:
                    continue
            return processes
        except (OSError, subprocess.TimeoutExpired):
            return {}

    @staticmethod
    def python_script(command, script):
        executable, separator, arguments = command.partition(" ")
        return bool(separator and re.fullmatch(r"(?:Python|python(?:[0-9]+(?:\.[0-9]+)?)?)", Path(executable).name)
                    and arguments.startswith(str(script) + " "))

    def channels(self, server, connection, host, now):
        """Associate helper files with this live server, its prepare and helpers.

        Nearby emits events rather than heartbeats: an old ready event is usable
        only while that exact helper remains alive. USB additionally has a 1 Hz
        heartbeat. Neither path evidence nor historical byte totals prove media
        is flowing now.
        """
        unavailable = lambda message: {"state": "unavailable", "message": message}
        result = {"lan": {"state": "ready", "message": "扫码或粘贴本次链接连接。"},
                  "nearby": unavailable("未确认本次附近助手。"),
                  "usb": unavailable("未确认本次 USB 助手。")}
        if host.startswith("127."):
            result["lan"] = unavailable("当前地址仅供此 Mac 使用。")
        meta = self.read("phone/session.json")
        if (not server or not isinstance(meta, dict) or meta.get("pid") != server[0]
                or meta.get("host") != host or meta.get("port") != connection["port"]
                or meta.get("token") != connection["token"] or meta.get("mode") != "game"
                or not number(meta.get("expires_at")) or not now < meta["expires_at"] <= now + 3600):
            self.usb_progress = None
            return result
        processes = self.channel_processes()
        live_server = processes.get(server[0])
        parent = processes.get(server[1])
        try:
            server_birth = datetime.datetime.strptime(server[3], "%a %b %d %H:%M:%S %Y").timestamp()
        except (ValueError, TypeError):
            server_birth = None
        if (not live_server or live_server[0] != server[1]
                or live_server[1] != server_birth or live_server[2] != server[4] or not parent
                or not self.python_script(parent[2], self.prepare)
                or parent[1] > live_server[1]):
            self.usb_progress = None
            return result
        if re.search(r"(?:^|\s)--lan-only(?:\s|$)", parent[2]):
            self.usb_progress = None
            for name in ("nearby", "usb"):
                result[name] = unavailable("本次以仅局域网模式启动。")
            return result
        for name in ("nearby", "usb"):
            path = self.bridge / "runtime/transports" / (name + ".json")
            suffix = f"--session-file {self.bridge / 'phone/session.json'}"
            suffix += f" --status-file {path}"
            script = self.bridge / ("transports/peer/build/peer-host" if name == "nearby" else
                                    "transports/usb/coredevice/usb_standby.py")
            candidates = [(pid, process) for pid, process in processes.items()
                          if process[0] == server[1] and process[1] >= live_server[1]
                          and (process[2] == f"{script} {suffix}" if name == "nearby" else
                               self.python_script(process[2], script)
                               and process[2].partition(" ")[2] == f"{script} {suffix}")]
            if len(candidates) != 1:
                if name == "usb": self.usb_progress = None
                continue
            pid, process = candidates[0]
            value = self.read(f"runtime/transports/{name}.json")
            if (not isinstance(value, dict) or not number(value.get("updated_at"))
                    or not process[1] <= value["updated_at"] <= now + 2
                    or (name == "usb" and now - value["updated_at"] > 5)):
                result[name] = unavailable("状态尚未发布或已过期，等待更新。")
                if name == "usb": self.usb_progress = None
                continue
            if name == "nearby":
                if value.get("event") == "stopped":
                    result[name] = {"state": "error", "message": "附近助手已停止。"}
                elif value.get("ready") is True:
                    result[name] = {"state": "ready", "message": "在 iPhone 选择附近主机；允许系统选择点对点路径。"}
                else:
                    result[name] = {"state": "waiting", "message": "正在准备附近主机发现。"}
                continue
            state = value.get("state")
            counters = [value.get(key, 0) for key in ("authenticated_sockets", "active_sockets", "stream_bytes")]
            if (value.get("transport") != "coredevice-usb" or value.get("production") is not True
                    or any(type(value.get(key)) is not int or value[key] != expected
                           for key, expected in (("pid", pid), ("helper_pid", pid), ("session_pid", server[0])))
                    or any(type(count) is not int or count < 0 for count in counters)
                    or state not in ("standby", "waiting_phone", "connected", "transmitting", "stopped")
                    or (state in ("connected", "transmitting") and
                        (not counters[0] or not counters[1] or value.get("stop_reason")))):
                result[name] = {"state": "error", "message": "USB 助手已停止或状态无效。"}
                self.usb_progress = None
            elif state == "stopped" or value.get("error") == "ambiguous_wired_devices":
                result[name] = {"state": "error", "message": "USB 助手已停止。" if state == "stopped" else "检测到多台 USB 设备，请只连接目标 iPhone。"}
                self.usb_progress = None
            elif state in ("standby", "waiting_phone"):
                result[name] = {"state": "waiting", "message": "请用 USB 连接 iPhone 并在串流 App 选择 USB。"}
                self.usb_progress = None
            else:
                key = (server[0], connection["token"], pid, process[1])
                previous = self.usb_progress
                flowing_at = None
                if previous and previous[0] == key and counters[2] >= previous[1]:
                    flowing_at = value["updated_at"] if counters[2] > previous[1] else previous[2]
                self.usb_progress = (key, counters[2], flowing_at)
                flowing = flowing_at is not None and now - flowing_at <= 3
                result[name] = {"state": "connected", "message": "已认证连接，正在传输影音。" if flowing else "已认证连接，等待影音数据。"}
        return result

    def record_status_error(self, error):
        # Never serialize the exception text/args/strerror: they may contain
        # endpoint addresses, URLs or credentials. Only OS errno descriptions
        # and fixed fallback text may enter this local diagnostic.
        code = getattr(error, "errno", None)
        code = code if type(code) is int and 0 <= code <= 4095 else None
        description = (os.strerror(code) if code is not None
                       else "Status request timed out" if isinstance(error, TimeoutError)
                       else "Invalid status response" if isinstance(error, ValueError)
                       else "HTTP status request failed")
        diagnostic = {"type": type(error).__name__, "errno": code, "message": description}
        self.write_private_diagnostic("last-status-error.json", diagnostic)

    def write_private_diagnostic(self, filename, diagnostic):
        if filename == "last-window-enumeration-error.json" and self.screen_capture_preflight is not None:
            diagnostic = {**diagnostic, "screen_capture_preflight": dict(self.screen_capture_preflight)}
        directory = self.bridge / "macos/runtime"
        temporary = None
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".diagnostic-",
                                             dir=directory, delete=False) as output:
                temporary = Path(output.name)
                os.fchmod(output.fileno(), 0o600)
                json.dump(diagnostic, output, ensure_ascii=False)
                output.write("\n")
            os.replace(temporary, directory / filename)
        except OSError:
            # Diagnostics must not replace the original status failure.
            pass
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def stop(self, process, owned_server):
        # Prepare owns another session containing server/capture; first let its
        # existing finally block clean that session normally.
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        if owned_server:
            current = self.identity(owned_server[0])
            # Parent may become init after prepare exits; PID/group/birth/command
            # must still equal the previously proven direct child.
            if current and (current[0], *current[2:]) == (owned_server[0], *owned_server[2:]):
                try:
                    os.killpg(current[2], signal.SIGTERM)
                    time.sleep(0.15)
                    remaining = self.identity(current[0])
                    if remaining and (remaining[0], *remaining[2:]) == (current[0], *current[2:]):
                        os.killpg(current[2], signal.SIGKILL)
                except ProcessLookupError:
                    pass


class Controller:
    def __init__(self, runtime, emit, clock=time.time, *, passive_status=False):
        self.runtime, self.emit, self.clock = runtime, emit, clock
        self.passive_status = passive_status
        self.process = self.owned_server = self.calibration = None
        self.connection = None
        self.window = None
        self.host = None
        self.started_at = 0
        self.last_geometry = 0
        self.failures = 0
        self.last = None
        self.external = None
        self.last_status = 0
        self.emission_count = 0

    def output(self, state, message, **extra):
        assert state in STATES
        result = {"state": state, "message": message}
        if self.window:
            result["game_title"] = "原神"
        if self.calibration:
            result["resolution"] = f"{self.calibration['client_width']} × {self.calibration['client_height']}"
        result.update(extra)
        if self.external:
            result["external_owner"] = True
        if result != self.last:
            self.last = result
            self.emission_count += 1
            self.emit(result)

    def inspect(self):
        self.window = game_window(self.runtime)
        if not self.window:
            self.calibration = None
            self.output("waiting_game", "请先打开原神，保持游戏窗口可见。")
            return False
        try:
            previous = previous_calibration(self.runtime)
            try:
                self.calibration = validate_calibration(previous, self.window, self.clock())
            except Invalid:
                if not hasattr(self.runtime, "measure_borderless"):
                    raise
                self.calibration = self.runtime.measure_borderless(self.window, previous, self.clock())
        except Invalid as error:
            self.calibration = None
            self.output("needs_calibration", str(error))
            return False
        return True

    def refresh_passive(self):
        """Observe a live process/session without ScreenCaptureKit or new geometry."""
        self.external = self.connection = self.window = self.calibration = None
        try:
            games = {pid for pid, kind in self.runtime.game_processes() if kind == "game"}
            if not games:
                self.output("waiting_game", "原神尚未运行。")
                return
            previous = previous_calibration(self.runtime)
            if not isinstance(previous, dict) or previous.get("pid") not in games:
                self.output("needs_calibration", "游戏进程已运行；启动或点击刷新时检查窗口。", game_title="原神")
                return
            window = {"window_id": previous.get("window_id"), "pid": previous["pid"],
                      "frame_points": frame(previous.get("frame_points"))}
            # This is saved geometry, used only to authenticate an already running
            # session. It never authorizes a new capture or proves fresh geometry.
            self.calibration = validate_calibration(previous, window, self.clock())
            self.window = window
            if not self.attach_external():
                self.output("needs_calibration", "游戏进程已运行；启动或点击刷新时检查窗口。")
        except Invalid as error:
            self.connection = self.external = None
            self.output("error", str(error))

    def refresh(self):
        if self.process or self.external:
            self.tick(force_geometry=True)
            return
        try:
            if self.inspect():
                if not self.attach_external():
                    self.output("ready", "原神窗口已校准，可以生成配对链接。")
        except Invalid as error:
            self.output("error", str(error))

    def start(self, command):
        if self.process or self.external:
            self.tick(force_geometry=True)
            return
        try:
            if not self.inspect():
                return
            if self.attach_external():
                return
            requested = host_address(command.get("host", self.calibration.get("host", "127.0.0.1")))
            self.host = self.runtime.launch_host(requested, auto_rebind="host" not in command)
            seconds = command.get("seconds", 600)
            if not number(seconds) or not 1 <= seconds <= 3600:
                raise Invalid("会话时限须为 1–3600 秒。")
            self.output("starting", "正在启动原生串流主机…")
            self.process = self.runtime.spawn(self.calibration, self.host, seconds)
            self.started_at = self.last_geometry = self.clock()
            self.connection = self.owned_server = None
            self.failures = 0
        except (Invalid, OSError) as error:
            self.output("error", str(error) if isinstance(error, Invalid) else "无法启动串流入口，请检查本地文件。")

    def validate_connection(self):
        meta = self.runtime.read("phone/session.json")
        link = self.runtime.read("session/connection.private.json")
        if not isinstance(meta, dict) or not isinstance(link, dict):
            return None
        identity = self.runtime.identity(meta.get("pid"))
        if not identity or identity[1] != self.process.pid or identity[2] != identity[0]:
            return None
        self.owned_server = identity
        if (link.get("pid") != identity[0] or meta.get("host") != self.host or meta.get("mode") != "game"
                or not number(meta.get("expires_at")) or meta["expires_at"] <= self.clock()
                or meta["expires_at"] > self.clock() + 3600
                or type(meta.get("port")) is not int or not 1 <= meta["port"] <= 65535
                or not isinstance(meta.get("token"), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", meta["token"])):
            return None
        expected = f"http://{self.host}:{meta['port']}/#token={meta['token']}"
        if link.get("url") != expected:
            return None
        return {"url": expected, "expires_at": meta["expires_at"], "port": meta["port"], "token": meta["token"]}

    def attach_external(self):
        meta = self.runtime.read("phone/session.json")
        if not isinstance(meta, dict):
            return False
        identity = self.runtime.identity(meta.get("pid"))
        if not identity:
            return False
        if (meta.get("mode") != "game" or not number(meta.get("expires_at"))
                or not self.clock() < meta["expires_at"] <= self.clock() + 3600
                or type(meta.get("port")) is not int or not 1 <= meta["port"] <= 65535
                or not isinstance(meta.get("token"), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", meta["token"])):
            raise Invalid("已有主机的会话无法验证，不会接管该服务。")
        host = host_address(meta.get("host"))
        saved_host = self.calibration.get("host", host)
        if saved_host != host and self.runtime.launch_host(host_address(saved_host), auto_rebind=True) != host:
            raise Invalid("已有主机与校准地址不匹配，不会接管该服务。")
        connection = {"url": f"http://{host}:{meta['port']}/#token={meta['token']}",
                      "expires_at": meta["expires_at"], "port": meta["port"], "token": meta["token"]}
        self.host, self.external = host, identity
        try:
            self.display_connection(connection)
            self.connection = connection
            self.last_geometry = self.clock()
            return True
        except Invalid:
            self.external = None
            raise

    def display_connection(self, connection):
        status = self.runtime.status(self.host, connection["port"], connection["token"])
        native = status.get("native_video")
        if (not isinstance(native, dict) or native.get("window_id") != self.window["window_id"]
                or native.get("client_rect_source") != "configured"
                or native.get("client_rect_normalized") != dict(zip(FRAME_KEYS, self.calibration["client_rect"]))
                or status.get("mode") != "game" or type(status.get("running")) is not bool):
            raise Invalid("主机窗口或客户区状态不匹配，已停止配对。")
        self.failures = 0
        stats = {k: native[k] for k in ("state", "width", "height", "bitrate", "frames_received", "frames_sent",
                 "frames_dropped", "audio_packets_received", "audio_packets_sent", "audio_packets_dropped") if k in native}
        connected = (status["running"] and native.get("active") is True
                     and number(native.get("frames_received")) and native["frames_received"] > 0)
        message = "客户端已连接，正在串流。" if connected else "请在 iPhone App 选择局域网、附近主机或 USB 连接。"
        if self.host.startswith("127."):
            message = "当前链接仅供此 Mac 使用；手机配对需配置已有的 Mac 局域网 IPv4。"
        if self.external:
            message += " 这是已运行的外部主机，此 App 只读显示，不接管或停止它。"
        if status.get("renew_on_activity") is True:
            idle = status.get("idle_timeout_seconds")
            if not number(idle) or not 1 <= idle <= 3600:
                raise Invalid("主机会话空闲期限无效。")
            message += f" 有效连接期间自动续期；断开后最多 {idle:g} 秒关闭配对。"
        if "expires_at" in status:
            if not number(status["expires_at"]) or not self.clock() < status["expires_at"] <= self.clock() + 3600:
                raise Invalid("主机会话到期时间无效。")
            connection["expires_at"] = status["expires_at"]
        self.output("connected" if connected else "pairing", message, url=connection["url"],
                    expires_at=connection["expires_at"], stats=stats,
                    channels=self.runtime.channels(self.external or self.owned_server, connection, self.host, self.clock()))

    def tick(self, force_geometry=False):
        if self.passive_status and not force_geometry and not self.process:
            if self.clock() - self.last_status >= 1:
                self.last_status = self.clock()
                self.refresh_passive()
            return
        if not self.process and not self.external:
            return
        if not force_geometry and self.clock() - self.last_status < 1:
            return
        self.last_status = self.clock()
        try:
            if force_geometry or (not self.passive_status and self.clock() - self.last_geometry >= 2):
                current = game_window(self.runtime)
                self.last_geometry = self.clock()
                if not same_window_geometry(self.window, current):
                    self.stop(announce=False)
                    self.window = current
                    self.calibration = None
                    self.output("needs_calibration" if current else "waiting_game",
                                "游戏窗口已改变，串流已停止；请重新校准。" if current else "游戏窗口已关闭或隐藏，串流已停止。")
                    return
                self.window = current
            if self.external:
                current_identity = self.runtime.identity(self.external[0])
                meta = self.runtime.read("phone/session.json")
                if (current_identity != self.external or not isinstance(meta, dict)
                        or meta.get("pid") != self.external[0] or meta.get("host") != self.host
                        or meta.get("port") != self.connection["port"] or meta.get("token") != self.connection["token"]
                        or meta.get("mode") != "game" or not number(meta.get("expires_at"))
                        or not self.clock() < meta["expires_at"] <= self.clock() + 3600):
                    self.stop(announce=False)
                    self.output("stopped", "外部串流会话已结束。")
                    return
                self.connection["expires_at"] = meta["expires_at"]
                self.display_connection(self.connection)
                return
            if self.process.poll() is not None:
                self.stop(announce=False)
                self.output("stopped", "串流会话已结束，原神继续运行。")
                return
            connection = self.validate_connection()
            if not connection:
                if self.clock() - self.started_at > 14:
                    self.stop(announce=False)
                    self.output("error", "主机未发布可验证的会话；可能已有串流占用端口。")
                return
            self.connection = connection
            self.display_connection(connection)
        except Invalid as error:
            self.failures += 1
            # Never leave a formerly shown URL active while ownership/geometry is unknown.
            self.output("error", str(error))
            if force_geometry or self.failures >= 2:
                self.stop(announce=False)
        except OSError:
            self.stop(announce=False)
            self.output("error", "主机检查失败，串流已停止。")

    def stop(self, announce=True):
        if self.process:
            # Capture ownership once more before signalling prepare, which might
            # not have written its private link when Quit arrived during startup.
            meta = self.runtime.read("phone/session.json")
            identity = self.runtime.identity(meta.get("pid")) if isinstance(meta, dict) else None
            if identity and identity[1] == self.process.pid and identity[2] == identity[0]:
                self.owned_server = identity
            self.runtime.stop(self.process, self.owned_server)
        self.process = self.owned_server = self.connection = self.external = None
        if announce:
            self.output("stopped", "串流已停止，原神继续运行。")

    def command(self, value):
        # Background ticks may suppress unchanged snapshots, but each UI command
        # needs a response to finish its pending action, including during startup
        # when tick() has not yet received a connection file.
        before = self.emission_count
        keep_running = self.dispatch_command(value)
        if self.emission_count == before and self.last is not None:
            self.emission_count += 1
            self.emit(dict(self.last))
        return keep_running

    def dispatch_command(self, value):
        if not isinstance(value, dict) or value.get("command") not in ("refresh", "start", "stop", "quit"):
            self.output("error", "无法识别主机命令。")
            return True
        command = value["command"]
        if command == "quit":
            self.stop()
            return False
        if command == "refresh":
            self.runtime.record_screen_capture_preflight(value.get("ui_screen_capture_preflight"))
            self.refresh()
        elif command == "start":
            self.start(value)
        else:
            if self.external:
                self.tick(force_geometry=True)
            else:
                self.stop()
        return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--passive-status", action="store_true",
                        help="后台只读进程与既有会话；仅显式刷新或启动枚举窗口")
    args = parser.parse_args(argv)
    if not args.workspace.is_absolute() or not (args.workspace / "direct-bridge/session/prepare.py").is_file():
        parser.error("--workspace 必须是包含 direct-bridge/session/prepare.py 的绝对项目目录")
    commands = queue.Queue(maxsize=64)
    halt = threading.Event()

    def emit(value):
        try:
            print(json.dumps(value, ensure_ascii=False, allow_nan=False), flush=True)
        except (BrokenPipeError, OSError):
            halt.set()

    def read_commands():
        try:
            while not halt.is_set():
                line = sys.stdin.buffer.readline(65537)
                if not line:
                    break
                if len(line) > 65536 or not line.endswith(b"\n"):
                    break
                try:
                    commands.put(json.loads(line), timeout=1)
                except (ValueError, UnicodeError):
                    commands.put({}, timeout=1)
        except (OSError, queue.Full):
            pass
        finally:
            halt.set()

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: halt.set())
    runtime = Runtime(args.workspace.resolve())
    controller = Controller(runtime, emit, passive_status=args.passive_status)
    threading.Thread(target=read_commands, daemon=True, name="host-commands").start()
    try:
        if not halt.is_set():
            if args.passive_status:
                controller.refresh_passive()
            else:
                runtime.record_screen_capture_preflight(
                    {"1": True, "0": False}.get(os.environ.get("GENSHIN_HOST_UI_SCREEN_CAPTURE_PREFLIGHT")),
                    ui_source="controller_launch_environment")
                controller.refresh()
        while not halt.is_set():
            try:
                value = commands.get(timeout=0.25)
                if not controller.command(value):
                    break
            except queue.Empty:
                pass
            controller.tick()
    except Exception:
        # Exception messages can contain request URLs; protocol errors are deliberately fixed text.
        emit({"state": "error", "message": "主机控制器发生错误，正在清理本次串流。"})
        return 1
    finally:
        controller.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
