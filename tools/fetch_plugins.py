"""按 plugins.lock.json 拉取锁定的官方插件仓到 .plugins/。

用法：
  python tools/fetch_plugins.py                 # 拉取全部锁定插件
  python tools/fetch_plugins.py usb-relay ...   # 只拉取指定插件
  python tools/fetch_plugins.py --manifest      # 同时拉取 manifest 基线仓
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import plugin_fetch  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plugins', nargs='*')
    parser.add_argument('--manifest', action='store_true')
    args = parser.parse_args()
    entries = plugin_fetch.plugin_entries(ROOT)
    selected = args.plugins or list(entries)
    missing = [identifier for identifier in selected if identifier not in entries]
    if missing:
        print('锁文件未登记插件：' + ', '.join(missing), file=sys.stderr)
        return 1
    for identifier in selected:
        entry = entries[identifier]
        path = plugin_fetch.materialize(identifier, ROOT)
        print(f'  {identifier} @{entry["revision"][:12]} -> {path}')
    if args.manifest:
        manifest = plugin_fetch.ensure_manifest(ROOT)
        if not manifest:
            print('锁文件未登记 manifest 仓', file=sys.stderr)
            return 1
        print(f'  manifest {manifest["revision"]}@{manifest["commit"][:12]}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
