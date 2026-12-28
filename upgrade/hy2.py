#!/usr/bin/env python3
"""VVV per-machine migration. Regenerate the embedded patch data using tools/build_hy2_upgrade.py."""
import argparse
import base64
import fcntl
import hashlib
import ipaddress
import json
import os
import platform
import runpy
from urllib.parse import urlsplit
import shutil
import subprocess
import tarfile
import tempfile
import time
import zlib
from pathlib import Path

VERSION = '1.14.11'
DIGEST = {
    'amd64': '4ee312005becc6cdb9315508f42238d2908eac62cde895d2000aa278ec7feeec',
    'arm64': 'ec4d676f4f92b6f75065eb9b8e5ea9a3f4181d0624ba1517b5bebd4409bf4182',
}
BIN = Path('/usr/local/bin/sing-box')
LIB = Path('/usr/local/lib/vvv')
SRC = Path('/usr/local/lib/vvv-source')
STATE = Path('/etc/jp-relay/state.json')
LAND = STATE.with_name('landing-state.json')
PAIR = STATE.with_name('pairing-key.txt')
DIRECT = Path('/etc/sing-box/config.json')
REMOTE = Path('/etc/vvv-landing/sing-box/config.json')
SLOTS = Path('/etc/vvv-slots/hy2')
CENTER = Path('/etc/vvv-sub/config.json')
HOSTS = Path('/var/lib/vvv-sub/hosts')
CLIENT = Path('/etc/vvv/client.json')
MANAGER = Path('/usr/local/sbin/jp-relay-manager')
BACKUPS = Path('/var/backups/vvv-hy2')


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def run(*cmd):
    return subprocess.run(cmd, check=True, stdout=subprocess.PIPE, timeout=120).stdout


def read(path):
    return json.loads(path.read_bytes())


def dump(data):
    return (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def transform(name, data, embedded=False):
    text = data.decode()
    hunks = PATCHES[name]
    if name == 'client_adapters.py' and 'VERSION = 10' in text.splitlines():
        hunks = ADAPTER_V10_PATCHES
    if name == 'client_adapters.py' and 'VERSION = 11' in text.splitlines():
        hunks = ADAPTER_V11_PATCHES
    for before, after in hunks:
        if text.count(after) == 1:
            continue
        require(text.count(before) == 1, f'{name} 与基线不符，停止以保留本地定制')
        text = text.replace(before, after, 1)
    if name.endswith('.py') and not embedded:
        compile(text, name, 'exec')
    return text.encode()


def read_binary(work):
    arch = {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(platform.machine())
    require(arch in DIGEST, '仅支持 amd64 / arm64')
    name = f'sing-box-{VERSION}-linux-{arch}'
    archive = Path('/root') / (name + '.tar.gz')
    if not archive.exists():
        archive = work / archive.name
        run('curl', '-fsSL', '--retry', '3', '--proto', '=https', '-o', archive,
            f'https://github.com/SagerNet/sing-box/releases/download/v{VERSION}/{archive.name}')
    require(sha(archive.read_bytes()) == DIGEST[arch], '安装包 SHA256 不匹配，拒绝安装')
    with tarfile.open(archive, 'r:gz') as tar:
        member = tar.getmember(name + '/sing-box')
        require(member.isfile(), '内核不是普通文件')
        return tar.extractfile(member).read()


def configs():
    result = {}
    for cfg, unit in [(DIRECT, 'sing-box.service'), (REMOTE, 'vvv-landing-sing-box.service')]:
        if cfg.exists():
            result[cfg] = unit
    for cfg in SLOTS.glob('*.json'):
        result[cfg] = f'vvv-hy2-slot@{cfg.stem}.service'
    return result


def switch(config, side, tag, password, mode):
    nodes = [x for x in config[side] if x.get('type') == 'hysteria2' and x.get('tag') == tag]
    require(len(nodes) == 1, f'未找到唯一的 {tag}')
    obfs = nodes[0]['obfs']
    require(password and obfs['password'] == password, '配置与状态中的混淆密码不符')
    require(obfs['type'] in ('salamander', 'gecko'), '不支持的旧配置')
    obfs['type'] = mode


def update_key(pair, state, field, mode, client=None):
    prefix, enc, check = pair.strip().split('.')
    raw = base64.urlsafe_b64decode(enc + '=' * (-len(enc) % 4))
    require(prefix == 'JPR3' and sha(raw)[:20] == check, '对接码校验失败')
    doc = json.loads(raw if raw.startswith(b'{') else zlib.decompress(raw))
    require(doc['relay_id'] == state['relay_id'], '对接码与当前中转线路不一致')
    if doc.get('subscription_bootstrap') and (client or CLIENT.is_file()):
        cfg = client or read(CLIENT)
        if cfg.get('api_pin'):
            doc['subscription_bootstrap'].update(api_base_url=cfg['api_base_url'], api_pin=cfg['api_pin'])
    doc['hy2'][field] = mode
    raw = zlib.compress(json.dumps(doc, ensure_ascii=False, separators=(',', ':')).encode(), 9)
    enc = base64.urlsafe_b64encode(raw).decode().rstrip('=')
    return f'JPR3.{enc}.{sha(raw)[:20]}\n'.encode()


def plan_mode(action, mode, relay):
    if action == 'edge':
        state, cfg = read(STATE), read(DIRECT)
        switch(cfg, 'inbounds', 'hy2-in', state['hy2']['obfs_password'], mode)
        state['hy2']['obfs_type'] = mode
        return {DIRECT: dump(cfg), STATE: dump(state)}
    if action in ('landing', 'return'):
        state, cfg = read(LAND), read(REMOTE)
        prefix, side, tag = (('remote_', 'inbounds', 'landing-hy2-in') if action == 'landing'
                             else ('japan_', 'outbounds', 'back-to-japan'))
        field = prefix + 'obfs_type'
        switch(cfg, side, tag, state['hy2'][prefix + 'obfs_password'], mode)
        state['hy2'][field] = mode
        return {REMOTE: dump(cfg), PAIR: update_key(PAIR.read_text(), state, field, mode),
                LAND: dump(state)}
    require(action == 'slot' and relay, 'slot 必须指定 --relay-id')
    state = read(STATE)
    matches = [x for x in state['relays'] if x['id'] == relay]
    require(len(matches) == 1, '中转 ID 不唯一或不存在')
    item = matches[0]
    rh = item['hy2']
    changes = {}
    for path in SLOTS.glob('*.json'):
        cfg = read(path)
        if any(x.get('type') == 'hysteria2' and x.get('password') == rh['outbound_password']
               and x.get('server') == item['remote_ip'] and x.get('server_port') == item['remote_port']
               for x in cfg['outbounds']):
            switch(cfg, 'outbounds', 'slot-out', rh['outbound_obfs_password'], mode)
            changes[path] = dump(cfg)
    require(SLOTS / (str(rh['reserve_slot']) + '.json') in changes, '中转主槽不匹配')
    rh['outbound_obfs_type'] = mode
    changes[STATE] = dump(state)
    return changes


def tls_module(work):
    path = work / 'sync_tls.py'
    path.write_text(SYNC_TLS_SOURCE)
    return runpy.run_path(str(path))


def plan_sync(work, supplied_pin):
    tls = tls_module(work)
    changes = {LIB/'sync_tls.py': SYNC_TLS_SOURCE.encode()}
    if SRC.is_dir():
        changes[SRC/'sync_tls.py'] = SYNC_TLS_SOURCE.encode()
    require(CLIENT.is_file(), '本机尚未注册，请先核对角色')
    client = read(CLIENT)
    if CENTER.exists():
        cfg = read(CENTER)
        cert = CENTER.with_name('sync-api.pem')
        directory = cert.parent if cert.exists() else work
        pin, _ = tls['identity'](directory, cfg.get('api_pin'))
        if not cert.exists():
            changes[cert] = (work / cert.name).read_bytes()
        if not cfg.get('api_pin') and str(cfg.get('api_base_url')).startswith('http://'):
            cfg.setdefault('legacy_sync_until', int(time.time()) + 86400)
        require(int(cfg.get('listen_port', 18081)) == 18081, '同步端口不是默认值')
        api = f"https://{ipaddress.IPv4Address(cfg['public_ip'])}:18081"
        cfg.update(api_pin=pin, api_base_url=api)
        changes[CENTER] = dump(cfg)
        effective = 'http://127.0.0.1:18081'
    else:
        pin = supplied_pin or client.get('api_pin')
        require(pin and len(pin) == 64, '副机首次升级需通过主机 SSH 获取 --center-pin')
        u = urlsplit(client['api_base_url'])
        require(u.port == 18081 and u.scheme in ('http','https'), '请核对原中心地址')
        api = effective = f'https://{ipaddress.IPv4Address(u.hostname)}:18081'
    require(not supplied_pin or supplied_pin == pin, '主机指纹不匹配')
    require(not client.get('api_pin') or client['api_pin'] == pin, '拒绝更换既有指纹')
    if not CENTER.exists():
        require(tls['request'](api, pin, '/health') == b'ok', '主机 HTTPS 验证失败')
    client.update(api_pin=pin, api_base_url=api, effective_api_base_url=effective)
    changes[CLIENT] = dump(client)
    if PAIR.exists() and LAND.exists() and read(LAND).get('hy2'):
        state = read(LAND)
        field = 'remote_obfs_type'
        changes[PAIR] = update_key(PAIR.read_text(), state, field,
                                   state['hy2'].get(field, 'salamander'), client)
    return changes


def prepare(work, center_pin=None):
    require(PATCHES, '请使用构建后的独立升级文件')
    changes = plan_sync(work, center_pin)
    for name in PATCHES:
        paths = [SRC / name]
        if name.endswith('.py') or name in ('center_transport.sh', 'register_sync.sh'):
            paths.append(LIB / name)
        if name == 'host.sh':
            paths.append(MANAGER)
        for path in paths:
            if path.exists():
                changes[path] = transform(name, path.read_bytes())
                if path == MANAGER and b'# VVV_GLOBAL_NAME_GUARD_V1' in changes[path]:
                    changes[path] = transform('name_guard_runtime.py', changes[path], embedded=True)
    require(LIB/'sync_agent.py' in changes, '缺少同步程序')
    for name in ['client_adapters.py', 'client_package_renderer.py', 'client_local_renderer.py']:
        require(LIB / name in changes, f'缺少 {name}')
    if CENTER.exists():
        require(all(LIB/n in changes for n in ('sub_center.py', 'center_transport.sh', 'backup_manager.py')), '缺少订阅中心模块')
    if DIRECT.exists():
        require(MANAGER in changes and STATE.exists(), '缺少直连管理程序或状态')
    current = run(BIN, 'version').decode().splitlines()[0].split()[-1]
    require(tuple(map(int, current.split('.'))) <= tuple(map(int, VERSION.split('.'))),
            '当前版本更新，拒绝降级')
    changes[BIN] = read_binary(work)
    for cfg, path, field in [(DIRECT, STATE, 'sing_box_version'), (REMOTE, LAND, 'sing_box_runtime_version')]:
        if cfg.exists():
            state = read(path)
            if state.get(field) != VERSION:
                state[field] = VERSION
                changes[path] = dump(state)
    return changes


def stage(changes, work, all_configs):
    binary = BIN
    for i, (path, data) in enumerate(changes.items()):
        new = path in (LIB/'sync_tls.py', SRC/'sync_tls.py', CENTER.with_name('sync-api.pem'))
        require((path.is_file() or new and not path.exists()) and not path.is_symlink(), f'拒绝替换 {path}')
        if path == BIN:
            binary = work / 'sing-box'
            binary.write_bytes(data)
            binary.chmod(0o700)
        if path == MANAGER or path.suffix == '.sh' or path == LIB / 'client_adapters.py':
            tmp = work / str(i)
            tmp.write_bytes(data)
            run(*(['python3', '-B', tmp] if path.suffix == '.py' else
                  ['sh' if path.name == 'landing.sh' else 'bash', '-n', tmp]))
    require(run(binary, 'version').decode().splitlines()[0] == 'sing-box version ' + VERSION,
            '请先执行 prepare')
    require(all_configs, '未发现 VVV HY2 服务')
    for i, path in enumerate(all_configs):
        tmp = work / f'check{i}.json'
        tmp.write_bytes(changes.get(path, path.read_bytes()))
        run(binary, 'check', '-c', tmp)


def atomic(path, data):
    st = path.stat() if path.exists() else None
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            if st:
                os.fchown(fd, st.st_uid, st.st_gid)
                os.fchmod(fd, st.st_mode & 0o777)
            else:
                os.fchmod(fd, 0o600 if path.suffix == '.pem' else 0o755)
            f.flush()
            os.fsync(fd)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def activate(units):
    for unit in units:
        run('systemctl', 'restart', unit)
    time.sleep(3)
    for unit in units:
        run('systemctl', 'is-active', '--quiet', unit)
    if 'vvv-sub.service' in units:
        port = int(read(CENTER).get('listen_port') or 18081)
        reply = run('curl', '--noproxy', '*', '-fsS', '--max-time', '5',
                    f'http://127.0.0.1:{port}/health')
        require(reply.strip() == b'ok', '订阅中心本机健康检查失败')


def apply(changes, cfgs):
    changes = {p: v for p, v in changes.items() if not p.exists() or p.read_bytes() != v}
    if not changes:
        print('当前已是目标状态')
        return
    units = [unit for p, unit in cfgs.items() if p in changes or BIN in changes]
    if CENTER.exists() and any(p in changes for p in (CENTER, LIB/'sync_tls.py', LIB/'sub_center.py', LIB/'client_adapters.py')):
        units.insert(0, 'vvv-sub.service')
    for unit in units:
        run('systemctl', 'is-active', '--quiet', unit)
    BACKUPS.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup = Path(tempfile.mkdtemp(prefix=time.strftime('%Y%m%d-%H%M%S-'), dir=BACKUPS))
    print('本机备份目录', backup, flush=True)
    saved = {}
    artifacts = [CENTER.with_name('registration.code'), Path('/root/VVV-订阅中心恢复信息.txt')] if 'vvv-sub.service' in units else []
    for p in [*changes, *artifacts]:
        require(not p.is_symlink(), f'拒绝替换链接 {p}')
        if not p.exists():
            saved[p] = None
            continue
        dest = backup / p.relative_to('/')
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dest)
        saved[p] = dest
    state_files = [p for p in changes if p in (STATE, LAND)]
    sync = CLIENT.exists() and bool(state_files or CLIENT in changes or LIB/'sync_agent.py' in changes)
    migrating = CLIENT in changes and not CENTER.exists()
    watchers = []
    if CLIENT in changes:
        for name in ['vvv-sync.path', 'vvv-sync.timer']:
            if subprocess.run(['systemctl','is-active','--quiet',name]).returncode == 0:
                watchers.append(name)
    written = []
    try:
        if CLIENT in changes:
            run('systemctl', 'stop', *watchers, 'vvv-sync.service')
            require(saved[CLIENT].read_bytes() == CLIENT.read_bytes(), '上报状态发生变化，请重试')
        for p, data in changes.items():
            if p not in state_files:
                atomic(p, data)
                written.append(p)
        activate(units)
        if artifacts:
            with tempfile.TemporaryDirectory() as tmp:
                tls = tls_module(Path(tmp))
                require(tls['request']('https://127.0.0.1:18081', read(CENTER)['api_pin'], '/health') == b'ok',
                        '主机 HTTPS 验证失败')
            written.extend(artifacts)
            run('bash', LIB/'center_transport.sh', 'rewrite-registration')
        for p in state_files:
            require(saved[p].read_bytes() == p.read_bytes(), '本机状态已变化，停止')
            atomic(p, changes[p])
            written.append(p)
        if sync:
            run('systemctl', 'restart', 'vvv-sync.service')
            result = read(CLIENT).get('last_result') or {}
            require(result.get('ok') is True and result.get('subscription_refreshed') is True,
                    '订阅中心未确认本机上报')
        print('本机更新完成。请确认订阅与真实连接。')
    except BaseException:
        print('更新未完成，尝试恢复备份', backup, flush=True)
        for p in reversed(written):
            if p == CLIENT and migrating:
                # The old agent cannot authenticate the new leaf. Never restore a public HTTP URL.
                continue
            if saved[p] is None:
                p.unlink(missing_ok=True)
            else:
                atomic(p, saved[p].read_bytes())
        activate(units)
        if sync and not migrating:
            run('systemctl', 'restart', 'vvv-sync.service')
        raise
    finally:
        if watchers:
            run('systemctl', 'start', *watchers)


def inventory():
    # Print only whitelisted metadata. Never dump snapshots, credentials or URLs.
    hosts = HOSTS
    require(CENTER.is_file() and hosts.is_dir(), '请在订阅中心运行 inventory')
    records = sorted(hosts.glob('*.json'))
    require(records, '没有已上报的节点快照')
    registry = hosts.parent / 'registry.json'
    secure = {item['host_id'] for item in read(registry)['hosts'] if item.get('secure_sync')} if registry.exists() else set()
    for path in records:
        doc = read(path)
        role = doc.get('role')
        if role not in ('center','center-relay','direct','relay','landing','landing-direct'):
            role = 'unknown'
        states = doc.get('states') or {}
        state = states.get('direct') or doc.get('state') or {}
        address = state.get('public_ip') or state.get('remote_public_ip')
        try:
            suffix = str(ipaddress.IPv4Address(address)).split('.')[-1]
        except ValueError:
            suffix = '?'
        mode = (state.get('hy2') or {}).get('obfs_type', 'salamander')
        mode = mode if mode in ('gecko', 'salamander') else '?'
        age = int((time.time() - float(doc.get('last_seen_ts') or 0)) / 60)
        version_key = 'sing_box_runtime_version' if role == 'landing' else 'sing_box_version'
        ver = str(state.get(version_key) or '')
        if not (0 < len(ver) <= 16 and all(ch in '0123456789.' for ch in ver)):
            ver = '?'
        print('IP尾号', suffix, '角色', role, '直连HY2',
              mode if state.get('hy2') and role != 'landing' else '-',
              '内核记录', ver, '中转线路数', len(state.get('relays') or []), '距上报分钟', age,
              '上报', '已保护' if doc.get('host_id') in secure else '待核实')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['inventory', 'prepare', 'edge', 'slot', 'landing', 'return'])
    parser.add_argument('--center-pin')
    parser.add_argument('--relay-id')
    parser.add_argument('--mode', choices=['gecko', 'salamander'], default='gecko')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    require(os.geteuid() == 0, '需要 root')
    os.umask(0o077)
    if args.action == 'inventory':
        inventory()
        return
    with open('/run/lock/jp-relay-manager.lock', 'a') as lock, tempfile.TemporaryDirectory() as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        work = Path(tmp)
        cfgs = configs()
        baseline = {p: sha(p.read_bytes()) for p in [STATE, LAND, PAIR, *cfgs] if p.exists()}
        if args.action == 'prepare':
            changes = prepare(work, args.center_pin)
        else:
            require(CLIENT.exists(), '未注册订阅中心')
            require(read(CLIENT).get('api_pin') and (LIB/'sync_tls.py').read_text() == SYNC_TLS_SOURCE,
                    '请先执行 prepare 完成安全同步升级')
            require(PATCHES, '需要独立升级文件')
            for name in PATCHES:
                path = LIB / name if name.endswith('.py') else MANAGER if name == 'host.sh' else None
                if path and path.exists():
                    require(transform(name, path.read_bytes()) == path.read_bytes(), '请先执行 prepare')
            changes = plan_mode(args.action, args.mode, args.relay_id)
        stage(changes, work, cfgs)
        print('预检通过，涉及', len(cfgs), '个 HY2 服务配置')
        if args.apply:
            require(configs() == cfgs and all(sha(p.read_bytes()) == digest for p, digest in baseline.items()),
                    '预检期间配置发生变化，请重试')
            apply(changes, cfgs)
            if CENTER.exists() and args.action == 'prepare':
                print('副机使用的主机公开证书指纹', read(CENTER)['api_pin'])
        else:
            print('仅预检，未写入运行配置，未重启服务。')


