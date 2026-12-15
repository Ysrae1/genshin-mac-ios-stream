"""Startup release must not activate the separate, undeployed motion candidate."""
import unittest
import server


class StartupMotionGateTests(unittest.TestCase):
    def test_disabled_motion_is_not_advertised_and_cannot_emit_input(self):
        packets = []
        relay = server.Relay("test", packets.append, 600, motion_enabled=False)
        owner = "a" * 32
        started = relay.start(owner)
        self.assertNotIn("motion", started["capabilities"])
        with self.assertRaises(server.Rejected) as failure:
            relay.frame(owner, started["lease"], {"contacts": [], "motion": {}})
        self.assertEqual(failure.exception.code, "motion_disabled")
        self.assertEqual(packets, [])
        relay.frame(owner, started["lease"], {"contacts": []})
        self.assertEqual(len(packets), 1)


if __name__ == "__main__":
    unittest.main()
