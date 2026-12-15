#!/usr/bin/env python3
"""One-click game/stream preparation. No global settings or process takeover.

Codex, 2026-11-07. An authenticated existing host is reused. New prepare owns
its children and continues after this short-lived coordinator returns. Game and
CrossOver are never terminated, including on partial failure.
"""
import argparse
from contextlib import contextmanager
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

BASE = Path(__file__).resolve().parent
BACKEND = BASE.parent / "backend/controller.py"
spec = importlib.util.spec_from_file_location("startup_host_controller", BACKEND)
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)
background_spec = importlib.util.spec_from_file_location("startup_background_touch", BASE / "background_touch.py")
background_touch = importlib.util.module_from_spec(background_spec)
background_spec.loader.exec_module(background_touch)

engines = backend.engines
GAME_PATTERN = re.compile(r"(?:^|[/\\\s])YuanShen[.]exe(?:[\s\"']|$)", re.I)
LAUNCHER_PATTERN = re.compile(r"(?:^|[/\\\s])FPSUnlocker-(?:sectionfix|touchbridge(?:-arm)?)(?:[.]exe)?(?:[\s\"']|$)", re.I)


class StartupError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


def safe_snapshot(value):
    """Credentials are opt-in in memory, never included in progress or stdout."""
    return {key: value[key] for key in ("state", "message", "game_title", "resolution",
            "expires_at", "external_owner", "channels", "game_reused", "host_reused", "startup_owned", "code")
            if key in value}


def load_helper(workspace):
    source = workspace / "direct-bridge/macos/startup/game_helper.py"
    if not source.is_file():
        raise StartupError("helper_unavailable", "游戏助手的已验证自动启动入口尚未就绪，未启动游戏。")
    helper_spec = importlib.util.spec_from_file_location("startup_game_helper", source)
    module = importlib.util.module_from_spec(helper_spec)
    helper_spec.loader.exec_module(module)
    return module.GameHelper(workspace)


def private_write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=".startup-", delete=False) as output:
            temporary = Path(output.name)
            os.fchmod(output.fileno(), 0o600)
            json.dump(value, output, ensure_ascii=False, allow_nan=False)
            output.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def startup_lock(path, emit, timeout=95, clock=time.monotonic, sleep=time.sleep):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    deadline = clock() + timeout
    notified = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not notified:
                    emit({"state": "starting", "message": "已有启动流程正在进行，等待并复用它的结果。"})
                    notified = True
                if clock() >= deadline:
                    raise StartupError("startup_busy", "已有启动流程仍未结束；没有启动第二份游戏或主机。")
                sleep(0.2)
        yield
    finally:
        os.close(fd)


