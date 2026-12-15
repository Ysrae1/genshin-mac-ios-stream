"""Startup-owned lifecycle for the verified TBFF3 background-touch candidate.

Importing this module does not run Wine, query a session, or arm the game.
The worker binds one host, game and calibrated window. The coordinator waits for
foreground and active media; the gate owns same-window media reconnection.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import time

VERIFIED_DLL_SHA256 = "43fd45931ee0a9069e95fea7fd4d35922a27a98c9ec29a17aa3827db0a3bc430"
BASE = Path(__file__).resolve().parent


def candidate_paths(workspace):
    base = Path(workspace) / "direct-bridge/research/background-input/focus-filter"
    return base, base / "build/TouchBridgeGame.dll", base / "run-game-focus-filter.cmd"


def verified_command(workspace):
    base, dll, command = candidate_paths(workspace)
    required = [dll, command, base / "session_gate.py", base / "run_when_foreground.py",
                base.parents[1] / "game-startup-observation/focus-watch.exe"]
    if (not all(p.is_file() for p in required)
            or hashlib.sha256(dll.read_bytes()).hexdigest() != VERIFIED_DLL_SHA256):
        raise ValueError("background_touch_candidate_unverified")
    return command


def private_write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + "." + secrets.token_hex(6))
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as output:
            json.dump(value, output, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def process_identity(pid):
    if type(pid) is not int or pid <= 0:
        return None
    try:
        value = subprocess.run(["/bin/ps", "-ww", "-p", str(pid), "-o", "uid=,lstart=,command="],
                               capture_output=True, text=True, timeout=1, check=False,
                               env={**os.environ, "LC_ALL": "en_US.UTF-8"})
        fields = value.stdout.strip().split(None, 6)
        if value.returncode or len(fields) != 7 or int(fields[0]) != os.getuid():
            return None
        return {"pid": pid, "birth": " ".join(fields[1:6]), "command": fields[6]}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def runtime_paths(runtime):
    root = runtime.runtime_directory
    return root / "background-game.private.json", root / "background-worker.private.json"


def note_loaded_game(runtime, calibration):
    """Record a pinned CX25 launch or a verified, already-loaded ARM game."""
    engine = getattr(runtime, "engine", "cx25")
    game_file, _ = runtime_paths(runtime)
    mac_pid, windows_pid = calibration.get("pid"), calibration.get("windows_pid")
    identity = process_identity(mac_pid)
    if identity is None or type(windows_pid) is not int or windows_pid <= 0:
        return False
    if engine == "arm":
        if not runtime.verified_arm_pid(mac_pid) or process_identity(mac_pid) != identity:
            return False
    elif engine != "cx25" or not re.search(
            r'(?:^|[/\\\s])YuanShen[.]exe(?:[\s"\x27]|$)', identity["command"], re.IGNORECASE):
        return False
    private_write(game_file, {"schema": 1, "engine": engine, "game": identity, "windows_pid": windows_pid,
                              "dll_sha256": VERIFIED_DLL_SHA256})
    return True


def loaded_game(runtime, calibration):
    game_file, _ = runtime_paths(runtime)
    value = read_json(game_file)
    if (not isinstance(value, dict) or value.get("schema") != 1
            or value.get("engine", "cx25") not in ("cx25", "arm")
            or value.get("engine", "cx25") != getattr(runtime, "engine", "cx25")
            or value.get("dll_sha256") != VERIFIED_DLL_SHA256
            or not isinstance(value.get("game"), dict)
            or value["game"].get("pid") != calibration.get("pid")
            or value.get("windows_pid") != calibration.get("windows_pid")
            or process_identity(value["game"]["pid"]) != value["game"]):
        return None
    return value


def current_worker(runtime):
    _, worker_file = runtime_paths(runtime)
    value = read_json(worker_file)
    if not isinstance(value, dict) or not isinstance(value.get("worker"), dict):
        return None
    identity = value["worker"]
    if (str(BASE / "background_touch.py") not in identity.get("command", "")
            or process_identity(identity.get("pid")) != identity):
        return None
    return value


def ready_worker(process, request_file, *, timeout=4, sleep=time.sleep, clock=time.monotonic):
    """Read identity only after Python's launcher exec has finished in the child."""
    deadline = clock() + timeout
    while True:
        ready = read_json(request_file.parent / "ready.private.json")
        if isinstance(ready, dict) and ready.get("schema") == 1:
            identity = ready.get("worker")
            if (isinstance(identity, dict) and identity.get("pid") == process.pid
                    and str(BASE / "background_touch.py") in identity.get("command", "")
                    and process_identity(process.pid) == identity):
                return identity
            return None
        if process.poll() is not None or clock() >= deadline:
            return None
        sleep(0.05)


