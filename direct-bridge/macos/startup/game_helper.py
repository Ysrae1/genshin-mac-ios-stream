"""Bounded JSONL adapter for the original Toolbox GUI's own restore lifecycle."""
import json
import os
from pathlib import Path
import select
import subprocess
import time


class HelperError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


class GameHelper:
    def __init__(self, workspace):
        # The signed native host can supply its embedded, equally signed helper.
        override = os.environ.get("GENSHIN_GAME_HELPER_AX")
        self.binary = Path(override) if override else Path(workspace) / "direct-bridge/macos/startup/build/GameHelperAX"
        self.process = None
        self.buffer = bytearray()
        self.finished = False
        self.failure = None

    def preflight(self):
        if not self.binary.is_absolute() or not self.binary.is_file():
            raise HelperError("helper_missing", "缺少已构建的游戏助手界面控制组件。")
        try:
            result = subprocess.run([str(self.binary), "--preflight"], stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=5, check=False)
            value = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise HelperError("helper_preflight_failed", "无法检查游戏助手界面控制组件。") from None
        if result.returncode or value.get("state") != "ready":
            raise HelperError(value.get("code", "helper_preflight_failed"), value.get("message", "游戏助手尚未就绪。"))

    def _read_event(self, deadline):
        while time.monotonic() < deadline:
            if b"\n" in self.buffer:
                line, _, rest = self.buffer.partition(b"\n")
                self.buffer = bytearray(rest)
                try:
                    value = json.loads(line)
                    if isinstance(value, dict):
                        return value
                except ValueError:
                    break
            ready, _, _ = select.select([self.process.stdout], [], [], min(0.2, max(0, deadline-time.monotonic())))
            if ready:
                data = os.read(self.process.stdout.fileno(), 8192)
                if not data:
                    break
                self.buffer.extend(data)
                if len(self.buffer) > 65536:
                    break
        raise HelperError("helper_response_timeout", "游戏助手状态未及时返回，请检查 Mac 上本次助手流程。")

    def begin(self):
        self.process = subprocess.Popen([str(self.binary), "--run"], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        start_new_session=True, close_fds=True)
        deadline = time.monotonic() + 28
        while True:
            value = self._read_event(deadline)
            if value.get("state") == "ready":
                return
            if value.get("state") == "restored":
                self.finished = True
                # A failed begin can restore before emitting its failure.
                continue
            if value.get("state") == "error":
                self.failure = HelperError(value.get("code", "helper_failed"), value.get("message", "游戏助手流程失败。"))
                raise self.failure

    def wait_restored(self, timeout=30):
        if self.process is None:
            return
        deadline = time.monotonic() + timeout
        try:
            while not self.finished:
                value = self._read_event(deadline)
                if value.get("state") == "restored":
                    self.finished = True
                elif value.get("state") == "error":
                    self.failure = HelperError(value.get("code", "helper_failed"), value.get("message", "游戏助手流程失败。"))
            try:
                code = self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                code = None
            if self.failure:
                raise self.failure
            if code != 0:
                raise HelperError("helper_incomplete", "助手恢复已观察到，但启动流程未正常完成。")
        except HelperError:
            # Closing stdin asks only our AX helper to press the original
            # Cancel/Restore control. Do not terminate the original application.
            if self.process.stdin and not self.process.stdin.closed:
                self.process.stdin.close()
            try:
                self.process.wait(timeout=7)
            except subprocess.TimeoutExpired:
                pass  # Never hide uncertain restoration by killing the helper.
            raise
        finally:
            if self.process.stdin and not self.process.stdin.closed:
                self.process.stdin.close()
            if self.process.poll() is not None:
                self.process.stdout.close()
