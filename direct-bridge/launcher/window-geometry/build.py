"""Compile and audit the read-only Win64 probe. Never starts Wine or the executable."""
from pathlib import Path
import hashlib
import json
import os
import subprocess

base = Path(__file__).resolve().parent
cc = Path(os.environ['TOUCH_BRIDGE_CXX'])
output = base / 'window-geometry.exe'
subprocess.run([str(cc), '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror', '-nostdlib',
                '-fno-stack-protector', '-fno-builtin', '-Wl,--entry,probe_entry', '-Wl,--subsystem,console',
                str(base / 'window-geometry.cpp'), '-o', str(output), '-luser32', '-lkernel32'], check=True, timeout=90)
imports = subprocess.check_output([str(cc.parent / 'llvm-readobj'), '--coff-imports', str(output)], text=True, timeout=15)
symbols = sorted(line.split('Symbol: ', 1)[1].split(' ', 1)[0] for line in imports.splitlines() if 'Symbol: ' in line)
allowed = {'ClientToScreen', 'CloseHandle', 'EnumWindows', 'ExitProcess', 'GetClassNameW', 'GetClientRect',
           'GetLastError', 'GetStdHandle', 'GetWindowLongPtrW', 'GetWindowRect', 'GetWindowThreadProcessId',
           'IsIconic', 'IsProcessDPIAware', 'IsWindowVisible', 'OpenProcess', 'QueryFullProcessImageNameW',
           'SetLastError', 'SetProcessDPIAware', 'WriteFile'}
unexpected = set(symbols) - allowed
if unexpected:
    raise SystemExit('Unexpected PE imports: ' + ', '.join(sorted(unexpected)))
if set(symbols) != allowed:
    raise SystemExit('Missing expected PE imports: ' + ', '.join(sorted(allowed - set(symbols))))
(base / 'imports.txt').write_text(imports)
result = {'artifact': output.name, 'sha256': hashlib.sha256(output.read_bytes()).hexdigest(),
          'source_sha256': hashlib.sha256((base / 'window-geometry.cpp').read_bytes()).hexdigest(),
          'bytes': output.stat().st_size, 'compiled': True, 'executed': False, 'read_only': True,
          'import_allowlist_audit': 'passed', 'imports': symbols}
(base / 'build.json').write_text(json.dumps(result, indent=2) + '\n')
print(json.dumps(result, indent=2))
