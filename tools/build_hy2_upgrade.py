"""Build a standalone offline migration by embedding only unique before/after hunks."""
from pathlib import Path
import difflib
import subprocess
import json

ROOT = Path(__file__).resolve().parents[1]
BASE = '9598217a6f4bfc2f0a1a13b4c186d54d7c85658a'
FILES = ('host.sh', 'landing.sh', 'client_adapters.py', 'client_local_renderer.py',
         'client_package_renderer.py', 'sub_center.py', 'node_probe.py',
         'sync_agent.py', 'backup_manager.py', 'restore_manager.py', 'center_transport.sh',
         'name_guard_runtime.py', 'register_sync.sh', 'center_install.sh', 'bootstrap.sh')


# v10 was shipped both with the core and as an independent adapter upgrade.
V10 = '1556ff05023b54e2953e0607451a7689a89554a1'
V11 = '4a9fc08ebf1b47746d5fe1a0d38dbc42c6a10c02'


def hunks(name, base):
    rel = 'core-src/' + name
    old = subprocess.check_output(['git', 'show', base + ':' + rel], cwd=ROOT).decode()
    new = (ROOT / rel).read_text()
    a, b = old.splitlines(True), new.splitlines(True)
    result = []
    context = 1 if name in ('sub_center.py', 'center_install.sh') else 2
    # Span the preceding function's unique URI line when removing the v11 HY2 helper.
    if base == V11:
        context = 7
    for group in difflib.SequenceMatcher(None, a, b, autojunk=False).get_grouped_opcodes(context):
        left = ''.join(a[group[0][1]:group[-1][2]])
        right = ''.join(b[group[0][3]:group[-1][4]])
        if old.count(left) != 1 or new.count(right) != 1:
            raise ValueError('ambiguous patch: ' + name)
        result.append((left, right))
    return result


def build():
    patches = {name: hunks(name, BASE) for name in FILES}
    code = (ROOT / 'upgrade/hy2.py').read_text()
    start = code.index('# BEGIN GENERATED PATCHES')
    end = code.index('# END GENERATED PATCHES')
    payload = json.dumps(patches, ensure_ascii=False, indent=4)
    payload += '\nADAPTER_V10_PATCHES = ' + json.dumps(hunks('client_adapters.py', V10), ensure_ascii=False, indent=4)
    payload += '\nADAPTER_V11_PATCHES = ' + json.dumps(hunks('client_adapters.py', V11), ensure_ascii=False, indent=4)
    payload += '\nSYNC_TLS_SOURCE = ' + json.dumps((ROOT / 'core-src/sync_tls.py').read_text(), ensure_ascii=False)
    print(code[:start] + '# BEGIN GENERATED PATCHES\nPATCHES = ' + payload + '\n' + code[end:], end='')


if __name__ == '__main__':
    build()
