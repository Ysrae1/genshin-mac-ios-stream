#!/usr/bin/env python3
"""Validate one existing game window, then supervise the native stream server.

No Wine invocation, game launch, window mutation, or automatic crop inference.
"""

import argparse
import fcntl
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time

BASE = Path(__file__).resolve().parent
BRIDGE = BASE.parent
CAPTURE = BRIDGE / "video/capture/build-native/GameStreamCapture.app/Contents/MacOS/GameStreamCapture"
SERVER = BRIDGE / "phone/server.py"
SESSION = BRIDGE / "phone/session.json"
CONNECTION = BASE / "connection.private.json"
CHANNEL_RUNTIME = BRIDGE / "runtime/transports"


class PreparationError(Exception):
    pass


def client_rect(value):
    try:
        rect = tuple(float(v) for v in value.split(","))
        if (len(rect) != 4 or not all(math.isfinite(v) for v in rect)
                or not (0 <= rect[0] < 1 and 0 <= rect[1] < 1
                        and 0 < rect[2] <= 1 and 0 < rect[3] <= 1)
                or rect[0] + rect[2] > 1 or rect[1] + rect[3] > 1):
            raise ValueError()
        return rect
    except ValueError:
        raise argparse.ArgumentTypeError("客户区须为归一化 x,y,width,height，完整位于 [0,1] 内") from None