def ensure_worker(runtime, calibration, *, game_reused):
    """Preserve external/manual runs; only start for our recorded host/game."""
    owner = runtime.owned_session()
    if owner is None:
        return "external_host_preserved"
    base, _, _ = candidate_paths(runtime.workspace)
    if (base / "focus-filter.arm").exists() or (base / "focus-filter.arm.lock").exists():
        return "existing_filter_preserved"
    window_id = calibration.get("window_id")
    if type(window_id) is not int or window_id <= 0:
        return "calibration_window_invalid"
    engine = getattr(runtime, "engine", "cx25")
    if (engine == "arm" or not game_reused) and not note_loaded_game(runtime, calibration):
        return "game_reload_required"
    game = loaded_game(runtime, calibration)
    if game is None:
        return "game_reload_required"
    existing = current_worker(runtime)
    if existing is not None:
        if existing.get("engine", "cx25") == engine and existing.get("server") == owner["server"]:
            return "waiting_or_active"
        return "other_worker_preserved"
    verified_command(runtime.workspace)
    run_directory = runtime.runtime_directory / ("background-touch-" + secrets.token_hex(8))
    run_directory.mkdir(mode=0o700)
    request_file = run_directory / "request.private.json"
    private_write(request_file, {"schema": 1, "engine": engine, "server": owner["server"], "game": game["game"],
                                "windows_pid": game["windows_pid"], "window_id": window_id})
    output = os.open(run_directory / "worker.private.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(output, "w") as log:
        process = subprocess.Popen([sys.executable, str(BASE / "background_touch.py"),
                                    "--workspace", str(runtime.workspace), "--request", str(request_file)],
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   start_new_session=True, close_fds=True)
    worker = ready_worker(process, request_file)
    if worker is None:
        # No unverified PID is signalled. The child still has its host/game
        # identity checks and exits when that host ends.
        return "worker_identity_unavailable"
    _, record_file = runtime_paths(runtime)
    private_write(record_file, {"schema": 1, "engine": engine, "worker": worker, "server": owner["server"],
                                "request": str(request_file)})
    return "waiting_for_phone_and_foreground"


def stop_worker(runtime, owner):
    worker = current_worker(runtime)
    if (worker is None or worker.get("server") != owner["server"]
            or worker.get("engine", "cx25") != getattr(runtime, "engine", "cx25")):
        return False
    if current_worker(runtime) != worker:
        return False
    try:
        os.kill(worker["worker"]["pid"], signal.SIGTERM)
    except ProcessLookupError:
        pass
    except OSError:
        # Ending the owned host will independently revoke the gate's session.
        return False
    return True


def run_worker(workspace, request_file, *, runtime=None, gate=None, sleep=time.sleep):
    request = read_json(request_file)
    if (not isinstance(request, dict) or request.get("schema") != 1
            or request.get("engine", "cx25") not in ("cx25", "arm")
            or not isinstance(request.get("server"), list) or len(request["server"]) != 5
            or not isinstance(request.get("game"), dict)
            or type(request.get("windows_pid")) is not int or request["windows_pid"] <= 0
            or type(request.get("window_id")) is not int or request["window_id"] <= 0):
        return 2
    engine = request.get("engine", "cx25")
    # Import source only. Neither module's CLI entry point runs here.
    if runtime is None:
        import launch
        runtime = launch.StartupRuntime(workspace, engine=engine)
    if getattr(runtime, "engine", "cx25") != engine:
        return 2
    base, _, _ = candidate_paths(workspace)
    if gate is None:
        spec = importlib.util.spec_from_file_location("startup_session_gate", base / "session_gate.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
    state_file = request_file.parent / "state.private.json"
    child, reason, last_state = None, "session_ended", None
    def state(value):
        nonlocal last_state
        if value != last_state:
            private_write(state_file, {"state": value, "updated_at": time.time()})
            last_state = value
    def stop(_signal, _frame):
        raise gate.StopGate("stopped")
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    def still_owned():
        owner = runtime.owned_session()
        return (owner is not None and owner["server"] == request["server"]
                and process_identity(request["game"]["pid"]) == request["game"])
    try:
        worker = process_identity(os.getpid())
        if worker is None or not still_owned():
            return 2
        private_write(request_file.parent / "ready.private.json", {"schema": 1, "worker": worker})
        state("waiting_for_phone")
        session = runtime.bridge / "phone/session.json"
        host, port, token = gate.load_private_session(session)
        while still_owned():
            status = gate.fetch_status(host, port, token, 1)
            try:
                gate.active_identity(status)
            except gate.StopGate as error:
                if str(error) not in ("session_inactive", "native_stream_inactive"):
                    raise
                sleep(1)
                continue
            # The coordinator samples capture identity only once foreground
            # and active media coincide, so reconnects during waiting are safe.
            state("waiting_for_foreground")
            with (request_file.parent / "coordinator.private.log").open("w") as output:
                os.chmod(output.name, 0o600)
                child = subprocess.Popen([sys.executable, str(base / "run_when_foreground.py"),
                    "--engine", engine,
                    "--windows-pid", str(request["windows_pid"]), "--session-file", str(session),
                    "--wait-until-foreground", "--expected-window", str(request["window_id"]),
                    "--output-dir", str(request_file.parent / "coordinator")],
                    stdin=subprocess.DEVNULL, stdout=output, stderr=output, close_fds=True)
                while child.poll() is None and still_owned():
                    # Process identities are checked at 1 Hz; the gate owns
                    # the faster authenticated 800 ms revocation deadline.
                    events_file = request_file.parent / "coordinator/events.private.jsonl"
                    try:
                        events = [json.loads(line) for line in events_file.read_text().splitlines()]
                        if any(event.get("event") == "ARMED" for event in events):
                            state("active")
                    except (OSError, ValueError):
                        pass
                    sleep(1)
            reason = "coordinator_finished" if child.poll() is not None else "session_ended"
            break
    except gate.StopGate as error:
        reason = str(error)
    except Exception:
        reason = "worker_io_failed"
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                reason = "coordinator_cleanup_pending"
        state(reason)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--request", type=Path, required=True)
    args = parser.parse_args()
    sys.exit(run_worker(args.workspace, args.request))
