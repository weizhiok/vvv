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


def transform(name, data):
    text = data.decode()
    for before, after in PATCHES[name]:
        if text.count(after) == 1:
            continue
        require(text.count(before) == 1, f'{name} 与基线不符，停止以保留本地定制')
        text = text.replace(before, after, 1)
    if name.endswith('.py'):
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


def update_key(pair, state, field, mode):
    prefix, enc, check = pair.strip().split('.')
    raw = base64.urlsafe_b64decode(enc + '=' * (-len(enc) % 4))
    require(prefix == 'JPR3' and sha(raw)[:20] == check, '对接码校验失败')
    doc = json.loads(raw if raw.startswith(b'{') else zlib.decompress(raw))
    require(doc['relay_id'] == state['relay_id'], '对接码与当前中转线路不一致')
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


def prepare(work):
    require(PATCHES, '请使用构建后的独立升级文件')
    changes = {}
    for name in PATCHES:
        paths = [SRC / name]
        if name.endswith('.py'):
            paths.append(LIB / name)
        if name == 'host.sh':
            paths.append(MANAGER)
        for path in paths:
            if path.exists():
                changes[path] = transform(name, path.read_bytes())
    for name in ['client_adapters.py', 'client_package_renderer.py', 'client_local_renderer.py']:
        require(LIB / name in changes, f'缺少 {name}')
    if CENTER.exists():
        require(LIB / 'sub_center.py' in changes, '缺少订阅中心模块')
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
        require(path.is_file() and not path.is_symlink(), f'拒绝替换 {path}')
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
    st = path.stat()
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            os.fchown(fd, st.st_uid, st.st_gid)
            os.fchmod(fd, st.st_mode & 0o777)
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
    changes = {p: v for p, v in changes.items() if p.read_bytes() != v}
    if not changes:
        print('当前已是目标状态')
        return
    units = [unit for p, unit in cfgs.items() if p in changes or BIN in changes]
    if CENTER.exists() and any(p in changes for p in (LIB/'sub_center.py', LIB/'client_adapters.py')):
        units.insert(0, 'vvv-sub.service')
    for unit in units:
        run('systemctl', 'is-active', '--quiet', unit)
    BACKUPS.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup = Path(tempfile.mkdtemp(prefix=time.strftime('%Y%m%d-%H%M%S-'), dir=BACKUPS))
    print('本机备份目录', backup, flush=True)
    saved = {}
    for p in changes:
        dest = backup / p.relative_to('/')
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dest)
        saved[p] = dest
    state_files = [p for p in changes if p in (STATE, LAND)]
    sync = CLIENT.exists() and bool(state_files)
    written = []
    try:
        for p, data in changes.items():
            if p not in state_files:
                atomic(p, data)
                written.append(p)
        activate(units)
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
            atomic(p, saved[p].read_bytes())
        activate(units)
        if sync:
            run('systemctl', 'restart', 'vvv-sync.service')
        raise


