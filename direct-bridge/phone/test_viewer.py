import contextlib
import io
import unittest
import server


class ViewerTests(unittest.TestCase):
    def test_window(self):
        opts = server.parse_args(["--view-only", "--host", "127.0.0.1", "--video-window-id", "42"])
        self.assertEqual(opts.client_rect, (0, 0, 1, 1))
        self.assertTrue(opts.view_only)
        self.assertEqual(opts.video_transport, "native")

    def test_rejects_ambiguous_or_public_listener(self):
        for flags in ([], ["--host", "127.0.0.1"], ["--video-window-id", "42"],
                      ["--host", "203.0.113.1", "--video-window-id", "42"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                server.parse_args(["--view-only"] + flags)
