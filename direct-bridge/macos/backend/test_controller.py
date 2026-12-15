"""Offline controller tests. Never spawn real services, enumerate windows or open sockets."""
import copy
import errno
import importlib.util
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import controller as c

WINDOW = {"window_id": 77, "pid": 100, "frame_points": {"x": 5, "y": 10, "width": 900, "height": 500},
          "application": "YuanShen.exe", "title": "原神", "on_screen": True}
CALIBRATION = {"window_id": 77, "pid": 100, "frame_points": WINDOW["frame_points"],
               "client_rect": [0, 0.06, 1, 0.94], "client_width": 1800, "client_height": 940,
               "measured_at": 990, "host": "192.168.1.20"}
TOKEN = "test_token_0123456789"


class FakeRuntime:
    def __init__(self):
        self.values = {"macos/runtime/calibration.json": copy.deepcopy(CALIBRATION)}
        self.window_list = [copy.deepcopy(WINDOW)]
        self.spawned = []
        self.stopped = []
        self.ui_preflight_samples = []
        self.identities = {}
        self.process = Mock(pid=200)
        self.process.poll.return_value = None
        self.response = {"mode": "game", "running": False,
                         "native_video": {"window_id": 77, "client_rect_source": "configured",
                                          "client_rect_normalized": dict(zip(c.FRAME_KEYS, CALIBRATION["client_rect"])),
                                          "active": False, "state": "ready", "frames_received": 0}}

    def windows(self): return copy.deepcopy(self.window_list)
    def launch_host(self, address, *, auto_rebind): return address
    def record_screen_capture_preflight(self, ui_sample=None): self.ui_preflight_samples.append(ui_sample)
    def read(self, path): return copy.deepcopy(self.values.get(path))
    def identity(self, pid): return self.identities.get(pid)
    def channels(self, server, connection, host, now):
        return {"lan": {"state": "ready", "message": "等待手机"}}
    def status(self, host, port, token):
        assert token == TOKEN
        return copy.deepcopy(self.response)
    def spawn(self, calibration, host, seconds):
        self.spawned.append((calibration, host, seconds))
        return self.process
    def stop(self, process, identity): self.stopped.append((process.pid, identity))

    def publish(self, parent=200):
        self.identities[300] = (300, parent, 300, "Fri Nov 6 12:00:00 2026", "python /workspace/direct-bridge/phone/server.py")
        meta = {"pid": 300, "host": CALIBRATION["host"], "mode": "game", "port": 8000,
                "expires_at": 1600, "token": TOKEN}
        self.values["phone/session.json"] = meta
        self.values["session/connection.private.json"] = {"pid": 300, "expires_at": 1600,
                                                        "url": f"http://{meta['host']}:8000/#token={TOKEN}"}


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.runtime = FakeRuntime()
        self.events = []
        self.now = 1000
        self.controller = c.Controller(self.runtime, self.events.append, clock=lambda: self.now)

    def state(self): return self.events[-1]["state"]

    def test_passive_launch_and_repeated_ticks_never_enumerate_windows(self):
        self.runtime.publish(parent=999)
        self.runtime.game_processes = Mock(return_value=[(100, "game")])
        self.runtime.windows = Mock(side_effect=AssertionError("background must not enumerate windows"))
        controller = c.Controller(self.runtime, self.events.append, clock=lambda: self.now,
                                  passive_status=True)
        controller.refresh_passive()
        self.assertEqual(self.state(), "pairing")
        self.runtime.response["running"] = True
        self.runtime.response["native_video"].update(active=True, frames_received=4)
        for _ in range(3):
            self.now += 3
            controller.tick()
        self.assertEqual(self.state(), "connected")
        self.runtime.game_processes.return_value = []
        self.now += 3
        controller.tick()
        self.assertEqual(self.state(), "waiting_game")
        self.assertNotIn("url", self.events[-1])
        self.runtime.windows.assert_not_called()
        self.assertEqual(self.runtime.ui_preflight_samples, [])
        self.assertEqual(self.runtime.stopped, [])

    def test_borderless_measurement_requires_real_client_match(self):
        mac = {"window_id": 78, "pid": 101,
               "frame_points": {"x": 100, "y": 150, "width": 1311, "height": 603}}
        win = {"schema": 1, "matches": 1, "image_basename": "YuanShen.exe",
               "class_name": "UnityWndClass", "pid": 236, "hwnd": "0x30054",
               "visible": True, "minimized": False, "style": 0x90000000, "exstyle": 0,
               "frame": [200, 300, 2822, 1506], "client": [0, 0, 2622, 1206],
               "client_origin": [200, 300]}
        result = c.measured_borderless_calibration(mac, win, CALIBRATION, 1000)
        self.assertEqual(result["client_rect"], [0, 0, 1, 1])
        self.assertEqual(result["window_id"], 78)
        self.assertEqual(result["client_height"], 1206)
        for change in ({"matches": 2}, {"image_basename": "Other.exe"},
                       {"class_name": "Other"}, {"minimized": True},
                       {"style": 0x90c40000}, {"exstyle": 0x200},
                       {"client_origin": [200, 356]}, {"client": [0, 0, 2622, 1150]},
                       {"frame": [200, 244, 2822, 1506]}):
            with self.subTest(change=change), self.assertRaises(c.Invalid):
                c.measured_borderless_calibration(mac, {**win, **change}, CALIBRATION, 1000)
        with self.assertRaises(c.Invalid):
            c.measured_borderless_calibration({**mac, "frame_points": {**mac["frame_points"], "x": 110}},
                                             win, CALIBRATION, 1000)

    def test_new_window_uses_measured_borderless_fallback_only_on_invalid_calibration(self):
        self.runtime.measure_borderless = Mock(return_value=CALIBRATION)
        self.controller.refresh()
        self.runtime.measure_borderless.assert_not_called()
        self.runtime.window_list[0]["window_id"] = 78
        self.runtime.measure_borderless.return_value = {**CALIBRATION, "window_id": 78,
                                                      "client_rect": [0, 0, 1, 1]}
        self.controller.refresh()
        self.assertEqual(self.state(), "ready")
        self.assertEqual(self.controller.calibration["client_rect"], [0, 0, 1, 1])
        self.runtime.measure_borderless.assert_called_once()

    def start(self): self.controller.command({"command": "start"})

    def test_waiting_and_calibration_and_ready(self):
        self.runtime.window_list = []
        self.controller.refresh()
        self.assertEqual(self.state(), "waiting_game")
        self.runtime.window_list = [WINDOW]
        self.runtime.values.clear()
        self.controller.refresh()
        self.assertEqual(self.state(), "needs_calibration")
        self.runtime.values["macos/runtime/calibration.json"] = CALIBRATION
        self.controller.refresh()
        self.assertEqual(self.state(), "ready")
        self.assertFalse(self.runtime.spawned)

    def test_repeated_identical_refresh_always_replies(self):
        for state in ("waiting_game", "needs_calibration", "ready", "pairing"):
            with self.subTest(state=state):
                runtime = FakeRuntime()
                events = []
                controller = c.Controller(runtime, events.append, clock=lambda: 1000)
                if state == "waiting_game":
                    runtime.window_list = []
                elif state == "needs_calibration":
                    runtime.values.clear()
                elif state == "pairing":
                    runtime.publish(parent=999)
                for index in range(3):
                    self.assertTrue(controller.command({"command": "refresh"}))
                    self.assertEqual(len(events), index + 1)
                    self.assertEqual(events[-1]["state"], state)
                self.assertEqual(events[0], events[1])
                self.assertEqual(events[1], events[2])
                self.assertFalse(runtime.spawned)
                self.assertFalse(runtime.stopped)

    def test_refresh_during_startup_replies_without_connection_file(self):
        self.start()
        self.assertEqual(self.state(), "starting")
        for command in ("refresh", "refresh", "start"):
            before = len(self.events)
            self.controller.command({"command": command})
            self.assertEqual(len(self.events), before + 1)
            self.assertEqual(self.state(), "starting")
        self.assertEqual(len(self.runtime.spawned), 1)

    def test_refresh_forwards_each_ui_sample_without_starting_services(self):
        for sample in (False, True, False):
            self.controller.command({"command": "refresh", "ui_screen_capture_preflight": sample})
        self.controller.command({"command": "refresh"})
        self.assertEqual(self.runtime.ui_preflight_samples, [False, True, False, None])
        self.assertFalse(self.runtime.spawned)
        self.assertFalse(self.runtime.stopped)

    def test_repeated_stop_and_invalid_command_always_reply(self):
        for command in ("stop", "stop", "unknown", "unknown", "quit"):
            before = len(self.events)
            self.controller.command({"command": command})
            self.assertEqual(len(self.events), before + 1)

    def test_background_refresh_still_deduplicates_unchanged_state(self):
        self.controller.refresh()
        self.controller.refresh()
        self.assertEqual(len(self.events), 1)

    def test_reject_stale_pid_window_frame_time_and_crop(self):
        for change in ({"pid": 999}, {"window_id": 99}, {"frame_points": dict(WINDOW["frame_points"], width=901)},
                       {"frame_points": dict(WINDOW["frame_points"], height=501)},
                       {"measured_at": 0}, {"measured_at": -1}, {"measured_at": 1010},
                       {"measured_at": float("nan")}, {"client_rect": [0, 0, 2, 1]}):
            self.runtime.values["macos/runtime/calibration.json"] = {**CALIBRATION, **change}
            self.start()
            self.assertEqual(self.state(), "needs_calibration")
        self.assertFalse(self.runtime.spawned)

    def test_translated_old_calibration_keeps_original_measurement_and_crop(self):
        self.now += 7200
        stored = self.runtime.values["macos/runtime/calibration.json"]
        stored["max_age_seconds"] = 3600
        original = copy.deepcopy(stored)
        self.runtime.window_list[0]["frame_points"].update(x=100, y=161)
        self.controller.refresh()
        self.assertEqual(self.state(), "ready")
        self.start()
        self.assertEqual(self.state(), "starting")
        self.assertEqual(self.runtime.spawned[0][0], original)
        self.assertEqual(stored, original)

    def test_old_calibration_attaches_only_to_matching_live_native_crop(self):
        self.now += 7200
        self.runtime.publish(parent=999)
        self.runtime.values["phone/session.json"]["expires_at"] = self.now + 600
        self.runtime.window_list[0]["frame_points"].update(x=-900, y=161)
        self.controller.refresh()
        self.assertEqual(self.state(), "pairing")
        self.assertEqual(self.controller.calibration["measured_at"], CALIBRATION["measured_at"])
        self.runtime.response["native_video"]["client_rect_normalized"]["y"] += .01
        self.controller.tick(force_geometry=True)
        self.assertEqual(self.state(), "error")
        self.assertNotIn("url", self.events[-1])
        self.assertFalse(self.runtime.stopped)

    def test_start_and_own_real_session_pairing_without_controller(self):
        self.start()
        self.assertEqual(self.state(), "starting")
        self.runtime.publish()
        self.controller.tick()
        self.assertEqual(self.state(), "pairing")
        self.assertIn("url", self.events[-1])
        self.assertNotIn("external_owner", self.events[-1])

    def test_connected_requires_controller_and_native_frames(self):
        self.start()
        self.runtime.publish()
        self.runtime.response["running"] = True
        self.runtime.response["native_video"].update(active=True, frames_received=4)
        self.controller.tick()
        self.assertEqual(self.state(), "connected")
        self.runtime.response["running"] = False
        self.now += 1
        self.controller.tick()
        self.assertEqual(self.state(), "pairing")

    def test_forged_link_not_published(self):
        self.start()
        self.runtime.publish()
        self.runtime.values["session/connection.private.json"]["url"] = "http://attacker.invalid/#token=fake"
        self.controller.tick()
        self.assertEqual(self.state(), "starting")
        self.assertFalse(any("url" in event for event in self.events))

    def test_unrelated_server_never_adopted_as_owned(self):
        self.start()
        self.runtime.publish(parent=999)
        self.controller.tick()
        self.assertIsNone(self.controller.owned_server)
        self.controller.stop()
        self.assertEqual(self.runtime.stopped, [(200, None)])
        self.assertFalse(any("url" in event for event in self.events))

    def test_translation_preserves_owned_and_external_live_connections(self):
        for external in (False, True):
            with self.subTest(external=external):
                self.setUp()
                if not external: self.start()
                self.runtime.publish(parent=999 if external else 200)
                self.runtime.response["running"] = True
                self.runtime.response["native_video"].update(active=True, frames_received=4)
                self.controller.refresh()
                self.runtime.window_list[0]["frame_points"].update(x=100, y=161)
                self.controller.tick(force_geometry=True)
                self.assertEqual(self.state(), "connected")
                self.assertIn("url", self.events[-1])
                self.assertEqual(self.controller.window["frame_points"]["y"], 161)
                self.assertEqual(self.controller.calibration["measured_at"], CALIBRATION["measured_at"])
                self.assertFalse(self.runtime.stopped)

    def test_identity_and_size_changes_stop_owned_host_or_detach_external(self):
        for external in (False, True):
            for change in ({"pid": 999}, {"window_id": 99}, {"on_screen": False},
                           {"frame_points": dict(WINDOW["frame_points"], width=901)},
                           {"frame_points": dict(WINDOW["frame_points"], height=501)}):
                with self.subTest(external=external, change=change):
                    self.setUp()
                    if not external: self.start()
                    self.runtime.publish(parent=999 if external else 200)
                    self.controller.refresh()
                    self.runtime.window_list[0].update(change)
                    self.controller.tick(force_geometry=True)
                    self.assertEqual(self.state(), "waiting_game" if change.get("on_screen") is False else "needs_calibration")
                    self.assertEqual(len(self.runtime.stopped), 0 if external else 1)
                    self.assertNotIn("url", self.events[-1])

    def test_external_is_readonly_and_quit_does_not_kill(self):
        self.runtime.publish(parent=999)
        self.controller.refresh()
        self.assertEqual(self.state(), "pairing")
        self.assertTrue(self.events[-1]["external_owner"])
        self.controller.command({"command": "stop"})
        self.controller.command({"command": "start"})
        self.assertFalse(self.runtime.spawned)
        self.assertFalse(self.runtime.stopped)
        self.assertFalse(self.controller.command({"command": "quit"}))
        self.assertFalse(self.runtime.stopped)

    def test_owned_renewal_passes_original_hour_limit_and_metadata_copy_lag(self):
        self.start()
        self.runtime.publish()
        self.controller.tick()
        self.now = 5000
        self.runtime.values["phone/session.json"]["expires_at"] = 5600
        # prepare's private URL copy may trail atomic server metadata briefly.
        self.runtime.response.update(expires_at=5600, renew_on_activity=True, idle_timeout_seconds=600)
        self.controller.tick()
        self.assertEqual(self.state(), "pairing")
        self.assertEqual(self.events[-1]["expires_at"], 5600)
        self.assertFalse(self.runtime.stopped)

    def test_external_refreshes_lease_before_testing_cached_expiry(self):
        self.runtime.publish(parent=999)
        self.controller.refresh()
        self.now = 1601
        self.runtime.values["phone/session.json"]["expires_at"] = 2200
        self.controller.tick()
        self.assertEqual(self.state(), "pairing")
        self.assertEqual(self.events[-1]["expires_at"], 2200)
        self.now = 2201
        self.controller.tick()
        self.assertEqual(self.state(), "stopped")
        self.assertFalse(self.runtime.stopped)

    def test_external_wrong_native_window_never_shows_url(self):
        self.runtime.publish(parent=999)
        self.runtime.response["native_video"]["window_id"] = 88
        self.controller.refresh()
        self.assertEqual(self.state(), "error")
        self.assertFalse(any("url" in event for event in self.events))
        self.assertFalse(self.runtime.stopped)

    def test_expired_external_metadata_rejected(self):
        self.runtime.publish(parent=999)
        self.runtime.values["phone/session.json"]["expires_at"] = 999
        self.controller.refresh()
        self.assertEqual(self.state(), "error")
        self.assertFalse(any("url" in event for event in self.events))

    def test_quit_cleans_owned_host(self):
        self.start()
        self.runtime.publish()
        self.assertFalse(self.controller.command({"command": "quit"}))
        self.assertEqual(self.runtime.stopped[0][0], 200)
        self.assertEqual(self.runtime.stopped[0][1][0], 300)

    def test_timeout_does_not_show_fake_pairing(self):
        self.start()
        self.now += 15
        self.controller.tick()
        self.assertEqual(self.state(), "error")
        self.assertEqual(len(self.runtime.stopped), 1)
        self.assertFalse(any("url" in event for event in self.events))

    def test_bad_lifetime_and_host_do_not_spawn(self):
        for command in ({"seconds": 3601}, {"seconds": float("nan")}, {"host": "0.0.0.0"}, {"host": "8.8.8.8"}):
            self.controller.command({"command": "start", **command})
            self.assertEqual(self.state(), "error")
        self.assertFalse(self.runtime.spawned)


