#!/usr/bin/env python3
"""Pure VVV client-recognition and rendering module."""

import base64
import json
import re
import zlib
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

VERSION = 11
DEFAULT_UPGRADE_URL = (
    "https://raw.githubusercontent.com/weizhiok/vvv/client-support/client_upgrade.py"
)

CLIENT_UP_MBPS = 30
CLIENT_DOWN_MBPS = 50
FIXED_HOP_INTERVAL_SECONDS = 30
MIHOMO_HOP_INTERVAL = "20-30"


def b64std(text):
    return base64.b64encode(text.encode()).decode()


def loon_q(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"') + '"'


def loon_name(value):
    return str(value).replace('=', '-').replace('\n', ' ').replace('\r', ' ')


def vless_uri(node):
    params = [
        ('encryption', 'none'),
        ('flow', 'xtls-rprx-vision'),
        ('security', 'reality'),
        ('sni', node['sni']),
        ('fp', 'chrome'),
        ('pbk', node['public_key']),
        ('sid', node['short_id']),
        ('type', 'tcp'),
        ('headerType', 'none'),
    ]
    return (
        f"vless://{node['uuid']}@{node['server']}:{node['port']}?"
        f"{urlencode(params)}#{quote(node['name'], safe='')}"
    )


def hy2_obfs(node):
    # Legacy snapshots predate the mode field. Keep remote values out of option names.
    return 'gecko' if node.get('obfs_type') == 'gecko' else 'salamander'


def certificate_pin(node):
    # VVV stores SHA-256 of the leaf certificate, not the public key.
    for key in ('pin', 'fingerprint'):
        value = str(node.get(key) or '').replace(':', '').strip().lower()
        if re.fullmatch(r'[0-9a-f]{64}', value):
            return value
    return ''


def hy2_ports(node):
    value = str(node.get('ports') or node.get('port_hopping_ports') or node['port']).strip()
    return value or str(node['port'])


def fixed_hop_interval(node):
    try:
        value = int(node.get('hop_interval_seconds') or FIXED_HOP_INTERVAL_SECONDS)
    except (TypeError, ValueError):
        value = FIXED_HOP_INTERVAL_SECONDS
    return max(5, value)


def client_up_mbps(node):
    try:
        return max(1, int(node.get('client_up_mbps') or CLIENT_UP_MBPS))
    except (TypeError, ValueError):
        return CLIENT_UP_MBPS


def client_down_mbps(node):
    try:
        return max(1, int(node.get('client_down_mbps') or CLIENT_DOWN_MBPS))
    except (TypeError, ValueError):
        return CLIENT_DOWN_MBPS


def _sn_write_int(buffer, value):
    buffer.extend(int(value).to_bytes(4, 'little', signed=True))


def _sn_write_bool(buffer, value):
    buffer.append(1 if value else 0)


def _sn_write_utf8_length(buffer, value):
    if value >> 6 == 0:
        buffer.append(0x80 | value)
    elif value >> 13 == 0:
        buffer.append(0xC0 | (value & 0x3F))
        buffer.append(value >> 6)
    elif value >> 20 == 0:
        buffer.append(0xC0 | (value & 0x3F))
        buffer.append(0x80 | ((value >> 6) & 0x7F))
        buffer.append(value >> 13)
    elif value >> 27 == 0:
        buffer.append(0xC0 | (value & 0x3F))
        buffer.append(0x80 | ((value >> 6) & 0x7F))
        buffer.append(0x80 | ((value >> 13) & 0x7F))
        buffer.append(value >> 20)
    else:
        buffer.append(0xC0 | (value & 0x3F))
        buffer.append(0x80 | ((value >> 6) & 0x7F))
        buffer.append(0x80 | ((value >> 13) & 0x7F))
        buffer.append(0x80 | ((value >> 20) & 0x7F))
        buffer.append(value >> 27)


def _sn_write_string(buffer, value):
    if value is None:
        buffer.append(0x80)
        return
    value = str(value)
    if not value:
        buffer.append(0x81)
        return
    if 1 < len(value) < 32 and all(ord(char) <= 0x7F for char in value):
        encoded = bytearray(value.encode('ascii'))
        encoded[-1] |= 0x80
        buffer.extend(encoded)
        return
    char_count = len(value.encode('utf-16-le')) // 2
    _sn_write_utf8_length(buffer, char_count + 1)
    buffer.extend(value.encode('utf-8'))


def _sn_link(type_name, payload):
    encoded = base64.urlsafe_b64encode(zlib.compress(payload, 9)).decode().rstrip('=')
    return f'sn://{type_name}?{encoded}'


def _nekobox_vless_sn(node):
    data = bytearray()
    _sn_write_int(data, 4)  # StandardV2RayBean serialization version.
    _sn_write_string(data, node['server'])
    _sn_write_int(data, node['port'])
    _sn_write_string(data, node['uuid'])
    _sn_write_string(data, 'xtls-rprx-vision')
    _sn_write_int(data, -1)  # VMessBean alterId=-1 means VLESS.
    _sn_write_string(data, 'tcp')
    _sn_write_string(data, 'tls')
    _sn_write_string(data, node['sni'])
    _sn_write_string(data, '')  # ALPN
    _sn_write_string(data, '')  # Certificates
    _sn_write_bool(data, True)  # allowInsecure
    _sn_write_string(data, 'chrome')
    _sn_write_string(data, node['public_key'])
    _sn_write_string(data, node['short_id'])
    _sn_write_bool(data, False)  # ECH
    _sn_write_string(data, '')
    _sn_write_int(data, 2)  # packetEncoding=xudp
    _sn_write_bool(data, False)  # mux
    _sn_write_bool(data, False)  # mux padding
    _sn_write_int(data, 0)  # mux type
    _sn_write_int(data, 1)  # mux concurrency
    _sn_write_int(data, 1)  # AbstractBean extra version
    _sn_write_string(data, node['name'])
    _sn_write_string(data, '')  # custom outbound JSON
    _sn_write_string(data, '')  # custom config JSON
    return _sn_link('vmess', bytes(data))


def _nekobox_hy2_sn(node):
    data = bytearray()
    _sn_write_int(data, 7)  # HysteriaBean serialization version.
    _sn_write_string(data, node['server'])
    _sn_write_int(data, 1080)  # HysteriaBean uses serverPorts; exported serverPort stays default.
    _sn_write_int(data, 2)  # Hysteria 2
    _sn_write_int(data, 0)  # auth payload type used by NekoBox exports
    _sn_write_string(data, node['password'])
    _sn_write_int(data, 0)  # UDP
    _sn_write_string(data, node['obfs_password'])
    _sn_write_string(data, node['sni'])
    _sn_write_string(data, '')  # ALPN
    _sn_write_int(data, client_up_mbps(node))
    _sn_write_int(data, client_down_mbps(node))
    _sn_write_bool(data, True)  # allowInsecure
    _sn_write_string(data, '')  # CA text
    _sn_write_int(data, 0)  # stream receive window
    _sn_write_int(data, 0)  # connection receive window
    _sn_write_bool(data, False)  # disable MTU discovery
    _sn_write_int(data, fixed_hop_interval(node))
    _sn_write_string(data, hy2_ports(node))
    _sn_write_int(data, 1)  # AbstractBean extra version
    _sn_write_string(data, node['name'])
    _sn_write_string(data, '')
    _sn_write_string(data, '')
    return _sn_link('hysteria', bytes(data))


def nekobox_nodes(nodes):
    # NekoBox 1.4.2 serializes an obfs password but always uses Salamander.
    return [node for node in nodes
            if node['protocol'] == 'vless' or hy2_obfs(node) == 'salamander']


def render_nekobox_sn_links(nodes):
    lines = [
        _nekobox_vless_sn(node) if node['protocol'] == 'vless' else _nekobox_hy2_sn(node)
        for node in nekobox_nodes(nodes)
    ]
    return '\n'.join(lines) + ('\n' if lines else '')


def endpoint_authority(server, port):
    host = str(server)
    if ':' in host and not host.startswith('['):
        host = f'[{host}]'
    return f'{host}:{port}'


def generic_hy2_uri(node, scheme='hysteria2', v2rayn=False):
    pin = certificate_pin(node)
    params = [
        ('obfs', hy2_obfs(node)),
        ('obfs-password', node['obfs_password']),
        ('sni', node['sni']),
        ('insecure', '0' if v2rayn and pin else '1'),
        ('mport', hy2_ports(node)),
    ]
    if pin:
        params.append(('pinSHA256', pin))
    if v2rayn:
        params.extend([('security', 'tls'), ('alpn', 'h3')])
        if hy2_obfs(node) == 'gecko':
            # Defaults in v2rayN 8.0.6 and v2rayNG 2.4.9. Windows uses these
            # fields to distinguish Gecko from Salamander after importing.
            params.extend([('minPacketSize', '512'), ('maxPacketSize', '1200')])
    return (
        f"{scheme}://{quote(node['password'], safe='')}@"
        f"{endpoint_authority(node['server'], node['port'])}/?"
        f"{urlencode(params, safe=',-')}#{quote(node['name'], safe='')}"
    )


def shadowrocket_hy2_uri(node):
    params = [
        ('peer', node['sni']),
        ('insecure', '1'),
        ('obfs', hy2_obfs(node)),
        ('obfs-password', node['obfs_password']),
        ('fastopen', '1'),
        ('upmbps', str(client_up_mbps(node))),
        ('downmbps', str(client_down_mbps(node))),
    ]
    if certificate_pin(node):
        params.append(('hpkp', certificate_pin(node)))
    params.append(('mport', hy2_ports(node)))
    return (
        f"hysteria2://{quote(node['password'], safe='')}@"
        f"{endpoint_authority(node['server'], node['port'])}?"
        f"{urlencode(params, safe=',-')}#{quote(node['name'], safe='')}"
    )


def nekobox_hy2_uri(node):
    params = [
        ('sni', node['sni']),
        ('insecure', '1'),
        ('obfs', hy2_obfs(node)),
        ('obfs-password', node['obfs_password']),
        ('mport', hy2_ports(node)),
    ]
    return (
        f"hy2://{quote(node['password'], safe='')}@"
        f"{endpoint_authority(node['server'], node['port'])}/?"
        f"{urlencode(params, safe=',-')}#{quote(node['name'], safe='')}"
    )


def single_node_subscription_url(node, format_name):
    base = str(node.get('subscription_url') or '').strip()
    node_id = str(node.get('id') or '').strip()
    if not base or not re.fullmatch(r'[0-9a-f]{24}', node_id):
        return ''
    parsed = urlsplit(base)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update({'format': format_name, 'node': node_id})
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def render_share(nodes):
    text = '\n'.join(
        vless_uri(node) if node['protocol'] == 'vless' else generic_hy2_uri(node)
        for node in nodes
    )
    return text + ('\n' if text else '')


def render_v2rayn_uris(nodes):
    # One line per node for the clipboard. Preserve the center's display order.
    lines = [vless_uri(n) if n['protocol'] == 'vless' else generic_hy2_uri(n, v2rayn=True)
             for n in nodes]
    return '\n'.join(lines) + ('\n' if lines else '')


def render_v2rayn(nodes):
    links = render_v2rayn_uris(nodes)
    return b64std(links) + '\n' if links else ''


def render_shadowrocket_uris(nodes):
    lines = [
        vless_uri(node) if node['protocol'] == 'vless' else shadowrocket_hy2_uri(node)
        for node in nodes
    ]
    return '\n'.join(lines) + ('\n' if lines else '')


def render_nekobox_uris(nodes):
    lines = [
        vless_uri(node) if node['protocol'] == 'vless' else nekobox_hy2_uri(node)
        for node in nekobox_nodes(nodes)
    ]
    return '\n'.join(lines) + ('\n' if lines else '')


def render_loon_import(nodes):
    lines = []
    for node in nodes:
        url = single_node_subscription_url(node, 'loon')
        if url:
            lines.append('loon://import?nodelist=' + quote(url, safe=''))
    return '\n'.join(lines) + ('\n' if lines else '')


def render_nekobox_import(nodes):
    lines = []
    for node in nekobox_nodes(nodes):
        url = single_node_subscription_url(node, 'nekobox')
        if url:
            lines.append(url)
    return '\n'.join(lines) + ('\n' if lines else '')


def render_quantumultx(nodes):
    lines = []
    for node in nodes:
        if node['protocol'] == 'hysteria2':
            pin = certificate_pin(node)
            verification = f'tls-verification=true, tls-cert-sha256={pin}' if pin else 'tls-verification=true'
            ports = hy2_ports(node)
            hop = ''
            if ports != str(node['port']):
                interval = min(3600, fixed_hop_interval(node))
                hop = f'port-hopping={ports}, port-hopping-interval={interval}, '
            lines.append(
                f"hysteria2={node['server']}:{node['port']}, password={node['password']}, "
                f"{hy2_obfs(node)}-password={node['obfs_password']}, {hop}"
                f"tls-host={node['sni']}, {verification}, udp-relay=true, "
                f"download-bandwidth={client_down_mbps(node)}, tag={node['name']}"
            )
            continue
        if node['protocol'] != 'vless':
            continue
        lines.append(
            f"vless={node['server']}:{node['port']}, method=none, password={node['uuid']}, "
            f"obfs=over-tls, obfs-host={node['sni']}, reality-base64-pubkey={node['public_key']}, "
            f"reality-hex-shortid={node['short_id']}, vless-flow=xtls-rprx-vision, fast-open=false, "
            f"udp-relay={'true' if node.get('udp', True) else 'false'}, tag={node['name']}"
        )
    return '\n'.join(lines) + ('\n' if lines else '')


def render_loon(nodes):
    lines = []
    for node in nodes:
        if node['protocol'] == 'vless':
            lines.append(
                f"{loon_name(node['name'])} = VLESS,{node['server']},{node['port']},{loon_q(node['uuid'])},"
                f"transport=tcp,flow=xtls-rprx-vision,public-key={loon_q(node['public_key'])},"
                f"short-id={node['short_id']},udp={'true' if node.get('udp', True) else 'false'},"
                f"over-tls=true,sni={node['sni']},skip-cert-verify=true"
            )
        else:
            pin = certificate_pin(node)
            verification = f'skip-cert-verify=false,tls-cert-sha256={pin}' if pin else 'skip-cert-verify=true'
            lines.append(
                f"{loon_name(node['name'])} = Hysteria2,{node['server']},{node['port']},"
                f"{node['password']},sni={node['sni']},{verification},fast-open=true,"
                f"{hy2_obfs(node)}-password={node['obfs_password']},server-ports={loon_q(hy2_ports(node))},"
                f"hop-interval={fixed_hop_interval(node)},udp=true,block-quic=true,"
                f"download-bandwidth={client_down_mbps(node)}"
            )
    return '\n'.join(lines) + ('\n' if lines else '')


def render_shadowrocket(nodes):
    return b64std(render_shadowrocket_uris(nodes)) + '\n'


def render_mihomo_proxies(nodes, hop_interval, include_fast_open=False, pin_supported=False):
    lines = ['proxies:']
    for node in nodes:
        if node['protocol'] == 'vless':
            lines += [
                f'  - name: {json.dumps(node["name"], ensure_ascii=False)}',
                '    type: vless',
                f'    server: {node["server"]}',
                f'    port: {node["port"]}',
                f'    uuid: {node["uuid"]}',
                '    network: tcp',
                f'    udp: {str(node.get("udp", True)).lower()}',
                '    tls: true',
                '    flow: xtls-rprx-vision',
                '    encryption: ""',
                f'    servername: {node["sni"]}',
                '    client-fingerprint: chrome',
                '    skip-cert-verify: true',
                '    reality-opts:',
                f'      public-key: {node["public_key"]}',
                f'      short-id: "{node["short_id"]}"',
            ]
        else:
            lines += [
                f'  - name: {json.dumps(node["name"], ensure_ascii=False)}',
                '    type: hysteria2',
                f'    server: {node["server"]}',
                f'    port: {node["port"]}',
                f'    ports: {json.dumps(hy2_ports(node))}',
                f'    hop-interval: {json.dumps(str(hop_interval)) if isinstance(hop_interval, str) else int(hop_interval)}',
                f'    password: {json.dumps(node["password"])}',
                f'    up: "{client_up_mbps(node)} Mbps"',
                f'    down: "{client_down_mbps(node)} Mbps"',
                f'    obfs: {hy2_obfs(node)}',
                f'    obfs-password: {json.dumps(node["obfs_password"])}',
                f'    sni: {node["sni"]}',
            ]
            pin = certificate_pin(node) if pin_supported else ''
            if pin:
                lines.extend(['    skip-cert-verify: false', f'    fingerprint: "{pin}"'])
            else:
                lines.append('    skip-cert-verify: true')
            lines += [
                '    alpn: [h3]',
                '    udp: true',
            ]
            if include_fast_open:
                lines.append('    fast-open: true')
    lines.append('')
    return '\n'.join(lines)



def render_clash(nodes):
    return render_mihomo_proxies(nodes, MIHOMO_HOP_INTERVAL, pin_supported=True)


def render_nekobox(nodes):
    selected = nekobox_nodes(nodes)
    return render_mihomo_proxies(selected, FIXED_HOP_INTERVAL_SECONDS) if selected else 'proxies: []\n'


RENDERERS = {
    'v2rayn': {'render': render_v2rayn, 'content_type': 'text/plain; charset=utf-8'},
    'v2rayn-uri': {'render': render_v2rayn_uris, 'content_type': 'text/plain; charset=utf-8'},
    'clash': {'render': render_clash, 'content_type': 'text/yaml; charset=utf-8'},
    'nekobox': {'render': render_nekobox, 'content_type': 'text/yaml; charset=utf-8'},
    'nekobox-sn': {'render': render_nekobox_sn_links, 'content_type': 'text/plain; charset=utf-8'},
    'nekobox-uri': {'render': render_nekobox_uris, 'content_type': 'text/plain; charset=utf-8'},
    'nekobox-import': {'render': render_nekobox_import, 'content_type': 'text/plain; charset=utf-8'},
    'quantumultx': {'render': render_quantumultx, 'content_type': 'text/plain; charset=utf-8'},
    'loon': {'render': render_loon, 'content_type': 'text/plain; charset=utf-8'},
    'loon-import': {'render': render_loon_import, 'content_type': 'text/plain; charset=utf-8'},
    'shadowrocket': {'render': render_shadowrocket, 'content_type': 'text/plain; charset=utf-8'},
    'shadowrocket-uri': {'render': render_shadowrocket_uris, 'content_type': 'text/plain; charset=utf-8'},
    'share': {'render': render_share, 'content_type': 'text/plain; charset=utf-8'},
}

LOCAL_OUTPUTS = [
    {'filename': 'Quantumult-X.conf', 'format': 'quantumultx', 'display_name': 'Quantumult X'},
    {'filename': 'Loon.conf', 'format': 'loon', 'display_name': 'Loon'},
    {'filename': 'Loon-Import.txt', 'format': 'loon-import',
     'display_name': 'Loon 正式导入链接', 'display': False},
    {'filename': 'Shadowrocket.txt', 'format': 'shadowrocket-uri', 'display_name': 'Shadowrocket 分享链接'},
    {'filename': 'NekoBoxForAndroid-SN.txt', 'format': 'nekobox-sn', 'display_name': 'NekoBox For Android'},
    {'filename': 'Clash-Verge-Rev.yaml', 'format': 'clash', 'display_name': 'Clash Verge Rev / Mihomo'},
    {'filename': 'v2rayN.txt', 'format': 'v2rayn-uri', 'display_name': 'v2rayN'},
    {'filename': 'NekoBoxForAndroid.yaml', 'format': 'nekobox',
     'display_name': 'NekoBoxForAndroid YAML', 'display': False},
    {'filename': 'NekoBoxForAndroid.txt', 'format': 'nekobox-import',
     'display_name': 'NekoBoxForAndroid 单节点订阅', 'display': False},
    {'filename': 'NekoBoxForAndroid-基础URI.txt', 'format': 'nekobox-uri',
     'display_name': 'NekoBoxForAndroid 基础分享链接', 'display': False},
]

CLIENT_RULES = [
    {'name': 'v2rayN', 'format': 'v2rayn', 'user_agent': [r'\bv2rayng?\b']},
    {'name': 'NekoBoxForAndroid', 'format': 'nekobox', 'user_agent': [r'nekobox/android(?:/[0-9.]+)?']},
    {'name': 'Clash Verge Rev', 'format': 'clash', 'user_agent': [r'clash[- ]?verge', r'clash-verge-rev']},
    {'name': 'Mihomo', 'format': 'clash', 'user_agent': [r'\bmihomo\b', r'\bclash\b']},
    {'name': 'Quantumult X', 'format': 'quantumultx', 'user_agent': [r'quantumult[ -]?x', r'quantumult%20x']},
    {'name': 'Loon', 'format': 'loon', 'user_agent': [r'\bloon\b']},
    {'name': 'Shadowrocket', 'format': 'shadowrocket', 'user_agent': [r'shadowrocket']},
]


def normalize_headers(headers):
    return {str(key).lower(): str(value) for key, value in dict(headers).items()}


def detect_client(headers):
    values = normalize_headers(headers)
    # A specific User-Agent takes precedence over a generic Accept hint.
    for header in ('user-agent', 'accept'):
        for rule in CLIENT_RULES:
            if any(re.search(pattern, values.get(header, ''), re.IGNORECASE) for pattern in rule['user_agent']):
                return {
                    'name': rule['name'],
                    'format': rule['format'],
                    'content_type': RENDERERS[rule['format']]['content_type'],
                }
    return None


def render(format_name, nodes):
    renderer = RENDERERS.get(format_name)
    if not renderer:
        raise ValueError(f'unsupported subscription format: {format_name}')
    return renderer['render'](nodes)


def available_formats():
    return sorted(RENDERERS)


def local_outputs():
    return [dict(item) for item in LOCAL_OUTPUTS]


def smoke_test():
    sample = [
        {
            'name': 'JP-VLESS-127.0.0.1:443', 'protocol': 'vless', 'server': '127.0.0.1',
            'port': 443, 'uuid': '11111111-1111-4111-8111-111111111111',
            'sni': 'www.softbank.jp', 'public_key': 'PublicKeyAudit',
            'short_id': '0123456789abcdef', 'udp': True,
            'id': '1' * 24, 'subscription_url': 'https://sub.example.test/secret',
        },
        {
            'name': 'JP-HY2-127.0.0.1:443', 'protocol': 'hysteria2', 'server': '127.0.0.1',
            'port': 443, 'ports': '443,20000-50000', 'hop_interval_seconds': 30,
            'password': 'password', 'sni': 'jp-hy2.jp-relay.local',
            'obfs_password': 'salamander', 'pin': 'aa' * 32, 'limit_mbps': 50,
            'client_up_mbps': 30, 'client_down_mbps': 50, 'udp': True,
            'id': '2' * 24, 'subscription_url': 'https://sub.example.test/secret',
        },
    ]
    for format_name in available_formats():
        output = render(format_name, sample)
        if not isinstance(output, str):
            raise RuntimeError(f'{format_name} renderer returned non-text output')
    detected = detect_client({'User-Agent': 'NekoBox/Android/1.4.2 (Prefer ClashMeta Format)'})
    if not detected or detected.get('name') != 'NekoBoxForAndroid' or detected.get('format') != 'nekobox':
        raise RuntimeError('NekoBoxForAndroid 1.4.2 user agent was not recognized')
    gecko = [sample[0], dict(sample[1], obfs_type='gecko')]
    for agent in ('v2rayN/8.0.6', 'v2rayNG/2.4.9'):
        detected = detect_client({'User-Agent': agent})
        if not detected or detected['format'] != 'v2rayn':
            raise RuntimeError('v2rayN subscription not recognized')
        raw = base64.b64decode(render(detected['format'], gecko)).decode()
        if raw != render('v2rayn-uri', gecko) or 'obfs=gecko' not in raw or 'pinSHA256=' not in raw:
            raise RuntimeError('v2rayN links incomplete')
    if 'fingerprint: "' + 'aa' * 32 + '"' not in render('clash', gecko):
        raise RuntimeError('Mihomo certificate pin missing')
    if 'gecko-password=' not in render('quantumultx', gecko):
        raise RuntimeError('Quantumult X Gecko support missing')
    if 'type: hysteria2' in render('nekobox', gecko):
        raise RuntimeError('NekoBox 1.4.2 cannot import Gecko')
    expected_loon = (
        'JP-HY2-127.0.0.1:443 = Hysteria2,127.0.0.1,443,password,'
        'sni=jp-hy2.jp-relay.local,skip-cert-verify=false,tls-cert-sha256=' + 'aa' * 32 + ',fast-open=true,'
        'salamander-password=salamander,server-ports="443,20000-50000",'
        'hop-interval=30,udp=true,block-quic=true,download-bandwidth=50'
    )
    if expected_loon not in render('loon', sample).splitlines():
        raise RuntimeError('Loon Hysteria 2 contract changed')
    clash = render('clash', sample)
    if 'hop-interval: "20-30"' not in clash or 'up: "30 Mbps"' not in clash:
        raise RuntimeError('Mihomo Hysteria 2 client tuning fields are missing')
    if 'proxy-groups:' in clash or 'rules:' in clash or 'mixed-port:' in clash:
        raise RuntimeError('Clash node-only output contains full-profile fields')
    neko = render('nekobox', sample)
    if not neko.startswith('proxies:\n'):
        raise RuntimeError('NekoBox subscription is not ClashMeta YAML')
    if 'type: vless' not in neko or 'type: hysteria2' not in neko:
        raise RuntimeError('NekoBox ClashMeta subscription protocol output is incomplete')
    if 'ports: "443,20000-50000"' not in neko or 'hop-interval: 30' not in neko:
        raise RuntimeError('NekoBox ClashMeta subscription lost HY2 port hopping')
    if 'hop-interval: "20-30"' in neko:
        raise RuntimeError('NekoBox ClashMeta subscription reused Mihomo random hopping')
    if 'up: "30 Mbps"' not in neko or 'down: "50 Mbps"' not in neko:
        raise RuntimeError('NekoBox ClashMeta subscription lost client bandwidth')
    if 'flow: xtls-rprx-vision' not in neko or 'reality-opts:' not in neko:
        raise RuntimeError('NekoBox ClashMeta subscription lost VLESS Reality')
    neko_sn = render('nekobox-sn', sample).splitlines()
    if len(neko_sn) != 2 or not neko_sn[0].startswith('sn://vmess?') or not neko_sn[1].startswith('sn://hysteria?'):
        raise RuntimeError('NekoBox local SN links are missing')
    shadow = render('shadowrocket-uri', sample)
    for value in ('peer=', 'fastopen=1', 'upmbps=30', 'downmbps=50', 'hpkp=', 'mport='):
        if value not in shadow:
            raise RuntimeError(f'Shadowrocket parameter missing: {value}')
    basic_neko = render('nekobox-uri', sample)
    if ':443,20000-50000/' in basic_neko or 'mport=443,20000-50000' not in basic_neko:
        raise RuntimeError('NekoBox URI must keep one authority port and use mport')
    if not render('loon-import', sample).startswith('loon://import?nodelist='):
        raise RuntimeError('Loon import scheme is missing')
    if 'format=nekobox' not in render('nekobox-import', sample):
        raise RuntimeError('NekoBox single-node subscription link is missing')
    names = [item['filename'] for item in local_outputs()]
    if len(names) != len(set(names)) or 'Shadowrocket.txt' not in names:
        raise RuntimeError('local output manifest is invalid')
    if 'Loon-Shadowrocket.txt' in names:
        raise RuntimeError('obsolete duplicated local outputs are still present')
    if 'NekoBoxForAndroid.yaml' not in names or 'NekoBoxForAndroid-SN.txt' not in names:
        raise RuntimeError('NekoBox local YAML or SN output is missing')
    display_order = [item['display_name'] for item in local_outputs() if item.get('display', True)]
    if display_order != ['Quantumult X', 'Loon', 'Shadowrocket 分享链接',
                         'NekoBox For Android', 'Clash Verge Rev / Mihomo', 'v2rayN']:
        raise RuntimeError('local client display order changed')
    return True


if __name__ == '__main__':
    smoke_test()
    print(json.dumps({'ok': True, 'version': VERSION, 'formats': available_formats(),
                      'local_outputs': local_outputs(), 'default_upgrade_url': DEFAULT_UPGRADE_URL}, ensure_ascii=False))