def inventory():
    # Print only whitelisted metadata. Never dump snapshots, credentials or URLs.
    hosts = HOSTS
    require(CENTER.is_file() and hosts.is_dir(), '请在订阅中心运行 inventory')
    records = sorted(hosts.glob('*.json'))
    require(records, '没有已上报的节点快照')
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
              '内核记录', ver, '中转线路数', len(state.get('relays') or []), '距上报分钟', age)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['inventory', 'prepare', 'edge', 'slot', 'landing', 'return'])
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
            changes = prepare(work)
        else:
            require(CLIENT.exists(), '未注册订阅中心')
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
            "from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit\n\nVERSION = 10\nDEFAULT_UPGRADE_URL = (\n    \"https://raw.githubusercontent.com/weizhiok/vvv/client-support/client_upgrade.py\"\n"
        ],
        [
            "        f\"{urlencode(params)}#{quote(node['name'], safe='')}\"\n    )\n\n\n",
            "        f\"{urlencode(params)}#{quote(node['name'], safe='')}\"\n    )\n\n\ndef hy2_obfs(node):\n    # Legacy snapshots predate the mode field. Keep remote values out of option names.\n    return 'gecko' if node.get('obfs_type') == 'gecko' else 'salamander'\n\n\n"
        ],
        [
            "        _nekobox_vless_sn(node) if node['protocol'] == 'vless' else _nekobox_hy2_sn(node)\n        for node in nodes\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n",
            "        _nekobox_vless_sn(node) if node['protocol'] == 'vless' else _nekobox_hy2_sn(node)\n        for node in nodes\n        if node['protocol'] == 'vless' or hy2_obfs(node) == 'salamander'\n    ]\n    return '\\n'.join(lines) + ('\\n' if lines else '')\n"
        ],
        [
            "def generic_hy2_uri(node, scheme='hysteria2'):\n    params = [\n        ('obfs', 'salamander'),\n        ('obfs-password', node['obfs_password']),\n        ('sni', node['sni']),\n",
            "def generic_hy2_uri(node, scheme='hysteria2'):\n    params = [\n        ('obfs', hy2_obfs(node)),\n        ('obfs-password', node['obfs_password']),\n        ('sni', node['sni']),\n"
        ],
        [
            "        ('peer', node['sni']),\n        ('insecure', '1'),\n        ('obfs', 'salamander'),\n        ('obfs-password', node['obfs_password']),\n        ('fastopen', '1'),\n",
            "        ('peer', node['sni']),\n        ('insecure', '1'),\n        ('obfs', hy2_obfs(node)),\n        ('obfs-password', node['obfs_password']),\n        ('fastopen', '1'),\n"
        ],
        [
            "        ('sni', node['sni']),\n        ('insecure', '1'),\n        ('obfs', 'salamander'),\n        ('obfs-password', node['obfs_password']),\n        ('mport', hy2_ports(node)),\n",
            "        ('sni', node['sni']),\n        ('insecure', '1'),\n        ('obfs', hy2_obfs(node)),\n        ('obfs-password', node['obfs_password']),\n        ('mport', hy2_ports(node)),\n"
        ],
        [
            "                f\"{loon_name(node['name'])} = Hysteria2,{node['server']},{node['port']},\"\n                f\"{node['password']},sni={node['sni']},skip-cert-verify=true,fast-open=true,\"\n                f\"salamander-password={node['obfs_password']},server-ports={loon_q(hy2_ports(node))},\"\n                f\"hop-interval={fixed_hop_interval(node)},udp=true,block-quic=true,\"\n                f\"download-bandwidth={client_down_mbps(node)}\"\n",
            "                f\"{loon_name(node['name'])} = Hysteria2,{node['server']},{node['port']},\"\n                f\"{node['password']},sni={node['sni']},skip-cert-verify=true,fast-open=true,\"\n                f\"{hy2_obfs(node)}-password={node['obfs_password']},server-ports={loon_q(hy2_ports(node))},\"\n                f\"hop-interval={fixed_hop_interval(node)},udp=true,block-quic=true,\"\n                f\"download-bandwidth={client_down_mbps(node)}\"\n"
        ],
        [
            "                f'    up: \"{client_up_mbps(node)} Mbps\"',\n                f'    down: \"{client_down_mbps(node)} Mbps\"',\n                '    obfs: salamander',\n                f'    obfs-password: {json.dumps(node[\"obfs_password\"])}',\n                f'    sni: {node[\"sni\"]}',\n",
            "                f'    up: \"{client_up_mbps(node)} Mbps\"',\n                f'    down: \"{client_down_mbps(node)} Mbps\"',\n                f'    obfs: {hy2_obfs(node)}',\n                f'    obfs-password: {json.dumps(node[\"obfs_password\"])}',\n                f'    sni: {node[\"sni\"]}',\n"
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
            "            'name': protocol_name(base, 'HY2'),\n            'protocol': 'hysteria2', 'server': ip, 'port': int(port), 'password': password,\n            'sni': hy2.get('server_name'), 'obfs_password': hy2.get('obfs_password'),\n            'pin': hy2.get('certificate_pin_hex'), 'udp': True, 'category': category,\n",
            "            'name': protocol_name(base, 'HY2'),\n            'protocol': 'hysteria2', 'server': ip, 'port': int(port), 'password': password,\n            'obfs_type': hy2.get('obfs_type', 'salamander'),\n            'sni': hy2.get('server_name'), 'obfs_password': hy2.get('obfs_password'),\n            'pin': hy2.get('certificate_pin_hex'), 'udp': True, 'category': category,\n"
        ]
    ],
    "node_probe.py": [
        [
            "            'type': 'hysteria2', 'tag': 'proxy', 'server': node['server'], 'server_port': int(node['port']),\n            'up_mbps': int(node.get('limit_mbps') or 50), 'down_mbps': int(node.get('limit_mbps') or 50),\n            'password': node['password'], 'obfs': {'type': 'salamander', 'password': node['obfs_password']},\n            'tls': {'enabled': True, 'server_name': node['sni'], 'insecure': True, 'alpn': ['h3'], 'min_version': '1.3'},\n        }],\n",
            "            'type': 'hysteria2', 'tag': 'proxy', 'server': node['server'], 'server_port': int(node['port']),\n            'up_mbps': int(node.get('limit_mbps') or 50), 'down_mbps': int(node.get('limit_mbps') or 50),\n            'password': node['password'], 'obfs': {'type': node.get('obfs_type', 'salamander'), 'password': node['obfs_password']},\n            'tls': {'enabled': True, 'server_name': node['sni'], 'insecure': True, 'alpn': ['h3'], 'min_version': '1.3'},\n        }],\n"
        ]
    ]
}
# END GENERATED PATCHES

if __name__ == '__main__':
    main()