def local_ipv4(value):
    try:
        ip = ipaddress.IPv4Address(value)
        ranges = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                  "169.254.0.0/16", "127.0.0.0/8")
        if not any(ip in ipaddress.IPv4Network(r) for r in ranges):
            raise ValueError()
        return str(ip)
    except ValueError:
        raise argparse.ArgumentTypeError("请指定已有的局域网或回环 IPv4；不接受通配监听地址") from None


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--window-id", type=int, help="本次确认的 Mac 原神窗口 ID")
    p.add_argument("--arm-pid", type=int, help=argparse.SUPPRESS)
    p.add_argument("--client-rect", type=client_rect, help="本次已测量的归一化客户区 x,y,width,height")
    p.add_argument("--host", type=local_ipv4, default="127.0.0.1")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--seconds", type=float, default=600,
                   help="有效心跳续期的租约长度／最长空闲期限，1–3600 秒；默认 600")
    p.add_argument("--fixed-lifetime", action="store_true", help="诊断用：禁用活动续期，按 --seconds 固定结束")
    p.add_argument("--lan-only", action="store_true", help="只运行原局域网通道，不启动附近或 USB 助手")
    p.add_argument("--usb-reuse-control", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--capture-metrics", action="store_true", help="保留本次采集各阶段统计，用于定位影音空档")
    p.add_argument("--width", type=int, default=2622)
    p.add_argument("--fps", type=int, choices=(30, 60), default=60)
    p.add_argument("--video-bitrate", type=int, default=6000000,
                   help="原生 H.264 目标码率，250000–160000000 bps；默认 6000000")
    p.add_argument("--initial-seq", type=int, default=100000)
    p.add_argument("--dry-run", action="store_true", help="仅输出无凭据的命令和几何")
    p.add_argument("--windows-json", type=Path, help="仅供 dry-run 的离线 --list-windows JSON")
    p.add_argument("--interactive", action="store_true", help="双击入口：列出唯一窗口并输入已测量裁切")
    args = p.parse_args(argv)
    if args.arm_pid is not None and (args.arm_pid <= 0 or args.interactive or not args.window_id):
        p.error("ARM 采集需要启动主机实测的进程和窗口。")
    if args.windows_json and not args.dry_run:
        p.error("离线窗口清单只能与 --dry-run 一起使用，实际启动必须读取当前窗口")
    if args.interactive and args.dry_run:
        p.error("--interactive 不与 --dry-run 同用")
    if not args.interactive and (args.window_id is None or args.client_rect is None):
        p.error("需要本次 --window-id 和 --client-rect；双击入口可交互输入。不得沿用旧 ID 或猜测裁切")
    if args.window_id is not None and not 1 <= args.window_id <= 0xffffffff:
        p.error("window-id 超出范围")
    if (not 0 <= args.port <= 65535 or not math.isfinite(args.seconds)
            or not 1 <= args.seconds <= 3600 or not 320 <= args.width <= 3840
            or not 250000 <= args.video_bitrate <= 160000000
            or not 0 <= args.initial_seq <= 0xfffffffe):
        p.error("端口须为 0–65535，时限 1–3600 秒，宽度 320–3840，码率 250000–160000000，序列号 0–4294967294")
    return args


def read_windows(args):
    if args.windows_json:
        raw = args.windows_json.read_text()
    else:
        if not CAPTURE.is_file() or not os.access(CAPTURE, os.X_OK):
            raise PreparationError("缺少已编译的原生采集器；请先完成 video/capture 的既有构建流程")
        try:
            result = subprocess.run([str(CAPTURE), "--list-windows"], capture_output=True,
                                    text=True, timeout=15, check=False)
        except subprocess.TimeoutExpired:
            raise PreparationError("窗口只读枚举在 15 秒内未完成；未启动服务") from None
        if result.returncode:
            raise PreparationError("窗口枚举失败；请用现有采集器 --preflight 检查权限。入口不会请求新权限")
        raw = result.stdout
    try:
        result = json.loads(raw)
    except ValueError:
        raise PreparationError("窗口清单不是有效 JSON") from None
    if not isinstance(result, list):
        raise PreparationError("窗口清单格式错误，预期 JSON 数组")
    return result


def select_window(windows, wanted_id, arm_pid=None):
    matches = [w for w in windows if isinstance(w, dict)
               and w.get("title") == "原神" and (arm_pid is not None or w.get("application") == "YuanShen.exe")]
    if len(matches) != 1:
        raise PreparationError(f"发现 {len(matches)} 个匹配原神窗口；必须恰好一个，未启动服务")
    window = matches[0]
    if (type(window.get("window_id")) is not int or not 1 <= window["window_id"] <= 0xffffffff
            or type(window.get("pid")) is not int or window["pid"] <= 0):
        raise PreparationError("窗口 ID 或 Mac PID 无效")
    if wanted_id is not None and window["window_id"] != wanted_id:
        raise PreparationError("指定 ID 不属于当前唯一原神窗口；重新确认窗口和客户区后再启动")
    if arm_pid is not None:
        if window["pid"] != arm_pid:
            raise PreparationError("ARM 游戏进程已改变，未启动服务。")
        sys.path.insert(0, str(BRIDGE / "macos"))
        try:
            from startup import arm_identity, engine
            dll = BRIDGE / "research/background-input/focus-filter/build/TouchBridgeGame.dll"
            if not arm_identity.has_touch_bridge(arm_pid, engine.user_processes(), dll):
                raise PreparationError("无法确认 ARM 窗口与触控组件属于同一游戏。")
        except (OSError, ValueError, subprocess.SubprocessError):
            raise PreparationError("ARM 游戏进程检查失败，未启动服务。") from None
        finally:
            sys.path.pop(0)
    if window.get("on_screen") is not True:
        raise PreparationError("原神窗口当前不在屏幕上；恢复该窗口后重新测量")
    frame = window.get("frame_points")
    if (not isinstance(frame, dict) or any(type(frame.get(k)) not in (int, float)
            or not math.isfinite(frame[k]) for k in ("x", "y", "width", "height"))
            or frame["width"] <= 0 or frame["height"] <= 0):
        raise PreparationError("窗口外框数据无效")
    return {k: window[k] for k in ("window_id", "pid", "application", "title", "frame_points")}


def build_command(args):
    rect = ",".join(format(v, ".17g") for v in args.client_rect)
    capture = BRIDGE / "runtime/capture-with-metrics.command" if args.capture_metrics else CAPTURE
    if args.capture_metrics and (not capture.is_file() or not os.access(capture, os.X_OK)):
        raise PreparationError("采集统计入口不可用，未启动服务")
    return [sys.executable, str(SERVER), "--mode", "game", "--host", args.host,
            "--port", str(args.port), "--seconds", str(args.seconds),
            "--initial-seq", str(args.initial_seq), "--video-window-id", str(args.window_id),
            "--video-transport", "native", "--video-width", str(args.width),
            "--video-fps", str(args.fps), "--video-bitrate", str(args.video_bitrate),
            "--native-send-buffer", "system",
            "--video-capture", str(capture), "--client-rect", rect] + (
                [] if args.fixed_lifetime else ["--renew-on-activity"])


def private_connection(metadata, args, pid):
    if (metadata.get("pid") != pid or metadata.get("host") != args.host
            or metadata.get("mode") != "game" or type(metadata.get("port")) is not int
            or not 1 <= metadata["port"] <= 65535
            or type(metadata.get("expires_at")) not in (int, float)
            or not math.isfinite(metadata["expires_at"])
            or not time.time() < metadata["expires_at"] <= time.time() + 3600
            or not isinstance(metadata.get("token"), str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", metadata["token"])):
        return None
    return {"pid": pid, "expires_at": metadata["expires_at"],
            "url": f"http://{args.host}:{metadata['port']}/#token={metadata['token']}"}


def write_connection(connection):
    temporary = CONNECTION.with_name(f".connection.{connection['pid']}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(connection, output, ensure_ascii=False)
            output.write("\n")
        os.replace(temporary, CONNECTION)
    finally:
        temporary.unlink(missing_ok=True)


def refresh_connection(args, pid, connection):
    try:
        updated = private_connection(json.loads(SESSION.read_text()), args, pid)
    except (OSError, ValueError):
        updated = None
    if updated and updated["url"] == connection["url"] and updated != connection:
        write_connection(updated)
        return updated
    return connection


def stop_owned_group(process, grace_seconds=5):
    # start_new_session below makes this a group containing only our server and
    # the capture helper it starts. Never signal Wine, the game, or other relays.
    for sig, timeout in ((signal.SIGTERM, grace_seconds), (signal.SIGKILL, 2)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            continue
        # The server normally reaps capture itself. If it crashed, its own
        # surviving capture may still hold the group; kill only that group.
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            break


def start_channels(args):
    """Independent helpers follow this exact private session, never the game."""
    if args.lan_only:
        return []
    CHANNEL_RUNTIME.mkdir(parents=True, exist_ok=True, mode=0o700)
    commands = [
        ("nearby", [str(BRIDGE / "transports/peer/build/peer-host"),
                    "--session-file", str(SESSION), "--status-file", str(CHANNEL_RUNTIME / "nearby.json")]),
        ("usb", [sys.executable, str(BRIDGE / "transports/usb/coredevice/usb_standby.py"),
                 "--session-file", str(SESSION),
                 "--status-file", str(CHANNEL_RUNTIME / "usb.json")])]
    processes = []
    for name, command in commands:
        log = None
        try:
            (CHANNEL_RUNTIME / (name + ".json")).unlink(missing_ok=True)
            fd = os.open(CHANNEL_RUNTIME / (name + ".log"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            log = os.fdopen(fd, "w")
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            processes.append((name, process))
        except OSError:
            print(f"{name} 通道未启动，局域网服务继续；请查看通道构建。", flush=True)
        finally:
            if log is not None:
                log.close()
    return processes


def supervise(args, command):
    lock_fd = os.open(BASE / ".launch.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        raise PreparationError("另一个串流入口仍在运行；先在该终端按 Ctrl-C，不会关闭其服务") from None
    process = None
    channels = []
    reported_channels = set()
    stopping = False
    previous = {}

    def halt(_sig, _frame):
        nonlocal stopping
        stopping = True

    try:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[sig] = signal.signal(sig, halt)
        if stopping:
            return 130
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, start_new_session=True)
        deadline = time.monotonic() + 10
        connection = None
        while not stopping and process.poll() is None and time.monotonic() < deadline:
            try:
                connection = private_connection(json.loads(SESSION.read_text()), args, process.pid)
            except (OSError, ValueError):
                pass
            if connection:
                break
            time.sleep(0.1)
        if not connection:
            if stopping:
                return 130
            raise PreparationError("服务未在 10 秒内发布属于本次进程的会话；不会使用其他会话令牌")
        write_connection(connection)
        channels = start_channels(args)
        print(f"本次私有连接文件：{CONNECTION}", flush=True)
        if sys.stdout.isatty():
            print("在原生 App 中粘贴：\n" + connection["url"], flush=True)
        if args.host.startswith("127."):
            print("当前仅供本机使用；连接 iPhone 时以 --host 指定已有的 Mac 局域网 IPv4。", flush=True)
        print("Ctrl-C 停止本次服务；原神继续运行。窗口尺寸或装饰变化后须重新测量并重连。", flush=True)
        while not stopping:
            try:
                return process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                connection = refresh_connection(args, process.pid, connection)
                for name, channel in channels:
                    if channel.poll() is not None and name not in reported_channels:
                        reported_channels.add(name)
                        print(f"{name} 通道已退出，局域网服务继续。诊断见 runtime/transports。", flush=True)
        return 130
    finally:
        for name, channel in channels:
            if channel.poll() is None:
                stop_owned_group(channel, grace_seconds=10 if name == "usb" else 5)
        if process is not None:
            stop_owned_group(process)
            try:
                if json.loads(CONNECTION.read_text()).get("pid") == process.pid:
                    CONNECTION.unlink()
            except (OSError, ValueError):
                pass
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        os.close(lock_fd)


def main(argv=None):
    args = parse_args(argv)
    try:
        window = select_window(read_windows(args), args.window_id, args.arm_pid)
        if args.interactive:
            if not sys.stdin.isatty():
                raise PreparationError("交互入口需要终端；命令行请传 --window-id 和 --client-rect")
            print(f"当前唯一原神窗口：ID {window['window_id']}，Mac PID {window['pid']}，外框 {window['frame_points']}")
            print("仅接受本次测量后的客户区；没有测量结果时按 Ctrl-C 退出。不会自动猜测标题栏高度。")
            args.window_id = window["window_id"]
            if args.client_rect is None:
                args.client_rect = client_rect(input("客户区 x,y,width,height（归一化）：").strip())
            args.host = local_ipv4(input(f"监听 IPv4 [{args.host}]：").strip() or args.host)
            if select_window(read_windows(args), args.window_id) != window:
                raise PreparationError("输入期间窗口身份或外框改变；请重新测量再启动")
        command = build_command(args)
        print(json.dumps({"window": window, "client_rect_normalized": args.client_rect,
                          "client_rect_source": "operator_supplied_measurement",
                          "capture_width_limit": args.width, "fps_requested": args.fps,
                          "video_bitrate_requested": args.video_bitrate,
                          "geometry_verified_by_launcher": False,
                          "command": shlex.join(command)}, ensure_ascii=False, indent=2), flush=True)
        if args.dry_run:
            return 0
        return supervise(args, command)
    except (PreparationError, OSError, argparse.ArgumentTypeError, EOFError) as error:
        print(f"启动停止：{error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已取消，未启动服务。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
