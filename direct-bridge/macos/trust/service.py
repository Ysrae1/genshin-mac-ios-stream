#!/usr/bin/env python3
"""Application-scoped device trust. No SSH, shell commands, or global configuration.

Codex, 2026-11-07. TLS pin + P256 device proof + single-use operation challenges.
Only the user's private local control socket can open/approve/revoke pairing.
"""
from __future__ import annotations
import argparse
import base64
import collections
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import socketserver
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time

OPENSSL = '/usr/bin/openssl'
MIGRATION_OPENSSL = '/opt/homebrew/opt/openssl@3/bin/openssl'
MAX_BODY = 8192
HEX64 = re.compile(r'^[0-9a-f]{64}$')
SPKI_PREFIX = bytes.fromhex('3059301306072a8648ce3d020106082a8648ce3d030107034200')

class Rejected(Exception):
    def __init__(self, code, status=400):
        self.code, self.status = code, status
        super().__init__(code)

def b64(data): return base64.b64encode(data).decode('ascii')
def sha(data): return hashlib.sha256(data).hexdigest()
def wire(*parts): return '\n'.join(parts).encode('utf-8')
def decode(value, size=None, maximum=256):
    if not isinstance(value, str) or len(value) > maximum * 2:
        raise Rejected('invalid_encoding')
    try: result = base64.b64decode(value, validate=True)
    except (ValueError, TypeError): raise Rejected('invalid_encoding') from None
    if b64(result) != value or len(result) > maximum or (size is not None and len(result) != size):
        raise Rejected('invalid_encoding')
    return result

def safe_name(value):
    if not isinstance(value, str): raise Rejected('invalid_name')
    value = ''.join(c for c in value if c.isprintable()).strip()
    if not 1 <= len(value) <= 64: raise Rejected('invalid_name')
    return value

def local_computer_name():
    """Read the user's macOS ComputerName; never change host/certificate identity."""
    try:
        result = subprocess.run(['/usr/sbin/scutil', '--get', 'ComputerName'],
                                capture_output=True, text=True, timeout=2)
        if result.returncode == 0:
            value = ''.join(c for c in result.stdout if c.isprintable()).strip()
            # Keep the existing protocol's character and UTF-8 size limits.
            value = value[:64].encode('utf-8')[:128].decode('utf-8', errors='ignore').strip()
            return safe_name(value)
    except (OSError, UnicodeError, subprocess.TimeoutExpired, Rejected):
        pass
    return 'Mac'

def private_directory(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise Rejected('unsafe_state_directory')
    os.chmod(path, 0o700)

def atomic_json(path, value):
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(value, out, ensure_ascii=False, separators=(',', ':'))
            out.flush(); os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)

def strict_der_signature(signature):
    # P-256 ECDSA DER: minimal positive INTEGERs, each in [1,n-1].
    order = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
    if not 8 <= len(signature) <= 72 or signature[0] != 0x30 or signature[1] != len(signature) - 2:
        return False
    position = 2
    for _ in range(2):
        if position + 2 > len(signature) or signature[position] != 2: return False
        length = signature[position + 1]; position += 2
        if not 1 <= length <= 33 or position + length > len(signature): return False
        number = signature[position:position + length]; position += length
        if number[0] & 0x80 or (len(number) > 1 and number[0] == 0 and not number[1] & 0x80): return False
        if not 0 < int.from_bytes(number, 'big') < order: return False
    return position == len(signature)

