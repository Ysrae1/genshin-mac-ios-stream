#!/usr/bin/env python3
"""Explicit one-run coordinator. Starts one read-only Wine watcher, never a game."""
import argparse
from datetime import datetime
import importlib.util
import json
import os
import secrets
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

from session_gate import StopGate, active_identity, fetch_status, load_private_session, ServerSessionIdentity

BASE = Path(__file__).resolve().parent
WATCH = BASE.parents[1] / "game-startup-observation" / "focus-watch.exe"


def watcher_command(engine, windows_pid, continuous):
    if engine not in ("cx25", "arm"):
        raise ValueError("unknown_engine")
    spec = importlib.util.spec_from_file_location(
        "startup_engine", BASE.parents[2] / "macos/startup/engine.py")
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    return [str(config.wine_path(engine)), "--bottle", config.bottle(engine), "--no-update",
            str(WATCH), str(windows_pid), *(["--continuous"] if continuous else [])]


def is_fresh_foreground(sample, received, pid, now_wall, now_tick):
    try:
        source_time = datetime.fromisoformat(sample["utc"].replace("Z", "+00:00")).timestamp()
        return (sample.get("target_pid") == pid and sample.get("target_foreground") is True
                and sample.get("target_gui_valid") is True
                and sample.get("target_owner_mismatch") is False
                and 0 <= now_tick - received <= .35 and 0 <= now_wall - source_time <= .5)
    except (KeyError, ValueError, TypeError):
        return False


def installed_line(line, pid):
    return f" pid={pid} " in line and " FOCUS_FILTER_INSTALLED " in line


def require_expected_capture(identity, expected):
    if expected is not None and identity != tuple(expected):
        raise StopGate("expected_capture_changed")


