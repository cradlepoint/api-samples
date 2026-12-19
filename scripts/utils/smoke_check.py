#!/usr/bin/env python3
"""
Offline smoke check for every top-level scripts/*.py and every web_apps/*/
entry point. No credentials and no network are needed.

For each target it checks that:
  1. the file compiles,
  2. every imported module can be found (it is never executed for apps), and
  3. for scripts that use argparse, `--help` exits 0.

`--help` runs in a subprocess with dummy credentials and a dead proxy, so
nothing can reach the real API or use real keys.

Usage: python3 scripts/utils/smoke_check.py [-v]
Exit code is 0 only when every target passes.
"""
import ast
import importlib.util
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Web app entry points that are not serve.py.
APP_ENTRY = {
    'cisco_to_cradlepoint_zfw_converter': 'app.py',
    'config_builder': 'config_builder.py',
    'ncm_api_key_encryptor': 'ncm_api_key_encryptor.py',
    'netcloud_router_lookup': 'router_lookup.py',
    'rma_wizard': 'rma_wizard.py',
    'script_manager': 'script_manager.py',
}


def targets():
    for name in sorted(os.listdir(os.path.join(ROOT, 'scripts'))):
        if name.endswith('.py'):
            yield 'scripts/' + name, os.path.join(ROOT, 'scripts', name), True
    apps = os.path.join(ROOT, 'web_apps')
    for app in sorted(os.listdir(apps)):
        if os.path.isdir(os.path.join(apps, app)) and not app.startswith(('.', '__')):
            entry = APP_ENTRY.get(app, 'serve.py')
            yield 'web_apps/%s/%s' % (app, entry), os.path.join(apps, app, entry), False


def missing_imports(tree, path):
    """Top-level imported modules that cannot be found."""
    here = os.path.dirname(path)
    sys.path[:0] = [here, ROOT, os.path.join(ROOT, 'scripts')]
    try:
        missing = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                try:
                    if importlib.util.find_spec(name.split('.')[0]) is None:
                        missing.add(name)
                except (ImportError, ValueError):
                    missing.add(name)
        return sorted(missing)
    finally:
        del sys.path[:3]


def check(path, is_script):
    with open(path, encoding='utf-8') as f:
        src = f.read()
    try:
        tree = ast.parse(src, path)
    except SyntaxError as e:
        return 'syntax error: %s' % e
    miss = missing_imports(tree, path)
    if miss:
        return 'missing imports: %s' % ', '.join(miss)
    if is_script and 'argparse' in src:
        env = dict(os.environ)
        for k in ('X_CP_API_ID', 'X_CP_API_KEY', 'X_ECM_API_ID', 'X_ECM_API_KEY', 'NCM_API_TOKEN'):
            env[k] = 'dummy'
        for k in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy'):
            env[k] = 'http://127.0.0.1:9'
        try:
            r = subprocess.run([sys.executable, path, '--help'], env=env, cwd=ROOT,
                               capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return '--help timed out'
        if r.returncode != 0:
            tail = (r.stderr.strip().splitlines() or ['no stderr'])[-1]
            return '--help exited %d: %s' % (r.returncode, tail)
    return None


def main():
    verbose = '-v' in sys.argv
    total = passed = 0
    for label, path, is_script in targets():
        total += 1
        if not os.path.isfile(path):
            problem = 'entry point not found'
        else:
            problem = check(path, is_script)
        if problem is None:
            passed += 1
            if verbose:
                print('ok    ' + label)
        else:
            print('FAIL  %s: %s' % (label, problem))
    print('passed %d of %d' % (passed, total))
    return 0 if passed == total else 1


if __name__ == '__main__':
    sys.exit(main())
