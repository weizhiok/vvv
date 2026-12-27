"""Live loopback tests for public API policy and installed VVV upgrade paths."""
import base64
import http.client
import json
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'core-src'), str(ROOT / 'upgrade')]
import hy2
import name_guard_runtime as guard
import sub_center as center
import sync_agent as agent
import sync_tls as tls


class Public(center.Handler):
    posts = 0

    def setup(self):
        super().setup()
        self.client_address = ('192.0.2.2', self.client_address[1])

    def do_POST(self):
        Public.posts += 1
        super().do_POST()


class Transport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = d = Path(tmp.name)
        for module, attrs in [(center, dict(CFG=d/'center', TICKETS=d/'tickets', REGISTRY=d/'registry', HOSTS=d/'hosts',
                                            backup=lambda *args: None, regenerate=lambda: 1)),
                              (agent, dict(CFG=d/'client', snapshot_payload=lambda role: {},
                                           regenerate_local_clients=lambda: True)),
                              (hy2, dict(CLIENT=d/'client', CENTER=d/'center', LIB=d/'lib', SRC=d/'src'))]:
            ctx = patch.multiple(module, **attrs)
            ctx.start()
            self.addCleanup(ctx.stop)
        self.pin, ctx = tls.identity(d)
        server = center.ThreadingHTTPServer(('127.0.0.1', 0), tls.handler_for(Public, ctx))
        self.port = server.server_port
        self.url = f'https://127.0.0.1:{self.port}'
        self.cfg = dict(api_base_url=self.url, public_ip='192.0.2.1', api_pin=self.pin, master_token='test')
        center.atomic_json(center.CFG, self.cfg)
        center.atomic_json(center.REGISTRY, dict(hosts=[dict(host_id='legacy01', token='test')]))
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def plain(self, route='sync'):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        try:
            conn.request('POST', '/api/v1/'+route, b'{"host_id":"legacy01"}', {'Authorization':'Bearer test'})
            res = conn.getresponse()
            res.read()
            return res.status
        finally:
            conn.close()

    def test_public_transport(self):
        self.assertEqual(tls.request(self.url, self.pin, '/health'), b'ok')
        count = Public.posts
        with self.assertRaises(ssl.SSLError):
            tls.request(self.url, 'f'*64, '/api/v1/sync', 'test', {})
        self.assertEqual(count, Public.posts)
        for url in ('http://192.0.2.1:18081', self.url.replace('https:', 'http:')):
            with self.assertRaises(ValueError):
                tls.connect(url, self.pin)
        self.assertEqual(self.plain(), 426)
        for seconds in (-1, 60):
            center.atomic_json(center.CFG, dict(self.cfg, legacy_sync_until=time.time()+seconds))
            self.assertEqual(self.plain(), 426 if seconds < 0 else 200)
        for endpoint in ('register', 'register-ticket', 'reserve-name', 'relay-ticket'):
            self.assertEqual(self.plain(endpoint), 426)
        response = tls.request(self.url, self.pin, '/api/v1/sync', 'test', dict(host_id='legacy01'))
        self.assertTrue(response['subscription_refreshed'])
        self.assertEqual(self.plain(), 426)

    def test_new_registration(self):
        source = (ROOT/'core-src/center_transport.sh').read_text()
        program = source.split("<<'PY_VVC1'\n")[1].split('\nPY_VVC1')[0]
        code = subprocess.check_output([sys.executable, '-c', program, self.url, 'test', self.pin]).decode()
        self.assertTrue(agent.register(code, 'direct')['registered'])
        self.assertEqual(agent.read(agent.CFG)['api_pin'], self.pin)
        self.assertTrue(agent.sync(False)['subscription_refreshed'])
        doc = agent.decode_vvc1(code)
        del doc['api_pin']
        with self.assertRaises(ValueError):
            agent.decode_vvc1(agent.encode_vvc1(doc))

    def test_relay_ticket(self):
        relay = dict(host_id='relay001', role='relay', state={'relays':[{'id':'r1'}]})
        auth = tls.request(self.url, self.pin, '/api/v1/register', 'test', relay)
        result = tls.request(self.url, self.pin, '/api/v1/relay-ticket', auth['host_token'],
                             dict(host_id='relay001', relay_id='r1'))
        bootstrap = result['subscription_bootstrap']
        self.assertEqual(bootstrap['api_pin'], self.pin)
        data = hy2.dump(dict(schema=4, type='jp-relay-landing', relay_id='r1', subscription_bootstrap=bootstrap))
        encoded = base64.urlsafe_b64encode(data).decode().rstrip('=')
        key = f'JPR3.{encoded}.{hy2.sha(data)[:20]}'
        self.assertTrue(agent.register(key, 'landing')['registered'])
        self.assertTrue(agent.sync(False)['subscription_refreshed'])

    def test_upgrade_and_identity(self):
        self.assertEqual(hy2.SYNC_TLS_SOURCE, (ROOT/'core-src/sync_tls.py').read_text())
        self.assertEqual(tls.identity(self.root, self.pin)[0], self.pin)
        with self.assertRaises(RuntimeError):
            tls.identity(self.root, '0'*64)
        tmp = self.root/'stage'
        tmp.mkdir()
        api = 'http://192.0.2.1:18081'
        center.atomic_json(center.CFG, dict(public_ip='192.0.2.1', api_base_url=api))
        agent.atomic(agent.CFG, dict(api_base_url=api, host_token='test'))
        pem = self.root/'sync-api.pem'
        pem.unlink()
        changes = hy2.plan_sync(tmp, None)
        self.assertFalse(pem.exists())
        self.assertIn(pem, changes)
        for p in (center.CFG, agent.CFG, pem):
            hy2.atomic(p, changes[p])
        cfg = hy2.read(center.CFG)
        self.assertGreater(cfg['legacy_sync_until'], time.time())
        self.assertEqual(tls.identity(self.root, cfg['api_pin'])[0], cfg['api_pin'])
        self.assertEqual(hy2.plan_sync(tmp, None)[center.CFG], changes[center.CFG])
        center.CFG.unlink()
        agent.atomic(agent.CFG, dict(api_base_url=api, host_token='test'))
        with self.assertRaises(RuntimeError):
            hy2.plan_sync(tmp, None)
        with patch.object(hy2, 'tls_module', return_value={'request':lambda base, pin, endpoint: b'ok'}):
            update = json.loads(hy2.plan_sync(tmp, self.pin)[agent.CFG])
        self.assertEqual(update['effective_api_base_url'], 'https://192.0.2.1:18081')
        self.assertEqual(update['api_pin'], self.pin)
        self.assertEqual(update['host_token'], 'test')

    def test_installed_patches(self):
        for name, current in [('name_guard_runtime.py', guard.manager_name_guard_block()),
                              ('sub_center.py', guard.patched_sub_center_text((ROOT/'core-src/sub_center.py').read_text()))]:
            old = current
            for before, after in reversed(hy2.PATCHES[name]):
                self.assertEqual(old.count(after), 1)
                old = old.replace(after, before, 1)
            self.assertEqual(hy2.transform(name, old.encode(), name.startswith('name_guard')), current.encode())


if __name__ == '__main__':
    unittest.main()
