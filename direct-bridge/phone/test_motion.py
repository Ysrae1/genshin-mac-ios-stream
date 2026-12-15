"""Raw motion protocol boundaries; fake clocks/sinks, no game/device input."""
from copy import deepcopy
import json
import unittest

import motion
import server
import test_server


REFERENCE_ID = "a22a56b0-1928-4db8-a72d-24832684691b"
SECOND_REFERENCE_ID = "e243f24d-711c-4b5e-a6d6-9469c7e5e8f0"


def sample(sequence=1, timestamp=2000.0, **extra):
    return {
        "version": 1, "sequence": sequence,
        "referenceFrameID": REFERENCE_ID, "timestamp": timestamp,
        "rotationRate": {"x": 0.2, "y": -0.3, "z": 0.0},
        "attitude": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
        "gravity": {"x": 0.0, "y": -1.0, "z": 0.0},
        "userAcceleration": {"x": 0.0, "y": 0.0, "z": 0.0},
        "referenceFrame": motion.REFERENCE_FRAME,
        "rotationRateSource": motion.RATE_SOURCE,
        "interfaceOrientation": "landscapeRight",
        **extra,
    }


class MotionRelayTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.packets = []
        self.relay = server.Relay("test-token", self.packets.append, 600, lambda: self.now)
        self.owner = "a" * 32
        self.lease = self.relay.start(self.owner)["lease"]

    def frame(self, value, contacts=None, **extra):
        return self.relay.frame(self.owner, self.lease,
            {"contacts": contacts or [], "motion": value, **extra})

    def state(self):
        return self.relay.status()["motion"]

    def test_capability_is_host_receipt_not_game_delivery(self):
        status = self.relay.start(self.owner)
        self.assertEqual(status["capabilities"]["motion"],
                         {"version": 1, "input": "frame", "game_delivery": False})
        self.assertFalse(status["motion"]["game_delivery"])
        self.assertEqual(status["motion"]["game_provider"], "provider_unavailable")
        self.assertEqual(self.packets, [])

    def test_old_contacts_only_keeps_protocol_and_motion_unchanged(self):
        self.frame(sample())
        before = self.state()
        self.relay.frame(self.owner, self.lease, {"contacts": [test_server.contact()]})
        self.assertEqual(server.HEADER.unpack(self.packets[-1][:12]), (b"TB01", 2, 1))
        self.assertEqual(self.state(), before)
        self.assertEqual(len(self.packets[-1]), 28)

    def test_values_units_and_device_axes_are_not_transformed(self):
        incoming = sample(rotationRate={"x": 20.25, "y": -31.5, "z": -0.75},
                          attitude={"x": .1, "y": -.2, "z": .3, "w": .9})
        state = self.frame(incoming)["motion"]
        self.assertEqual(state["latest"], incoming)
        self.assertTrue(state["fresh"])
        self.assertEqual(state["age_ms"], 0)
        self.assertEqual(state["accepted_samples"], 1)
        self.assertFalse(state["game_delivery"])

    def test_optional_vectors_can_be_absent_and_uuid_case_is_canonicalized(self):
        incoming = sample(referenceFrameID=REFERENCE_ID.upper())
        for key in ("attitude", "gravity", "userAcceleration"):
            del incoming[key]
        parsed = motion.parse_motion(incoming)
        self.assertEqual(parsed["referenceFrameID"], REFERENCE_ID)
        self.assertNotIn("attitude", parsed)

    def test_payload_and_status_are_detached_from_stored_sample(self):
        incoming = sample()
        self.frame(incoming)
        incoming["rotationRate"]["x"] = 123
        status = self.state()
        status["latest"]["rotationRate"]["x"] = 456
        self.assertEqual(self.state()["latest"]["rotationRate"]["x"], .2)

    def test_validation_precedes_touch_send_and_state_change(self):
        self.frame(sample(), [test_server.contact()])
        before = self.state()
        bad = [[], True, {}, sample(version=True), sample(version=2), sample(sequence=True),
               sample(sequence=0), sample(sequence=motion.MAX_SEQUENCE + 1),
               sample(timestamp=-1), sample(timestamp=float("inf")), sample(timestamp=10 ** 1000),
               sample(timestamp=True), sample(rotationRate={"x": float("nan"), "y": 0, "z": 0}),
               sample(rotationRate={"x": 0, "y": 0}), sample(attitude=None),
               sample(gravity={"x": 0, "y": 0, "z": True}),
               sample(referenceFrameID="not-a-uuid"), sample(referenceFrameID=REFERENCE_ID.replace("-", "")),
               sample(referenceFrame="other"), sample(rotationRateSource="raw"),
               sample(interfaceOrientation=[]), sample(interfaceOrientation="screen"), sample(extra=1)]
        for value in bad:
            with self.subTest(value=str(value)[:100]):
                with self.assertRaises(server.Rejected) as raised:
                    self.frame(value, [test_server.contact(phase=3)])
                self.assertEqual((raised.exception.status, raised.exception.code), (400, "invalid_motion"))
                self.assertEqual(len(self.packets), 1)
                self.assertEqual(len(self.relay.active), 1)
                self.assertEqual(self.state(), before)

    def test_unknown_top_level_field_is_rejected(self):
        with self.assertRaises(server.Rejected) as raised:
            self.frame(sample(), extra=1)
        self.assertEqual(raised.exception.code, "invalid_frame")
        self.assertEqual(self.packets, [])

    def test_invalid_owner_is_checked_before_motion(self):
        for owner, lease in (("b" * 32, self.lease), (self.owner, "bad")):
            with self.assertRaises(server.Rejected) as raised:
                self.relay.frame(owner, lease, {"contacts": [], "motion": {}})
            self.assertEqual(raised.exception.code, "session_not_owned")
        self.assertEqual(self.state()["accepted_samples"], 0)
        self.assertEqual(self.packets, [])

    def test_http_auth_rejection_cannot_update_motion(self):
        handler = test_server.HTTPBoundaryTests().handler()
        handler.path = "/frame"
        handler.server.relay = self.relay
        handler.headers["X-Controller-Id"] = self.owner
        handler.headers["X-Session-Lease"] = self.lease
        handler.headers.replace_header("X-Session-Token", "wrong")
        handler._body = lambda limit: {"contacts": [], "motion": sample()}
        replies = []
        handler._send = lambda status, body, **kw: replies.append((status, body))
        handler.do_POST()
        self.assertEqual(replies[-1], (403, {"error": "invalid_token"}))
        self.assertEqual(self.state()["accepted_samples"], 0)
        self.assertEqual(self.packets, [])

    def test_failed_touch_send_cannot_accept_motion(self):
        def fail(_):
            raise OSError("fixture")
        self.relay.send = fail
        with self.assertRaises(server.Rejected):
            self.frame(sample())
        self.assertEqual(self.state()["accepted_samples"], 0)
        self.assertIsNone(self.state()["latest"])

    def test_bad_touch_lifecycle_cannot_accept_valid_motion(self):
        with self.assertRaises(server.Rejected) as raised:
            self.frame(sample(), [test_server.contact(phase=2)])
        self.assertEqual(raised.exception.code, "invalid_lifecycle")
        self.assertEqual(self.state()["accepted_samples"], 0)

    def test_duplicate_and_old_samples_do_not_drop_touch_up(self):
        self.frame(sample(sequence=3), [test_server.contact()])
        self.now += .02
        self.frame(sample(sequence=3, timestamp=2001), [test_server.contact(phase=2)])
        self.frame(sample(sequence=2, timestamp=2002), [test_server.contact(phase=2)])
        self.frame(sample(sequence=4, timestamp=1999), [test_server.contact(phase=3)])
        state = self.state()
        self.assertFalse(self.relay.active)
        self.assertEqual(self.relay.sent_frames, 4)
        self.assertEqual(state["last_sequence"], 3)
        self.assertEqual(state["accepted_samples"], 1)
        self.assertEqual(state["ignored_samples"], 3)
        self.assertEqual(state["age_ms"], 20)

    def test_new_reference_accepts_new_sequence_without_comparing_old_reference_time(self):
        self.frame(sample(sequence=5))
        self.frame(sample(sequence=6, timestamp=10, referenceFrameID=SECOND_REFERENCE_ID))
        state = self.state()
        self.assertEqual(state["accepted_samples"], 2)
        self.assertEqual(state["latest"]["timestamp"], 10)

    def test_explicit_clear_does_not_create_zero_or_permit_replay(self):
        self.frame(sample(sequence=5))
        self.frame(None)
        self.assertIsNone(self.state()["latest"])
        self.assertFalse(self.state()["fresh"])
        self.assertEqual(self.state()["explicit_clears"], 1)
        self.frame(sample(sequence=5))
        self.assertIsNone(self.state()["latest"])
        self.assertEqual(self.state()["ignored_samples"], 1)

    def test_staleness_is_local_age_only_and_does_not_stop_touch_or_media_owner(self):
        self.relay.media_owner_alive = lambda owner, generation: True
        generation = self.relay.owner_generation
        self.frame(sample(timestamp=900000), [test_server.contact()])
        self.now += .11
        self.relay.tick()
        state = self.state()
        self.assertFalse(state["fresh"])
        self.assertEqual(state["age_ms"], 110)
        self.assertEqual(state["latest"]["timestamp"], 900000)
        self.assertEqual(self.relay.lease, self.lease)
        self.assertEqual(self.relay.controller, self.owner)
        self.assertIs(self.relay.owner_generation, generation)
        self.assertEqual(len(self.relay.active), 1)
        self.assertFalse(self.relay.input_suspended)

    def test_reset_clears_sample_and_sequence_even_if_udp_release_fails(self):
        self.frame(sample(sequence=50))
        def fail(_):
            raise OSError("fixture")
        self.relay.send = fail
        with self.assertRaises(server.Rejected):
            self.relay.reset(self.owner, self.lease)
        self.assertEqual(self.state()["last_sequence"], 0)
        self.assertIsNone(self.state()["latest"])
        self.assertNotEqual(self.relay.lease, self.lease)

    def test_resume_rotates_lease_and_restarts_motion_sequence(self):
        self.relay.media_owner_alive = lambda owner, generation: True
        self.frame(sample(sequence=50))
        old = self.lease
        self.lease = self.relay.resume(self.owner)["lease"]
        self.assertEqual(self.state()["last_sequence"], 0)
        self.assertIsNone(self.state()["latest"])
        with self.assertRaises(server.Rejected):
            self.relay.frame(self.owner, old, {"contacts": [], "motion": sample(sequence=51)})
        self.frame(sample(sequence=1, timestamp=2001))
        self.assertEqual(self.state()["last_sequence"], 1)
        self.assertEqual(self.state()["accepted_samples"], 2)

    def test_watchdog_suspend_clears_motion_but_preserves_media_owner(self):
        self.relay.media_owner_alive = lambda owner, generation: True
        generation = self.relay.owner_generation
        self.frame(sample())
        self.now += .81
        self.relay.tick()
        self.assertTrue(self.relay.input_suspended)
        self.assertIs(self.relay.owner_generation, generation)
        self.assertIsNone(self.state()["latest"])
        self.assertEqual(self.state()["last_sequence"], 0)

    def test_stop_and_new_owner_do_not_inherit_old_motion(self):
        self.frame(sample(sequence=50))
        self.relay.reset(self.owner, self.lease, stop=True)
        self.owner = "b" * 32
        self.lease = self.relay.start(self.owner)["lease"]
        self.assertIsNone(self.state()["latest"])
        self.frame(sample(sequence=1, timestamp=20))
        self.assertEqual(self.state()["latest"]["sequence"], 1)

    def test_single_slot_replaces_without_accumulating_sample_history(self):
        for sequence in range(1, 1001):
            self.frame(sample(sequence=sequence, timestamp=2000 + sequence / 60))
        self.assertEqual(self.state()["latest"]["sequence"], 1000)
        self.assertEqual(self.state()["accepted_samples"], 1000)
        self.assertLess(len(json.dumps(self.state())), 1500)


if __name__ == "__main__":
    unittest.main()
