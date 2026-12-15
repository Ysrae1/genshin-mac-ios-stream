"""Actual keepalive/media conversion with fake connected sockets; no device I/O."""
import json
import os
import socket
import unittest
from unittest.mock import patch

import usb_standby as standby
import usb_helper as helper
import test_usb_transfer_trace as fixtures


class Socket:
    def __init__(self, writer, *, old=15928, fail_set=False, mismatch=False):
        self.writer, self.value = writer, old
        self.fail_set, self.mismatch = fail_set, mismatch
        self.sets, self.gets = [], []

    def getsockopt(self, level, option):
        assert (level, option) == (socket.IPPROTO_TCP, socket.TCP_MAXSEG)
        self.gets.append((level, option))
        return self.value

    def setsockopt(self, level, option, value):
        assert not self.writer.parts, 'MSS must be set before media response bytes'
        self.sets.append((level, option, value))
        if self.fail_set: raise OSError(92, 'private failure text')
        if not self.mismatch: self.value = value


class MediaMaxsegTests(unittest.IsolatedAsyncioTestCase):
    async def run_bridge(self, flag='8000', *, path='/native/stream', transport='coredevice-usb',
                         fail_set=False, mismatch=False, old=15928):
        control = path != '/native/stream'
        method = 'POST' if control else 'GET'
        chunks = [fixtures.HEADER, b'MEDIA1', b'MEDIA2']
        fixture = fixtures.TransferTraceTests.setup_forward(self, chunks, path=path, method=method)
        phone, upstream, local_writer, down, _, _, connect = fixture
        sock = Socket(down, old=old, fail_set=fail_set, mismatch=mismatch)
        down.get_extra_info = lambda name: sock if name == 'socket' else None
        local_writer.get_extra_info = lambda name: self.fail('must not select local HTTP socket')
        if control:
            async def head(separator): return b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n'
            async def body(length): return b'{}'
            upstream.readuntil, upstream.readexactly = head, body
        metadata = dict(host='127.0.0.1', port=12345, token=fixtures.TOKEN,
                        expires_at=9999999999, pid=os.getpid())
        def info(connection):
            self.assertIs(connection, sock)
            return dict(tcp_info_available=True, tcp_max_segment_bytes=sock.value)
        with patch.dict(os.environ, {'GS_USB_MEDIA_MAXSEG': flag,
                'GS_USB_TCP_PROBE': '0', 'GS_USB_TRANSFER_TRACE': '0'}), \
             patch.object(standby.route, 'private_json', return_value=metadata), \
             patch.object(helper.asyncio, 'open_connection', connect), \
             patch.object(helper, 'usb_tcp_snapshot_reader', return_value=info):
            bridge = standby.StandbyTransport('unused', 'unused', object(), lambda *args: None)
            bridge.stats['transport'] = transport
            self.assertIs(bridge.forwarder, helper.forward_keepalive)
            await bridge.forwarder(phone, down, bridge.service, bridge.stats)
        self.assertTrue(local_writer.closed)
        if not control: self.assertEqual(b''.join(down.parts), b''.join(chunks))
        return bridge.stats, sock

    async def test_exact_flag_native_keepalive_media_sets_once_before_response(self):
        stats, sock = await self.run_bridge()
        self.assertEqual(sock.sets, [(socket.IPPROTO_TCP, socket.TCP_MAXSEG, 8000)])
        candidate = stats['usb_transfer_trace']['streams'][-1]['media_maxseg_candidate']
        self.assertEqual(candidate['old_bytes'], 15928)
        self.assertEqual(candidate['requested_bytes'], 8000)
        self.assertEqual(candidate['readback_bytes'], 8000)
        self.assertEqual(candidate['tcp_info_maxseg_bytes'], 8000)
        self.assertTrue(candidate['confirmed_applied'])
        self.assertEqual(candidate['result'], 'applied_confirmed')

    async def test_default_and_nonexact_flags_do_not_touch_socket_options(self):
        for flag in ('', '0', '1', '8192', '8000 '):
            stats, sock = await self.run_bridge(flag)
            self.assertEqual(sock.sets, [])
            self.assertEqual(sock.gets, [])
            self.assertNotIn('usb_transfer_trace', stats)

    async def test_control_socket_and_other_transport_untouched(self):
        for args in ({'path': '/frame'}, {'transport': 'usbmux-USB'}):
            stats, sock = await self.run_bridge(**args)
            self.assertEqual(sock.sets, [])
            self.assertEqual(sock.gets, [])
            self.assertNotIn('usb_transfer_trace', stats)

    async def test_set_failure_preserves_bytes_and_marks_unconfirmed(self):
        stats, sock = await self.run_bridge(fail_set=True)
        candidate = stats['usb_transfer_trace']['streams'][-1]['media_maxseg_candidate']
        self.assertEqual(len(sock.sets), 1)
        self.assertFalse(candidate['confirmed_applied'])
        self.assertEqual(candidate['result'], 'set_failed_unverified')
        self.assertEqual(candidate['error_errno'], 92)
        self.assertEqual(candidate['tcp_info_maxseg_bytes'], 15928)
        self.assertNotIn('private failure', json.dumps(candidate))

    async def test_readback_mismatch_is_not_success(self):
        stats, sock = await self.run_bridge(mismatch=True)
        candidate = stats['usb_transfer_trace']['streams'][-1]['media_maxseg_candidate']
        self.assertFalse(candidate['confirmed_applied'])
        self.assertEqual(candidate['result'], 'readback_mismatch')
        self.assertEqual(candidate['readback_bytes'], 15928)

    async def test_existing_smaller_mss_is_never_increased(self):
        stats, sock = await self.run_bridge(old=4096)
        candidate = stats['usb_transfer_trace']['streams'][-1]['media_maxseg_candidate']
        self.assertEqual(sock.sets, [])
        self.assertFalse(candidate['confirmed_applied'])
        self.assertEqual(candidate['result'], 'existing_smaller_no_increase')


if __name__ == '__main__': unittest.main()
