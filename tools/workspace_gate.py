"""跨仓统一门禁：主仓全量测试 + 四个插件仓 tests/run_all.py。

用法：
  python tools/workspace_gate.py                  # 跑全部门禁
  python tools/workspace_gate.py --skip-plugins   # 只跑主仓全量
  python tools/workspace_gate.py --check-baseline # 只校验工作区基线
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from plugin_catalog import OFFICIAL_PLUGINS  # noqa: E402
from plugin_sources import ENV_ROOT, plugin_dir  # noqa: E402
import workspace_baseline  # noqa: E402


def check_baseline():
    workspace = workspace_baseline.load_workspace(ROOT)
    workspace_baseline.verify_workspace(ROOT, workspace)
    print(f'基线校验通过：{workspace["kind"]} manifest={workspace["commit"]}')
    for project in workspace['projects']:
        print(f'  {project["name"]}: {project["revision"]}')
    for entry in workspace.get('copyfiles') or []:
        print(f'  copyfile: {entry["project"]}/{entry["src"]} -> {entry["dest"]}')
    return 0


def run_group(name, command, cwd, env):
    print(f'=== {name} ===', flush=True)
    result = subprocess.run(command, cwd=cwd, env=env)
    print(f'=== {name}: exit {result.returncode} ===', flush=True)
    return result.returncode == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-baseline', action='store_true', help='只校验工作区基线')
    parser.add_argument('--skip-plugins', action='store_true', help='只运行主仓全量测试')
    parser.add_argument('--only-plugins', action='store_true', help='只运行四个插件仓测试')
    args = parser.parse_args()
    if args.check_baseline:
        try:
            return check_baseline()
        except workspace_baseline.BaselineError as error:
            print(str(error), file=sys.stderr)
            return 1
    plugin_dirs = {} if args.skip_plugins else {identifier: plugin_dir(identifier) for identifier in OFFICIAL_PLUGINS}
    plugin_root = next(iter(plugin_dirs.values())).parent if plugin_dirs else None
    env = {**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1', 'DEVMUX_MAIN_ROOT': str(ROOT)}
    if plugin_root is not None:
        env[ENV_ROOT] = str(plugin_root)
    results = []
    if not args.only_plugins:
        results.append(('DevMux', run_group('DevMux 全量测试', [sys.executable, 'tests/run_all.py'], ROOT, env)))
    for identifier, directory in plugin_dirs.items():
        entry = directory / 'tests' / 'run_all.py'
        if not entry.is_file():
            print(f'缺少插件测试入口: {entry}', file=sys.stderr)
            results.append((identifier, False))
            continue
        results.append((identifier, run_group(f'{identifier} 测试', [sys.executable, str(entry)], directory, env)))
    failed = [name for name, ok in results if not ok]
    if failed:
        print('门禁失败：' + ', '.join(failed), file=sys.stderr)
        return 1
    print('门禁全部通过：' + ', '.join(name for name, _ in results))
    return 0


if __name__ == '__main__':
    sys.exit(main())