class StartupRuntime(backend.Runtime):
    def __init__(self, workspace, engine=None):
        super().__init__(workspace, engine)
        if self._engine is None:
            self._engine = self.engine
        if self.engine not in engines.APPS:
            raise StartupError("engine_invalid", "请选择 ARM 或 CX25。")
        self.runtime_directory = self.bridge / "macos/startup/runtime"

    def prepare_identity(self, pid):
        """Stable identity deliberately excludes the coordinator's mutable PPID."""
        if type(pid) is not int or pid <= 0:
            return None
        try:
            result = subprocess.run(["/bin/ps", "-ww", "-p", str(pid), "-o", "pgid=,lstart=,command="],
                                    capture_output=True, text=True, timeout=1, check=False,
                                    env={**os.environ, "LC_ALL": "en_US.UTF-8"})
            parts = result.stdout.strip().split(None, 6)
            if result.returncode or len(parts) != 7:
                return None
            group, birth, command = int(parts[0]), " ".join(parts[1:6]), parts[6]
            if group != pid or not self.python_script(command, self.prepare):
                return None
            return {"pid": pid, "pgid": group, "birth": birth, "command": command}
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None

    def owned_session(self):
        record = self.read("macos/startup/runtime/session-owner.private.json")
        if (not isinstance(record, dict) or record.get("schema") != 1
                or record.get("engine", "cx25") != self.engine):
            return None
        prepare, server = record.get("prepare"), record.get("server")
        if (not isinstance(prepare, dict) or not isinstance(server, list) or len(server) != 5
                or type(server[0]) is not int or server[0] <= 0
                or type(prepare.get("pid")) is not int or prepare["pid"] <= 0
                or server[1] != prepare["pid"] or server[2] != server[0]):
            return None
        current_prepare, current_server = self.prepare_identity(prepare["pid"]), self.identity(server[0])
        metadata = self.read("phone/session.json")
        if (current_prepare != prepare or current_server is None or list(current_server) != server
                or not isinstance(metadata, dict) or metadata.get("pid") != server[0]):
            return None
        return record

    def terminate_prepare(self, record):
        # Recheck immediately before the one allowed signal. No process groups,
        # force kill, game processes or unverified previous sessions are touched.
        if self.owned_session() != record:
            raise StartupError("ownership_changed", "串流进程身份已改变，未发送停止信号。")
        try:
            os.kill(record["prepare"]["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass

    def owned_processes_remain(self, record):
        prepare, server = record["prepare"], record["server"]
        current_prepare, current_server = self.prepare_identity(prepare["pid"]), self.identity(server[0])
        if current_prepare == prepare or current_server is not None and list(current_server) == server:
            return True
        # identity(None) can mean an unreadable process, not only an exited one.
        # Never report successful cleanup from a failed ps/identity query.
        return ((current_prepare is None and self.process_present(prepare["pid"]))
                or (current_server is None and self.process_present(server[0])))

    @staticmethod
    def process_present(pid):
        try:
            result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "pid="],
                                    capture_output=True, text=True, timeout=1, check=False)
            if result.returncode == 0 and result.stdout.strip() == str(pid):
                return True
            if result.returncode == 1 and not result.stdout.strip():
                return False
        except (OSError, subprocess.TimeoutExpired):
            pass
        raise StartupError("stop_incomplete", "暂时无法确认本次串流是否已退出；没有继续发送信号。")

    def clear_ownership(self, record):
        if self.read("macos/startup/runtime/session-owner.private.json") == record:
            (self.runtime_directory / "session-owner.private.json").unlink(missing_ok=True)

    def processes(self):
        try:
            return engines.user_processes()
        except (OSError, ValueError, subprocess.SubprocessError):
            raise StartupError("process_check_failed", "无法确认已有进程，已停止启动以避免重复。") from None

    def game_processes(self):
        return [(pid, "launcher" if LAUNCHER_PATTERN.search(command) else "game")
                for pid, command in self.processes()
                if backend.arm_identity.is_candidate(command) or LAUNCHER_PATTERN.search(command)]

    def assert_no_session_conflict(self):
        # A detached USB helper can follow the next session and race the new
        # prepare-owned helper. Never kill it or assume stale metadata is enough.
        scripts = (self.prepare, self.server,
                   self.bridge / "transports/usb/coredevice/usb_standby.py")
        for _pid, command in self.processes():
            if any(self.python_script(command, script) for script in scripts):
                raise StartupError("unverified_service_running",
                    "发现尚未验证归属的串流或 USB 助手，保留原进程；请在原主机结束该会话后重试。")

    def preflight(self):
        if self.engine == "arm":
            try:
                engines.arm_preflight()
            except (OSError, ValueError) as exc:
                raise StartupError("arm_preflight", "请确认 ARM 容器、CrossArch 和 D 盘游戏文件可用。") from exc
        launcher = "FPSUnlocker-touchbridge-arm.exe" if self.engine == "arm" else "FPSUnlocker-touchbridge.exe"
        required = [engines.wine_path(self.engine), self.bridge / "launcher/run-game-iphone-2622x1206.cmd",
                    self.bridge / "launcher/window-geometry/window-geometry.exe",
                    self.bridge / "launcher" / launcher,
                    self.bridge / "game/TouchBridgeGame.dll", self.prepare, self.server,
                    self.bridge / "runtime/capture-with-metrics.command",
                    self.bridge / "video/capture/build-native/GameStreamCapture.app/Contents/MacOS/GameStreamCapture"]
        if not all(path.is_file() for path in required):
            raise StartupError("missing_component", "现有启动器或冻结参数所需组件缺失，未启动新的流程。")
        try:
            background_touch.verified_command(self.workspace)
        except (OSError, ValueError):
            raise StartupError("background_touch_unverified", "后台触控组件与已验证版本不一致，未启动新游戏。") from None

    def open_crossover(self):
        try:
            result = subprocess.run(["/usr/bin/open", "-g", "-a", str(engines.APPS[self.engine])],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=8, check=False)
            if result.returncode:
                raise OSError()
        except (OSError, subprocess.TimeoutExpired):
            raise StartupError("crossover_open_failed", "CrossOver 未能打开，未启动游戏。") from None

    def launch_game(self):
        # Recheck immediately before launch. Another non-cooperating launcher
        # may have opened the game during the helper's setup.
        if self.game_processes():
            return False
        command_file = background_touch.verified_command(self.workspace)
        if self.engine == "arm":
            try:
                engines.enable_arm_hdr(self.game_processes)
            except (OSError, ValueError, subprocess.SubprocessError):
                # A missing setting must not make a verified ARM game unlaunchable.
                print("无法确认 ARM 原神 HDR 开关，沿用游戏当前配置。", file=sys.stderr)
            if self.game_processes():
                return False
        if self.engine == "arm" and backend.arm_identity.STREAM_MENU.is_file():
            # CrossOver's own helper becomes the game and owns its Retina icon.
            # Keep the separate launcher/bridge diagnostics. Wine's unbounded
            # MSync stderr can otherwise fill the disk during long sessions.
            subprocess.Popen([str(backend.arm_identity.STREAM_MENU)], cwd=command_file.parent,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
            return True
        windows_path = "Z:" + str(command_file).replace("/", "\\")
        self.runtime_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.runtime_directory / "game-launch.log",
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as output:
            subprocess.Popen([str(engines.wine_path(self.engine)), "--bottle", engines.bottle(self.engine), "--no-update",
                              "C:\\windows\\system32\\cmd.exe", "/d", "/c", windows_path],
                             cwd=command_file.parent, stdin=subprocess.DEVNULL, stdout=output,
                             stderr=output, start_new_session=True, close_fds=True,
                             env={**os.environ, "WINEDEBUG": "-all", "GS_STREAM_ENGINE": self.engine})
        return True

    def spawn(self, calibration, host, seconds):
        # Explicitly preserve the user's installed 160 Mbps / USB MSS 8000
        # transport settings. Motion candidate stays disabled for this feature.
        rect = ",".join(format(v, ".17g") for v in calibration["client_rect"])
        command = [sys.executable, str(self.prepare), "--window-id", str(calibration["window_id"]),
                   "--client-rect", rect, "--host", host, "--seconds", str(seconds),
                   "--width", "2622", "--fps", "60", "--video-bitrate", "160000000",
                   "--capture-metrics", "--usb-reuse-control"]
        if self.engine == "arm":
            if calibration.get("engine") != "arm" or not self.verified_arm_pid(calibration.get("pid")):
                raise backend.Invalid("ARM 游戏进程或触控组件已改变，未启动采集。")
            command.extend(["--arm-pid", str(calibration["pid"])])
        environment = {**os.environ, "GS_USB_MEDIA_MAXSEG": "8000", "GS_USB_TRANSFER_TRACE": "1",
                       "GS_USB_TCP_PROBE": "1", "GS_DISABLE_MOTION": "1"}
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True,
                                close_fds=True, env=environment)

    def record_ready(self, controller, game_reused, host_reused):
        if not host_reused:
            prepare = self.prepare_identity(controller.process.pid) if controller.process else None
            server = controller.owned_server
            if (prepare is None or server is None or server[1] != prepare["pid"]
                    or server[2] != server[0] or self.identity(server[0]) != server):
                raise StartupError("ownership_unverified", "无法保存本次主机的精确所有权，已停止新建主机。")
            private_write(self.runtime_directory / "session-owner.private.json",
                          {"schema": 1, "engine": self.engine, "created_at": time.time(), "prepare": prepare, "server": list(server)})
        # The startup CLI returns before the phone receives video. One owned
        # worker waits for that actual session; it never starts another game.
        try:
            self.background_touch_state = background_touch.ensure_worker(
                self, controller.calibration or {}, game_reused=game_reused)
        except Exception:
            # Preserve a working game/stream if this optional lifecycle cannot
            # be verified. Do not mask it as active or restart the session.
            self.background_touch_state = "unavailable"
        # Reusing an existing host never creates or overwrites its ownership.
        private_write(self.runtime_directory / "last-startup.json",
                      {"schema": 1, "engine": self.engine, "completed_at": time.time(), "coordinator_pid": os.getpid(),
                       "prepare_pid": controller.process.pid if controller.process else None,
                       "server_pid": (controller.external or controller.owned_server or [None])[0],
                       "game_reused": game_reused, "host_reused": host_reused,
                       "requested_new_host_policy": {"video_bitrate": 160000000,
                            "usb_media_maxseg": 8000, "motion_enabled": False},
                       "state": controller.last["state"],
                       "background_touch": self.background_touch_state})


