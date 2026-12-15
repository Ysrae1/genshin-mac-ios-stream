import hashlib
import hmac
import ipaddress
import os
import socket
import threading
import time
import unittest
from unittest.mock import patch, MagicMock
import hmac_probe as p


class Guards(unittest.TestCase):
    def value(self):
        return dict(candidate=True, tcp_ready=False, wired_preflight=True, rsd_opened=False,
                    owner_pid=os.getpid(), tunnelIPAddress='fd12:3456:789a:1::1',
                    created_unix_s=time.time(), expires_unix_s=time.time() + 30)

    def test_fresh(self):
        self.assertEqual(str(p.endpoint(self.value(), time.time())), 'fd12:3456:789a:1::1')

    def test_expired(self):
        value = self.value(); value['expires_unix_s'] = time.time() - 1
        with self.assertRaises(p.Rejected): p.endpoint(value, time.time())

    def test_wrong_address(self):
        for address in ['2001:db8::1', 'fd12:3456:789a:1::3', '127.0.0.1']:
            value = self.value(); value['tunnelIPAddress'] = address
            with self.assertRaises(p.Rejected): p.endpoint(value, time.time())

    def test_interface(self):
        address = ipaddress.IPv6Address('fd12:3456:789a:1::1')
        good = ('fixture', 9, 0x41, 'fd12:3456:789a:1::2')
        self.assertEqual(p.select_interface(address, [good])[1], 9)
        for records in [[], [('fixture', 9, 0x41, 'fd12:3456:789a:2::2')],
                        [('fixture', 9, 0, 'fd12:3456:789a:1::2')],
                        [good, ('other', 10, 0x41, 'fd12:3456:789a:1::2')]]:
            with self.assertRaises(p.Rejected): p.select_interface(address, records)

    def test_binding_failure_has_no_dial_or_fallback(self):
        value = self.value()
        session = dict(token='fixture_session_token_123', expires_at=time.time() + 60)
        sock = MagicMock(); sock.__enter__.return_value = sock
        sock.setsockopt.side_effect = OSError(22, 'fixture')
        with patch.object(p, 'private_json', side_effect=[value, session]), \
             patch.object(p, 'interfaces', return_value=[('fixture', 9, 0x41, 'fd12:3456:789a:1::2')]), \
             patch.object(p.socket, 'socket', return_value=sock) as factory:
            with self.assertRaises(OSError): p.probe('fixture-endpoint', 'fixture-session')
        sock.connect.assert_not_called(); self.assertEqual(factory.call_count, 1)

    def handshake(self, supplied):
        token = 'fixture_session_token_123'
        a, b = socket.socketpair(); a.settimeout(2); b.settimeout(2)
        results = []
        def server():
            try:
                nonce = bytes(range(32))
                b.sendall(b'GSUSB1 ' + nonce.hex().encode() + b'\n')
                expected = b'AUTH ' + hmac.new(token.encode(), b'GSUSB1:' + nonce,
                    hashlib.sha256).hexdigest().encode() + b'\n'
                valid = hmac.compare_digest(p.line(b, 80), expected)
                b.sendall(b'OK\n' if valid else b'NO\n')
                results.append((valid, b.recv(32)))
            finally: b.close()
        t = threading.Thread(target=server); t.start()
        try:
            if supplied == token: p.authenticate(a, supplied)
            else:
                with self.assertRaises(p.Rejected): p.authenticate(a, supplied)
        finally: a.close(); t.join(3)
        self.assertFalse(t.is_alive())
        self.assertEqual(results, [(supplied == token, b'')])

    def test_hmac_success_no_extra_bytes(self): self.handshake('fixture_session_token_123')
    def test_bad_hmac_rejected(self): self.handshake('wrong_fixture_session_token')


if __name__ == '__main__': unittest.main()