class RuntimeTests(unittest.TestCase):
    def test_start_rebinds_stale_address_to_the_previous_subnet(self):
        listing = """en0: flags=8863<UP,RUNNING>
\tinet 192.168.1.65 netmask 0xffffff00 broadcast 192.168.1.255
en5: flags=8863<UP,RUNNING>
\tinet 10.0.0.25 netmask 0xffffff00 broadcast 10.0.0.255
utun5: flags=8051<UP,RUNNING>
\tinet 192.168.1.26 netmask 0xffffff00
"""
        with patch.object(c, "bindable_host", side_effect=lambda ip: ip in {"192.168.1.65", "10.0.0.25", "192.168.1.26"}), \
                patch.object(c.subprocess, "check_output", return_value=listing):
            runtime = c.Runtime(Path.cwd())
            self.assertEqual(runtime.launch_host(CALIBRATION["host"], auto_rebind=True), "192.168.1.65")
            with self.assertRaisesRegex(c.Invalid, "指定的"):
                runtime.launch_host(CALIBRATION["host"], auto_rebind=False)
            with self.assertRaisesRegex(c.Invalid, "多个"):
                runtime.launch_host("192.168.5.20", auto_rebind=True)
            self.assertEqual(runtime.launch_host("10.0.0.25", auto_rebind=True), "10.0.0.25")

    def test_channel_process_inventory_preserves_complete_unicode_paths(self):
        runtime = c.Runtime(Path("/workspace with space/触控串流"))
        command = f"/usr/bin/python3 {runtime.prepare} --window-id 77"
        result = Mock(returncode=0, stdout=f"200 1 Fri Nov 6 12:00:00 2026 {command}\n")
        with patch.object(c.subprocess, "run", return_value=result) as run:
            self.assertEqual(runtime.channel_processes()[200][2], command)
            self.assertTrue(runtime.python_script(command, runtime.prepare))
        self.assertIn("-axww", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "en_US.UTF-8")

    def channel_fixture(self):
        runtime = c.Runtime(Path("/workspace with space"))
        now = 1794000100
        command = f"/usr/bin/python3 {runtime.server} --mode game"
        birth = c.datetime.datetime.fromtimestamp(now - 100).strftime("%a %b %d %H:%M:%S %Y")
        server = (300, 200, 300, birth, command)
        connection = {"port": 8000, "token": TOKEN}
        session = {"pid": 300, "host": "192.168.1.20", "mode": "game", "port": 8000,
                   "token": TOKEN, "expires_at": now + 600}
        processes = {200: (1, now - 101, f"/usr/bin/python3 {runtime.prepare} --window-id 77"),
                     300: (200, now - 100, command)}
        for name, pid in (("nearby", 400), ("usb", 500)):
            command = (str(runtime.bridge / "transports/peer/build/peer-host") if name == "nearby"
                       else f"/usr/bin/python3 {runtime.bridge / 'transports/usb/coredevice/usb_standby.py'}")
            command += f" --session-file {runtime.bridge / 'phone/session.json'}"
            command += f" --status-file {runtime.bridge / 'runtime/transports' / (name + '.json')}"
            processes[pid] = (200, now - 98, command)
        values = {"phone/session.json": session,
                  "runtime/transports/nearby.json": {"ready": True, "updated_at": now - 90, "event": "path",
                                                     "evidence": {"status": "satisfied", "availableInterfaceNames": ["private"]}},
                  "runtime/transports/usb.json": {"transport": "coredevice-usb", "production": True,
                                                 "pid": 500, "helper_pid": 500, "session_pid": 300,
                                                 "updated_at": now, "state": "waiting_phone", "error": "",
                                                 "authenticated_sockets": 0,
                                                 "active_sockets": 0, "stream_bytes": 0}}
        runtime.channel_processes = lambda: processes
        runtime.read = lambda path: copy.deepcopy(values.get(path))
        return runtime, server, connection, now, processes, values

    def test_channels_require_current_session_process_and_file_provenance(self):
        for mutation in ("token", "pid", "server_birth", "parent", "helper_parent", "helper_command", "old_file", "future_file", "missing_helper"):
            with self.subTest(mutation=mutation):
                runtime, server, connection, now, processes, values = self.channel_fixture()
                if mutation in ("token", "pid"):
                    values["phone/session.json"][mutation] = "replacement"
                elif mutation == "server_birth": processes[300] = (200, now - 80, processes[300][2])
                elif mutation == "parent": processes[200] = (1, now - 101, "python /other/prepare.py")
                elif mutation == "helper_parent": processes[500] = (999, now - 98, processes[500][2])
                elif mutation == "helper_command": processes[500] = (200, now - 98, processes[500][2] + " --other-session")
                elif mutation == "old_file": values["runtime/transports/usb.json"]["updated_at"] = now - 200
                elif mutation == "future_file": values["runtime/transports/usb.json"]["updated_at"] = now + 10
                else: processes.pop(500)
                channels = runtime.channels(server, connection, "192.168.1.20", now)
                self.assertEqual(channels["usb"]["state"], "unavailable")
                self.assertNotIn(TOKEN, json.dumps(channels))
                self.assertNotIn("192.168", json.dumps(channels))
                self.assertNotIn("private", json.dumps(channels))

    def test_nearby_live_ready_event_has_no_heartbeat_or_connection_claim(self):
        runtime, server, connection, now, processes, values = self.channel_fixture()
        result = runtime.channels(server, connection, "192.168.1.20", now)
        self.assertEqual(result["nearby"]["state"], "ready")
        self.assertNotIn("已连接", result["nearby"]["message"])
        self.assertNotIn("evidence", json.dumps(result))
        processes.pop(400)
        self.assertEqual(runtime.channels(server, connection, "192.168.1.20", now)["nearby"]["state"], "unavailable")

    def test_usb_standby_matches_only_exact_production_command(self):
        for parent_flag, helper_suffix, expected in (
                ("", "", "waiting"),
                (" --usb-reuse-control", "", "waiting"),
                ("", " --reuse-control", "unavailable"),
                ("", " --follow-session --connections 6", "unavailable"),
                (" --usb-reuse-control", " --reuse-control", "unavailable"),
                (" --usb-reuse-control", " --reuse-control --other", "unavailable")):
            with self.subTest(parent_flag=parent_flag, helper_suffix=helper_suffix):
                runtime, server, connection, now, processes, _ = self.channel_fixture()
                parent, helper = processes[200], processes[500]
                processes[200] = (*parent[:2], parent[2] + parent_flag)
                processes[500] = (*helper[:2], helper[2] + helper_suffix)
                result = runtime.channels(server, connection, "192.168.1.20", now)
                self.assertEqual(result["usb"]["state"], expected)
                self.assertEqual(result["nearby"]["state"], "ready")
        runtime, server, connection, now, processes, _ = self.channel_fixture()
        helper = processes[500]
        processes[500] = (*helper[:2], helper[2].replace("coredevice/usb_standby.py", "usb_helper.py"))
        self.assertEqual(runtime.channels(server, connection, "192.168.1.20", now)["usb"]["state"], "unavailable")

    def test_usb_standby_preserves_session_and_process_guards(self):
        for mutation in ("session", "parent", "birth", "stale"):
            with self.subTest(mutation=mutation):
                runtime, server, connection, now, processes, values = self.channel_fixture()
                helper = processes[500]
                if mutation == "session": values["phone/session.json"]["token"] = "replacement"
                elif mutation == "parent": processes[500] = (999, helper[1], processes[500][2])
                elif mutation == "birth": processes[500] = (200, now - 200, processes[500][2])
                else: values["runtime/transports/usb.json"]["updated_at"] = now - 6
                self.assertEqual(runtime.channels(server, connection, "192.168.1.20", now)["usb"]["state"], "unavailable")

    def test_usb_standby_history_and_state_claim_are_not_current_streaming(self):
        runtime, server, connection, now, _, values = self.channel_fixture()
        status = values["runtime/transports/usb.json"]
        def usb(): return runtime.channels(server, connection, "192.168.1.20", now)["usb"]
        self.assertEqual(usb()["state"], "waiting")
        status.update(authenticated_sockets=6, stream_bytes=999)
        self.assertEqual(usb()["state"], "waiting")
        status.update(state="transmitting", active_sockets=2)
        self.assertEqual(usb(), {"state": "connected", "message": "已认证连接，等待影音数据。"})
        status.update(stream_bytes=1000, updated_at=now + 1)
        now += 1
        self.assertIn("正在传输影音", usb()["message"])
        now += 4
        status["updated_at"] = now
        self.assertIn("等待影音", usb()["message"])
        status.update(state="waiting_phone", active_sockets=0)
        self.assertEqual(usb()["state"], "waiting")
        status.update(state="connected", active_sockets=2)
        self.assertIn("等待影音", usb()["message"])
        now += 6
        self.assertEqual(usb()["state"], "unavailable")

    def test_usb_standby_and_waiting_need_no_traffic_counters(self):
        runtime, server, connection, now, _, values = self.channel_fixture()
        status = values["runtime/transports/usb.json"]
        for key in ("authenticated_sockets", "active_sockets", "stream_bytes"):
            status.pop(key)
        for state in ("standby", "waiting_phone"):
            status.update(state=state, error="discovering_wired_device")
            self.assertEqual(runtime.channels(server, connection, "192.168.1.20", now)["usb"]["state"], "waiting")
        status["state"] = "connected"
        self.assertEqual(runtime.channels(server, connection, "192.168.1.20", now)["usb"]["state"], "error")

    def test_usb_errors_and_lan_only_are_reported_without_stopping_session(self):
        runtime, server, connection, now, processes, values = self.channel_fixture()
        status = values["runtime/transports/usb.json"]
        for mutation in ({"error": "ambiguous_wired_devices"}, {"state": "unknown"},
                         {"state": "stopped"}, {"authenticated_sockets": True},
                         {"transport": "usbmux-USB"}, {"production": False},
                         {"pid": 999}, {"helper_pid": 999}, {"session_pid": 999},
                         {"state": "transmitting", "authenticated_sockets": 3, "active_sockets": 0},
                         {"state": "connected", "authenticated_sockets": 3, "active_sockets": 2, "stop_reason": "signal"}):
            original = copy.deepcopy(status)
            status.update(mutation)
            self.assertEqual(runtime.channels(server, connection, "192.168.1.20", now)["usb"]["state"], "error")
            status.clear(); status.update(original)
        parent = processes[200]
        processes[200] = (*parent[:2], parent[2] + " --lan-only")
        result = runtime.channels(server, connection, "192.168.1.20", now)
        self.assertEqual(result["lan"]["state"], "ready")
        self.assertEqual(result["nearby"]["state"], "unavailable")
        self.assertEqual(result["usb"]["state"], "unavailable")

    def test_preflight_refresh_replaces_launch_sample_without_overriding_other_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = c.Runtime(Path(directory))
            core_graphics = Mock()
            core_graphics.CGPreflightScreenCaptureAccess.return_value = False
            helper = Mock(returncode=77, stdout='{"screen_recording":false}')
            with patch.dict(c.os.environ, {"GENSHIN_HOST_UI_SCREEN_CAPTURE_PREFLIGHT": "0"}), \
                    patch.object(c.ctypes, "CDLL", return_value=core_graphics), \
                    patch.object(c.subprocess, "run", return_value=helper) as run:
                for sample in (False, True, False):
                    runtime.record_screen_capture_preflight(sample)
                    self.assertEqual(runtime.screen_capture_preflight,
                        {"ui": sample, "ui_source": "ui_refresh_command", "controller": False, "helper": False})
                self.assertEqual([call.args[0] for call in run.call_args_list],
                                 [[str(runtime.capture), "--preflight"]] * 3)
                core_graphics.CGRequestScreenCaptureAccess.assert_not_called()
            path = runtime.bridge / "macos/runtime/last-window-enumeration-error.json"
            self.assertEqual(json.loads(path.read_text())["screen_capture_preflight"],
                             runtime.screen_capture_preflight)

    def test_missing_or_invalid_ui_sample_never_reuses_old_grant(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = c.Runtime(Path(directory))
            core_graphics = Mock()
            core_graphics.CGPreflightScreenCaptureAccess.return_value = True
            helper = Mock(returncode=0, stdout='{"screen_recording":true}')
            with patch.dict(c.os.environ, {"GENSHIN_HOST_UI_SCREEN_CAPTURE_PREFLIGHT": "1"}), \
                    patch.object(c.ctypes, "CDLL", return_value=core_graphics), \
                    patch.object(c.subprocess, "run", return_value=helper):
                runtime.record_screen_capture_preflight(True, ui_source="controller_launch_environment")
                for sample in (None, "true", "1", 1, 0, {}, []):
                    with self.subTest(sample=sample):
                        runtime.record_screen_capture_preflight(sample)
                        self.assertIsNone(runtime.screen_capture_preflight["ui"])
                        self.assertEqual(runtime.screen_capture_preflight["ui_source"], "ui_refresh_command")
                runtime.record_screen_capture_preflight()
                self.assertIsNone(runtime.screen_capture_preflight["ui"])

    def test_window_failure_diagnostic_preserves_safe_cause_and_exit_only(self):
        secret = "private-title account@example.invalid device-id 192.168.1.20 " + TOKEN
        failures = [
            (json.dumps({"event": "error", "message": "Screen Recording permission missing; use --request-permission explicitly " + secret}),
             "screen_recording_preflight_false"),
            (json.dumps({"event": "error", "message": 'Error Domain=com.apple.ScreenCaptureKit.SCStreamErrorDomain Code=-3801 "' + secret + '"'}),
             "com.apple.ScreenCaptureKit.SCStreamErrorDomain Code=-3801"),
            ("dyld: Library not loaded: /private/" + secret, "dynamic_library_load_failed"),
            (secret, "unrecognized_stderr_redacted"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            runtime = c.Runtime(Path(directory))
            for stderr, summary in failures:
                with self.subTest(summary=summary), patch.object(c.subprocess, "run",
                        return_value=Mock(returncode=1, stdout=secret, stderr=stderr)), self.assertRaises(c.Invalid):
                    runtime.windows()
                path = runtime.bridge / "macos/runtime/last-window-enumeration-error.json"
                self.assertEqual(json.loads(path.read_text()), {"type": "CaptureHelperExit", "code": 1, "stderr_summary": summary})
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                for sensitive in secret.split():
                    self.assertNotIn(sensitive, path.read_text())

    def test_window_timeout_launch_and_json_failure_are_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = c.Runtime(Path(directory))
            for error, expected_type, expected_code in (
                    (subprocess.TimeoutExpired("private-command", 4, stderr=b"private stderr"), "TimeoutExpired", None),
                    (PermissionError(errno.EACCES, "private-path"), "PermissionError", errno.EACCES)):
                with patch.object(c.subprocess, "run", side_effect=error), self.assertRaises(c.Invalid):
                    runtime.windows()
                path = runtime.bridge / "macos/runtime/last-window-enumeration-error.json"
                result = json.loads(path.read_text())
                self.assertEqual((result["type"], result["code"]), (expected_type, expected_code))
                self.assertNotIn("private", path.read_text())
            with patch.object(c.subprocess, "run", return_value=Mock(returncode=0, stdout="private invalid JSON", stderr="")), self.assertRaises(c.Invalid):
                runtime.windows()
            result = json.loads(path.read_text())
            self.assertEqual(result["stderr_summary"], "window_list_invalid_json")
            self.assertNotIn("private", path.read_text())

    def test_high_quality_bitrate_reaches_actual_server_command(self):
        runtime = c.Runtime(Path("/workspace"))
        calibration = {**CALIBRATION, "client_width": 2622}
        spec = importlib.util.spec_from_file_location("session_prepare", Path(__file__).resolve().parents[2] / "session/prepare.py")
        prepare = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(prepare)
        with patch.object(c.subprocess, "Popen") as popen:
            runtime.spawn(calibration, CALIBRATION["host"], 600)
        prepare_command = popen.call_args.args[0]
        args = prepare.parse_args(prepare_command[2:])
        command = prepare.build_command(args)
        self.assertEqual(command[command.index("--video-bitrate") + 1], "40000000")
        self.assertEqual(command[command.index("--video-width") + 1], "2622")
        self.assertEqual(command[command.index("--video-fps") + 1], "60")

    def test_identity_requires_exact_absolute_workspace_script(self):
        runtime = c.Runtime(Path("/workspace with space"))
        command = f"/opt/homebrew/bin/python3 {runtime.server} --mode game"
        result = Mock(returncode=0, stdout=f"200 300 Fri Nov 6 12:00:00 2026 {command}\n")
        with patch.object(c.subprocess, "run", return_value=result):
            self.assertEqual(runtime.identity(300)[:3], (300, 200, 300))
            result.stdout = result.stdout.replace(str(runtime.server), "/other/phone/server.py")
            self.assertIsNone(runtime.identity(300))

    def test_reused_pid_not_killed(self):
        runtime = c.Runtime(Path("/workspace"))
        process = Mock(pid=200)
        old = (300, 200, 300, "old birth", "command")
        new = (300, 1, 300, "new birth", "command")
        with patch.object(runtime, "identity", return_value=new), patch.object(c.os, "killpg") as kill:
            runtime.stop(process, old)
            kill.assert_not_called()
            process.terminate.assert_called_once()

    def test_orphan_proven_server_cleanup_targets_only_owned_group(self):
        runtime = c.Runtime(Path("/workspace"))
        process = Mock(pid=200)
        old = (300, 200, 300, "same birth", "command")
        orphan = (300, 1, 300, "same birth", "command")
        with patch.object(runtime, "identity", return_value=orphan), patch.object(c.os, "killpg") as kill, \
                patch.object(c.time, "sleep"):
            runtime.stop(process, old)
            self.assertEqual([call.args[0] for call in kill.call_args_list], [300, 300])

    def test_status_only_get_no_controller_claim(self):
        runtime = c.Runtime(Path("/workspace"))
        transport = Mock()
        transport.getresponse.return_value = Mock(status=200, read=Mock(return_value=b'{"mode":"game"}'))
        with patch.object(c.http.client, "HTTPConnection", return_value=transport):
            runtime.status("127.0.0.1", 8000, TOKEN)
        transport.request.assert_called_once_with("GET", "/status", headers={"X-Session-Token": TOKEN})
        transport.close.assert_called_once()

    def test_status_diagnostic_is_private_and_excludes_endpoint_and_token(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = c.Runtime(Path(directory))
            transport = Mock()
            sensitive = "http://192.168.1.20:8000/#token=" + TOKEN
            transport.request.side_effect = PermissionError(errno.EACCES, sensitive)
            with patch.object(c.http.client, "HTTPConnection", return_value=transport), \
                    self.assertRaises(c.Invalid) as failure:
                runtime.status("192.168.1.20", 8000, TOKEN)
            path = runtime.bridge / "macos/runtime/last-status-error.json"
            diagnostic = json.loads(path.read_text())
            self.assertEqual(set(diagnostic), {"type", "errno", "message"})
            self.assertEqual(diagnostic["type"], "PermissionError")
            self.assertEqual(diagnostic["errno"], errno.EACCES)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            for secret in ("192.168.1.20", "8000", TOKEN, "http://"):
                self.assertNotIn(secret, path.read_text())
                self.assertNotIn(secret, str(failure.exception))
            self.assertIn("可能", str(failure.exception))
            transport.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
