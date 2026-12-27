"""Authenticated VVV sync over a pinned, self-signed per-center TLS identity."""
import hashlib
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

CERT_NAME = 'sync-api.pem'
PIN_PATTERN = r'[0-9a-f]{64}'


def fingerprint(pem):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


def identity(directory, expected=''):
    path = directory / CERT_NAME
    if not path.exists():
        if expected:
            raise RuntimeError('缺少原同步证书，请从可信备份恢复。')
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            cert, key = Path(tmp)/'cert', Path(tmp)/'key'
            subprocess.run(['openssl', 'req', '-new', '-x509', '-nodes', '-newkey', 'ec',
                            '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-sha256', '-days', '3650',
                            '-subj', '/CN=vvv-sync.invalid', '-addext', 'subjectAltName=DNS:vvv-sync.invalid',
                            '-addext', 'basicConstraints=critical,CA:FALSE',
                            '-keyout', key, '-out', cert], check=True, timeout=30)
            combined = Path(tmp)/'combined'
            combined.write_bytes(cert.read_bytes() + key.read_bytes())
            combined.chmod(0o600)
            os.link(combined, path)
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise RuntimeError('同步证书权限异常')
    pem = path.read_text().split('-----END CERTIFICATE-----')[0] + '-----END CERTIFICATE-----'
    pin = fingerprint(pem)
    if expected and not secrets.compare_digest(expected, pin):
        raise RuntimeError('同步证书与原指纹不一致')
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(path)
    return pin, ctx


def connect(base, pin, timeout=15):
    """Only fetch a public certificate before authenticating the peer. No redirects or proxies."""
    u = urlsplit(base)
    host = str(ipaddress.IPv4Address(u.hostname))
    if u.username is not None or u.password is not None or u.query or u.fragment or u.path not in ('', '/'):
        raise ValueError('非法同步地址')
    if base.rstrip('/') == 'http://127.0.0.1:18081':
        return http.client.HTTPConnection(host, 18081, timeout=timeout)
    if u.scheme != 'https' or not re.fullmatch(PIN_PATTERN, pin or ''):
        raise ValueError('禁止公网明文上报或缺少可信指纹，请获取新的对接码。')
    port = u.port or 443
    pem = ssl.get_server_certificate((host, port), timeout=timeout)
    if not secrets.compare_digest(fingerprint(pem), pin):
        raise ssl.SSLError('订阅中心指纹不匹配，未发送任何凭据')
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    # Identity is the exact pinned leaf, independent of address and subscription DNS.
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cadata=pem)
    conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    conn.connect()
    if not secrets.compare_digest(hashlib.sha256(conn.sock.getpeercert(True)).hexdigest(), pin):
        conn.close()
        raise ssl.SSLError('同步证书发生变更')
    conn.auto_open = False
    return conn


def request(base, pin, path, token='', payload=None):
    conn = connect(base, pin)
    try:
        headers = {'Content-Type':'application/json', 'User-Agent':'VVV-Sync/6.0'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        conn.request('GET' if data is None else 'POST', path, data, headers)
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f'订阅中心返回 HTTP {response.status}，未跟随重定向')
        body = response.read()
        return body.strip() if data is None else json.loads(body)
    finally:
        conn.close()


class TLSDispatch:
    """Negotiate in a worker so one slow handshake cannot block the accept loop."""
    def handle(self):
        self.request.settimeout(30)
        try:
            if self.request.recv(1, socket.MSG_PEEK) == bytes([22]):  # TLS handshake record
                with self.tls_context.wrap_socket(self.request, server_side=True) as wrapped:
                    self.RequestHandlerClass(wrapped, self.client_address, self.server)
            else:
                self.RequestHandlerClass(self.request, self.client_address, self.server)
        except (ssl.SSLError, ConnectionError, TimeoutError):
            return


def handler_for(handler, context):
    import socketserver
    class Connection(TLSDispatch, socketserver.BaseRequestHandler):
        tls_context = context
        RequestHandlerClass = handler
    return Connection
