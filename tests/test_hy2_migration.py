#!/usr/bin/env python3
import base64
import json
import io
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'core-src'), str(ROOT / 'upgrade')]
import client_adapters as adapters
import client_local_renderer as local
import client_package_renderer as package
import sub_center as center
import node_probe
import hy2 as migration


def sample(i):
    return dict(public_ip=f'192.0.2.{i}', listen_port=443, sni='test.invalid', protocol_mode='dual',
                vless=dict(direct_user=dict(uuid='foo'), reality=dict(public_key='pk', short_id='ff')),
                hy2=dict(server_name='test.invalid', direct_user=dict(password='test', name='me'),
                         obfs_password='old-key', certificate_pin_hex='ab'*32))


def hy(tag, key):
    return dict(type='hysteria2', tag=tag, obfs=dict(type='salamander', password=key))


class Migration(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.tmp = Path(work.name)
        files = {k: self.tmp / k for k in ('CLIENT','STATE','DIRECT','LAND','REMOTE','SLOTS','PAIR','BACKUPS','CENTER')}
        ctx = patch.multiple(migration, **files)
        ctx.start()
        self.addCleanup(ctx.stop)

    def test_inventory_redaction(self):
        migration.CENTER.touch()
        hosts = self.tmp/'hosts'
        hosts.mkdir()
        for i, role in enumerate(('center', 'direct', 'landing', 'landing-direct', 'relay'), 1):
            state = sample(i)
            state['sing_box_version'] = '1.13.18'
            if role == 'landing':
                state['remote_public_ip'] = state.pop('public_ip')
                state['sing_box_runtime_version'] = '1.14.11'
            doc = dict(role=role, state=state, host_token='do-not-print')
            (hosts / f'{i}.json').write_bytes(migration.dump(doc))
        output = io.StringIO()
        with patch.object(migration, 'HOSTS', hosts), redirect_stdout(output):
            migration.inventory()
        text = output.getvalue()
        self.assertEqual(len(text.splitlines()), 5)
        self.assertIn('IP尾号 3 角色 landing 直连HY2 - 内核记录 1.14.11', text)
        for value in ['old-key', '192.0.2.', 'do-not-print', 'test.invalid']:
            self.assertNotIn(value, text)

    def test_embedded_migration(self):
        self.assertIn('host.sh', migration.PATCHES)
        for name, hunks in migration.PATCHES.items():
            new = (ROOT / 'core-src' / name).read_bytes()
            self.assertEqual(migration.transform(name, new), new)
            old = new.decode()
            for before, after in reversed(hunks):
                self.assertEqual(old.count(after), 1)
                old = old.replace(after, before, 1)
            self.assertEqual(migration.transform(name, old.encode()), new)
        with self.assertRaises(RuntimeError):
            migration.transform('host.sh', b'unrecognized')

    def test_mixed(self):
        hosts = [dict(host_id=str(i), state=sample(i), role='direct' if i > 1 else 'center')
                 for i in range(1, 6)]
        hosts[3].update(role='landing-direct', states={'direct': hosts[3]['state']})
        def snapshot():
            return [n for h in hosts for n in center.nodes_from_host(h)]
        baseline = snapshot()
        for i in [0, 1, 2, 3, 4, 5]:
            if i:
                hosts[i-1]['state']['hy2']['obfs_type'] = 'gecko'
            nodes = snapshot()
            self.assertEqual(len(nodes), 10)
            self.assertEqual([n['id'] for n in baseline], [n['id'] for n in nodes])
            self.assertEqual(baseline[::2], nodes[::2])
            text = adapters.render('loon', nodes)
            self.assertEqual(text.count('gecko-password='), i)
            self.assertEqual(text.count('salamander-password='), 5-i)
            for fmt in adapters.available_formats():
                adapters.render(fmt, nodes)
            self.assertEqual(adapters.render('clash',nodes).count('obfs: gecko'), i)
            self.assertEqual(adapters.render('shadowrocket-uri',nodes).count('obfs=gecko'), i)
        state = hosts[0]['state']
        for node in [package.hy2_node('a',state,'p'),local.main_contexts(state,self.tmp)[0]['nodes'][1]]:
            self.assertIn('gecko-password=old-key', adapters.render('loon',[node]))
        node_probe.build_sing(nodes[1], 12000, self.tmp/'probe')
        self.assertEqual(migration.read(self.tmp/'probe')['outbounds'][0]['obfs']['type'], 'gecko')
        self.assertEqual(center.nodes_from_host(dict(hosts[0], role='landing')), [])

    def test_edge(self):
        state = sample(1)
        migration.STATE.write_bytes(migration.dump(state))
        cfg = dict(inbounds=[hy('hy2-in','old-key')])
        migration.DIRECT.write_bytes(migration.dump(cfg))
        change = migration.plan_mode('edge','gecko',None)
        self.assertEqual(migration.read(migration.STATE), state)
        self.assertEqual(json.loads(change[migration.STATE])['hy2']['obfs_type'],'gecko')
        self.assertEqual(json.loads(change[migration.DIRECT])['inbounds'][0]['obfs']['type'],'gecko')
        state['hy2']['obfs_password'] = 'mismatch'
        migration.STATE.write_bytes(migration.dump(state))
        with self.assertRaises(RuntimeError):
            migration.plan_mode('edge','gecko',None)

    def test_relay(self):
        state = sample(1)
        state['relays'] = [dict(id='r', remote_ip='192.0.2.3',remote_port=553,
            hy2=dict(outbound_obfs_password='slot-pass',outbound_password='slot', reserve_slot=1,client_password='client'))]
        migration.STATE.write_bytes(migration.dump(state))
        migration.SLOTS.mkdir()
        for i in [1,2,3]:
            node = dict(hy('slot-out','slot-pass'), server='192.0.2.3',server_port=553,password='slot' if i<3 else 'other')
            (migration.SLOTS / f'{i}.json').write_bytes(migration.dump(dict(outbounds=[node])))
        change = migration.plan_mode('slot','gecko','r')
        self.assertEqual(len(change),3)
        self.assertNotIn(migration.SLOTS/'3.json',change)
        new = json.loads(change[migration.STATE])
        self.assertEqual(new['hy2'],state['hy2'])
        self.assertEqual(new['relays'][0]['hy2']['outbound_obfs_type'],'gecko')
        nodes = center.nodes_from_host(dict(host_id='1', role='center-relay',state=new))
        self.assertEqual(adapters.render('loon',nodes).count('salamander-password='),2)
        landing = dict(relay_id='r',hy2=dict(remote_obfs_password='slot-pass',japan_obfs_password='old-key'))
        migration.LAND.write_bytes(migration.dump(landing))
        raw = zlib.compress(migration.dump(landing))
        migration.PAIR.write_text('JPR3.'+base64.urlsafe_b64encode(raw).decode().rstrip('=')+'.'+migration.sha(raw)[:20])
        migration.REMOTE.write_bytes(migration.dump(dict(inbounds=[hy('landing-hy2-in','slot-pass')],
                                                          outbounds=[hy('back-to-japan','old-key')])))
        for action in ('landing','return'):
            for path, data in migration.plan_mode(action,'gecko',None).items():
                path.write_bytes(data)
        cfg = migration.read(migration.REMOTE)
        for side in ('inbounds','outbounds'):
            self.assertEqual(cfg[side][0]['obfs']['type'],'gecko')
        key = migration.PAIR.read_text().split('.')[1]
        self.assertEqual(json.loads(zlib.decompress(base64.urlsafe_b64decode(key+'=='))),migration.read(migration.LAND))

    def test_rollback(self):
        migration.STATE.write_bytes(b'old')
        migration.DIRECT.write_bytes(b'original')
        migration.CLIENT.touch()
        with patch.object(migration,'activate'), patch.object(migration, 'run', side_effect=[OSError('sync'),b'']):
            with self.assertRaises(OSError):
                migration.apply({migration.STATE:b'changed',migration.DIRECT:b'new'}, {})
        self.assertEqual(migration.STATE.read_bytes(),b'old')
        self.assertEqual(migration.DIRECT.read_bytes(),b'original')


if __name__ == '__main__':
    unittest.main()