def verify(public_key, message, signature):
    try:
        key, signed = decode(public_key, 65), decode(signature, maximum=72)
        if key[0] != 4 or not strict_der_signature(signed): return False
        with tempfile.TemporaryDirectory(prefix='genshin-proof-') as temp:
            pub = Path(temp) / 'pub.pem'; sig = Path(temp) / 'sig.der'
            encoded = b64(SPKI_PREFIX + key)
            pub.write_text('-----BEGIN PUBLIC KEY-----\n' + '\n'.join(encoded[i:i+64] for i in range(0,len(encoded),64)) + '\n-----END PUBLIC KEY-----\n')
            sig.write_bytes(signed)
            result = subprocess.run([OPENSSL, 'dgst', '-sha256', '-verify', str(pub), '-signature', str(sig)], input=message, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
            return result.returncode == 0
    except (Rejected, OSError, subprocess.TimeoutExpired): return False

def identity(directory):
    key, certificate = directory / 'host-key.pem', directory / 'host-cert.pem'
    if key.exists() != certificate.exists(): raise Rejected('incomplete_host_identity')
    if not key.exists():
        # Both files originate inside private temporary directory; no partially
        # generated identity is ever silently replaced after pairing.
        with tempfile.TemporaryDirectory(prefix='.identity-', dir=directory) as temp:
            k, c = Path(temp)/'key.pem', Path(temp)/'cert.pem'
            result = subprocess.run([OPENSSL, 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-pkeyopt', 'ec_param_enc:named_curve', '-sha256', '-nodes', '-keyout', str(k), '-out', str(c), '-days', '3650', '-subj', '/CN=Genshin Stream Device Trust'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            if result.returncode: raise Rejected('identity_generation_failed')
            os.chmod(k, 0o600); os.chmod(c, 0o600)
            os.replace(k, key); os.replace(c, certificate)
    for file in (key, certificate):
        info = file.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Rejected('unsafe_identity_permissions')
    der = ssl.PEM_cert_to_DER_cert(certificate.read_text())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(certificate), str(key))
    return sha(der), context

def openssl_output(arguments, data=None, *, executable=OPENSSL):
    result = subprocess.run([executable, *arguments], input=data, capture_output=True, timeout=15)
    if result.returncode: raise Rejected('certificate_conversion_failed')
    return result.stdout

def certificate_spki(certificate, *, named=False):
    pem = openssl_output(['x509', '-in', str(certificate), '-pubkey', '-noout'])
    arguments = ['ec', '-pubin', '-pubout', '-outform', 'DER']
    if named: arguments += ['-param_enc', 'named_curve']
    return openssl_output(arguments, pem, executable=MIGRATION_OPENSSL if named else OPENSSL)

def atomic_bytes(path, contents):
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(contents); output.flush(); os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)

def migrate_unpaired_ec(directory):
    """Explicit offline repair; preserve private-key bytes and all device trust.

    Only an unpaired identity may receive a new certificate fingerprint. The
    conversion does not change X.509 version, TLS policy, or the P-256 key pair.
    """
    private_directory(directory)
    fd = os.open(directory/'service.lock', os.O_RDWR | os.O_CREAT | getattr(os,'O_NOFOLLOW',0), 0o600)
    try:
        try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: raise Rejected('service_must_be_stopped') from None
        key, certificate = directory/'host-key.pem', directory/'host-cert.pem'
        if not key.is_file() or not certificate.is_file(): raise Rejected('missing_host_identity')
        old_host, _ = identity(directory)
        device_file = directory/'devices.json'
        old_devices = None
        if device_file.exists():
            # Reuse the same permission, host identity and schema checks.
            trust = Trust(directory, old_host)
            if not isinstance(trust.devices,dict) or trust.devices:
                raise Rejected('paired_devices_prevent_migration')
            old_devices = device_file.read_bytes()
        old_cert = certificate.read_bytes(); old_key = key.read_bytes()
        before = certificate_spki(certificate)
        expected = certificate_spki(certificate,named=True)
        if len(expected) != 91 or not expected.startswith(SPKI_PREFIX):
            raise Rejected('unsupported_certificate_key')
        if before == expected:
            return {'state':'unchanged','message':'证书已经使用 named curve。','host_id':old_host}
        with tempfile.TemporaryDirectory(prefix='.named-ec-',dir=directory) as temporary:
            temp = Path(temporary); named_key = temp/'same-key.pem'; new_cert = temp/'named-cert.pem'
            # Only this temporary serialization changes. The actual host-key.pem
            # remains byte-for-byte unchanged and retains the identical EC key.
            named_key.write_bytes(openssl_output(['ec','-in',str(key),'-param_enc','named_curve'], executable=MIGRATION_OPENSSL))
            os.chmod(named_key,0o600)
            same_key = openssl_output(['ec','-in',str(named_key),'-pubout','-outform','DER'])
            if same_key != expected: raise Rejected('certificate_key_mismatch')
            serial = openssl_output(['x509','-in',str(certificate),'-serial','-noout']).decode().strip()
            if not re.fullmatch(r'serial=[0-9A-Fa-f]+',serial): raise Rejected('invalid_certificate_serial')
            # Fixed product subject and previous serial/validity duration. No V3
            # extensions are added: this repair isolates EC parameter encoding.
            openssl_output(['req','-new','-x509','-key',str(named_key),'-sha256','-days','3650','-set_serial','0x'+serial.split('=',1)[1],'-subj','/CN=Genshin Stream Device Trust','-out',str(new_cert)])
            os.chmod(new_cert,0o600)
            if certificate_spki(new_cert) != expected: raise Rejected('named_curve_conversion_failed')
            context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.minimum_version=ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(str(new_cert),str(key))
            new_host=sha(ssl.PEM_cert_to_DER_cert(new_cert.read_text()))
            # Backups are immutable per original identity; no other key is made.
            backup=directory/('host-cert-before-named-'+old_host[:12]+'.pem')
            if backup.exists() and backup.read_bytes()!=old_cert: raise Rejected('backup_conflict')
            if not backup.exists(): atomic_bytes(backup,old_cert)
            if old_devices is not None:
                devices_backup=directory/('devices-before-named-'+old_host[:12]+'.json')
                if devices_backup.exists() and devices_backup.read_bytes()!=old_devices: raise Rejected('backup_conflict')
                if not devices_backup.exists(): atomic_bytes(devices_backup,old_devices)
            try:
                if old_devices is not None: atomic_json(device_file,{'schema':1,'host_id':new_host,'devices':{}})
                atomic_bytes(certificate,new_cert.read_bytes())
            except BaseException:
                atomic_bytes(certificate,old_cert)
                if old_devices is not None: atomic_bytes(device_file,old_devices)
                raise
            if key.read_bytes()!=old_key: raise Rejected('private_key_changed')
            return {'state':'migrated','message':'已保留原密钥并将未配对证书改为 named curve。','host_id':new_host,'previous_host_id':old_host,'private_key_unchanged':True,'certificate_backup':str(backup),'certificate_path':str(certificate)}
    finally: os.close(fd)

class Trust:
    def __init__(self, directory, host_id, name=None, now=time.time, verify_signature=verify):
        self.directory, self.host_id, self.name, self.now, self.verify = directory, host_id, name or local_computer_name(), now, verify_signature
        self.lock = threading.RLock()
        self.until = 0; self.attempts = 0
        self.pairs = {}; self.challenges = {}; self.rates = collections.defaultdict(collections.deque)
        self.devices = {}
        devices_file = directory / 'devices.json'
        if devices_file.exists():
            info = devices_file.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise Rejected('unsafe_devices_permissions')
            stored = json.loads(devices_file.read_text())
            if stored.get('host_id') != host_id or stored.get('schema') != 1: raise Rejected('host_identity_changed')
            self.devices = stored['devices']

    def save(self): atomic_json(self.directory/'devices.json', {'schema':1,'host_id':self.host_id,'devices':self.devices})
    def prune(self):
        now = self.now()
        self.pairs = {k:v for k,v in self.pairs.items() if v['expires_at'] > now}
        self.challenges = {k:v for k,v in self.challenges.items() if v['expires_at'] > now}
        for key in list(self.rates):
            rate = self.rates[key]
            while rate and rate[0] < now-60: rate.popleft()
            if not rate: del self.rates[key]
    def rate_limit(self, address):
        with self.lock:
            self.prune()
            # Global cap bounds spoofed-address bookkeeping and expensive crypto.
            if sum(map(len,self.rates.values())) >= 240: raise Rejected('rate_limited',429)
            rate = self.rates[address]
            if len(rate) >= 90: raise Rejected('rate_limited',429)
            rate.append(self.now())
    def info(self):
        with self.lock:
            return {'protocol':1,'host_id':self.host_id,'name':self.name,'pairing_open':self.until > self.now() and self.attempts < 3}
    def begin(self, data):
        with self.lock:
            self.prune()
            if self.until <= self.now() or self.attempts >= 3: raise Rejected('pairing_closed',403)
            commitment = data.get('commitment')
            if not isinstance(commitment,str) or not HEX64.fullmatch(commitment): raise Rejected('invalid_commitment')
            self.attempts += 1
            pair_id = secrets.token_hex(16); nonce = b64(secrets.token_bytes(32))
            expires = min(self.until, self.now()+120)
            self.pairs[pair_id] = {'commitment':commitment,'server_nonce':nonce,'expires_at':expires,'status':'committed'}
            return {'pair_id':pair_id,'host_commitment':sha(wire('GS-HOST-COMMIT-1',self.host_id,pair_id,nonce)),'expires_at':expires}
    def pair(self, data):
        with self.lock:
            self.prune()
            pair_id = data.get('pair_id'); item = self.pairs.get(pair_id)
            if item is None or item['status'] != 'committed': raise Rejected('invalid_pairing',403)
            # The commitment can be revealed only once, including failed proofs.
            item['status'] = 'denied'
            if self.until <= self.now() or data.get('host_id') != self.host_id: raise Rejected('invalid_pairing',403)
            public_key, nonce = data.get('public_key'), data.get('nonce')
            key_bytes = decode(public_key,65); decode(nonce,32)
            if key_bytes[0] != 4 or not hmac.compare_digest(item['commitment'],sha(wire('GS-PAIR-COMMIT-1',public_key,nonce))): raise Rejected('invalid_commitment',403)
            name = safe_name(data.get('name'))
            message = wire('GS-PAIR-1',self.host_id,pair_id,public_key,nonce)
            if not self.verify(public_key,message,data.get('signature')): raise Rejected('invalid_proof',403)
            code_hash = hashlib.sha256(wire('GS-SAS-1',self.host_id,pair_id,public_key,nonce,item['server_nonce'])).digest()
            item.update(public_key=public_key,device_id=sha(key_bytes),name=name,status='pending',code=f'{int.from_bytes(code_hash[:8],"big")%1000000:06d}',poll_token=secrets.token_urlsafe(32))
            return {k:item[k] for k in ('server_nonce','code','poll_token','expires_at','status')} | {'pair_id':pair_id}
    def pair_status(self,data):
        with self.lock:
            self.prune()
            item = self.pairs.get(data.get('pair_id'))
            if item is None: return {'status':'expired'}
            token = data.get('poll_token')
            if not isinstance(token,str) or not hmac.compare_digest(token,item.get('poll_token','')) or not item.get('poll_token'): raise Rejected('invalid_pairing',403)
            result = {'status':item['status'],'host_id':self.host_id}
            if item['status'] == 'approved': result['device_id'] = item['device_id']
            return result
    def challenge(self,data):
        with self.lock:
            self.prune()
            device_id,operation = data.get('device_id'),data.get('operation')
            if operation not in ('start','status'): raise Rejected('unsupported_operation')
            if device_id not in self.devices: raise Rejected('untrusted_device',403)
            if len(self.challenges) >= 64: raise Rejected('rate_limited',429)
            challenge_id = secrets.token_hex(32); expires = int(self.now()) + 30
            message = wire('GS-COMMAND-1',self.host_id,device_id,operation,challenge_id,str(expires))
            self.challenges[challenge_id] = {'device_id':device_id,'operation':operation,'message':message,'expires_at':expires}
            return {'challenge_id':challenge_id,'message':b64(message),'expires_at':expires}
    def authorize(self,data):
        with self.lock:
            self.prune()
            challenge_id,device_id = data.get('challenge_id'),data.get('device_id')
            item = self.challenges.pop(challenge_id,None)
            if item is None or item['device_id'] != device_id or device_id not in self.devices: raise Rejected('invalid_challenge',403)
            if not self.verify(self.devices[device_id]['public_key'],item['message'],data.get('signature')): raise Rejected('invalid_proof',403)
            return item['operation']
    def local(self,data):
        with self.lock:
            self.prune()
            command = data.get('command')
            if command == 'open-pairing':
                if self.until > self.now(): return self.local({'command':'status'})
                self.until=self.now()+120; self.attempts=0
            elif command == 'close-pairing':
                self.until=0
                for item in self.pairs.values():
                    if item['status'] in ('pending','committed'): item['status']='denied'
            elif command in ('approve','deny'):
                item = self.pairs.get(data.get('pair_id'))
                if item is None or item['status'] != 'pending': raise Rejected('pair_not_pending')
                if command == 'approve':
                    code=data.get('code')
                    if not isinstance(code,str) or not hmac.compare_digest(code,item['code']): raise Rejected('code_mismatch')
                    self.devices[item['device_id']] = {'name':item['name'],'public_key':item['public_key'],'paired_at':self.now()}
                    self.save(); item['status']='approved'; self.until=0
                    for other in self.pairs.values():
                        if other is not item and other['status'] in ('pending','committed'): other['status']='denied'
                else: item['status']='denied'
            elif command == 'rename-device':
                device_id=data.get('device_id')
                if not isinstance(device_id,str) or device_id not in self.devices: raise Rejected('unknown_device')
                name=safe_name(data.get('name'))
                previous=self.devices[device_id]
                if previous['name'] != name:
                    # A display label is metadata, never a new trust identity.
                    self.devices[device_id]={**previous,'name':name}
                    try: self.save()
                    except BaseException:
                        self.devices[device_id]=previous
                        raise
            elif command == 'revoke':
                device_id=data.get('device_id')
                if device_id not in self.devices: raise Rejected('unknown_device')
                del self.devices[device_id]; self.save()
                self.challenges={k:v for k,v in self.challenges.items() if v['device_id'] != device_id}
                for item in self.pairs.values():
                    if item.get('device_id') == device_id: item['status']='denied'
            elif command != 'status': raise Rejected('unknown_command')
            return {'state':'ready','host_id':self.host_id,'pairing_open':self.until>self.now() and self.attempts<3,'pairing_expires_at':self.until,'pending':[{'pair_id':k,**{key:v[key] for key in ('name','code','device_id','expires_at')}} for k,v in self.pairs.items() if v['status']=='pending'], 'devices':[{'device_id':k,'name':v['name'],'paired_at':v['paired_at']} for k,v in self.devices.items()]}

class Startup:
    def __init__(self,workspace):
        self.workspace=workspace; self.lock=threading.Lock(); self.running=False; self.result=None
    def module(self):
        path=self.workspace/'direct-bridge/macos/startup/launch.py'
        spec=importlib.util.spec_from_file_location('genshin_startup',path)
        module=importlib.util.module_from_spec(spec); sys.modules[spec.name]=module; spec.loader.exec_module(module)
        return module
    def run(self,operation):
        with self.lock:
            if self.running: return {'state':'starting','message':'正在准备游戏与串流主机。'}
            if operation == 'start':
                self.running=True; self.result=None
                threading.Thread(target=self.worker,daemon=True).start()
                return {'state':'starting','message':'正在准备游戏与串流主机。'}
            if self.result is not None and self.result.get('state') == 'error': return self.result.copy()
        try: return self.normalize(self.module().run_status(self.workspace,include_connection=True))
        except Exception: return {'state':'error','message':'暂时无法读取主机状态。'}
    def normalize(self,result):
        result=dict(result)
        connection=result.get('connection')
        if isinstance(connection,dict) and isinstance(connection.get('url'),str): result['url']=connection['url']
        return result
    def worker(self):
        try: result=self.normalize(self.module().run_startup(self.workspace,include_connection=True))
        except Exception as exc:
            # Never return traceback/command/env/credentials across protocol.
            result={'state':'error','message':'启动未完成，请在 Mac 主机中查看状态。','error':getattr(exc,'code','startup_failed')}
        with self.lock: self.result=result; self.running=False

class AppStartup(Startup):
    """Keep a pending authenticated start in memory until the GUI owns it."""

    def __init__(self, workspace, app, *, clock=time.monotonic):
        super().__init__(workspace)
        self.app = app
        self.clock = clock
        self.pending = None

    def expire(self):
        if self.pending and self.clock() >= self.pending['deadline']:
            self.pending = None
            self.result = {'state': 'error', 'message': 'Mac 主机没有完成启动，请检查 Mac 是否已登录并处于唤醒状态。'}

    def run(self, operation):
        with self.lock:
            self.expire()
            if operation == 'start' and self.pending is None:
                try:
                    subprocess.run(['/usr/bin/open', '-g', '-a', str(self.app)],
                                   check=True, timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except (OSError, subprocess.SubprocessError):
                    self.result = {'state': 'error', 'message': '无法打开 Mac 上的原神串流主机。'}
                    return self.result.copy()
                self.result = None
                self.pending = {'id': secrets.token_hex(16), 'claimed': False, 'deadline': self.clock() + 18}
            if self.pending:
                message = '正在准备游戏与串流主机。' if self.pending['claimed'] else '正在打开 Mac 上的原神串流主机。'
                return {'state': 'starting', 'message': message}
        return super().run('status')

    def local(self, request):
        with self.lock:
            self.expire()
            command = request.get('command')
            if command == 'status':
                return {'background_receiver': True, 'remote_start_pending': bool(self.pending and not self.pending['claimed'])}
            if command == 'claim-start':
                if self.pending and not self.pending['claimed']:
                    self.pending.update(claimed=True, deadline=self.clock() + 150)
                    return {'request_id': self.pending['id']}
                return {}
            if (not self.pending or not self.pending['claimed']
                    or request.get('request_id') != self.pending['id']):
                raise Rejected('unknown_start_request')
            self.pending = None
            if request.get('outcome') != 'success':
                self.result = {'state': 'error', 'message': '启动未完成，请在 Mac 主机中查看状态。'}
            return {}

class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    server_version='GenshinTrust/1'
    def setup(self): super().setup(); self.connection.settimeout(5)
    def log_message(self,*args): pass
    def respond(self,status,data):
        raw=json.dumps(data,ensure_ascii=False,separators=(',',':')).encode()
        self.send_response(status); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(raw))); self.send_header('Cache-Control','no-store'); self.send_header('Connection','close'); self.end_headers(); self.wfile.write(raw); self.close_connection=True
    def do_GET(self): self.dispatch(False)
    def do_POST(self): self.dispatch(True)
    def dispatch(self,is_post):
        try:
            self.server.trust.rate_limit(self.client_address[0])
            if not is_post:
                if self.path != '/v1/info': raise Rejected('not_found',404)
                return self.respond(200,self.server.trust.info())
            if self.headers.get('Transfer-Encoding') is not None: raise Rejected('unsupported_transfer')
            try: length=int(self.headers.get('Content-Length','-1'))
            except ValueError: raise Rejected('invalid_length') from None
            if not 1 <= length <= MAX_BODY: raise Rejected('invalid_length',413)
            data=json.loads(self.rfile.read(length))
            if not isinstance(data,dict): raise Rejected('invalid_json')
            methods={'/v1/pair/begin':self.server.trust.begin,'/v1/pair':self.server.trust.pair,'/v1/pair/status':self.server.trust.pair_status,'/v1/challenge':self.server.trust.challenge}
            if self.path in methods: result=methods[self.path](data)
            elif self.path == '/v1/command': result=self.server.startup.run(self.server.trust.authorize(data))
            else: raise Rejected('not_found',404)
            self.respond(200,result)
        except Rejected as exc: self.respond(exc.status,{'error':exc.code})
        except (ValueError,UnicodeError): self.respond(400,{'error':'invalid_json'})
        except (BrokenPipeError,ConnectionError,socket.timeout): pass
        except Exception: self.respond(500,{'error':'internal_error'})

