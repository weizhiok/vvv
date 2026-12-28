"""Check the installed displays and actual HTTP responses using fictional credentials."""
import base64
from contextlib import redirect_stdout
import http.client
import io
import shutil
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qsl, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'core-src'), str(ROOT/'upgrade')]
import client_adapters as adapter
import client_local_renderer as local
import client_package_renderer as package
import sub_center as center
import hy2
import clients_v12 as installer
import client_upgrade_engine as engine
from client_upgrade_isolation_validation import sample_main_state, sample_landing_state

WINDOWS = 'v2rayN/8.0.6'
ANDROID = 'v2rayNG/2.4.9'
NEKO = 'NekoBox/Android/1.4.2 (Prefer ClashMeta Format)'
AGENTS = {WINDOWS:'v2rayn', ANDROID:'v2rayn', NEKO:'nekobox', 'Clash-Verge/v2.6.0':'clash',
          'mihomo/1.19.36':'clash', 'Loon/3.5.5':'loon', 'Shadowrocket/2.2.94':'shadowrocket',
          'Quantumult%20X/1.9.1':'quantumultx', 'Quantumult X/1.9.1':'quantumultx'}


class ClientMatrix(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = root = Path(td.name)
        self.state = sample_main_state()
        self.state['hy2']['obfs_type'] = 'gecko'
        self.state['direct_base_name'] = 'JP-东京 #1 + &'
        self.landing = sample_landing_state()
        self.landing['hy2']['japan_obfs_type'] = 'gecko'
        paths = patch.multiple(center, HOSTS=root/'hosts', CFG=root/'config', OUT=root/'cache',
                               ORDER=root/'order', OVERRIDES=root/'aliases')
        paths.start()
        self.addCleanup(paths.stop)
        center.HOSTS.mkdir()
        center.atomic_json(center.CFG, {'subscription_suffix':'fixture'})
        client = patch.object(package, 'CLIENT_CFG', root/'etc/vvv/client.json')
        client.start()
        self.addCleanup(client.stop)

    def test_http_clients_with_five_servers(self):
        for n in range(5):
            state = dict(self.state, public_ip=f'192.0.2.{n+1}', relays=[], direct_base_name=f'JP-测试 {n}')
            center.atomic_json(center.HOSTS/f'{n}.json', dict(
                host_id=f'host-{n}', role='direct' if n else 'center-relay', state=state))
        self.assertEqual(center.regenerate(), 10)
        server = center.ThreadingHTTPServer(('127.0.0.1', 0), center.Handler)
        threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def get(agent, status=200):
            con = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                con.request('GET', '/fixture', headers={'User-Agent':agent, 'Accept':'*/*'})
                res = con.getresponse()
                self.assertEqual(res.status, status)
                body = res.read()
                if status == 200:
                    fmt = AGENTS[agent]
                    self.assertEqual(res.getheader('X-VVV-Format'), fmt)
                    self.assertEqual(res.getheader('Cache-Control'), 'private, no-store')
                    self.assertEqual(body, (center.OUT/fmt).read_bytes())
                return body
            finally:
                con.close()

        report = io.StringIO()
        with redirect_stdout(report):
            installer.check_center(dict(listen_port=server.server_port, subscription_suffix='fixture'))
        self.assertIn('VLESS 5，HY2 5，其中 Gecko 5', report.getvalue())
        self.assertNotIn('fixture', report.getvalue())
        responses = {agent:get(agent) for agent in AGENTS}
        self.assertEqual(responses[WINDOWS], responses[ANDROID])
        links = base64.b64decode(responses[ANDROID].strip(), validate=True).decode().splitlines()
        self.assertEqual(len(links), 10)
        self.assertEqual(sum(x.startswith('vless://') for x in links), 5)
        self.assertEqual(sum(x.startswith('hysteria2://') and 'obfs=gecko' in x for x in links), 5)
        self.assertEqual(responses[NEKO].count(b'type: vless'), 5)
        self.assertNotIn(b'hysteria2', responses[NEKO])
        self.assertEqual(responses['Quantumult X/1.9.1'].count(b'gecko-password='), 5)
        self.assertEqual(responses['Loon/3.5.5'].count(b'tls-cert-sha256='), 5)
        self.assertEqual(responses['mihomo/1.19.36'].count(b'fingerprint: "'), 5)
        shadow = base64.b64decode(responses['Shadowrocket/2.2.94'].strip(), validate=True).decode()
        self.assertEqual(shadow.splitlines(), [x for x in links if x.startswith('vless://')])
        self.assertEqual((center.OUT/'shadowrocket-uri').read_text(), shadow)
        self.assertIn('Shadowrocket 订阅验证通过，VLESS 5，HY2 0', report.getvalue())
        for other in ('v2ray/1.0', 'v2rayNext/1.0', 'Mozilla/5.0'):
            self.assertNotIn(b'vless://', get(other, 415))
        self.assertEqual(adapter.detect_client({'user-agent':ANDROID.lower(),'Accept':'clash'})['format'],'v2rayn')
        self.assertEqual(adapter.detect_client({'user-agent':'Loon', 'Accept':'v2rayN'})['format'],'loon')

    def test_uri_contract(self):
        self.state['hy2']['direct_user']['password'] = 'a:/@+%?#'
        self.state['hy2']['obfs_password'] = 'b=+&%#'
        nodes = package.main_nodes(self.state, 'direct', '')[2]
        old = dict(nodes[1], obfs_type='salamander')
        links = adapter.render('v2rayn-uri', [*nodes, old]).splitlines()
        v, h, legacy = map(urlsplit, links)
        self.assertEqual([unquote(x.fragment) for x in (v, h)], [n['name'] for n in nodes])
        self.assertEqual(v.username, nodes[0]['uuid'])
        self.assertEqual(dict(parse_qsl(v.query)), dict(encryption='none', security='reality', fp='chrome',
            flow='xtls-rprx-vision', pbk='public-key', sid='0123456789abcdef',
            sni=self.state['sni'], type='tcp', headerType='none'))
        self.assertEqual(unquote(h.username), 'a:/@+%?#')
        self.assertEqual(h.port, 443)
        query = dict(parse_qsl(h.query))
        self.assertEqual(query, {'obfs':'gecko','obfs-password':'b=+&%#','mport':'443,20000-50000',
            'pinSHA256':'aa'*32,'insecure':'0','sni':'jp-hy2.local','alpn':'h3','security':'tls',
            'minPacketSize':'512','maxPacketSize':'1200'})
        self.assertEqual(dict(parse_qsl(legacy.query))['obfs'], 'salamander')
        self.assertNotIn('PacketSize', legacy.query)
        qx = adapter.render('quantumultx', [nodes[1], old]).splitlines()
        for i, key in enumerate(['gecko-password=', 'salamander-password=']):
            self.assertIn(key, qx[i])
            self.assertNotIn('salamander-password=' if i == 0 else 'gecko-password=', qx[i])
            self.assertIn('port-hopping=443,20000-50000, port-hopping-interval=30', qx[i])
        for fmt in ['nekobox', 'nekobox-uri','nekobox-sn','nekobox-import']:
            self.assertEqual(adapter.render(fmt, [nodes[1]]), adapter.render(fmt, []))
        self.assertEqual(adapter.render('nekobox', [nodes[1],old]).count('type: hysteria2'), 1)

    def test_install_and_regeneration(self):
        for mode in ('dual', 'vless', 'hy2'):
            self.state['protocol_mode'] = self.landing['protocol_mode'] = mode
            for kind, initial, regenerated in [
                ('direct', package.main_nodes(self.state,'direct',''), local.main_contexts(self.state,self.root)[0]),
                ('landing', package.landing_nodes(self.landing), local.landing_contexts(self.landing,self.root)[0])
            ]:
                with self.subTest(kind=kind, mode=mode):
                    out = self.root/f'{kind}-{mode}'
                    console = io.StringIO()
                    with redirect_stdout(console):
                        package.render_package(adapter, *initial, out)
                    again = local.render_context(regenerated, adapter)
                    shadow = (out/'Shadowrocket.txt').read_text().splitlines()
                    expected = [adapter.vless_uri(n) for n in initial[2] if n['protocol']=='vless']
                    self.assertEqual(shadow, expected)
                    for screen in (console.getvalue(), again):
                        heading = '【Shadowrocket 分享链接】'
                        self.assertEqual(screen.count(heading), int(mode!='hy2'))
                        block = screen.partition(heading)[2].split('\n【', 1)[0].strip()
                        self.assertEqual(block.splitlines(), expected)
                        self.assertEqual(screen.count('【v2rayN】'), 1)
                        block = screen.split('【v2rayN】')[1].strip()
                        self.assertEqual('vless://' in block, mode!='hy2')
                        self.assertEqual('obfs=gecko' in block, mode!='vless')
                        self.assertEqual(block, (out/'v2rayN.txt').read_text().strip())
                    for row in adapter.local_outputs():
                        local_file = regenerated['directory']/row['filename']
                        self.assertEqual(local_file.read_bytes(), (out/row['filename']).read_bytes())
                        self.assertEqual(local_file.stat().st_mode & 0o077, 0)

    def test_v10_upgrade(self):
        self.check_upgrade(10, hy2.ADAPTER_V10_PATCHES)

    def test_v11_upgrade(self):
        self.check_upgrade(11, hy2.ADAPTER_V11_PATCHES)

    def check_upgrade(self, version, patches):
        new = (ROOT/'core-src/client_adapters.py').read_text()
        old = new
        for before, after in reversed(patches):
            self.assertEqual(old.count(after), 1)
            old = old.replace(after, before, 1)
        self.assertIn(f'VERSION = {version}', old)
        self.assertEqual(hy2.transform('client_adapters.py', old.encode()), new.encode())
        lib = self.root/'usr/local/lib/vvv'
        lib.mkdir(parents=True)
        target = lib/'client_adapters.py'
        target.write_text(old)
        shutil.copy2(ROOT/'core-src/client_local_renderer.py', lib)
        center.atomic_json(self.root/'etc/jp-relay/state.json', self.state)
        candidate = self.root/'client_upgrade.py'
        candidate.write_text(old)
        with self.assertRaises(RuntimeError):
            installer.install(engine, candidate, self.root)
        self.assertEqual(target.read_text(), old)
        directory = local.main_contexts(self.state, self.root)[0]['directory']
        directory.mkdir(parents=True, exist_ok=True)
        stale = directory/'Shadowrocket.txt'
        stale.write_text('hysteria2://stale\n')
        candidate.write_text(new)
        report = io.StringIO()
        with redirect_stdout(report):
            installer.install(engine, candidate, self.root)
            installer.install(engine, candidate, self.root)
        self.assertIn(f'v{version} → v12', report.getvalue())
        self.assertIn('v12 → v12', report.getvalue())
        self.assertNotIn('direct-password', report.getvalue())
        self.assertEqual(target.read_text(), new)
        self.assertTrue(stale.read_text().startswith('vless://'))
        self.assertNotIn('hysteria2://', stale.read_text())


if __name__ == '__main__':
    unittest.main()
