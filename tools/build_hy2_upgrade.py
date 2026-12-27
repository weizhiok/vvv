"""Build a standalone offline migration by embedding only unique before/after hunks."""
from pathlib import Path
import difflib
import subprocess
import json

ROOT = Path(__file__).resolve().parents[1]
BASE = '9598217a6f4bfc2f0a1a13b4c186d54d7c85658a'
FILES = ('host.sh', 'landing.sh', 'client_adapters.py', 'client_local_renderer.py',
         'client_package_renderer.py', 'sub_center.py', 'node_probe.py')


def build():
    patches = {}
    for name in FILES:
        rel = 'core-src/' + name
        old = subprocess.check_output(['git', 'show', BASE + ':' + rel], cwd=ROOT).decode()
        new = (ROOT / rel).read_text()
        a, b = old.splitlines(True), new.splitlines(True)
        patches[name] = []
        for group in difflib.SequenceMatcher(None, a, b, autojunk=False).get_grouped_opcodes(2):
            left = ''.join(a[group[0][1]:group[-1][2]])
            right = ''.join(b[group[0][3]:group[-1][4]])
            if old.count(left) != 1 or new.count(right) != 1:
                raise ValueError('ambiguous patch: ' + name)
            patches[name].append((left, right))
    code = (ROOT / 'upgrade/hy2.py').read_text()
    start = code.index('# BEGIN GENERATED PATCHES')
    end = code.index('# END GENERATED PATCHES')
    payload = json.dumps(patches, ensure_ascii=False, indent=4)
    print(code[:start] + '# BEGIN GENERATED PATCHES\nPATCHES = ' + payload + '\n' + code[end:], end='')


if __name__ == '__main__':
    build()