def result_for(controller, include_connection=False, **extra):
    result = {**safe_snapshot(controller.last or {"state": "error", "message": "主机尚未就绪。"}),
              "startup_owned": bool(controller.runtime.owned_session()), **extra}
    if include_connection and controller.connection and result["state"] in ("pairing", "connected"):
        result["connection"] = dict(controller.connection)
    return result


def validate_workspace(workspace):
    path = Path(workspace)
    if not path.is_absolute() or not (path / "direct-bridge/session/prepare.py").is_file():
        raise StartupError("invalid_workspace", "需要当前项目的绝对目录。")
    return path.resolve()


def run_status(workspace, include_connection=False, *, runtime=None):
    """Read processes and authenticated sessions; never enumerate capture windows."""
    workspace = validate_workspace(workspace)
    runtime = runtime or StartupRuntime(workspace)
    controller = backend.Controller(runtime, lambda _value: None)
    owned = bool(runtime.owned_session())
    try:
        controller.refresh_passive()
        return result_for(controller, include_connection,
                          game_reused=controller.window is not None,
                          host_reused=controller.external is not None)
    except backend.Invalid as error:
        return {"state": "error", "message": str(error), "code": "status_unverified", "startup_owned": owned}


def stop_owned_session(runtime, record, clock, sleep, timeout):
    background_touch.stop_worker(runtime, record)
    runtime.terminate_prepare(record)
    deadline = clock() + timeout
    while runtime.owned_processes_remain(record):
        if clock() >= deadline:
            raise StartupError("stop_incomplete", "已请求本次串流正常退出，清理尚未完成；没有强制结束进程，游戏保留。")
        sleep(0.15)
    runtime.clear_ownership(record)