# BEGIN GENERATED PATCHES
PATCHES = {
    "host.sh": [
        [
            "SING_BOX=\"/usr/local/bin/sing-box\"\nSING_CFG=\"/etc/sing-box/config.json\"\nSING_BOX_FALLBACK_VERSION=\"1.13.12\"\nSING_BOX_VERSION=\"$SING_BOX_FALLBACK_VERSION\"\nSING_BOX_VERSION_SOURCE=\"备用稳定版\"\n",
            "SING_BOX=\"/usr/local/bin/sing-box\"\nSING_CFG=\"/etc/sing-box/config.json\"\nSING_BOX_FALLBACK_VERSION=\"1.14.11\"\nSING_BOX_VERSION=\"$SING_BOX_FALLBACK_VERSION\"\nSING_BOX_VERSION_SOURCE=\"备用稳定版\"\n"
        ],
        [
            "      --arg pinhex \"$(jq -r '.pin_hex' <<< \"$meta\")\" \\\n      --arg pinb64 \"$(jq -r '.public_key_sha256' <<< \"$meta\")\" \\\n      '{server_name:$server_name,certificate_path:$cert,key_path:$key,certificate_fingerprint:$fp,certificate_pin_hex:$pinhex,certificate_public_key_sha256:$pinb64,obfs_password:$obfs,direct_user:{name:\"jp-direct-hy2\",password:$password},reserve_users:$reserve}')\"\n  fi\n\n",
            "      --arg pinhex \"$(jq -r '.pin_hex' <<< \"$meta\")\" \\\n      --arg pinb64 \"$(jq -r '.public_key_sha256' <<< \"$meta\")\" \\\n      '{server_name:$server_name,certificate_path:$cert,key_path:$key,certificate_fingerprint:$fp,certificate_pin_hex:$pinhex,certificate_public_key_sha256:$pinb64,obfs_type:\"gecko\",obfs_password:$obfs,direct_user:{name:\"jp-direct-hy2\",password:$password},reserve_users:$reserve}')\"\n  fi\n\n"
        ],
        [
            " \"type\":\"hysteria2\",\"tag\":\"hy2-in\",\"listen\":\"0.0.0.0\",\"listen_port\":port,\n \"up_mbps\":limit_mbps,\"down_mbps\":limit_mbps,\"ignore_client_bandwidth\":False,\"users\":users,\n \"obfs\":{\"type\":\"salamander\",\"password\":h[\"obfs_password\"]},\n \"tls\":{\"enabled\":True,\"server_name\":h[\"server_name\"],\"alpn\":[\"h3\"],\"min_version\":\"1.3\",\n        \"certificate_path\":h[\"certificate_path\"],\"key_path\":h[\"key_path\"]}\n",
            " \"type\":\"hysteria2\",\"tag\":\"hy2-in\",\"listen\":\"0.0.0.0\",\"listen_port\":port,\n \"up_mbps\":limit_mbps,\"down_mbps\":limit_mbps,\"ignore_client_bandwidth\":False,\"users\":users,\n \"obfs\":{\"type\":h.get(\"obfs_type\",\"salamander\"),\"password\":h[\"obfs_password\"]},\n \"tls\":{\"enabled\":True,\"server_name\":h[\"server_name\"],\"alpn\":[\"h3\"],\"min_version\":\"1.3\",\n        \"certificate_path\":h[\"certificate_path\"],\"key_path\":h[\"key_path\"]}\n"
        ],
        [
            "      \"type\":\"hysteria2\",\"tag\":\"slot-out\",\"server\":relay['remote_ip'],\"server_port\":int(relay['remote_port']),\n      \"up_mbps\":limit,\"down_mbps\":limit,\"password\":rh['outbound_password'],\n      \"obfs\":{\"type\":\"salamander\",\"password\":rh['outbound_obfs_password']},\n      \"tls\":{\"enabled\":True,\"server_name\":rh['outbound_server_name'],\"insecure\":True,\"alpn\":[\"h3\"],\n             \"min_version\":\"1.3\",\"certificate_public_key_sha256\":[rh['remote_certificate_public_key_sha256']]}\n",
            "      \"type\":\"hysteria2\",\"tag\":\"slot-out\",\"server\":relay['remote_ip'],\"server_port\":int(relay['remote_port']),\n      \"up_mbps\":limit,\"down_mbps\":limit,\"password\":rh['outbound_password'],\n      \"obfs\":{\"type\":rh.get(\"outbound_obfs_type\",\"salamander\"),\"password\":rh['outbound_obfs_password']},\n      \"tls\":{\"enabled\":True,\"server_name\":rh['outbound_server_name'],\"insecure\":True,\"alpn\":[\"h3\"],\n             \"min_version\":\"1.3\",\"certificate_public_key_sha256\":[rh['remote_certificate_public_key_sha256']]}\n"
        ],
        [
            "        --arg pinhex \"$(jq -r '.pin_hex' \"$material\")\" \\\n        --arg pinb64 \"$(jq -r '.public_key_sha256' \"$material\")\" \\\n        '{client_user:$client_user,client_password:$client_password,reserve_slot:$reserve_slot,outbound_password:$outbound_password,outbound_obfs_password:$outbound_obfs,outbound_tag:$outtag,test_inbound_tag:$testtag,test_socks_port:$testport,outbound_server_name:$server_name,remote_certificate_pem:$cert_pem,remote_key_pem:$key_pem,remote_certificate_fingerprint:$fp,remote_certificate_pin_hex:$pinhex,remote_certificate_public_key_sha256:$pinb64}')\"\n    fi\n    jq \\\n",
            "        --arg pinhex \"$(jq -r '.pin_hex' \"$material\")\" \\\n        --arg pinb64 \"$(jq -r '.public_key_sha256' \"$material\")\" \\\n        '{client_user:$client_user,client_password:$client_password,reserve_slot:$reserve_slot,outbound_password:$outbound_password,outbound_obfs_type:\"gecko\",outbound_obfs_password:$outbound_obfs,outbound_tag:$outtag,test_inbound_tag:$testtag,test_socks_port:$testport,outbound_server_name:$server_name,remote_certificate_pem:$cert_pem,remote_key_pem:$key_pem,remote_certificate_fingerprint:$fp,remote_certificate_pin_hex:$pinhex,remote_certificate_public_key_sha256:$pinb64}')\"\n    fi\n    jq \\\n"
        ],
        [
            "    payload[\"hy2\"]={\n      \"japan_client_password\":rh[\"client_password\"],\n      \"japan_obfs_password\":h[\"obfs_password\"],\n      \"japan_server_name\":h[\"server_name\"],\n",
            "    payload[\"hy2\"]={\n      \"japan_client_password\":rh[\"client_password\"],\n      \"japan_obfs_type\":h.get(\"obfs_type\",\"salamander\"),\n      \"japan_obfs_password\":h[\"obfs_password\"],\n      \"japan_server_name\":h[\"server_name\"],\n"
        ],
        [
            "      \"japan_certificate_public_key_sha256\":h[\"certificate_public_key_sha256\"],\n      \"remote_password\":rh[\"outbound_password\"],\n      \"remote_obfs_password\":rh[\"outbound_obfs_password\"],\n      \"remote_server_name\":rh[\"outbound_server_name\"],\n",
            "      \"japan_certificate_public_key_sha256\":h[\"certificate_public_key_sha256\"],\n      \"remote_password\":rh[\"outbound_password\"],\n      \"remote_obfs_type\":rh.get(\"outbound_obfs_type\",\"salamander\"),\n      \"remote_obfs_password\":rh[\"outbound_obfs_password\"],\n      \"remote_server_name\":rh[\"outbound_server_name\"],\n"
        ]
    ],
    "landing.sh": [
        [
            "SING_BOX=\"/usr/local/bin/sing-box\"\nSING_CFG=\"/etc/vvv-landing/sing-box/config.json\"\nSING_BOX_FALLBACK_VERSION=\"1.13.12\"\nSING_BOX_VERSION=\"$SING_BOX_FALLBACK_VERSION\"\nSING_BOX_VERSION_SOURCE=\"备用稳定版\"\n",
            "SING_BOX=\"/usr/local/bin/sing-box\"\nSING_CFG=\"/etc/vvv-landing/sing-box/config.json\"\nSING_BOX_FALLBACK_VERSION=\"1.14.11\"\nSING_BOX_VERSION=\"$SING_BOX_FALLBACK_VERSION\"\nSING_BOX_VERSION_SOURCE=\"备用稳定版\"\n"
        ],
        [
            "\n  if mode_has_hy2; then\n    JAPAN_HY2_PASSWORD=\"$(printf '%s' \"$PAIR_JSON\" | jq -er '.hy2.japan_client_password')\"\n    JAPAN_HY2_OBFS=\"$(printf '%s' \"$PAIR_JSON\" | jq -er '.hy2.japan_obfs_password')\"\n",
            "\n  if mode_has_hy2; then\n    JAPAN_HY2_MODE=\"$(printf '%s' \"$PAIR_JSON\" | jq -er '.hy2.japan_obfs_type // \"salamander\"')\"\n    REMOTE_HY2_MODE=\"$(printf '%s' \"$PAIR_JSON\" | jq -er '.hy2.remote_obfs_type // \"salamander\"')\"\n    for mode in \"$JAPAN_HY2_MODE\" \"$REMOTE_HY2_MODE\"; do\n      case \"$mode\" in gecko|salamander) ;; *) fail \"不支持的 HY2 混淆类型\" ;; esac\n    done\n    JAPAN_HY2_PASSWORD=\"$(printf '%s' \"$PAIR_JSON\" | jq -er '.hy2.japan_client_password')\"\n    JAPAN_HY2_OBFS=\"$(printf '%s' \"$PAIR_JSON\" | jq -er '.hy2.japan_obfs_password')\"\n"
        ],
        [
            "      \"down_mbps\": ${HY2_LIMIT_MBPS},\n      \"ignore_client_bandwidth\": false,\n      \"obfs\": {\"type\": \"salamander\", \"password\": \"${REMOTE_HY2_OBFS}\"},\n      \"tls\": {\n        \"enabled\": true,\n",
            "      \"down_mbps\": ${HY2_LIMIT_MBPS},\n      \"ignore_client_bandwidth\": false,\n      \"obfs\": {\"type\": \"${REMOTE_HY2_MODE}\", \"password\": \"${REMOTE_HY2_OBFS}\"},\n      \"tls\": {\n        \"enabled\": true,\n"
        ],
        [
            "      \"down_mbps\": ${HY2_LIMIT_MBPS},\n      \"password\": \"${JAPAN_HY2_PASSWORD}\",\n      \"obfs\": {\"type\": \"salamander\", \"password\": \"${JAPAN_HY2_OBFS}\"},\n      \"tls\": {\n        \"enabled\": true,\n",
            "      \"down_mbps\": ${HY2_LIMIT_MBPS},\n      \"password\": \"${JAPAN_HY2_PASSWORD}\",\n      \"obfs\": {\"type\": \"${JAPAN_HY2_MODE}\", \"password\": \"${JAPAN_HY2_OBFS}\"},\n      \"tls\": {\n        \"enabled\": true,\n"
        ]
    ],
    "client_adapters.py": [
        [
            "from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit\n\nVERSION = 9\nDEFAULT_UPGRADE_URL = (\n    \"https://raw.githubusercontent.com/weizhiok/vvv/client-support/client_upgrade.py\"\n",
            "from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit\n\nVERSION = 12\nDEFAULT_UPGRADE_URL = (\n    \"https://raw.githubusercontent.com/weizhiok/vvv/client-support/client_upgrade.py\"\n"
        ],
        [
            "        f\"{urlencode(params)}#{quote(node['name'], safe='')}\"\n    )\n\n\n",
            "        f\"{urlencode(params)}#{quote(node['name'], safe='')}\"\n    )\n\n\ndef hy2_obfs(node):\n    # Legacy snapshots predate the mode field. Keep remote values out of option names.\n    return 'gecko' if node.get('obfs_type') == 'gecko' else 'salamander'\n\n\ndef certificate_pin(node):\n    # VVV stores SHA-256 of the leaf certificate, not the public key.\n    for key in ('pin', 'fingerprint'):\n        value = str(node.get(key) or '').replace(':', '').strip().lower()\n        if re.fullmatch(r'[0-9a-f]{64}', value):\n            return value\n    return ''\n\n\n"
        ],
        [
            "\n\ndef render_nekobox_sn_links(nodes):\n    lines = [\n        _nekobox_vless_sn(node) if node['protocol'] == 'vless' else _nekobox_hy2_sn(node)\n        for node in nodes\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n",
            "\n\ndef nekobox_nodes(nodes):\n    # NekoBox 1.4.2 serializes an obfs password but always uses Salamander.\n    return [node for node in nodes\n            if node['protocol'] == 'vless' or hy2_obfs(node) == 'salamander']\n\n\ndef render_nekobox_sn_links(nodes):\n    lines = [\n        _nekobox_vless_sn(node) if node['protocol'] == 'vless' else _nekobox_hy2_sn(node)\n        for node in nekobox_nodes(nodes)\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n"
        ],
        [
            "\n\ndef generic_hy2_uri(node, scheme='hysteria2'):\n    params = [\n        ('obfs', 'salamander'),\n        ('obfs-password', node['obfs_password']),\n        ('sni', node['sni']),\n        ('insecure', '1'),\n        ('mport', hy2_ports(node)),\n    ]\n    if node.get('pin'):\n        params.append(('pinSHA256', node['pin']))\n    return (\n        f\"{scheme}://{quote(node['password'], safe='')}@\"\n        f\"{endpoint_authority(node['server'], node['port'])}/?\"\n        f\"{urlencode(params, safe=',-')}#{quote(node['name'], safe='')}\"\n    )\n\n\ndef shadowrocket_hy2_uri(node):\n    params = [\n        ('peer', node['sni']),\n        ('insecure', '1'),\n        ('obfs', 'salamander'),\n        ('obfs-password', node['obfs_password']),\n        ('fastopen', '1'),\n        ('upmbps', str(client_up_mbps(node))),\n        ('downmbps', str(client_down_mbps(node))),\n    ]\n    if node.get('pin'):\n        params.append(('hpkp', str(node['pin']).replace(':', '').lower()))\n    params.append(('mport', hy2_ports(node)))\n    return (\n        f\"hysteria2://{quote(node['password'], safe='')}@\"\n        f\"{endpoint_authority(node['server'], node['port'])}?\"\n        f\"{urlencode(params, safe=',-')}#{quote(node['name'], safe='')}\"\n    )\n",
            "\n\ndef generic_hy2_uri(node, scheme='hysteria2', v2rayn=False):\n    pin = certificate_pin(node)\n    params = [\n        ('obfs', hy2_obfs(node)),\n        ('obfs-password', node['obfs_password']),\n        ('sni', node['sni']),\n        ('insecure', '0' if v2rayn and pin else '1'),\n        ('mport', hy2_ports(node)),\n    ]\n    if pin:\n        params.append(('pinSHA256', pin))\n    if v2rayn:\n        params.extend([('security', 'tls'), ('alpn', 'h3')])\n        if hy2_obfs(node) == 'gecko':\n            # Defaults in v2rayN 8.0.6 and v2rayNG 2.4.9. Windows uses these\n            # fields to distinguish Gecko from Salamander after importing.\n            params.extend([('minPacketSize', '512'), ('maxPacketSize', '1200')])\n    return (\n        f\"{scheme}://{quote(node['password'], safe='')}@\"\n        f\"{endpoint_authority(node['server'], node['port'])}/?\"\n        f\"{urlencode(params, safe=',-')}#{quote(node['name'], safe='')}\"\n    )\n"
        ],
        [
            "        ('sni', node['sni']),\n        ('insecure', '1'),\n        ('obfs', 'salamander'),\n        ('obfs-password', node['obfs_password']),\n        ('mport', hy2_ports(node)),\n",
            "        ('sni', node['sni']),\n        ('insecure', '1'),\n        ('obfs', hy2_obfs(node)),\n        ('obfs-password', node['obfs_password']),\n        ('mport', hy2_ports(node)),\n"
        ],
        [
            "\n\ndef render_shadowrocket_uris(nodes):\n    lines = [\n        vless_uri(node) if node['protocol'] == 'vless' else shadowrocket_hy2_uri(node)\n        for node in nodes\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n\n",
            "\n\ndef render_v2rayn_uris(nodes):\n    # One line per node for the clipboard. Preserve the center's display order.\n    lines = [vless_uri(n) if n['protocol'] == 'vless' else generic_hy2_uri(n, v2rayn=True)\n             for n in nodes]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n\n\ndef render_v2rayn(nodes):\n    links = render_v2rayn_uris(nodes)\n    return b64std(links) + '\\n' if links else ''\n\n\ndef render_shadowrocket_uris(nodes):\n    # Temporary VLESS-only policy for both subscriptions and local exports.\n    lines = [vless_uri(node) for node in nodes if node['protocol'] == 'vless']\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n\n"
        ],
        [
            "    lines = [\n        vless_uri(node) if node['protocol'] == 'vless' else nekobox_hy2_uri(node)\n        for node in nodes\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n",
            "    lines = [\n        vless_uri(node) if node['protocol'] == 'vless' else nekobox_hy2_uri(node)\n        for node in nekobox_nodes(nodes)\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n"
        ],
        [
            "def render_nekobox_import(nodes):\n    lines = []\n    for node in nodes:\n        url = single_node_subscription_url(node, 'nekobox')\n        if url:\n",
            "def render_nekobox_import(nodes):\n    lines = []\n    for node in nekobox_nodes(nodes):\n        url = single_node_subscription_url(node, 'nekobox')\n        if url:\n"
        ],
        [
            "    lines = []\n    for node in nodes:\n        if node['protocol'] != 'vless':\n            continue\n",
            "    lines = []\n    for node in nodes:\n        if node['protocol'] == 'hysteria2':\n            pin = certificate_pin(node)\n            verification = f'tls-verification=true, tls-cert-sha256={pin}' if pin else 'tls-verification=true'\n            ports = hy2_ports(node)\n            hop = ''\n            if ports != str(node['port']):\n                interval = min(3600, fixed_hop_interval(node))\n                hop = f'port-hopping={ports}, port-hopping-interval={interval}, '\n            lines.append(\n                f\"hysteria2={node['server']}:{node['port']}, password={node['password']}, \"\n                f\"{hy2_obfs(node)}-password={node['obfs_password']}, {hop}\"\n                f\"tls-host={node['sni']}, {verification}, udp-relay=true, \"\n                f\"download-bandwidth={client_down_mbps(node)}, tag={node['name']}\"\n            )\n            continue\n        if node['protocol'] != 'vless':\n            continue\n"
        ],
        [
            "            )\n        else:\n            lines.append(\n                f\"{loon_name(node['name'])} = Hysteria2,{node['server']},{node['port']},\"\n                f\"{node['password']},sni={node['sni']},skip-cert-verify=true,fast-open=true,\"\n                f\"salamander-password={node['obfs_password']},server-ports={loon_q(hy2_ports(node))},\"\n                f\"hop-interval={fixed_hop_interval(node)},udp=true,block-quic=true,\"\n                f\"download-bandwidth={client_down_mbps(node)}\"\n",
            "            )\n        else:\n            pin = certificate_pin(node)\n            verification = f'skip-cert-verify=false,tls-cert-sha256={pin}' if pin else 'skip-cert-verify=true'\n            lines.append(\n                f\"{loon_name(node['name'])} = Hysteria2,{node['server']},{node['port']},\"\n                f\"{node['password']},sni={node['sni']},{verification},fast-open=true,\"\n                f\"{hy2_obfs(node)}-password={node['obfs_password']},server-ports={loon_q(hy2_ports(node))},\"\n                f\"hop-interval={fixed_hop_interval(node)},udp=true,block-quic=true,\"\n                f\"download-bandwidth={client_down_mbps(node)}\"\n"
        ],
        [
            "\ndef render_shadowrocket(nodes):\n    return b64std(render_shadowrocket_uris(nodes)) + '\\n'\n\n\ndef render_mihomo_proxies(nodes, hop_interval, include_fast_open=False):\n    lines = ['proxies:']\n    for node in nodes:\n",
            "\ndef render_shadowrocket(nodes):\n    links = render_shadowrocket_uris(nodes)\n    return b64std(links) + '\\n' if links else ''\n\n\ndef render_mihomo_proxies(nodes, hop_interval, include_fast_open=False, pin_supported=False):\n    lines = ['proxies:']\n    for node in nodes:\n"
        ],
        [
            "                f'    up: \"{client_up_mbps(node)} Mbps\"',\n                f'    down: \"{client_down_mbps(node)} Mbps\"',\n                '    obfs: salamander',\n                f'    obfs-password: {json.dumps(node[\"obfs_password\"])}',\n                f'    sni: {node[\"sni\"]}',\n                '    skip-cert-verify: true',\n                '    alpn: [h3]',\n                '    udp: true',\n",
            "                f'    up: \"{client_up_mbps(node)} Mbps\"',\n                f'    down: \"{client_down_mbps(node)} Mbps\"',\n                f'    obfs: {hy2_obfs(node)}',\n                f'    obfs-password: {json.dumps(node[\"obfs_password\"])}',\n                f'    sni: {node[\"sni\"]}',\n            ]\n            pin = certificate_pin(node) if pin_supported else ''\n            if pin:\n                lines.extend(['    skip-cert-verify: false', f'    fingerprint: \"{pin}\"'])\n            else:\n                lines.append('    skip-cert-verify: true')\n            lines += [\n                '    alpn: [h3]',\n                '    udp: true',\n"
        ],
        [
            "\ndef render_clash(nodes):\n    return render_mihomo_proxies(nodes, MIHOMO_HOP_INTERVAL)\n\n\ndef render_nekobox(nodes):\n    return render_mihomo_proxies(nodes, FIXED_HOP_INTERVAL_SECONDS)\n\n\nRENDERERS = {\n    'clash': {'render': render_clash, 'content_type': 'text/yaml; charset=utf-8'},\n    'nekobox': {'render': render_nekobox, 'content_type': 'text/yaml; charset=utf-8'},\n",
            "\ndef render_clash(nodes):\n    return render_mihomo_proxies(nodes, MIHOMO_HOP_INTERVAL, pin_supported=True)\n\n\ndef render_nekobox(nodes):\n    selected = nekobox_nodes(nodes)\n    return render_mihomo_proxies(selected, FIXED_HOP_INTERVAL_SECONDS) if selected else 'proxies: []\\n'\n\n\nRENDERERS = {\n    'v2rayn': {'render': render_v2rayn, 'content_type': 'text/plain; charset=utf-8'},\n    'v2rayn-uri': {'render': render_v2rayn_uris, 'content_type': 'text/plain; charset=utf-8'},\n    'clash': {'render': render_clash, 'content_type': 'text/yaml; charset=utf-8'},\n    'nekobox': {'render': render_nekobox, 'content_type': 'text/yaml; charset=utf-8'},\n"
        ],
        [
            "    {'filename': 'NekoBoxForAndroid-SN.txt', 'format': 'nekobox-sn', 'display_name': 'NekoBox For Android'},\n    {'filename': 'Clash-Verge-Rev.yaml', 'format': 'clash', 'display_name': 'Clash Verge Rev / Mihomo'},\n    {'filename': 'NekoBoxForAndroid.yaml', 'format': 'nekobox',\n     'display_name': 'NekoBoxForAndroid YAML', 'display': False},\n",
            "    {'filename': 'NekoBoxForAndroid-SN.txt', 'format': 'nekobox-sn', 'display_name': 'NekoBox For Android'},\n    {'filename': 'Clash-Verge-Rev.yaml', 'format': 'clash', 'display_name': 'Clash Verge Rev / Mihomo'},\n    {'filename': 'v2rayN.txt', 'format': 'v2rayn-uri', 'display_name': 'v2rayN'},\n    {'filename': 'NekoBoxForAndroid.yaml', 'format': 'nekobox',\n     'display_name': 'NekoBoxForAndroid YAML', 'display': False},\n"
        ],
        [
            "\nCLIENT_RULES = [\n    {'name': 'NekoBoxForAndroid', 'format': 'nekobox', 'user_agent': [r'nekobox/android(?:/[0-9.]+)?']},\n    {'name': 'Clash Verge Rev', 'format': 'clash', 'user_agent': [r'clash[- ]?verge', r'clash-verge-rev']},\n",
            "\nCLIENT_RULES = [\n    {'name': 'v2rayN', 'format': 'v2rayn', 'user_agent': [r'\\bv2rayng?\\b']},\n    {'name': 'NekoBoxForAndroid', 'format': 'nekobox', 'user_agent': [r'nekobox/android(?:/[0-9.]+)?']},\n    {'name': 'Clash Verge Rev', 'format': 'clash', 'user_agent': [r'clash[- ]?verge', r'clash-verge-rev']},\n"
        ],
        [
            "def detect_client(headers):\n    values = normalize_headers(headers)\n    combined = values.get('user-agent', '') + '\\n' + values.get('accept', '')\n    for rule in CLIENT_RULES:\n        if any(re.search(pattern, combined, re.IGNORECASE) for pattern in rule.get('user_agent', [])):\n            return {\n                'name': rule['name'],\n                'format': rule['format'],\n                'content_type': RENDERERS[rule['format']]['content_type'],\n            }\n    return None\n\n",
            "def detect_client(headers):\n    values = normalize_headers(headers)\n    # A specific User-Agent takes precedence over a generic Accept hint.\n    for header in ('user-agent', 'accept'):\n        for rule in CLIENT_RULES:\n            if any(re.search(pattern, values.get(header, ''), re.IGNORECASE) for pattern in rule['user_agent']):\n                return {\n                    'name': rule['name'],\n                    'format': rule['format'],\n                    'content_type': RENDERERS[rule['format']]['content_type'],\n                }\n    return None\n\n"
        ],
        [
            "    if not detected or detected.get('name') != 'NekoBoxForAndroid' or detected.get('format') != 'nekobox':\n        raise RuntimeError('NekoBoxForAndroid 1.4.2 user agent was not recognized')\n    expected_loon = (\n        'JP-HY2-127.0.0.1:443 = Hysteria2,127.0.0.1,443,password,'\n        'sni=jp-hy2.jp-relay.local,skip-cert-verify=true,fast-open=true,'\n        'salamander-password=salamander,server-ports=\"443,20000-50000\",'\n        'hop-interval=30,udp=true,block-quic=true,download-bandwidth=50'\n",
            "    if not detected or detected.get('name') != 'NekoBoxForAndroid' or detected.get('format') != 'nekobox':\n        raise RuntimeError('NekoBoxForAndroid 1.4.2 user agent was not recognized')\n    gecko = [sample[0], dict(sample[1], obfs_type='gecko')]\n    for agent in ('v2rayN/8.0.6', 'v2rayNG/2.4.9'):\n        detected = detect_client({'User-Agent': agent})\n        if not detected or detected['format'] != 'v2rayn':\n            raise RuntimeError('v2rayN subscription not recognized')\n        raw = base64.b64decode(render(detected['format'], gecko)).decode()\n        if raw != render('v2rayn-uri', gecko) or 'obfs=gecko' not in raw or 'pinSHA256=' not in raw:\n            raise RuntimeError('v2rayN links incomplete')\n    if 'fingerprint: \"' + 'aa' * 32 + '\"' not in render('clash', gecko):\n        raise RuntimeError('Mihomo certificate pin missing')\n    if 'gecko-password=' not in render('quantumultx', gecko):\n        raise RuntimeError('Quantumult X Gecko support missing')\n    if 'type: hysteria2' in render('nekobox', gecko):\n        raise RuntimeError('NekoBox 1.4.2 cannot import Gecko')\n    expected_loon = (\n        'JP-HY2-127.0.0.1:443 = Hysteria2,127.0.0.1,443,password,'\n        'sni=jp-hy2.jp-relay.local,skip-cert-verify=false,tls-cert-sha256=' + 'aa' * 32 + ',fast-open=true,'\n        'salamander-password=salamander,server-ports=\"443,20000-50000\",'\n        'hop-interval=30,udp=true,block-quic=true,download-bandwidth=50'\n"
        ],
        [
            "    if len(neko_sn) != 2 or not neko_sn[0].startswith('sn://vmess?') or not neko_sn[1].startswith('sn://hysteria?'):\n        raise RuntimeError('NekoBox local SN links are missing')\n    shadow = render('shadowrocket-uri', sample)\n    for value in ('peer=', 'fastopen=1', 'upmbps=30', 'downmbps=50', 'hpkp=', 'mport='):\n        if value not in shadow:\n            raise RuntimeError(f'Shadowrocket parameter missing: {value}')\n    basic_neko = render('nekobox-uri', sample)\n    if ':443,20000-50000/' in basic_neko or 'mport=443,20000-50000' not in basic_neko:\n",
            "    if len(neko_sn) != 2 or not neko_sn[0].startswith('sn://vmess?') or not neko_sn[1].startswith('sn://hysteria?'):\n        raise RuntimeError('NekoBox local SN links are missing')\n    for group in (sample, gecko):\n        expected = vless_uri(group[0]) + '\\n'\n        if (render('shadowrocket-uri', group) != expected or\n                base64.b64decode(render('shadowrocket', group)).decode() != expected or\n                render('shadowrocket-uri', group[1:]) or render('shadowrocket', group[1:])):\n            raise RuntimeError('Shadowrocket must only receive VLESS')\n    basic_neko = render('nekobox-uri', sample)\n    if ':443,20000-50000/' in basic_neko or 'mport=443,20000-50000' not in basic_neko:\n"
        ],
        [
            "    display_order = [item['display_name'] for item in local_outputs() if item.get('display', True)]\n    if display_order != ['Quantumult X', 'Loon', 'Shadowrocket 分享链接',\n                         'NekoBox For Android', 'Clash Verge Rev / Mihomo']:\n        raise RuntimeError('local client display order changed')\n    return True\n",
            "    display_order = [item['display_name'] for item in local_outputs() if item.get('display', True)]\n    if display_order != ['Quantumult X', 'Loon', 'Shadowrocket 分享链接',\n                         'NekoBox For Android', 'Clash Verge Rev / Mihomo', 'v2rayN']:\n        raise RuntimeError('local client display order changed')\n    return True\n"
        ],
        [
            "if __name__ == '__main__':\n    smoke_test()\n    print(json.dumps({'ok': True, 'version': VERSION, 'formats': available_formats()}, ensure_ascii=False))\n",
            "if __name__ == '__main__':\n    smoke_test()\n    print(json.dumps({'ok': True, 'version': VERSION, 'formats': available_formats(),\n                      'local_outputs': local_outputs(), 'default_upgrade_url': DEFAULT_UPGRADE_URL}, ensure_ascii=False))\n"
        ]
    ],
    "client_local_renderer.py": [
        [
            "\ndef hy2_node(name, server, port, password, sni, obfs, pin='', fingerprint='', limit=50,\n             ports=None, hop_interval=30):\n    return {\n        'name': protocol_name(name, 'HY2'), 'protocol': 'hysteria2',\n        'server': str(server), 'port': int(port), 'password': str(password),\n        'sni': str(sni), 'obfs_password': str(obfs), 'pin': str(pin),\n        'fingerprint': str(fingerprint), 'limit_mbps': int(limit),\n        'client_up_mbps': 30, 'client_down_mbps': 50, 'udp': True,\n",
            "\ndef hy2_node(name, server, port, password, sni, obfs, pin='', fingerprint='', limit=50,\n             ports=None, hop_interval=30, obfs_type='salamander'):\n    return {\n        'name': protocol_name(name, 'HY2'), 'protocol': 'hysteria2',\n        'server': str(server), 'port': int(port), 'password': str(password),\n        'sni': str(sni), 'obfs_type': obfs_type, 'obfs_password': str(obfs), 'pin': str(pin),\n        'fingerprint': str(fingerprint), 'limit_mbps': int(limit),\n        'client_up_mbps': 30, 'client_down_mbps': 50, 'udp': True,\n"
        ],
        [
            "                                  hy2.get('certificate_pin_hex', ''),\n                                  hy2.get('certificate_fingerprint', ''), limit,\n                                  hop_ports, hop_interval))\n        return decorate_subscription(nodes, identity, stable_key)\n\n",
            "                                  hy2.get('certificate_pin_hex', ''),\n                                  hy2.get('certificate_fingerprint', ''), limit,\n                                  hop_ports, hop_interval, hy2.get('obfs_type', 'salamander')))\n        return decorate_subscription(nodes, identity, stable_key)\n\n"
        ],
        [
            "                              hy2.get('japan_certificate_pin_hex', ''),\n                              hy2.get('japan_certificate_fingerprint', ''), limit,\n                              hop_ports, hop_interval))\n    return [{\n        'id': 'landing', 'title': '中转客户端节点',\n",
            "                              hy2.get('japan_certificate_pin_hex', ''),\n                              hy2.get('japan_certificate_fingerprint', ''), limit,\n                              hop_ports, hop_interval, hy2.get('japan_obfs_type', 'salamander')))\n    return [{\n        'id': 'landing', 'title': '中转客户端节点',\n"
        ]
    ],
    "client_package_renderer.py": [
        [
            "        'server': state['public_ip'], 'port': int(state['listen_port']),\n        'ports': ports, 'hop_interval_seconds': interval, 'password': password,\n        'sni': hy2['server_name'], 'obfs_password': hy2['obfs_password'],\n        'pin': hy2.get('certificate_pin_hex', ''),\n",
            "        'server': state['public_ip'], 'port': int(state['listen_port']),\n        'ports': ports, 'hop_interval_seconds': interval, 'password': password,\n        'obfs_type': hy2.get('obfs_type', 'salamander'),\n        'sni': hy2['server_name'], 'obfs_password': hy2['obfs_password'],\n        'pin': hy2.get('certificate_pin_hex', ''),\n"
        ],
        [
            "        'hy2': {\n            'server_name': (state.get('hy2') or {}).get('japan_server_name'),\n            'obfs_password': (state.get('hy2') or {}).get('japan_obfs_password'),\n            'certificate_pin_hex': (state.get('hy2') or {}).get('japan_certificate_pin_hex', ''),\n",
            "        'hy2': {\n            'server_name': (state.get('hy2') or {}).get('japan_server_name'),\n            'obfs_type': (state.get('hy2') or {}).get('japan_obfs_type', 'salamander'),\n            'obfs_password': (state.get('hy2') or {}).get('japan_obfs_password'),\n            'certificate_pin_hex': (state.get('hy2') or {}).get('japan_certificate_pin_hex', ''),\n"
        ]
    ],
    "sub_center.py": [
        [
            "import secrets\nimport subprocess\n",
            "import secrets\nimport ssl\nimport subprocess\n"
        ],
        [
            "            'protocol': 'hysteria2', 'server': ip, 'port': int(port), 'password': password,\n            'sni': hy2.get('server_name'), 'obfs_password': hy2.get('obfs_password'),\n",
            "            'protocol': 'hysteria2', 'server': ip, 'port': int(port), 'password': password,\n            'obfs_type': hy2.get('obfs_type', 'salamander'),\n            'sni': hy2.get('server_name'), 'obfs_password': hy2.get('obfs_password'),\n"
        ],
        [
            "\n    def do_GET(self):\n        cfg = read_json(CFG, {}) or {}\n",
            "\n    def protected(self):\n        return isinstance(self.connection, ssl.SSLSocket) or self.client_address[0] == '127.0.0.1'\n\n    def do_GET(self):\n        if not self.protected():\n            return self.send_bytes(426, b'HTTPS required')\n        cfg = read_json(CFG, {}) or {}\n"
        ],
        [
            "        path = urlparse(self.path).path\n        body = self.json_body()\n",
            "        path = urlparse(self.path).path\n        if not self.protected() and (path != '/api/v1/sync' or\n                                     time.time() >= float(cfg.get('legacy_sync_until') or 0)):\n            return self.send_bytes(426, b'HTTPS required')\n        body = self.json_body()\n"
        ],
        [
            "                ticket = relay_ticket_record(host_id, relay_id)\n                bootstrap = {'api_base_url': str(cfg.get('api_base_url') or ''), 'relay_id': relay_id,\n                             'registration_token': ticket['registration_token']}\n",
            "                ticket = relay_ticket_record(host_id, relay_id)\n                bootstrap = {'api_pin': cfg['api_pin'], 'api_base_url': str(cfg.get('api_base_url') or ''), 'relay_id': relay_id,\n                             'registration_token': ticket['registration_token']}\n"
        ],
        [
            "                    registry['hosts'].append(entry)\n                entry.update(role=role, hostname=str(body.get('hostname') or ''), relay_id=relay_id, updated_at=now())\n                atomic_json(REGISTRY, registry)\n",
            "                    registry['hosts'].append(entry)\n                entry.update(secure_sync=True, role=role, hostname=str(body.get('hostname') or ''), relay_id=relay_id, updated_at=now())\n                atomic_json(REGISTRY, registry)\n"
        ],
        [
            "                    registry['hosts'].append(entry)\n                entry.update(role=role, hostname=str(body.get('hostname') or ''), updated_at=now())\n                atomic_json(REGISTRY, registry)\n",
            "                    registry['hosts'].append(entry)\n                entry.update(secure_sync=True, role=role, hostname=str(body.get('hostname') or ''), updated_at=now())\n                atomic_json(REGISTRY, registry)\n"
        ],
        [
            "                    return self.send_bytes(403, b'Forbidden\\n')\n                backup('before-node-sync')\n",
            "                    return self.send_bytes(403, b'Forbidden\\n')\n                if entry.get('secure_sync') and not self.protected():\n                    return self.send_bytes(426, b'HTTPS required')\n                entry['secure_sync'] = self.protected()\n                backup('before-node-sync')\n"
        ],
        [
            "def serve():\n    cfg = read_json(CFG, {}) or {}\n    HOSTS.mkdir(parents=True, exist_ok=True)\n",
            "def serve():\n    from sync_tls import handler_for, identity\n    cfg = json.loads(CFG.read_bytes())\n    pin, context = identity(CFG.parent, cfg.get('api_pin'))\n    api = f\"https://{cfg['public_ip']}:{cfg.get('listen_port', 18081)}\"\n    if not cfg.get('api_pin') and str(cfg.get('api_base_url')).startswith('http://'):\n        cfg.setdefault('legacy_sync_until', int(time.time()) + 86400)\n    if cfg.get('api_pin') != pin or cfg.get('api_base_url') != api:\n        cfg.update(api_pin=pin, api_base_url=api)\n        atomic_json(CFG, cfg)\n    HOSTS.mkdir(parents=True, exist_ok=True)\n"
        ],
        [
            "    regenerate()\n    ThreadingHTTPServer((str(cfg.get('listen_host') or '0.0.0.0'), int(cfg.get('listen_port') or 18081)), Handler).serve_forever()\n\n",
            "    regenerate()\n    ThreadingHTTPServer((str(cfg.get('listen_host') or '0.0.0.0'), int(cfg.get('listen_port') or 18081)), handler_for(Handler, context)).serve_forever()\n\n"
        ]
    ],
    "node_probe.py": [
        [
            "            'type': 'hysteria2', 'tag': 'proxy', 'server': node['server'], 'server_port': int(node['port']),\n            'up_mbps': int(node.get('limit_mbps') or 50), 'down_mbps': int(node.get('limit_mbps') or 50),\n            'password': node['password'], 'obfs': {'type': 'salamander', 'password': node['obfs_password']},\n            'tls': {'enabled': True, 'server_name': node['sni'], 'insecure': True, 'alpn': ['h3'], 'min_version': '1.3'},\n        }],\n",
            "            'type': 'hysteria2', 'tag': 'proxy', 'server': node['server'], 'server_port': int(node['port']),\n            'up_mbps': int(node.get('limit_mbps') or 50), 'down_mbps': int(node.get('limit_mbps') or 50),\n            'password': node['password'], 'obfs': {'type': node.get('obfs_type', 'salamander'), 'password': node['obfs_password']},\n            'tls': {'enabled': True, 'server_name': node['sni'], 'insecure': True, 'alpn': ['h3'], 'min_version': '1.3'},\n        }],\n"
        ]
    ],
    "sync_agent.py": [
        [
            "from pathlib import Path\nfrom urllib.parse import urlparse\nfrom urllib.request import Request, urlopen\n\nCFG = Path('/etc/vvv/client.json')\n",
            "from pathlib import Path\nfrom urllib.parse import urlparse\n\nCFG = Path('/etc/vvv/client.json')\n"
        ],
        [
            "\n\ndef post(url, token, obj):\n    data = json.dumps(obj, ensure_ascii=False).encode()\n    headers = {'Content-Type': 'application/json', 'User-Agent': 'VVV-Sync/5.0'}\n    if token:\n        headers['Authorization'] = 'Bearer ' + token\n    request = Request(url, data=data, method='POST', headers=headers)\n    with urlopen(request, timeout=30) as response:\n        return json.loads(response.read().decode())\n\n\n",
            "\n\ndef post(url, token, obj, pin=None):\n    from sync_tls import request\n    if pin is None:\n        pin = (read(CFG) or {}).get('api_pin')\n    base, endpoint = url.rsplit('/api/v1/', 1)\n    return request(base, pin, '/api/v1/' + endpoint, token, obj)\n\n\n"
        ],
        [
            "    if obj.get('schema') != 1 or obj.get('type') != 'vvv-subscription-center':\n        raise ValueError('VVC1 用途错误。')\n    _validate_api(obj.get('api_base_url'))\n    if not str(obj.get('master_token') or ''):\n        raise ValueError('VVC1 缺少注册授权。')\n",
            "    if obj.get('schema') != 1 or obj.get('type') != 'vvv-subscription-center':\n        raise ValueError('VVC1 用途错误。')\n    _validate_api(obj.get('api_base_url'), obj.get('api_pin'))\n    if not str(obj.get('master_token') or ''):\n        raise ValueError('VVC1 缺少注册授权。')\n"
        ],
        [
            "    if not isinstance(bootstrap, dict):\n        raise ValueError('该 JPR3 没有订阅中心注册票据。请先把中转主机注册到订阅中心，再重新生成 JPR3。')\n    _validate_api(bootstrap.get('api_base_url'))\n    if not str(bootstrap.get('relay_id') or '') or not str(bootstrap.get('registration_token') or ''):\n        raise ValueError('JPR3 中的订阅注册票据不完整。')\n",
            "    if not isinstance(bootstrap, dict):\n        raise ValueError('该 JPR3 没有订阅中心注册票据。请先把中转主机注册到订阅中心，再重新生成 JPR3。')\n    _validate_api(bootstrap.get('api_base_url'), bootstrap.get('api_pin'))\n    if not str(bootstrap.get('relay_id') or '') or not str(bootstrap.get('registration_token') or ''):\n        raise ValueError('JPR3 中的订阅注册票据不完整。')\n"
        ],
        [
            "\n\ndef _validate_api(value):\n    parsed = urlparse(str(value or ''))\n    if parsed.scheme != 'http' or not parsed.hostname:\n        raise ValueError('订阅中心 API 地址无效。')\n    try:\n        ipaddress.ip_address(parsed.hostname)\n    except ValueError as exc:\n        raise ValueError('订阅中心 API 必须使用 IP 地址，不能使用域名。') from exc\n",
            "\n\ndef _validate_api(value, pin):\n    parsed = urlparse(str(value or ''))\n    if parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None or parsed.path not in ('', '/') or parsed.query or parsed.fragment:\n        raise ValueError('订阅中心 API 地址无效。')\n    if not re.fullmatch(r'[0-9a-f]{64}', pin or ''):\n        raise ValueError('对接码缺少同步证书指纹，请从主机重新导出。')\n    try:\n        ipaddress.IPv4Address(parsed.hostname)\n    except ValueError as exc:\n        raise ValueError('订阅中心 API 必须使用 IP 地址，不能使用域名。') from exc\n"
        ],
        [
            "\n\ndef save_registration(role, public_api, api_base, response, method):\n    current = time.time()\n    obj = {\n        'schema': 5,\n        'api_base_url': public_api,\n        'effective_api_base_url': api_base,\n        'center_ip': urlparse(public_api).hostname,\n",
            "\n\ndef save_registration(role, public_api, api_base, response, method, pin=None):\n    current = time.time()\n    obj = {\n        'schema': 5,\n        'api_base_url': public_api, 'api_pin': pin,\n        'effective_api_base_url': api_base,\n        'center_ip': urlparse(public_api).hostname,\n"
        ],
        [
            "        api_base = local_api_for(role, public_api)\n        payload.update(relay_id=bootstrap['relay_id'], registration_token=bootstrap['registration_token'])\n        response = require_registration_success(post(api_base + '/api/v1/register-ticket', '', payload))\n        return save_registration(role, public_api, api_base, response, 'JPR3-ticket')\n    decoded = decode_vvc1(value)\n    public_api = str(decoded['api_base_url']).rstrip('/')\n    api_base = local_api_for(role, public_api)\n    response = require_registration_success(post(api_base + '/api/v1/register', decoded['master_token'], payload))\n    return save_registration(role, public_api, api_base, response, 'VVC1')\n\n\n",
            "        api_base = local_api_for(role, public_api)\n        payload.update(relay_id=bootstrap['relay_id'], registration_token=bootstrap['registration_token'])\n        response = require_registration_success(post(api_base + '/api/v1/register-ticket', '', payload, bootstrap['api_pin']))\n        return save_registration(role, public_api, api_base, response, 'JPR3-ticket', bootstrap['api_pin'])\n    decoded = decode_vvc1(value)\n    public_api = str(decoded['api_base_url']).rstrip('/')\n    api_base = local_api_for(role, public_api)\n    response = require_registration_success(post(api_base + '/api/v1/register', decoded['master_token'], payload, decoded['api_pin']))\n    return save_registration(role, public_api, api_base, response, 'VVC1', decoded['api_pin'])\n\n\n"
        ],
        [
            "    port = parsed.port or 18081\n    cfg['center_ip'] = str(ip)\n    cfg['api_base_url'] = f'http://{ip}:{port}'\n    if not str(cfg.get('effective_api_base_url') or '').startswith('http://127.0.0.1:'):\n        cfg['effective_api_base_url'] = cfg['api_base_url']\n",
            "    port = parsed.port or 18081\n    cfg['center_ip'] = str(ip)\n    cfg['api_base_url'] = f'https://{ip}:{port}'\n    if not str(cfg.get('effective_api_base_url') or '').startswith('http://127.0.0.1:'):\n        cfg['effective_api_base_url'] = cfg['api_base_url']\n"
        ]
    ],
    "backup_manager.py": [
        [
            "CONFIG_FILES = [\n    Path('/etc/vvv-sub/config.json'),\n    Path('/var/lib/vvv-sub/registry.json'),\n    Path('/var/lib/vvv-sub/node-overrides.json'),\n",
            "CONFIG_FILES = [\n    Path('/etc/vvv-sub/config.json'),\n    Path('/etc/vvv-sub/sync-api.pem'),\n    Path('/var/lib/vvv-sub/registry.json'),\n    Path('/var/lib/vvv-sub/node-overrides.json'),\n"
        ]
    ],
    "restore_manager.py": [
        [
            "ALLOWED_EXACT = {\n    'manifest.json',\n    'etc/vvv-sub/config.json', 'etc/vvv-sub/cloud.json', 'etc/vvv-sub/cloudflared.token',\n    'var/lib/vvv-sub/registry.json', 'var/lib/vvv-sub/node-overrides.json', 'var/lib/vvv-sub/node-order.json',\n    'etc/jp-relay/state.json', 'etc/jp-relay/landing-state.json', 'etc/jp-relay/pairing-key.txt',\n",
            "ALLOWED_EXACT = {\n    'manifest.json',\n    'etc/vvv-sub/config.json', 'etc/vvv-sub/sync-api.pem', 'etc/vvv-sub/cloud.json', 'etc/vvv-sub/cloudflared.token',\n    'var/lib/vvv-sub/registry.json', 'var/lib/vvv-sub/node-overrides.json', 'var/lib/vvv-sub/node-order.json',\n    'etc/jp-relay/state.json', 'etc/jp-relay/landing-state.json', 'etc/jp-relay/pairing-key.txt',\n"
        ],
        [
            "    if center.exists():\n        obj = json.loads(center.read_text(encoding='utf-8'))\n        obj.update(schema=4, public_ip=current_ip, api_base_url=f'http://{current_ip}:18081', listen_host='0.0.0.0', listen_port=18081, recovery_password=password)\n        center.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\\n', encoding='utf-8'); os.chmod(center, 0o600)\n        cloud = Path('/etc/vvv-sub/cloud.json')\n",
            "    if center.exists():\n        obj = json.loads(center.read_text(encoding='utf-8'))\n        obj.update(schema=4, public_ip=current_ip, api_base_url=f'https://{current_ip}:18081', listen_host='0.0.0.0', listen_port=18081, recovery_password=password)\n        center.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\\n', encoding='utf-8'); os.chmod(center, 0o600)\n        cloud = Path('/etc/vvv-sub/cloud.json')\n"
        ]
    ],
    "center_transport.sh": [
        [
            "  local mode=\"$1\" base suffix api\n  base=\"$(base_for \"$mode\")\"; suffix=\"$(value '.subscription_suffix')\"\n  api=\"http://$(value '.public_ip'):$(value '.listen_port')\"\n  atomic_jq '.schema=4 | .transport_mode=$mode | .base_url=$base | .subscription_url=$url | .api_base_url=$api | .updated_at=(now|todate)' \\\n    --arg mode \"$mode\" --arg base \"$base\" --arg url \"${base}/${suffix}\" --arg api \"$api\"\n",
            "  local mode=\"$1\" base suffix api\n  base=\"$(base_for \"$mode\")\"; suffix=\"$(value '.subscription_suffix')\"\n  api=\"https://$(value '.public_ip'):$(value '.listen_port')\"\n  atomic_jq '.schema=4 | .transport_mode=$mode | .base_url=$base | .subscription_url=$url | .api_base_url=$api | .updated_at=(now|todate)' \\\n    --arg mode \"$mode\" --arg base \"$base\" --arg url \"${base}/${suffix}\" --arg api \"$api\"\n"
        ],
        [
            "  local api master registration_code\n  api=\"$(value '.api_base_url')\"; master=\"$(value '.master_token')\"\n  registration_code=\"$(python3 - \"$api\" \"$master\" <<'PY_VVC1'\nimport base64,hashlib,json,sys\napi,master=sys.argv[1:]\nobj={'schema':1,'type':'vvv-subscription-center','api_base_url':api,'master_token':master}\nraw=json.dumps(obj,ensure_ascii=False,separators=(',',':')).encode()\nenc=base64.urlsafe_b64encode(raw).decode().rstrip('=')\n",
            "  local api master registration_code\n  api=\"$(value '.api_base_url')\"; master=\"$(value '.master_token')\"\n  registration_code=\"$(python3 - \"$api\" \"$master\" \"$(value '.api_pin')\" <<'PY_VVC1'\nimport base64,hashlib,json,sys\napi,master,pin=sys.argv[1:]\nif not api.startswith('https://') or len(pin)!=64:\n    raise SystemExit('订阅中心 TLS 尚未就绪')\nobj={'schema':1,'type':'vvv-subscription-center','api_base_url':api,'api_pin':pin,'master_token':master}\nraw=json.dumps(obj,ensure_ascii=False,separators=(',',':')).encode()\nenc=base64.urlsafe_b64encode(raw).decode().rstrip('=')\n"
        ]
    ],
    "name_guard_runtime.py": [
        [
            "import json, re, sys\nfrom pathlib import Path\nfrom urllib.error import HTTPError, URLError\nfrom urllib.request import Request, urlopen\n\nrequested, operation_id = sys.argv[1:]\n",
            "import json, re, sys\nfrom pathlib import Path\n\nrequested, operation_id = sys.argv[1:]\n"
        ],
        [
            "if not api or not token or not host_id:\n    raise SystemExit('当前主机尚未完成订阅中心注册，不能新建节点。')\npayload = json.dumps({'host_id': host_id, 'name': requested, 'operation_id': operation_id}, ensure_ascii=False).encode()\nrequest = Request(api + '/api/v1/reserve-name', data=payload, method='POST', headers={\n    'Authorization': 'Bearer ' + token,\n    'Content-Type': 'application/json',\n    'User-Agent': 'VVV-NameGuard/1.0',\n})\ntry:\n    with urlopen(request, timeout=30) as response:\n        result = json.loads(response.read().decode())\nexcept HTTPError as exc:\n    detail = exc.read().decode(errors='replace').strip()\n    raise SystemExit(f'订阅中心拒绝名称分配（HTTP {exc.code}）：{detail or exc.reason}')\nexcept (URLError, TimeoutError, OSError) as exc:\n    raise SystemExit(f'无法连接订阅中心完成名称保护：{exc}')\nallocated = str(result.get('allocated_name') or '')\nreservation_id = str(result.get('reservation_id') or '')\n",
            "if not api or not token or not host_id:\n    raise SystemExit('当前主机尚未完成订阅中心注册，不能新建节点。')\nsys.path.insert(0, '/usr/local/lib/vvv')\nfrom sync_tls import request\ntry:\n    result = request(api, cfg.get('api_pin'), '/api/v1/reserve-name', token,\n                     {'host_id': host_id, 'name': requested, 'operation_id': operation_id})\nexcept (ValueError, RuntimeError, OSError) as exc:\n    raise SystemExit(f'无法安全连接订阅中心完成名称保护：{exc}')\nallocated = str(result.get('allocated_name') or '')\nreservation_id = str(result.get('reservation_id') or '')\n"
        ]
    ],
    "register_sync.sh": [
        [
            "code=\"${2:-}\"\ninstall -d -m700 /etc/vvv /usr/local/lib/vvv\ninstall -m755 \"$BASE_DIR/sync_agent.py\" /usr/local/lib/vvv/sync_agent.py\n\nif [[ -n \"$code\" ]]; then\n",
            "code=\"${2:-}\"\ninstall -d -m700 /etc/vvv /usr/local/lib/vvv\nif [[ \"$BASE_DIR\" != /usr/local/lib/vvv ]]; then\n  install -m755 \"$BASE_DIR/sync_tls.py\" /usr/local/lib/vvv/sync_tls.py\n  install -m755 \"$BASE_DIR/sync_agent.py\" /usr/local/lib/vvv/sync_agent.py\nfi\n\nif [[ -n \"$code\" ]]; then\n"
        ]
    ],
    "center_install.sh": [
        [
            "install -d -m755 /var/www/vvv-acme /etc/caddy\nfor file in sub_center.py sync_agent.py backup_manager.py rclone_manager.sh client_adapters.py adapter_manager.py center_transport.sh center_manager.sh restore_manager.py diagnostic_report.py node_probe.py ipv4_only.sh; do\n  [[ -f \"$BASE_DIR/$file\" ]] && install -m755 \"$BASE_DIR/$file\" \"/usr/local/lib/vvv/$file\"\n",
            "install -d -m755 /var/www/vvv-acme /etc/caddy\nfor file in sub_center.py sync_agent.py sync_tls.py backup_manager.py rclone_manager.sh client_adapters.py adapter_manager.py center_transport.sh center_manager.sh restore_manager.py diagnostic_report.py node_probe.py ipv4_only.sh; do\n  [[ -f \"$BASE_DIR/$file\" ]] && install -m755 \"$BASE_DIR/$file\" \"/usr/local/lib/vvv/$file\"\n"
        ],
        [
            " 'public_port':int(port),'transport_mode':transport,'subscription_suffix':suffix,'base_url':'',\n 'subscription_url':'','api_base_url':f'http://{ip}:18081','listen_host':'0.0.0.0','listen_port':18081,\n 'master_token':master,'recovery_password':recovery,'refresh_hours':24}\n",
            " 'public_port':int(port),'transport_mode':transport,'subscription_suffix':suffix,'base_url':'',\n 'subscription_url':'','api_base_url':f'https://{ip}:18081','listen_host':'0.0.0.0','listen_port':18081,\n 'master_token':master,'recovery_password':recovery,'refresh_hours':24}\n"
        ],
        [
            "obj=json.load(open(path,encoding='utf-8'))\nobj.update(schema=4,public_ip=ip,api_base_url=f'http://{ip}:18081',listen_host='0.0.0.0',listen_port=18081)\nfd,tmp=tempfile.mkstemp(prefix='.config.',dir=os.path.dirname(path))\n",
            "obj=json.load(open(path,encoding='utf-8'))\nobj.update(schema=4,public_ip=ip,api_base_url=f'https://{ip}:18081',listen_host='0.0.0.0',listen_port=18081)\nfd,tmp=tempfile.mkstemp(prefix='.config.',dir=os.path.dirname(path))\n"
        ],
        [
            "ensure_service vvv-sub.service restart 60\n/usr/local/lib/vvv/center_transport.sh apply-initial || fail \"订阅传输前端安装失败。\"\n",
            "ensure_service vvv-sub.service restart 60\ncurl --noproxy '*' -fsS --retry 20 --retry-connrefused --retry-delay 1 --max-time 3 \"http://127.0.0.1:${SERVICE_PORT}/health\" >/dev/null || fail \"同步服务启动失败。\"\n/usr/local/lib/vvv/center_transport.sh apply-initial || fail \"订阅传输前端安装失败。\"\n"
        ]
    ],
    "bootstrap.sh": [
        [
            "obj['listen_host']='0.0.0.0'\nobj['listen_port']=18081\nobj['api_base_url']=f\"http://{obj.get('public_ip','')}:18081\"\nfor key in ('mode','subscription_token','https_pinned','https_upgraded_at'):\n    obj.pop(key,None)\n",
            "obj['listen_host']='0.0.0.0'\nobj['listen_port']=18081\nobj['api_base_url']=f\"https://{obj.get('public_ip','')}:18081\"\nfor key in ('mode','subscription_token','https_pinned','https_upgraded_at'):\n    obj.pop(key,None)\n"
        ],
        [
            "    assert int(s.get('public_port',0)) > 0\n    assert s.get('master_token') and s.get('recovery_password')\n    assert str(s.get('api_base_url','')).startswith('http://')\nexcept Exception:\n    raise SystemExit(1)\n",
            "    assert int(s.get('public_port',0)) > 0\n    assert s.get('master_token') and s.get('recovery_password')\n    assert str(s.get('api_base_url','')).startswith(('http://','https://'))\nexcept Exception:\n    raise SystemExit(1)\n"
        ],
        [
            "  echo \"========== 安装参数（全部前置设置） ==========\"\n  echo\n  echo \"请选择要安装的代理协议：\"\n  echo \"1. 同时安装双协议（TCP + UDP）【默认】\"\n",
            "  echo \"========== 安装参数（全部前置设置） ==========\"\n  echo\n  echo \"全新安装的 Hysteria 2 默认使用 Gecko，已有节点沿用原设置。\"\n  echo \"请选择要安装的代理协议：\"\n  echo \"1. 同时安装双协议（TCP + UDP）【默认】\"\n"
        ],
        [
            "  local changed=0 file target mode\n  install -d -m700 /usr/local/lib/vvv\n  for file in sub_center.py backup_manager.py rclone_manager.sh client_adapters.py client_package_renderer.py client_local_renderer.py hy2_port_hop.py hy2_port_hop.sh adapter_manager.py center_transport.sh restore_manager.py diagnostic_report.py node_probe.py; do\n    target=\"/usr/local/lib/vvv/$file\"\n    if [[ ! -f \"$target\" ]] || ! cmp -s \"$BASE_DIR/$file\" \"$target\"; then\n",
            "  local changed=0 file target mode\n  install -d -m700 /usr/local/lib/vvv\n  for file in sub_center.py sync_tls.py sync_agent.py backup_manager.py rclone_manager.sh client_adapters.py client_package_renderer.py client_local_renderer.py hy2_port_hop.py hy2_port_hop.sh adapter_manager.py center_transport.sh restore_manager.py diagnostic_report.py node_probe.py; do\n    target=\"/usr/local/lib/vvv/$file\"\n    if [[ ! -f \"$target\" ]] || ! cmp -s \"$BASE_DIR/$file\" \"$target\"; then\n"
        ],
        [
            "    echo \"检测到订阅中心程序更新，保留全部数据并重新启动内部服务。\"\n    python3 /usr/local/lib/vvv/client_adapters.py >/dev/null\n    timeout 75 systemctl restart vvv-sub.service\n  fi\n  if [[ -f /etc/vvv-sub/.schema4-migrated ]]; then\n",
            "    echo \"检测到订阅中心程序更新，保留全部数据并重新启动内部服务。\"\n    python3 /usr/local/lib/vvv/client_adapters.py >/dev/null\n    python3 /usr/local/lib/vvv/name_guard_runtime.py --manager /usr/local/sbin/jp-relay-manager --sub-center /usr/local/lib/vvv/sub_center.py --no-restart-center\n    timeout 75 systemctl restart vvv-sub.service\n    for _ in {1..30}; do\n      jq -e '.api_pin | length == 64' \"$CENTER_CFG\" >/dev/null && break\n      sleep 1\n    done\n    /usr/local/lib/vvv/center_transport.sh rewrite-registration\n  fi\n  if [[ -f /etc/vvv-sub/.schema4-migrated ]]; then\n"
        ],
        [
            "  install -m755 \"$BASE_DIR/vvv_manager.sh\" /usr/local/lib/vvv/vvv_manager.sh\n  install -m755 \"$BASE_DIR/register_sync.sh\" /usr/local/lib/vvv/register_sync.sh\n  install -m755 \"$BASE_DIR/sync_agent.py\" /usr/local/lib/vvv/sync_agent.py\n  install -m755 \"$BASE_DIR/restore_manager.py\" /usr/local/lib/vvv/restore_manager.py\n",
            "  install -m755 \"$BASE_DIR/vvv_manager.sh\" /usr/local/lib/vvv/vvv_manager.sh\n  install -m755 \"$BASE_DIR/register_sync.sh\" /usr/local/lib/vvv/register_sync.sh\n  install -m755 \"$BASE_DIR/sync_tls.py\" /usr/local/lib/vvv/sync_tls.py\n  install -m755 \"$BASE_DIR/sync_agent.py\" /usr/local/lib/vvv/sync_agent.py\n  install -m755 \"$BASE_DIR/restore_manager.py\" /usr/local/lib/vvv/restore_manager.py\n"
        ]
    ]
}
ADAPTER_V10_PATCHES = [
    [
        "from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit\n\nVERSION = 10\nDEFAULT_UPGRADE_URL = (\n    \"https://raw.githubusercontent.com/weizhiok/vvv/client-support/client_upgrade.py\"\n",
        "from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit\n\nVERSION = 12\nDEFAULT_UPGRADE_URL = (\n    \"https://raw.githubusercontent.com/weizhiok/vvv/client-support/client_upgrade.py\"\n"
    ],
    [
        "    # Legacy snapshots predate the mode field. Keep remote values out of option names.\n    return 'gecko' if node.get('obfs_type') == 'gecko' else 'salamander'\n\n\n",
        "    # Legacy snapshots predate the mode field. Keep remote values out of option names.\n    return 'gecko' if node.get('obfs_type') == 'gecko' else 'salamander'\n\n\ndef certificate_pin(node):\n    # VVV stores SHA-256 of the leaf certificate, not the public key.\n    for key in ('pin', 'fingerprint'):\n        value = str(node.get(key) or '').replace(':', '').strip().lower()\n        if re.fullmatch(r'[0-9a-f]{64}', value):\n            return value\n    return ''\n\n\n"
    ],
    [
        "\n\ndef render_nekobox_sn_links(nodes):\n    lines = [\n        _nekobox_vless_sn(node) if node['protocol'] == 'vless' else _nekobox_hy2_sn(node)\n        for node in nodes\n        if node['protocol'] == 'vless' or hy2_obfs(node) == 'salamander'\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n",
        "\n\ndef nekobox_nodes(nodes):\n    # NekoBox 1.4.2 serializes an obfs password but always uses Salamander.\n    return [node for node in nodes\n            if node['protocol'] == 'vless' or hy2_obfs(node) == 'salamander']\n\n\ndef render_nekobox_sn_links(nodes):\n    lines = [\n        _nekobox_vless_sn(node) if node['protocol'] == 'vless' else _nekobox_hy2_sn(node)\n        for node in nekobox_nodes(nodes)\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n"
    ],
    [
        "\n\ndef generic_hy2_uri(node, scheme='hysteria2'):\n    params = [\n        ('obfs', hy2_obfs(node)),\n        ('obfs-password', node['obfs_password']),\n        ('sni', node['sni']),\n        ('insecure', '1'),\n        ('mport', hy2_ports(node)),\n    ]\n    if node.get('pin'):\n        params.append(('pinSHA256', node['pin']))\n    return (\n        f\"{scheme}://{quote(node['password'], safe='')}@\"\n        f\"{endpoint_authority(node['server'], node['port'])}/?\"\n        f\"{urlencode(params, safe=',-')}#{quote(node['name'], safe='')}\"\n    )\n\n\ndef shadowrocket_hy2_uri(node):\n    params = [\n        ('peer', node['sni']),\n        ('insecure', '1'),\n        ('obfs', hy2_obfs(node)),\n        ('obfs-password', node['obfs_password']),\n        ('fastopen', '1'),\n        ('upmbps', str(client_up_mbps(node))),\n        ('downmbps', str(client_down_mbps(node))),\n    ]\n    if node.get('pin'):\n        params.append(('hpkp', str(node['pin']).replace(':', '').lower()))\n    params.append(('mport', hy2_ports(node)))\n    return (\n        f\"hysteria2://{quote(node['password'], safe='')}@\"\n        f\"{endpoint_authority(node['server'], node['port'])}?\"\n        f\"{urlencode(params, safe=',-')}#{quote(node['name'], safe='')}\"\n    )\n",
        "\n\ndef generic_hy2_uri(node, scheme='hysteria2', v2rayn=False):\n    pin = certificate_pin(node)\n    params = [\n        ('obfs', hy2_obfs(node)),\n        ('obfs-password', node['obfs_password']),\n        ('sni', node['sni']),\n        ('insecure', '0' if v2rayn and pin else '1'),\n        ('mport', hy2_ports(node)),\n    ]\n    if pin:\n        params.append(('pinSHA256', pin))\n    if v2rayn:\n        params.extend([('security', 'tls'), ('alpn', 'h3')])\n        if hy2_obfs(node) == 'gecko':\n            # Defaults in v2rayN 8.0.6 and v2rayNG 2.4.9. Windows uses these\n            # fields to distinguish Gecko from Salamander after importing.\n            params.extend([('minPacketSize', '512'), ('maxPacketSize', '1200')])\n    return (\n        f\"{scheme}://{quote(node['password'], safe='')}@\"\n        f\"{endpoint_authority(node['server'], node['port'])}/?\"\n        f\"{urlencode(params, safe=',-')}#{quote(node['name'], safe='')}\"\n    )\n"
    ],
    [
        "\n\ndef render_shadowrocket_uris(nodes):\n    lines = [\n        vless_uri(node) if node['protocol'] == 'vless' else shadowrocket_hy2_uri(node)\n        for node in nodes\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n\n",
        "\n\ndef render_v2rayn_uris(nodes):\n    # One line per node for the clipboard. Preserve the center's display order.\n    lines = [vless_uri(n) if n['protocol'] == 'vless' else generic_hy2_uri(n, v2rayn=True)\n             for n in nodes]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n\n\ndef render_v2rayn(nodes):\n    links = render_v2rayn_uris(nodes)\n    return b64std(links) + '\\n' if links else ''\n\n\ndef render_shadowrocket_uris(nodes):\n    # Temporary VLESS-only policy for both subscriptions and local exports.\n    lines = [vless_uri(node) for node in nodes if node['protocol'] == 'vless']\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n\n"
    ],
    [
        "    lines = [\n        vless_uri(node) if node['protocol'] == 'vless' else nekobox_hy2_uri(node)\n        for node in nodes\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n",
        "    lines = [\n        vless_uri(node) if node['protocol'] == 'vless' else nekobox_hy2_uri(node)\n        for node in nekobox_nodes(nodes)\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n"
    ],
    [
        "def render_nekobox_import(nodes):\n    lines = []\n    for node in nodes:\n        url = single_node_subscription_url(node, 'nekobox')\n        if url:\n",
        "def render_nekobox_import(nodes):\n    lines = []\n    for node in nekobox_nodes(nodes):\n        url = single_node_subscription_url(node, 'nekobox')\n        if url:\n"
    ],
    [
        "    lines = []\n    for node in nodes:\n        if node['protocol'] != 'vless':\n            continue\n",
        "    lines = []\n    for node in nodes:\n        if node['protocol'] == 'hysteria2':\n            pin = certificate_pin(node)\n            verification = f'tls-verification=true, tls-cert-sha256={pin}' if pin else 'tls-verification=true'\n            ports = hy2_ports(node)\n            hop = ''\n            if ports != str(node['port']):\n                interval = min(3600, fixed_hop_interval(node))\n                hop = f'port-hopping={ports}, port-hopping-interval={interval}, '\n            lines.append(\n                f\"hysteria2={node['server']}:{node['port']}, password={node['password']}, \"\n                f\"{hy2_obfs(node)}-password={node['obfs_password']}, {hop}\"\n                f\"tls-host={node['sni']}, {verification}, udp-relay=true, \"\n                f\"download-bandwidth={client_down_mbps(node)}, tag={node['name']}\"\n            )\n            continue\n        if node['protocol'] != 'vless':\n            continue\n"
    ],
    [
        "            )\n        else:\n            lines.append(\n                f\"{loon_name(node['name'])} = Hysteria2,{node['server']},{node['port']},\"\n                f\"{node['password']},sni={node['sni']},skip-cert-verify=true,fast-open=true,\"\n                f\"{hy2_obfs(node)}-password={node['obfs_password']},server-ports={loon_q(hy2_ports(node))},\"\n                f\"hop-interval={fixed_hop_interval(node)},udp=true,block-quic=true,\"\n",
        "            )\n        else:\n            pin = certificate_pin(node)\n            verification = f'skip-cert-verify=false,tls-cert-sha256={pin}' if pin else 'skip-cert-verify=true'\n            lines.append(\n                f\"{loon_name(node['name'])} = Hysteria2,{node['server']},{node['port']},\"\n                f\"{node['password']},sni={node['sni']},{verification},fast-open=true,\"\n                f\"{hy2_obfs(node)}-password={node['obfs_password']},server-ports={loon_q(hy2_ports(node))},\"\n                f\"hop-interval={fixed_hop_interval(node)},udp=true,block-quic=true,\"\n"
    ],
    [
        "\ndef render_shadowrocket(nodes):\n    return b64std(render_shadowrocket_uris(nodes)) + '\\n'\n\n\ndef render_mihomo_proxies(nodes, hop_interval, include_fast_open=False):\n    lines = ['proxies:']\n    for node in nodes:\n",
        "\ndef render_shadowrocket(nodes):\n    links = render_shadowrocket_uris(nodes)\n    return b64std(links) + '\\n' if links else ''\n\n\ndef render_mihomo_proxies(nodes, hop_interval, include_fast_open=False, pin_supported=False):\n    lines = ['proxies:']\n    for node in nodes:\n"
    ],
    [
        "                f'    obfs-password: {json.dumps(node[\"obfs_password\"])}',\n                f'    sni: {node[\"sni\"]}',\n                '    skip-cert-verify: true',\n                '    alpn: [h3]',\n                '    udp: true',\n",
        "                f'    obfs-password: {json.dumps(node[\"obfs_password\"])}',\n                f'    sni: {node[\"sni\"]}',\n            ]\n            pin = certificate_pin(node) if pin_supported else ''\n            if pin:\n                lines.extend(['    skip-cert-verify: false', f'    fingerprint: \"{pin}\"'])\n            else:\n                lines.append('    skip-cert-verify: true')\n            lines += [\n                '    alpn: [h3]',\n                '    udp: true',\n"
    ],
    [
        "\ndef render_clash(nodes):\n    return render_mihomo_proxies(nodes, MIHOMO_HOP_INTERVAL)\n\n\ndef render_nekobox(nodes):\n    return render_mihomo_proxies(nodes, FIXED_HOP_INTERVAL_SECONDS)\n\n\nRENDERERS = {\n    'clash': {'render': render_clash, 'content_type': 'text/yaml; charset=utf-8'},\n    'nekobox': {'render': render_nekobox, 'content_type': 'text/yaml; charset=utf-8'},\n",
        "\ndef render_clash(nodes):\n    return render_mihomo_proxies(nodes, MIHOMO_HOP_INTERVAL, pin_supported=True)\n\n\ndef render_nekobox(nodes):\n    selected = nekobox_nodes(nodes)\n    return render_mihomo_proxies(selected, FIXED_HOP_INTERVAL_SECONDS) if selected else 'proxies: []\\n'\n\n\nRENDERERS = {\n    'v2rayn': {'render': render_v2rayn, 'content_type': 'text/plain; charset=utf-8'},\n    'v2rayn-uri': {'render': render_v2rayn_uris, 'content_type': 'text/plain; charset=utf-8'},\n    'clash': {'render': render_clash, 'content_type': 'text/yaml; charset=utf-8'},\n    'nekobox': {'render': render_nekobox, 'content_type': 'text/yaml; charset=utf-8'},\n"
    ],
    [
        "    {'filename': 'NekoBoxForAndroid-SN.txt', 'format': 'nekobox-sn', 'display_name': 'NekoBox For Android'},\n    {'filename': 'Clash-Verge-Rev.yaml', 'format': 'clash', 'display_name': 'Clash Verge Rev / Mihomo'},\n    {'filename': 'NekoBoxForAndroid.yaml', 'format': 'nekobox',\n     'display_name': 'NekoBoxForAndroid YAML', 'display': False},\n",
        "    {'filename': 'NekoBoxForAndroid-SN.txt', 'format': 'nekobox-sn', 'display_name': 'NekoBox For Android'},\n    {'filename': 'Clash-Verge-Rev.yaml', 'format': 'clash', 'display_name': 'Clash Verge Rev / Mihomo'},\n    {'filename': 'v2rayN.txt', 'format': 'v2rayn-uri', 'display_name': 'v2rayN'},\n    {'filename': 'NekoBoxForAndroid.yaml', 'format': 'nekobox',\n     'display_name': 'NekoBoxForAndroid YAML', 'display': False},\n"
    ],
    [
        "\nCLIENT_RULES = [\n    {'name': 'NekoBoxForAndroid', 'format': 'nekobox', 'user_agent': [r'nekobox/android(?:/[0-9.]+)?']},\n    {'name': 'Clash Verge Rev', 'format': 'clash', 'user_agent': [r'clash[- ]?verge', r'clash-verge-rev']},\n",
        "\nCLIENT_RULES = [\n    {'name': 'v2rayN', 'format': 'v2rayn', 'user_agent': [r'\\bv2rayng?\\b']},\n    {'name': 'NekoBoxForAndroid', 'format': 'nekobox', 'user_agent': [r'nekobox/android(?:/[0-9.]+)?']},\n    {'name': 'Clash Verge Rev', 'format': 'clash', 'user_agent': [r'clash[- ]?verge', r'clash-verge-rev']},\n"
    ],
    [
        "def detect_client(headers):\n    values = normalize_headers(headers)\n    combined = values.get('user-agent', '') + '\\n' + values.get('accept', '')\n    for rule in CLIENT_RULES:\n        if any(re.search(pattern, combined, re.IGNORECASE) for pattern in rule.get('user_agent', [])):\n            return {\n                'name': rule['name'],\n                'format': rule['format'],\n                'content_type': RENDERERS[rule['format']]['content_type'],\n            }\n    return None\n\n",
        "def detect_client(headers):\n    values = normalize_headers(headers)\n    # A specific User-Agent takes precedence over a generic Accept hint.\n    for header in ('user-agent', 'accept'):\n        for rule in CLIENT_RULES:\n            if any(re.search(pattern, values.get(header, ''), re.IGNORECASE) for pattern in rule['user_agent']):\n                return {\n                    'name': rule['name'],\n                    'format': rule['format'],\n                    'content_type': RENDERERS[rule['format']]['content_type'],\n                }\n    return None\n\n"
    ],
    [
        "    if not detected or detected.get('name') != 'NekoBoxForAndroid' or detected.get('format') != 'nekobox':\n        raise RuntimeError('NekoBoxForAndroid 1.4.2 user agent was not recognized')\n    expected_loon = (\n        'JP-HY2-127.0.0.1:443 = Hysteria2,127.0.0.1,443,password,'\n        'sni=jp-hy2.jp-relay.local,skip-cert-verify=true,fast-open=true,'\n        'salamander-password=salamander,server-ports=\"443,20000-50000\",'\n        'hop-interval=30,udp=true,block-quic=true,download-bandwidth=50'\n",
        "    if not detected or detected.get('name') != 'NekoBoxForAndroid' or detected.get('format') != 'nekobox':\n        raise RuntimeError('NekoBoxForAndroid 1.4.2 user agent was not recognized')\n    gecko = [sample[0], dict(sample[1], obfs_type='gecko')]\n    for agent in ('v2rayN/8.0.6', 'v2rayNG/2.4.9'):\n        detected = detect_client({'User-Agent': agent})\n        if not detected or detected['format'] != 'v2rayn':\n            raise RuntimeError('v2rayN subscription not recognized')\n        raw = base64.b64decode(render(detected['format'], gecko)).decode()\n        if raw != render('v2rayn-uri', gecko) or 'obfs=gecko' not in raw or 'pinSHA256=' not in raw:\n            raise RuntimeError('v2rayN links incomplete')\n    if 'fingerprint: \"' + 'aa' * 32 + '\"' not in render('clash', gecko):\n        raise RuntimeError('Mihomo certificate pin missing')\n    if 'gecko-password=' not in render('quantumultx', gecko):\n        raise RuntimeError('Quantumult X Gecko support missing')\n    if 'type: hysteria2' in render('nekobox', gecko):\n        raise RuntimeError('NekoBox 1.4.2 cannot import Gecko')\n    expected_loon = (\n        'JP-HY2-127.0.0.1:443 = Hysteria2,127.0.0.1,443,password,'\n        'sni=jp-hy2.jp-relay.local,skip-cert-verify=false,tls-cert-sha256=' + 'aa' * 32 + ',fast-open=true,'\n        'salamander-password=salamander,server-ports=\"443,20000-50000\",'\n        'hop-interval=30,udp=true,block-quic=true,download-bandwidth=50'\n"
    ],
    [
        "    if len(neko_sn) != 2 or not neko_sn[0].startswith('sn://vmess?') or not neko_sn[1].startswith('sn://hysteria?'):\n        raise RuntimeError('NekoBox local SN links are missing')\n    shadow = render('shadowrocket-uri', sample)\n    for value in ('peer=', 'fastopen=1', 'upmbps=30', 'downmbps=50', 'hpkp=', 'mport='):\n        if value not in shadow:\n            raise RuntimeError(f'Shadowrocket parameter missing: {value}')\n    basic_neko = render('nekobox-uri', sample)\n    if ':443,20000-50000/' in basic_neko or 'mport=443,20000-50000' not in basic_neko:\n",
        "    if len(neko_sn) != 2 or not neko_sn[0].startswith('sn://vmess?') or not neko_sn[1].startswith('sn://hysteria?'):\n        raise RuntimeError('NekoBox local SN links are missing')\n    for group in (sample, gecko):\n        expected = vless_uri(group[0]) + '\\n'\n        if (render('shadowrocket-uri', group) != expected or\n                base64.b64decode(render('shadowrocket', group)).decode() != expected or\n                render('shadowrocket-uri', group[1:]) or render('shadowrocket', group[1:])):\n            raise RuntimeError('Shadowrocket must only receive VLESS')\n    basic_neko = render('nekobox-uri', sample)\n    if ':443,20000-50000/' in basic_neko or 'mport=443,20000-50000' not in basic_neko:\n"
    ],
    [
        "    display_order = [item['display_name'] for item in local_outputs() if item.get('display', True)]\n    if display_order != ['Quantumult X', 'Loon', 'Shadowrocket 分享链接',\n                         'NekoBox For Android', 'Clash Verge Rev / Mihomo']:\n        raise RuntimeError('local client display order changed')\n    return True\n",
        "    display_order = [item['display_name'] for item in local_outputs() if item.get('display', True)]\n    if display_order != ['Quantumult X', 'Loon', 'Shadowrocket 分享链接',\n                         'NekoBox For Android', 'Clash Verge Rev / Mihomo', 'v2rayN']:\n        raise RuntimeError('local client display order changed')\n    return True\n"
    ]
]
ADAPTER_V11_PATCHES = [
    [
        "\nimport base64\nimport json\nimport re\nimport zlib\nfrom urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit\n\nVERSION = 11\nDEFAULT_UPGRADE_URL = (\n    \"https://raw.githubusercontent.com/weizhiok/vvv/client-support/client_upgrade.py\"\n)\n\nCLIENT_UP_MBPS = 30\nCLIENT_DOWN_MBPS = 50\nFIXED_HOP_INTERVAL_SECONDS = 30\n",
        "\nimport base64\nimport json\nimport re\nimport zlib\nfrom urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit\n\nVERSION = 12\nDEFAULT_UPGRADE_URL = (\n    \"https://raw.githubusercontent.com/weizhiok/vvv/client-support/client_upgrade.py\"\n)\n\nCLIENT_UP_MBPS = 30\nCLIENT_DOWN_MBPS = 50\nFIXED_HOP_INTERVAL_SECONDS = 30\n"
    ],
    [
        "    return (\n        f\"{scheme}://{quote(node['password'], safe='')}@\"\n        f\"{endpoint_authority(node['server'], node['port'])}/?\"\n        f\"{urlencode(params, safe=',-')}#{quote(node['name'], safe='')}\"\n    )\n\n\ndef shadowrocket_hy2_uri(node):\n    params = [\n        ('peer', node['sni']),\n        ('insecure', '1'),\n        ('obfs', hy2_obfs(node)),\n        ('obfs-password', node['obfs_password']),\n        ('fastopen', '1'),\n        ('upmbps', str(client_up_mbps(node))),\n        ('downmbps', str(client_down_mbps(node))),\n    ]\n    if certificate_pin(node):\n        params.append(('hpkp', certificate_pin(node)))\n    params.append(('mport', hy2_ports(node)))\n    return (\n        f\"hysteria2://{quote(node['password'], safe='')}@\"\n        f\"{endpoint_authority(node['server'], node['port'])}?\"\n        f\"{urlencode(params, safe=',-')}#{quote(node['name'], safe='')}\"\n    )\n\n\ndef nekobox_hy2_uri(node):\n    params = [\n        ('sni', node['sni']),\n        ('insecure', '1'),\n        ('obfs', hy2_obfs(node)),\n        ('obfs-password', node['obfs_password']),\n        ('mport', hy2_ports(node)),\n",
        "    return (\n        f\"{scheme}://{quote(node['password'], safe='')}@\"\n        f\"{endpoint_authority(node['server'], node['port'])}/?\"\n        f\"{urlencode(params, safe=',-')}#{quote(node['name'], safe='')}\"\n    )\n\n\ndef nekobox_hy2_uri(node):\n    params = [\n        ('sni', node['sni']),\n        ('insecure', '1'),\n        ('obfs', hy2_obfs(node)),\n        ('obfs-password', node['obfs_password']),\n        ('mport', hy2_ports(node)),\n"
    ],
    [
        "\ndef render_v2rayn(nodes):\n    links = render_v2rayn_uris(nodes)\n    return b64std(links) + '\\n' if links else ''\n\n\ndef render_shadowrocket_uris(nodes):\n    lines = [\n        vless_uri(node) if node['protocol'] == 'vless' else shadowrocket_hy2_uri(node)\n        for node in nodes\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n\n\ndef render_nekobox_uris(nodes):\n    lines = [\n        vless_uri(node) if node['protocol'] == 'vless' else nekobox_hy2_uri(node)\n        for node in nekobox_nodes(nodes)\n",
        "\ndef render_v2rayn(nodes):\n    links = render_v2rayn_uris(nodes)\n    return b64std(links) + '\\n' if links else ''\n\n\ndef render_shadowrocket_uris(nodes):\n    # Temporary VLESS-only policy for both subscriptions and local exports.\n    lines = [vless_uri(node) for node in nodes if node['protocol'] == 'vless']\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n\n\ndef render_nekobox_uris(nodes):\n    lines = [\n        vless_uri(node) if node['protocol'] == 'vless' else nekobox_hy2_uri(node)\n        for node in nekobox_nodes(nodes)\n"
    ],
    [
        "                f\"hop-interval={fixed_hop_interval(node)},udp=true,block-quic=true,\"\n                f\"download-bandwidth={client_down_mbps(node)}\"\n            )\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n\n\ndef render_shadowrocket(nodes):\n    return b64std(render_shadowrocket_uris(nodes)) + '\\n'\n\n\ndef render_mihomo_proxies(nodes, hop_interval, include_fast_open=False, pin_supported=False):\n    lines = ['proxies:']\n    for node in nodes:\n        if node['protocol'] == 'vless':\n            lines += [\n",
        "                f\"hop-interval={fixed_hop_interval(node)},udp=true,block-quic=true,\"\n                f\"download-bandwidth={client_down_mbps(node)}\"\n            )\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n\n\ndef render_shadowrocket(nodes):\n    links = render_shadowrocket_uris(nodes)\n    return b64std(links) + '\\n' if links else ''\n\n\ndef render_mihomo_proxies(nodes, hop_interval, include_fast_open=False, pin_supported=False):\n    lines = ['proxies:']\n    for node in nodes:\n        if node['protocol'] == 'vless':\n            lines += [\n"
    ],
    [
        "    if 'up: \"30 Mbps\"' not in neko or 'down: \"50 Mbps\"' not in neko:\n        raise RuntimeError('NekoBox ClashMeta subscription lost client bandwidth')\n    if 'flow: xtls-rprx-vision' not in neko or 'reality-opts:' not in neko:\n        raise RuntimeError('NekoBox ClashMeta subscription lost VLESS Reality')\n    neko_sn = render('nekobox-sn', sample).splitlines()\n    if len(neko_sn) != 2 or not neko_sn[0].startswith('sn://vmess?') or not neko_sn[1].startswith('sn://hysteria?'):\n        raise RuntimeError('NekoBox local SN links are missing')\n    shadow = render('shadowrocket-uri', sample)\n    for value in ('peer=', 'fastopen=1', 'upmbps=30', 'downmbps=50', 'hpkp=', 'mport='):\n        if value not in shadow:\n            raise RuntimeError(f'Shadowrocket parameter missing: {value}')\n    basic_neko = render('nekobox-uri', sample)\n    if ':443,20000-50000/' in basic_neko or 'mport=443,20000-50000' not in basic_neko:\n        raise RuntimeError('NekoBox URI must keep one authority port and use mport')\n    if not render('loon-import', sample).startswith('loon://import?nodelist='):\n        raise RuntimeError('Loon import scheme is missing')\n    if 'format=nekobox' not in render('nekobox-import', sample):\n        raise RuntimeError('NekoBox single-node subscription link is missing')\n",
        "    if 'up: \"30 Mbps\"' not in neko or 'down: \"50 Mbps\"' not in neko:\n        raise RuntimeError('NekoBox ClashMeta subscription lost client bandwidth')\n    if 'flow: xtls-rprx-vision' not in neko or 'reality-opts:' not in neko:\n        raise RuntimeError('NekoBox ClashMeta subscription lost VLESS Reality')\n    neko_sn = render('nekobox-sn', sample).splitlines()\n    if len(neko_sn) != 2 or not neko_sn[0].startswith('sn://vmess?') or not neko_sn[1].startswith('sn://hysteria?'):\n        raise RuntimeError('NekoBox local SN links are missing')\n    for group in (sample, gecko):\n        expected = vless_uri(group[0]) + '\\n'\n        if (render('shadowrocket-uri', group) != expected or\n                base64.b64decode(render('shadowrocket', group)).decode() != expected or\n                render('shadowrocket-uri', group[1:]) or render('shadowrocket', group[1:])):\n            raise RuntimeError('Shadowrocket must only receive VLESS')\n    basic_neko = render('nekobox-uri', sample)\n    if ':443,20000-50000/' in basic_neko or 'mport=443,20000-50000' not in basic_neko:\n        raise RuntimeError('NekoBox URI must keep one authority port and use mport')\n    if not render('loon-import', sample).startswith('loon://import?nodelist='):\n        raise RuntimeError('Loon import scheme is missing')\n    if 'format=nekobox' not in render('nekobox-import', sample):\n        raise RuntimeError('NekoBox single-node subscription link is missing')\n"
    ]
]
SYNC_TLS_SOURCE = "\"\"\"Authenticated VVV sync over a pinned, self-signed per-center TLS identity.\"\"\"\nimport hashlib\nimport http.client\nimport ipaddress\nimport json\nimport os\nimport re\nimport secrets\nimport socket\nimport ssl\nimport subprocess\nimport tempfile\nfrom pathlib import Path\nfrom urllib.parse import urlsplit\n\nCERT_NAME = 'sync-api.pem'\nPIN_PATTERN = r'[0-9a-f]{64}'\n\n\ndef fingerprint(pem):\n    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()\n\n\ndef identity(directory, expected=''):\n    path = directory / CERT_NAME\n    if not path.exists():\n        if expected:\n            raise RuntimeError('缺少原同步证书，请从可信备份恢复。')\n        with tempfile.TemporaryDirectory(dir=directory) as tmp:\n            cert, key = Path(tmp)/'cert', Path(tmp)/'key'\n            subprocess.run(['openssl', 'req', '-new', '-x509', '-nodes', '-newkey', 'ec',\n                            '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-sha256', '-days', '3650',\n                            '-subj', '/CN=vvv-sync.invalid', '-addext', 'subjectAltName=DNS:vvv-sync.invalid',\n                            '-addext', 'basicConstraints=critical,CA:FALSE',\n                            '-keyout', key, '-out', cert], check=True, timeout=30)\n            combined = Path(tmp)/'combined'\n            combined.write_bytes(cert.read_bytes() + key.read_bytes())\n            combined.chmod(0o600)\n            os.link(combined, path)\n    if path.is_symlink() or path.stat().st_mode & 0o077:\n        raise RuntimeError('同步证书权限异常')\n    pem = path.read_text().split('-----END CERTIFICATE-----')[0] + '-----END CERTIFICATE-----'\n    pin = fingerprint(pem)\n    if expected and not secrets.compare_digest(expected, pin):\n        raise RuntimeError('同步证书与原指纹不一致')\n    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)\n    ctx.minimum_version = ssl.TLSVersion.TLSv1_2\n    ctx.load_cert_chain(path)\n    return pin, ctx\n\n\ndef connect(base, pin, timeout=15):\n    \"\"\"Only fetch a public certificate before authenticating the peer. No redirects or proxies.\"\"\"\n    u = urlsplit(base)\n    host = str(ipaddress.IPv4Address(u.hostname))\n    if u.username is not None or u.password is not None or u.query or u.fragment or u.path not in ('', '/'):\n        raise ValueError('非法同步地址')\n    if base.rstrip('/') == 'http://127.0.0.1:18081':\n        return http.client.HTTPConnection(host, 18081, timeout=timeout)\n    if u.scheme != 'https' or not re.fullmatch(PIN_PATTERN, pin or ''):\n        raise ValueError('禁止公网明文上报或缺少可信指纹，请获取新的对接码。')\n    port = u.port or 443\n    pem = ssl.get_server_certificate((host, port), timeout=timeout)\n    if not secrets.compare_digest(fingerprint(pem), pin):\n        raise ssl.SSLError('订阅中心指纹不匹配，未发送任何凭据')\n    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)\n    ctx.minimum_version = ssl.TLSVersion.TLSv1_2\n    # Identity is the exact pinned leaf, independent of address and subscription DNS.\n    ctx.check_hostname = False\n    ctx.verify_mode = ssl.CERT_REQUIRED\n    ctx.load_verify_locations(cadata=pem)\n    conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)\n    conn.connect()\n    if not secrets.compare_digest(hashlib.sha256(conn.sock.getpeercert(True)).hexdigest(), pin):\n        conn.close()\n        raise ssl.SSLError('同步证书发生变更')\n    conn.auto_open = False\n    return conn\n\n\ndef request(base, pin, path, token='', payload=None):\n    conn = connect(base, pin)\n    try:\n        headers = {'Content-Type':'application/json', 'User-Agent':'VVV-Sync/6.0'}\n        if token:\n            headers['Authorization'] = 'Bearer ' + token\n        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()\n        conn.request('GET' if data is None else 'POST', path, data, headers)\n        response = conn.getresponse()\n        if response.status != 200:\n            raise RuntimeError(f'订阅中心返回 HTTP {response.status}，未跟随重定向')\n        body = response.read()\n        return body.strip() if data is None else json.loads(body)\n    finally:\n        conn.close()\n\n\nclass TLSDispatch:\n    \"\"\"Negotiate in a worker so one slow handshake cannot block the accept loop.\"\"\"\n    def handle(self):\n        self.request.settimeout(30)\n        try:\n            if self.request.recv(1, socket.MSG_PEEK) == bytes([22]):  # TLS handshake record\n                with self.tls_context.wrap_socket(self.request, server_side=True) as wrapped:\n                    self.RequestHandlerClass(wrapped, self.client_address, self.server)\n            else:\n                self.RequestHandlerClass(self.request, self.client_address, self.server)\n        except (ssl.SSLError, ConnectionError, TimeoutError):\n            return\n\n\ndef handler_for(handler, context):\n    import socketserver\n    class Connection(TLSDispatch, socketserver.BaseRequestHandler):\n        tls_context = context\n        RequestHandlerClass = handler\n    return Connection\n"
# END GENERATED PATCHES

if __name__ == '__main__':
    main()
