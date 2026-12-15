#!/usr/bin/env python3
"""One interface-bound GSUSB1 handshake; never sends HTTP or game input."""
import argparse
import ctypes
import hashlib
import hmac
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import socket
import stat
import sys
import time

PORT = 49373
IPV6_BOUND_IF = 125  # Darwin SDK netinet6/in6.h; failure has no fallback.


class Rejected(Exception):
    pass


def private_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        s = os.fstat(fd)
        if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077:
            raise Rejected('private_file_permissions')
        if s.st_size > 65536:
            raise Rejected('private_file_size')
        with os.fdopen(fd, 'r', closefd=False) as f:
            value = json.load(f)
        if not isinstance(value, dict):
            raise Rejected('private_file_schema')
        return value
    finally:
        os.close(fd)


def endpoint(value, now):
    expiry, created, owner = (value.get(k) for k in ('expires_unix_s', 'created_unix_s', 'owner_pid'))
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
           for v in (expiry, created)):
        raise Rejected('endpoint_time_invalid')
    if expiry <= now + 4 or expiry > now + 121 or created > now + 1 or now - created > 121:
        raise Rejected('endpoint_expired')
    if not isinstance(owner, int) or isinstance(owner, bool) or owner <= 1:
        raise Rejected('endpoint_owner_invalid')
    if (value.get('candidate') is not True or value.get('wired_preflight') is not True or
            value.get('rsd_opened') is not False or value.get('tcp_ready') is not False):
        raise Rejected('endpoint_not_assertion_candidate')
    try:
        address = ipaddress.IPv6Address(value['tunnelIPAddress'])
    except (KeyError, ValueError, TypeError):
        raise Rejected('endpoint_address_invalid') from None
    if address.packed[0] & 0xfe != 0xfc or int(address) & ((1 << 64) - 1) != 1:
        raise Rejected('endpoint_address_rejected')
    return address


def select_interface(address, records):
    matches = []
    for name, index, flags, local in records:
        if flags & 0x41 != 0x41 or index <= 0:
            continue
        local = ipaddress.IPv6Address(local)
        if local.packed[:8] == address.packed[:8] and int(local) & ((1 << 64) - 1) == 2:
            matches.append((name, index, local))
    matches = list(dict.fromkeys(matches))
    if len(matches) != 1:
        raise Rejected('matching_interface_not_unique')
    return matches[0]


def interfaces():
    if sys.platform != 'darwin':
        raise Rejected('darwin_required')
    class SockAddr(ctypes.Structure):
        _fields_ = [('length', ctypes.c_uint8), ('family', ctypes.c_uint8)]
    class SockAddr6(ctypes.Structure):
        _fields_ = [('length', ctypes.c_uint8), ('family', ctypes.c_uint8),
                    ('port', ctypes.c_uint16), ('flow', ctypes.c_uint32),
                    ('address', ctypes.c_uint8 * 16), ('scope', ctypes.c_uint32)]
    class IfAddr(ctypes.Structure):
        pass
    IfAddr._fields_ = [('next', ctypes.POINTER(IfAddr)), ('name', ctypes.c_char_p),
                       ('flags', ctypes.c_uint), ('address', ctypes.POINTER(SockAddr)),
                       ('netmask', ctypes.c_void_p), ('destination', ctypes.c_void_p),
                       ('data', ctypes.c_void_p)]
    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    lib.getifaddrs.argtypes = [ctypes.POINTER(ctypes.POINTER(IfAddr))]
    lib.getifaddrs.restype = ctypes.c_int
    lib.freeifaddrs.argtypes = [ctypes.POINTER(IfAddr)]
    head = ctypes.POINTER(IfAddr)()
    if lib.getifaddrs(ctypes.byref(head)) != 0:
        raise Rejected('interface_enumeration_failed')
    result = []
    try:
        current = head
        while current:
            record = current.contents
            if record.address and record.address.contents.family == socket.AF_INET6:
                raw = ctypes.cast(record.address, ctypes.POINTER(SockAddr6)).contents
                name = record.name.decode('ascii')
                result.append((name, socket.if_nametoindex(name), record.flags,
                               str(ipaddress.IPv6Address(bytes(raw.address)))))
            current = record.next
        return result
    finally:
        lib.freeifaddrs(head)


def line(sock, maximum, deadline=None):
    deadline = time.monotonic() + 3 if deadline is None else deadline
    data = bytearray()
    while len(data) < maximum:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Rejected('handshake_deadline')
        sock.settimeout(remaining)
        part = sock.recv(1)
        if not part:
            raise Rejected('handshake_eof')
        data += part
        if part == b'\n':
            return bytes(data)
    raise Rejected('handshake_line_limit')


def authenticate(sock, token):
    deadline = time.monotonic() + 3
    greeting = line(sock, 80, deadline)
    if not re.fullmatch(rb'GSUSB1 [a-f0-9]{64}\n', greeting):
        raise Rejected('invalid_usb_challenge')
    nonce = bytes.fromhex(greeting[7:-1].decode('ascii'))
    digest = hmac.new(token.encode('ascii'), b'GSUSB1:' + nonce, hashlib.sha256).hexdigest()
    sock.sendall(b'AUTH ' + digest.encode('ascii') + b'\n')
    if line(sock, 8, deadline) != b'OK\n':
        raise Rejected('usb_authentication_failed')


def probe(endpoint_path, session_path):
    value = private_json(endpoint_path)
    address = endpoint(value, time.time())
    os.kill(value['owner_pid'], 0)  # Existence only; never signals the assertion process.
    session = private_json(session_path)
    token = session.get('token')
    if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,256}', token):
        raise Rejected('session_token_invalid')
    expiry = session.get('expires_at')
    if not isinstance(expiry, (int, float)) or isinstance(expiry, bool) or expiry <= time.time():
        raise Rejected('session_expired')
    name, index, local = select_interface(address, interfaces())
    started = time.monotonic()
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.setsockopt(socket.IPPROTO_IPV6, IPV6_BOUND_IF, index)
        if sock.getsockopt(socket.IPPROTO_IPV6, IPV6_BOUND_IF) != index:
            raise Rejected('interface_binding_unconfirmed')
        sock.bind((str(local), 0, 0, index))
        # Re-read both the live assertion and interface immediately before dialing.
        if private_json(endpoint_path) != value:
            raise Rejected('assertion_changed')
        endpoint(value, time.time())
        if select_interface(address, interfaces()) != (name, index, local):
            raise Rejected('interface_changed')
        os.kill(value['owner_pid'], 0)
        sock.connect((str(address), PORT, 0, index))
        if ipaddress.IPv6Address(sock.getsockname()[0].split('%')[0]) != local:
            raise Rejected('local_endpoint_changed')
        endpoint(value, time.time())
        authenticate(sock, token)
        # No session, HTTP or media bytes are ever sent after authentication.
    return {'status': 'hmac_authenticated_and_closed',
            'elapsed_ms': round((time.monotonic() - started) * 1000, 3),
            'interface_bound': True, 'game_requests': 0}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--endpoint-file', type=Path, required=True)
    p.add_argument('--session-file', type=Path, required=True)
    args = p.parse_args()
    try:
        result = probe(args.endpoint_file, args.session_file)
    except Rejected as e:
        result = {'status': str(e)}
    except OSError as e:
        result = {'status': 'os_error', 'errno': e.errno}
    except (ValueError, TypeError):
        result = {'status': 'invalid_private_data'}
    print(json.dumps(result))
    return 0 if result['status'] == 'hmac_authenticated_and_closed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