def run_stop(workspace, emit=None, *, runtime=None, clock=time.monotonic, sleep=time.sleep, timeout=12):
    """Stop only a durably recorded, still-identical prepare/server generation."""
    workspace = validate_workspace(workspace)
    runtime = runtime or StartupRuntime(workspace)
    publish = lambda value: (emit or (lambda _value: None))(safe_snapshot(value))
    with startup_lock(runtime.runtime_directory / "startup.lock", publish, clock=clock, sleep=sleep):
        record = runtime.owned_session()
        if record is None:
            raise StartupError("stop_not_owned", "当前串流不属于此一键启动流程，未停止任何进程。")
        stop_owned_session(runtime, record, clock, sleep, timeout)
        result = {"state": "stopped", "message": "本次串流主机已停止，游戏和 CrossOver 继续运行。", "startup_owned": False}
        publish(result)
        return result


def run_preflight(workspace, *, runtime=None, helper=None):
    """Check local components and existing AX trust without launching an app."""
    workspace = validate_workspace(workspace)
    runtime = runtime or StartupRuntime(workspace)
    runtime.preflight()
    if getattr(runtime, "engine", "cx25") == "arm":
        return {"state": "ready", "message": "ARM 串流组件检查通过。无需 Mac 游戏助手，未启动游戏或服务。"}
    (helper or load_helper(workspace)).preflight()
    return {"state": "ready", "message": "启动组件、游戏助手版本及现有辅助功能权限已确认；未启动任何应用或服务。"}


