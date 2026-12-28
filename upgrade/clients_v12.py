#!/usr/bin/env python3
"""Install the pinned adapter using VVV's local upgrade engine. Never print node details."""
import base64
import fcntl
import hashlib
import http.client
import io
import json
import os
import sys
import tempfile
import time
from contextlib import redirect_stdout
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SOURCE = 'https://raw.githubusercontent.com/weizhiok/vvv/8de5d091cc0ac37630c49d8601aa8a5a5313183c/client_upgrade.py'
DIGEST = 'dabac470124f3491bb59bd3193ebc2caf11e29d588271e473a66c37614118516'
LIB = Path('/usr/local/lib/vvv')
CENTER = Path('/etc/vvv-sub/config.json')


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def fetch(port, path, agent, expected='v2rayn'):
    # The front end routes this same path to the local HTTP listener.
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        conn.request('GET', path, headers={'User-Agent':agent, 'Accept':'*/*'})
        reply = conn.getresponse()
        require(reply.status == 200 and reply.getheader('X-VVV-Format') == expected,
                f'本机订阅接口未识别 {agent}（HTTP {reply.status}）')
        return base64.b64decode(reply.read().strip(), validate=True).decode().splitlines()
    finally:
        conn.close()


def check_center(cfg):
    path = '/' + cfg['subscription_suffix']
    port = int(cfg.get('listen_port') or 18081)
    for attempt in range(15):
        try:
            links = fetch(port, path, 'v2rayN/8.0.6')
            android = fetch(port, path, 'v2rayNG/2.4.9')
            shadow = fetch(port, path, 'Shadowrocket/2.2.94', 'shadowrocket')
            break
        except (OSError, http.client.HTTPException):
            if attempt == 14:
                raise
            time.sleep(1)
    require(links == android, '两个客户端的订阅不一致')
    require(shadow == [x for x in links if x.startswith('vless://')],
            'Shadowrocket 订阅与预期 VLESS 列表不一致')
    vless = hy2 = gecko = 0
    for line in links:
        u = urlsplit(line)
        params = parse_qs(u.query)
        require(u.hostname and u.port and u.username, '节点缺少必要字段')
        if u.scheme == 'vless':
            require(params.get('security') == ['reality'] and params.get('flow') == ['xtls-rprx-vision'],
                    'VLESS 参数异常')
            vless += 1
        elif u.scheme == 'hysteria2':
            require(params.get('obfs-password') and params.get('obfs') in (['gecko'], ['salamander']),
                    'HY2 参数异常')
            gecko += int(params['obfs'] == ['gecko'])
            hy2 += 1
        else:
            raise RuntimeError('出现未知链接格式')
    print(f'Shadowrocket 订阅验证通过，VLESS {len(shadow)}，HY2 0')
    print(f'v2rayN 与 v2rayNG 订阅一致，VLESS {vless}，HY2 {hy2}，其中 Gecko {gecko}')
    if not links:
        print('当前订阅为空，请检查节点上报。')


def install(engine, candidate, root='/'):
    require(hashlib.sha256(candidate.read_bytes()).hexdigest() == DIGEST, '适配器校验失败，停止安装')
    with redirect_stdout(io.StringIO()):
        result = engine.apply_candidate(candidate, SOURCE, root)
    require(result['version'] == 12 and result['adapter_sha256'] == DIGEST, '安装结果校验失败')
    renderer = engine.load_renderer(root)
    _, contexts = renderer.detect_contexts(root)
    for context in contexts:
        directory = context['directory']
        file = directory / 'v2rayN.txt'
        links = file.read_text(encoding='utf-8').strip()
        require(not (file.stat().st_mode & 0o077), '节点文件权限异常')
        shadow_file = directory / 'Shadowrocket.txt'
        shadow = shadow_file.read_text(encoding='utf-8').splitlines()
        require(not (shadow_file.stat().st_mode & 0o077), 'Shadowrocket 文件权限异常')
        require(shadow == [x for x in links.splitlines() if x.startswith('vless://')] and
                len(shadow) == sum(n['protocol'] == 'vless' for n in context['nodes']),
                '本机 Shadowrocket 链接校验失败')
        if context['nodes']:
            summary = (directory/'客户端节点.txt').read_text(encoding='utf-8')
            heading = '【Shadowrocket 分享链接】'
            block = summary.partition(heading)[2].split('\n【', 1)[0].strip()
            require((heading in summary) == bool(shadow) and block.splitlines() == shadow,
                    'Shadowrocket 屏幕清单校验失败')
            require(len(links.splitlines()) == len(context['nodes']) and
                    '【v2rayN】\n' + links in summary, '本机节点清单校验失败')
    print(f"客户端支持 v{result['previous_version']} → v12，已核对 {len(contexts)} 组本机配置")
    print('本机 Shadowrocket 清单、代理配置和进程检查通过。')


def main():
    require(os.geteuid() == 0, '请用 root 执行')
    os.umask(0o077)
    require((LIB/'client_upgrade_engine.py').is_file(), '未找到 VVV 客户端升级引擎')
    sys.path.insert(0, str(LIB))
    import client_upgrade_engine as engine
    with open('/run/lock/vvv-client-v12.lock', 'a') as lock, tempfile.TemporaryDirectory() as work:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        candidate = Path(work)/'client_upgrade.py'
        print('正在下载并校验 v12 客户端支持模块…', flush=True)
        engine.download(SOURCE, candidate)
        install(engine, candidate)
        if CENTER.is_file():
            check_center(json.loads(CENTER.read_bytes()))
        print('本机升级与验证完成。')


if __name__ == '__main__':
    main()