def private_peer(address):
    try:
        ip = ipaddress.ip_address(address)
        return any(ip in ipaddress.ip_network(net) for net in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16','169.254.0.0/16','127.0.0.0/8'))
    except ValueError: return False

class HTTPServer(ThreadingHTTPServer):
    daemon_threads=True
    request_queue_size=16
    def __init__(self,*args,**kwargs):
        self.slots=threading.BoundedSemaphore(12)
        super().__init__(*args,**kwargs)
    def verify_request(self,request,address): return private_peer(address[0])
    def process_request(self,request,address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request); return
        try: super().process_request(request,address)
        except Exception:
            self.slots.release(); raise
    def process_request_thread(self,request,address):
        secured=None
        try:
            request.settimeout(5)
            secured=self.tls.wrap_socket(request,server_side=True)
            super().process_request_thread(secured,address)
        except (OSError,ssl.SSLError): pass
        finally:
            if secured is not None: secured.close()
            else: request.close()
            self.slots.release()

class LocalHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(3)
        try:
            raw=self.rfile.readline(MAX_BODY+1)
            if len(raw)>MAX_BODY: raise Rejected('invalid_length')
            request=json.loads(raw)
            if not isinstance(request,dict): raise Rejected('invalid_json')
            command = request.get('command')
            startup = getattr(self.server, 'app_startup', None)
            if startup is not None and command in ('claim-start', 'finish-start'):
                result = startup.local(request)
            else:
                result = self.server.trust.local(request)
                if startup is not None and command == 'status':
                    result.update(startup.local(request))
        except Rejected as exc: result={'error':exc.code}
        except Exception: result={'error':'invalid_request'}
        self.wfile.write(json.dumps(result,ensure_ascii=False).encode()+b'\n')

class LocalServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads=True

def control(directory,request):
    path=directory/'control.sock'
    info=path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077: raise Rejected('unsafe_control_socket')
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.settimeout(5); client.connect(str(path)); client.sendall(json.dumps(request).encode()+b'\n')
        with client.makefile('rb') as stream:
            raw=stream.readline(65537)
            if len(raw)>65536: raise Rejected('invalid_control_reply')
            return json.loads(raw)

def serve(args):
    directory=args.state_dir
    private_directory(directory)
    lock=open(directory/'service.lock','a+'); os.chmod(directory/'service.lock',0o600)
    # The opt-in agent can start while the App still owns its original server.
    # Wait for that exact server to quit before taking over the same identity.
    try: fcntl.flock(lock, fcntl.LOCK_EX if args.background_host_app else fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: raise Rejected('already_running') from None
    host_id,tls=identity(directory)
    trust=Trust(directory,host_id,name=args.name)
    app_startup = AppStartup(args.workspace, args.background_host_app) if args.background_host_app else None
    server=HTTPServer((args.bind,args.port),Handler); server.trust=trust; server.startup=app_startup or Startup(args.workspace); server.tls=tls
    control_path=directory/'control.sock'
    if control_path.exists():
        info=control_path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid(): raise Rejected('unsafe_control_socket')
        control_path.unlink()
    oldmask=os.umask(0o177)
    try: local=LocalServer(str(control_path),LocalHandler)
    finally: os.umask(oldmask)
    local.trust=trust; local.app_startup=app_startup
    threading.Thread(target=local.serve_forever,daemon=True).start()
    advertiser=None
    if not args.no_bonjour:
        advertiser=subprocess.Popen(['/usr/bin/dns-sd','-R',trust.name,'_genshin-start._tcp','local.',str(server.server_address[1]),'protocol=1','host_id='+host_id],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    stopped=threading.Event()
    def stop(*_):
        if not stopped.is_set():
            stopped.set(); threading.Thread(target=server.shutdown,daemon=True).start()
    for sig in (signal.SIGINT,signal.SIGTERM): signal.signal(sig,stop)
    if args.app_owner is not None:
        def watch_app_owner():
            while not stopped.is_set():
                if os.getppid() != args.app_owner:
                    stop()
                    return
                stopped.wait(1)
        threading.Thread(target=watch_app_owner, daemon=True).start()
    print(json.dumps({'state':'ready','port':server.server_address[1],'host_id':host_id}),flush=True)
    try: server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close(); local.shutdown(); local.server_close(); control_path.unlink(missing_ok=True)
        if advertiser is not None:
            advertiser.terminate()
            try: advertiser.wait(timeout=3)
            except subprocess.TimeoutExpired: advertiser.kill(); advertiser.wait()
        lock.close()

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace',type=Path,default=Path(__file__).resolve().parents[3])
    parser.add_argument('--state-dir',type=Path)
    sub=parser.add_subparsers(dest='command',required=True)
    server=sub.add_parser('serve'); server.add_argument('--bind',default='0.0.0.0'); server.add_argument('--port',type=int,default=48089); server.add_argument('--name'); server.add_argument('--no-bonjour',action='store_true')
    server.add_argument('--background-host-app', type=Path)
    server.add_argument('--app-owner', type=int)
    for command in ('status','open-pairing','close-pairing','migrate-unpaired-ec','claim-start'): sub.add_parser(command)
    finish = sub.add_parser('finish-start')
    finish.add_argument('--request-id', required=True)
    finish.add_argument('--outcome', required=True, choices=('success', 'failed'))
    for command in ('approve','deny'):
        p=sub.add_parser(command); p.add_argument('--pair-id',required=True)
        if command == 'approve': p.add_argument('--code',required=True)
    sub.add_parser('revoke').add_argument('--device-id',required=True)
    rename=sub.add_parser('rename-device'); rename.add_argument('--device-id',required=True); rename.add_argument('--name',required=True)
    args=parser.parse_args(); args.workspace=args.workspace.resolve()
    if args.state_dir is None:
        # Darwin sockaddr_un is only 104 bytes; project paths may be long/CJK.
        project_id=sha(str(args.workspace).encode())[:12]
        args.state_dir=Path.home()/'Library/Application Support/GenshinStreamTrust'/project_id
    try:
        if args.command == 'serve': serve(args)
        elif args.command == 'migrate-unpaired-ec':
            print(json.dumps(migrate_unpaired_ec(args.state_dir),ensure_ascii=False))
        else:
            request={key:value for key,value in vars(args).items() if key in ('command','pair_id','code','device_id','name','request_id','outcome')}
            result=control(args.state_dir,request); print(json.dumps(result,ensure_ascii=False)); return 1 if 'error' in result else 0
    except (Rejected,OSError,ValueError) as exc:
        print(json.dumps({'error':exc.code if isinstance(exc,Rejected) else 'service_unavailable'})); return 1
    return 0
if __name__=='__main__': sys.exit(main())