def select_engine(workspace, engine):
    """Change only the next local/paired startup. Never start or stop a session."""
    runtime = StartupRuntime(validate_workspace(workspace), engine=engine)
    with startup_lock(runtime.runtime_directory / "startup.lock", lambda _: None, timeout=0):
        if runtime.game_processes():
            raise StartupError("game_busy", "请先正常退出原神，再切换串流版本。")
        runtime.assert_no_session_conflict()
        if background_touch.current_worker(runtime):
            raise StartupError("worker_busy", "上次触控会话仍在退出，请稍后再切换。")
        runtime.preflight()
        private_write(runtime.bridge / engines.PREFERENCE, {"engine": engine})
    return {"state": "ready", "message": f"已选择 {engines.bottle(engine)}。下一次从 Mac 或 iPhone 启动时生效。"}


def run_startup(workspace, emit=None, include_connection=False, *, runtime=None, helper=None,
                clock=time.monotonic, sleep=time.sleep, game_timeout=60, host_timeout=16):
    """Prepare/reuse one session. Only explicit caller opts into credentials.

    May wait for a concurrent startup, then at most 60 seconds for a visible
    game, 30 for helper restoration, and 16 for authenticated host readiness.
    Production timeouts are bounded; tests supply a synthetic clock/runtime.
    """
    workspace = validate_workspace(workspace)
    emit = emit or (lambda _value: None)
    publish = lambda value: emit(safe_snapshot(value))
    directory = runtime.runtime_directory if runtime else workspace / "direct-bridge/macos/startup/runtime"
    with startup_lock(directory / "startup.lock", publish, clock=clock, sleep=sleep):
        runtime = runtime or StartupRuntime(workspace)
        arm = getattr(runtime, "engine", "cx25") == "arm"
        controller = backend.Controller(runtime, publish)
        success = False
        game_reused = bool(runtime.game_processes())
        try:
            publish({"state": "starting", "message": "正在检查现有游戏与串流会话…"})
            record = runtime.owned_session()
            if record:
                metadata = runtime.read("phone/session.json")
                if isinstance(metadata, dict) and metadata.get("mode") == "game" and metadata.get("pid") == record["server"][0]:
                    bound_host = backend.host_address(metadata.get("host"))
                    if not backend.bindable_host(bound_host):
                        # Only retire an exactly owned host whose address vanished,
                        # and only after confirming a viable replacement address.
                        runtime.launch_host(bound_host, auto_rebind=True)
                        publish({"state": "starting", "message": "Mac 的局域网地址已改变，正在重新准备串流…"})
                        stop_owned_session(runtime, record, clock, sleep, 12)
            # A valid active host returns before any helper, GUI or settings work.
            controller.refresh()
            if controller.connection and controller.last["state"] in ("pairing", "connected"):
                success = True
                runtime.record_ready(controller, True, True)
                return result_for(controller, include_connection, game_reused=True, host_reused=True)
            if controller.last and controller.last["state"] == "error":
                raise StartupError("existing_session_unverified", controller.last["message"])
            runtime.assert_no_session_conflict()
            runtime.preflight()
            if arm and not game_reused:
                publish({"state": "starting", "message": "正在通过 CrossArch 启动原神，等待手机尺寸的无边框窗口…"})
                runtime.open_crossover()
                game_reused = not runtime.launch_game()
            elif not game_reused:
                helper = helper or load_helper(workspace)
                helper.preflight()
                runtime.open_crossover()
                publish({"state": "starting", "message": "正在通过游戏助手准备既有启动辅助…"})
                helper_started = False
                try:
                    # Set before begin: even a partial helper start must finish
                    # its own restoration path. We never restore global files.
                    helper_started = True
                    helper.begin()
                    game_reused = not runtime.launch_game()
                    publish({"state": "starting", "message": "正在等待 2622 × 1206 无边框游戏窗口…"})
                finally:
                    if helper_started:
                        helper.wait_restored(timeout=30)
            else:
                publish({"state": "starting", "message": "原神或启动器已在运行，复用现有游戏。"})

            deadline = clock() + game_timeout
            while True:
                controller.refresh()
                if controller.window and controller.calibration:
                    break
                if controller.last and controller.last["state"] in ("error", "needs_calibration"):
                    raise StartupError("window_unverified", controller.last["message"])
                if clock() >= deadline:
                    raise StartupError("game_timeout", "游戏窗口尚未就绪；保留已启动的游戏与助手，不重复启动。")
                sleep(0.5)
            if (controller.calibration["client_width"], controller.calibration["client_height"]) != (2622, 1206):
                raise StartupError("game_geometry_mismatch", "当前游戏不是 2622 × 1206；保留游戏，请正常退出后重新启动。")
            if controller.calibration["client_rect"] != [0, 0, 1, 1]:
                raise StartupError("game_not_borderless", "当前游戏不是已测量的无边框窗口；保留游戏，请正常退出后重新启动。")
            if controller.connection:
                success = True
                runtime.record_ready(controller, True, True)
                return result_for(controller, include_connection, game_reused=True, host_reused=True)
            # Do not race a newly appeared helper/session after game startup.
            runtime.assert_no_session_conflict()
            controller.start({"seconds": 3600})
            deadline = clock() + host_timeout
            while True:
                controller.tick()
                if controller.connection and controller.last["state"] in ("pairing", "connected"):
                    runtime.record_ready(controller, game_reused, bool(controller.external))
                    success = True
                    return result_for(controller, include_connection, game_reused=game_reused,
                                      host_reused=bool(controller.external))
                if controller.last and controller.last["state"] in ("error", "stopped", "needs_calibration", "waiting_game"):
                    raise StartupError("host_unverified", controller.last["message"])
                if clock() >= deadline:
                    raise StartupError("host_timeout", "串流主机未能及时就绪；保留游戏，只清理本次新建主机。")
                sleep(0.2)
        except StartupError:
            raise
        except backend.Invalid as error:
            raise StartupError("host_unverified", str(error)) from None
        except Exception as error:
            # Helper messages and OS errors may include private paths/details.
            if hasattr(error, "code") and hasattr(error, "message"):
                raise StartupError(str(error.code), str(error.message)) from None
            raise StartupError("startup_failed", "启动流程未完成，保留游戏及既有服务；请查看本机启动状态。") from None
        finally:
            if not success and controller.process is not None:
                controller.stop(announce=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--status", action="store_true", help="只读检查，不启动或停止任何进程")
    parser.add_argument("--select-engine", choices=tuple(engines.APPS), help="仅切换后续串流版本，不启动游戏")
    parser.add_argument("--preflight", action="store_true", help="只读检查组件与已有授权，不打开助手")
    parser.add_argument("--stop", action="store_true", help="只停止本模块有精确所有权记录的串流主机")
    parser.add_argument("--json", action="store_true", help="JSONL 脱敏状态输出（默认）")
    args = parser.parse_args(argv)
    def emit(value):
        print(json.dumps(safe_snapshot(value), ensure_ascii=False, allow_nan=False), flush=True)
    try:
        if sum((args.status, args.preflight, args.stop, args.select_engine is not None)) > 1:
            parser.error("只可选择一项操作")
        result = (select_engine(args.workspace, args.select_engine) if args.select_engine else
                  run_stop(args.workspace, emit) if args.stop else run_preflight(args.workspace) if args.preflight else
                  run_status(args.workspace) if args.status else run_startup(args.workspace, emit))
        emit(result)
        return 0 if result["state"] not in ("error", "needs_calibration") else 1
    except StartupError as error:
        emit({"state": "error", "code": error.code, "message": error.message})
        return 1
    except KeyboardInterrupt:
        emit({"state": "error", "code": "startup_cancelled", "message": "启动请求已取消，保留游戏与既有会话。"})
        return 130
    except Exception as error:
        emit({"state": "error", "code": getattr(error, "code", "preflight_failed"),
              "message": getattr(error, "message", "启动组件检查未完成。")})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
