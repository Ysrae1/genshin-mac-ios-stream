"""Isolated loopback HTTP tests; fake relay sink, no UDP or device input."""
import http.client
import json
import socket
import threading
import unittest

import server


class CountingHTTP(server.RelayHTTP):
    accepted = 0

    def get_request(self):
        request = super().get_request()
        self.accepted += 1
        return request


class HTTPConnectionTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.packets = []
        self.relay = server.Relay("test-token", self.packets.append, 60, lambda: self.now)
        self.owner = "a" * 32
        self.lease = self.relay.start(self.owner)["lease"]
        self.httpd = CountingHTTP(("127.0.0.1", 0), self.relay)
        self.host = "%s:%s" % self.httpd.server_address
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": .01}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive())

    def headers(self):
        return {"Host": self.host, "Origin": "http://" + self.host,
                "X-Session-Token": "test-token", "X-Controller-Id": self.owner,
                "X-Session-Lease": self.lease, "Content-Type": "application/json"}

    def wire(self, body=b'{"contacts":[]}', path="/frame", overrides=None, extra=()):
        headers = self.headers()
        headers["Content-Length"] = str(len(body))
        headers.update(overrides or {})
        lines = [f"POST {path} HTTP/1.1", *(f"{k}: {v}" for k, v in headers.items()), *extra]
        return ("\r\n".join(lines) + "\r\n\r\n").encode() + body

    def test_control_lifecycle_reuses_one_tcp_connection(self):
        connection = http.client.HTTPConnection(*self.httpd.server_address, timeout=2)
        self.addCleanup(connection.close)
        original_socket = None
        for path, body in (("/session", {}),
                           ("/frame", {"contacts": [dict(id=1, phase=1, x=.2, y=.3)]}),
                           ("/frame", {"contacts": [dict(id=1, phase=2, x=.4, y=.5)]}),
                           ("/frame", {"contacts": [dict(id=1, phase=3, x=.4, y=.5)]}),
                           ("/reset", {"stop": True})):
            connection.request("POST", path, json.dumps(body), self.headers())
            response = connection.getresponse()
            payload = response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(int(response.getheader("Content-Length")), len(payload))
            self.assertFalse(response.will_close)
            original_socket = original_socket or connection.sock
            self.assertIs(connection.sock, original_socket)
        self.assertEqual(self.httpd.accepted, 1)
        self.assertEqual(self.relay.sent_frames, 4)
        self.assertFalse(self.relay.active)
        self.assertIsNone(self.relay.controller)

    def test_errors_close_and_do_not_parse_queued_request(self):
        cases = [
            (self.wire(overrides={"X-Session-Token": "wrong"}), 403),
            (self.wire(overrides={"Origin": "http://invalid"}), 403),
            (self.wire(overrides={"X-Session-Lease": "wrong"}), 409),
            (self.wire(body=b"invalid json"), 400),
            (self.wire(extra=("Content-Length: 15",)), 411),
            (self.wire(extra=("Transfer-Encoding: chunked",)), 400),
            (self.wire(path="/unknown"), 404),
        ]
        for request, status in cases:
            with self.subTest(status=status, request=request.split(b"\r\n", 1)[0]):
                with socket.create_connection(self.httpd.server_address, timeout=2) as sock:
                    sock.sendall(request + self.wire())
                    response = http.client.HTTPResponse(sock)
                    response.begin()
                    response.read()
                    self.assertEqual(response.status, status)
                    self.assertEqual(response.getheader("Connection"), "close")
                    self.assertEqual(sock.recv(1), b"")
                self.assertEqual(self.packets, [])

    def test_truncated_body_closes_without_emitting(self):
        with socket.create_connection(self.httpd.server_address, timeout=2) as sock:
            sock.sendall(self.wire(body=b"{", overrides={"Content-Length": "20"}))
            sock.shutdown(socket.SHUT_WR)
            response = http.client.HTTPResponse(sock)
            response.begin()
            response.read()
            self.assertEqual(response.status, 400)
            self.assertEqual(response.getheader("Connection"), "close")
            self.assertEqual(sock.recv(1), b"")
        self.assertEqual(self.packets, [])

    def test_connection_close_token_is_honored(self):
        with socket.create_connection(self.httpd.server_address, timeout=2) as sock:
            sock.sendall(self.wire(overrides={"Connection": "keep-alive, close"}) + self.wire())
            response = http.client.HTTPResponse(sock)
            response.begin()
            response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Connection"), "close")
            self.assertEqual(sock.recv(1), b"")
        self.assertEqual(self.relay.sent_frames, 1)

    def test_persistent_socket_does_not_bypass_watchdog_or_lease(self):
        connection = http.client.HTTPConnection(*self.httpd.server_address, timeout=2)
        self.addCleanup(connection.close)
        body = {"contacts": [dict(id=1, phase=1, x=.2, y=.3)]}
        connection.request("POST", "/frame", json.dumps(body), self.headers())
        response = connection.getresponse()
        response.read()
        self.assertEqual(response.status, 200)
        self.now += .81
        self.relay.tick()
        self.assertFalse(self.relay.active)
        connection.request("POST", "/frame", json.dumps(body), self.headers())
        response = connection.getresponse()
        response.read()
        self.assertEqual(response.status, 409)
        self.assertTrue(response.will_close)
        self.assertEqual(self.httpd.accepted, 1)
        self.assertEqual(self.relay.sent_frames, 2)


if __name__ == "__main__":
    unittest.main()
