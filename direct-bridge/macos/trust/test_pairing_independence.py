"""Exercise real pairing routes without a startup coordinator or any sockets."""
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import service


class PairingIndependenceTests(unittest.TestCase):
    def test_pairing_routes_work_without_game_or_capture_coordinator(self):
        with tempfile.TemporaryDirectory() as directory:
            host_id = "a" * 64
            trust = service.Trust(Path(directory), host_id, now=lambda: 1000,
                                  verify_signature=lambda _public, _message, signature: signature == "valid")
            # Deliberately no `startup`, game, window, or capture object.
            server = SimpleNamespace(trust=trust)

            def request(path, body=None):
                raw = json.dumps(body).encode() if body is not None else b""
                replies = []
                handler = SimpleNamespace(server=server, path=path, client_address=("127.0.0.1", 0),
                    headers={"Content-Length": str(len(raw))}, rfile=io.BytesIO(raw),
                    respond=lambda status, data: replies.append((status, data)))
                service.Handler.dispatch(handler, body is not None)
                self.assertEqual(len(replies), 1)
                self.assertEqual(replies[0][0], 200)
                return replies[0][1]

            self.assertFalse(request("/v1/info")["pairing_open"])
            trust.local({"command": "open-pairing"})
            public = service.b64(bytes([4]) + bytes(range(64)))
            nonce = service.b64(b"n" * 32)
            begin = request("/v1/pair/begin", {
                "commitment": service.sha(service.wire("GS-PAIR-COMMIT-1", public, nonce))})
            pair = request("/v1/pair", {"host_id": host_id, "pair_id": begin["pair_id"],
                "public_key": public, "nonce": nonce, "name": "Offline iPhone", "signature": "valid"})
            poll = {"pair_id": begin["pair_id"], "poll_token": pair["poll_token"]}
            self.assertEqual(request("/v1/pair/status", poll)["status"], "pending")
            trust.local({"command": "approve", "pair_id": begin["pair_id"], "code": pair["code"]})
            approved = request("/v1/pair/status", poll)
            self.assertEqual(approved["status"], "approved")
            self.assertEqual(approved["host_id"], host_id)
            self.assertFalse(hasattr(server, "startup"))


if __name__ == "__main__":
    unittest.main()
