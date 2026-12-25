"""官方插件源码目录解析：workspace 同级布局或 DEVMUX_PLUGINS_ROOT 覆盖。

插件源码独立成仓后，主仓不再跟踪四个官方插件。解析顺序固定：
  1. 环境变量 DEVMUX_PLUGINS_ROOT（各仓根目录拼插件 ID）
  2. 主仓同级 ../plugins/<id>（repo / sync_baseline 工作区布局）
  3. 主仓内 plugins/<id>（模板插件 example 与旧布局）

找不到含 manifest.json 的目录时抛 PluginSourceMissing，不做静默降级。
"""
import os
from pathlib import Path

from plugin_catalog import is_official

ROOT = Path(__file__).resolve().parent
ENV_ROOT = 'DEVMUX_PLUGINS_ROOT'


class PluginSourceMissing(RuntimeError):
    """官方插件源码目录缺失，需要先同步工作区。"""


def _candidate_roots():
    roots = []
    override = os.environ.get(ENV_ROOT, '').strip()
    if override:
        roots.append(Path(override))
    roots.append(ROOT.parent / 'plugins')
    roots.append(ROOT / '.plugins')
    roots.append(ROOT / 'plugins')
    result = []
    seen = set()
    for root in roots:
        key = os.path.normcase(str(root.resolve() if root.exists() else root))
        if key not in seen:
            seen.add(key)
            result.append(root)
    return result


def _materialize_from_lock(identifier):
    """官方插件缺失时按 plugins.lock.json 自动拉取到 .plugins/（单仓构建支持）。"""
    if not is_official(identifier):
        return None
    try:
        import plugin_fetch
    except ImportError:
        return None
    try:
        return plugin_fetch.materialize(identifier, ROOT)
    except Exception as error:
        raise PluginSourceMissing(
            '按 plugins.lock.json 拉取官方插件 ' + str(identifier) + ' 失败：' + str(error) +
            '。请检查网络后重试，或设置 DEVMUX_PLUGINS_ROOT 指向已有插件目录。') from error


def plugins_root():
    """工作区插件根：DEVMUX_PLUGINS_ROOT 优先，否则主仓同级 plugins 目录。"""
    override = os.environ.get(ENV_ROOT, '').strip()
    return Path(override) if override else ROOT.parent / 'plugins'


def plugin_dir(identifier):
    """返回包含 manifest.json 的插件源码目录；缺失时先尝试按锁文件拉取。"""
    searched = []
    for root in _candidate_roots():
        candidate = root / identifier
        if (candidate / 'manifest.json').is_file():
            return candidate.resolve()
        searched.append(str(candidate))
    fetched = _materialize_from_lock(identifier)
    if fetched is not None and (fetched / 'manifest.json').is_file():
        return fetched
    hint = '请在工作区内执行 repo sync（或运行 python tools/sync_baseline.py），或执行 python tools/fetch_plugins.py'
    if not is_official(identifier) and identifier != 'example':
        hint = '请检查插件 ID 或设置 DEVMUX_PLUGINS_ROOT'
    raise PluginSourceMissing(
        '缺少插件源码目录：' + str(identifier) + '；已搜索：' + ', '.join(searched) + '。' + hint)


def official_plugin_dirs():
    """按 OFFICIAL_PLUGINS 顺序返回 {插件ID: 源码目录}。"""
    from plugin_catalog import OFFICIAL_PLUGINS
    return {identifier: plugin_dir(identifier) for identifier in OFFICIAL_PLUGINS}


def all_plugin_dirs():
    """所有随仓插件目录：模板 example + 四个官方插件（全部要求存在）。"""
    from plugin_catalog import OFFICIAL_PLUGINS
    result = {'example': plugin_dir('example')}
    result.update({identifier: plugin_dir(identifier) for identifier in OFFICIAL_PLUGINS})
    return result