def waiting_identity(status, expected_capture, expected_window, continuous):
    native = status.get("native_video") if isinstance(status, dict) else None
    if expected_window is not None and (not isinstance(native, dict) or native.get("window_id") != expected_window):
        raise StopGate("game_window_changed")
    try:
        identity, _ = active_identity(status)
    except StopGate as error:
        if continuous and str(error) in ("session_inactive", "native_stream_inactive"):
            return None
        raise
    require_expected_capture(identity, expected_capture)
    return identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("cx25", "arm"), default="cx25")
    parser.add_argument("--windows-pid", type=int, required=True)
    parser.add_argument("--session-file", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--expected-capture", type=int, nargs=3)
    parser.add_argument("--expected-window", type=int)
    parser.add_argument("--wait-until-foreground", action="store_true")
    args = parser.parse_args()
    if args.wait_until_foreground and (args.expected_window is None or args.expected_window <= 0):
        parser.error("persistent waiting requires a positive expected window")
    if not 0 < args.windows_pid <= 0xffffffff:
        parser.error("positive current Windows game PID required")
    if args.expected_capture is not None and min(args.expected_capture) <= 0:
        parser.error("positive capture PID, window ID and generation required")
    args.output_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    os.chmod(args.output_dir, 0o700)
    def private(name):
        fd = os.open(args.output_dir / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        return os.fdopen(fd, "w", buffering=1)
    events, focus_out, watch_err, gate_out = [private(name) for name in
        ("events.private.jsonl", "focus.private.jsonl", "watch.private.log", "gate.private.log")]
    def emit(event, **fields):
        record = {"event": event, "time": time.time(), "monotonic": time.monotonic(), **fields}
        events.write(json.dumps(record) + "\n")
        print(json.dumps(record), flush=True)
    latest, lock = {}, threading.Lock()
    control_nonce = secrets.token_hex(16)
    confirmation_path = args.output_dir / "installation.private.json"
    watcher = gate = reader = None
    began = time.monotonic()
    wait_deadline = float("inf") if args.wait_until_foreground else began + 45
    reason, armed = "wait_timeout", False
    def interrupt(_sig, _frame):
        raise StopGate("interrupted")
    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    try:
        host, port, token = load_private_session(args.session_file)
        server_identity = ServerSessionIdentity(args.session_file, (host, port, token))
        watcher = subprocess.Popen(watcher_command(args.engine, args.windows_pid, args.wait_until_foreground),
                                   stdout=subprocess.PIPE,
                                   stderr=watch_err, text=True, bufsize=1)
        emit("WATCH_STARTED", watcher_pid=watcher.pid, windows_pid=args.windows_pid)
        def read_watch():
            last_saved, last_focus = 0, None
            for line in watcher.stdout:
                try:
                    sample = json.loads(line)
                except (ValueError, TypeError):
                    continue
                received = time.monotonic()
                focused = sample.get("target_foreground")
                if focused != last_focus or received - last_saved >= 5:
                    focus_out.write(json.dumps({"received_time": time.time(), "sample": sample}) + "\n")
                    last_saved, last_focus = received, focused
                with lock:
                    latest.update(sample=sample, received=received)
        reader = threading.Thread(target=read_watch, daemon=True)
        reader.start()
        def foreground():
            with lock:
                return is_fresh_foreground(latest.get("sample", {}), latest.get("received", 0),
                                           args.windows_pid, time.time(), time.monotonic())
        while time.monotonic() < wait_deadline:
            if watcher.poll() is not None:
                raise StopGate("watch_ended_before_ready")
            if not foreground():
                time.sleep(.1)
                continue
            server_identity.check()
            identity = waiting_identity(fetch_status(host, port, token, wait_deadline - time.monotonic()),
                                        args.expected_capture, args.expected_window, args.wait_until_foreground)
            server_identity.check()
            if identity is None or not foreground():
                time.sleep(.25)
                continue
            log_path = BASE / "focus-filter.private.log"
            with log_path.open("rb") as dll_log:
                dll_log.seek(0, 2)
                offset = dll_log.tell()
                gate = subprocess.Popen([sys.executable, str(BASE / "session_gate.py"),
                    "--session-file", str(args.session_file), "--windows-pid", str(args.windows_pid),
                    "--expected-capture", *map(str, identity),
                    "--installation-confirmation", str(confirmation_path),
                    "--session-nonce", control_nonce], stdout=gate_out, stderr=gate_out)
                emit("GATE_STARTED", gate_pid=gate.pid, dll_offset=offset, capture_identity=identity)
                install_deadline = time.monotonic() + 3
                pending = b""
                while True:
                    if not armed and time.monotonic() >= install_deadline:
                        raise StopGate("install_timeout")
                    chunk = dll_log.read(65536)
                    if chunk:
                        pending += chunk
                        lines = pending.split(b"\n")
                        pending = lines.pop()
                        for raw in lines:
                            line = raw.decode("utf-8", errors="replace")
                            if not armed and installed_line(line, args.windows_pid):
                                if not foreground():
                                    raise StopGate("focus_lost_before_install")
                                with private("installation.pending.private.json") as confirmation:
                                    json.dump({"nonce": control_nonce, "windows_pid": args.windows_pid,
                                               "installed": True}, confirmation)
                                os.replace(args.output_dir / "installation.pending.private.json", confirmation_path)
                                armed = True
                                emit("ARMED", dll_offset=dll_log.tell(), foreground_confirmed=foreground(), dll_line=line)
                                # Foreground admission is complete; the gate now owns
                                # continuity. No permanent focus sampling is needed.
                                if watcher.poll() is None:
                                    watcher.terminate()
                            elif armed and f" pid={args.windows_pid} " in line and " FOCUS_FILTER_RESTORED " in line:
                                emit("RESTORED", dll_line=line)
                                raise StopGate("dll_restored")
                    if gate.poll() is not None:
                        reason = "gate_finished" if gate.returncode == 0 else "gate_failed"
                        break
                    time.sleep(.025)
            break  # Never start another gate automatically.
    except StopGate as error:
        reason = str(error)
    except Exception:
        reason = "coordinator_io_failed"
    finally:
        for process in (gate, watcher):
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
        if reader is not None:
            reader.join(timeout=1)
        emit("FINISHED", reason=reason, armed=armed)
        for output in (events, focus_out, watch_err, gate_out):
            output.close()
    return 0 if armed and reason == "gate_finished" else 2


if __name__ == "__main__":
    raise SystemExit(main())
