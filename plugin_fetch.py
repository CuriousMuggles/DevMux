"""单仓模式依赖拉取：按 plugins.lock.json 指向的 manifest 基线拉取插件仓与基线元数据。

主仓单仓克隆后，scripts 会从 manifest 仓读取固定提交，把官方插件检出到
``<主仓>/.plugins/<插件ID>``；工作区（repo / sync_baseline）模式仍优先使用同级目录。
"""
import json
import os
import subprocess
import time
from pathlib import Path

LOCK_NAME = 'plugins.lock.json'
CACHE_DIR = '.plugins'
ENV_MANIFEST_REVISION = 'DEVMUX_MANIFEST_REVISION'


def _git(cwd, *args, git_dir=None, retries=4):
    command = ['git']
    if git_dir:
        command += ['--git-dir', str(git_dir)]
    command += [*args]
    last = ''
    for attempt in range(retries):
        result = subprocess.run(command, cwd=None if git_dir else cwd, text=True, encoding='utf-8',
                                capture_output=True)
        if result.returncode == 0:
            return result.stdout.strip()
        last = (result.stderr or result.stdout).strip()
        if attempt + 1 < retries:
            time.sleep(1 + attempt)
    raise RuntimeError('git ' + ' '.join(args) + ' 失败: ' + last)


def load_lock(main_root):
    path = Path(main_root) / LOCK_NAME
    if not path.is_file():
        return None
    try:
        lock = json.loads(path.read_text(encoding='utf-8-sig'))
    except ValueError as error:
        raise RuntimeError(f'{LOCK_NAME} 不是合法 JSON: {error}') from error
    if not lock.get('manifestUrl'):
        raise RuntimeError(f'{LOCK_NAME} 缺少 manifestUrl')
    return lock


def fetch_commit(directory, url, revision):
    """把 directory 准备为 url 仓库在 revision 的检出（可重复执行）。"""
    directory = Path(directory)
    if not (directory / '.git').exists():
        directory.mkdir(parents=True, exist_ok=True)
        _git(directory, 'init', '-q')
    remotes = _git(directory, 'remote').splitlines()
    if 'origin' in remotes:
        _git(directory, 'remote', 'set-url', 'origin', url)
    else:
        _git(directory, 'remote', 'add', 'origin', url)
    try:
        head = _git(directory, 'rev-parse', 'HEAD')
    except RuntimeError:
        head = ''
    if head != revision:
        try:
            _git(directory, 'fetch', '--quiet', 'origin', revision)
        except RuntimeError:
            _git(directory, 'fetch', '--quiet', 'origin', '+refs/heads/*:refs/remotes/origin/*',
                 '+refs/tags/*:refs/tags/*')
            _git(directory, 'fetch', '--quiet', 'origin', revision)
        _git(directory, 'checkout', '--quiet', '--detach', revision)
    actual = _git(directory, 'rev-parse', 'HEAD')
    if actual != revision:
        raise RuntimeError(f'{directory} HEAD {actual} 与锁定提交 {revision} 不一致')
    return directory


def ensure_manifest(main_root):
    """按 plugins.lock.json 拉取 manifest 仓并解析 revision。"""
    lock = load_lock(main_root)
    if not lock:
        return None
    url = lock['manifestUrl']
    revision = os.environ.get(ENV_MANIFEST_REVISION) or lock.get('manifestRevision') or 'master'
    git_dir = Path(main_root) / CACHE_DIR / '.manifest.git'
    if not (git_dir / 'HEAD').exists():
        git_dir.parent.mkdir(parents=True, exist_ok=True)
        _git(main_root, 'clone', '--quiet', '--bare', url, str(git_dir))
    else:
        _git(main_root, 'fetch', '--quiet', url, '+refs/heads/*:refs/heads/*',
             '+refs/tags/*:refs/tags/*', git_dir=git_dir)
    commit = _git(main_root, 'rev-parse', f'{revision}^{{commit}}', git_dir=git_dir)
    return {'gitDir': git_dir, 'revision': revision, 'commit': commit, 'url': url}


def manifest_text(main_root, manifest):
    return _git(main_root, 'show', f"{manifest['commit']}:default.xml", git_dir=manifest['gitDir'])


def plugin_entries(main_root):
    """从 manifest 基线读取官方插件仓库与固定提交，返回 {插件ID: {repository, revision, name}}。"""
    manifest = ensure_manifest(main_root)
    if not manifest:
        return {}
    import workspace_baseline
    projects = workspace_baseline.parse_manifest(manifest_text(main_root, manifest), base_dir=Path(main_root))
    entries = {}
    for project in projects:
        if project['path'].startswith('plugins/'):
            identifier = project['path'].split('/', 1)[1]
            entries[identifier] = {'repository': project['url'], 'revision': project['revision'],
                                   'name': project['name']}
        elif project['name'].startswith('devmux-plugin-'):
            identifier = project['name'][len('devmux-plugin-'):]
            entries[identifier] = {'repository': project['url'], 'revision': project['revision'],
                                   'name': project['name']}
    return entries


def materialize(identifier, main_root):
    """按 manifest 基线把单个插件仓检出到 <主仓>/.plugins/<ID>。"""
    entry = plugin_entries(main_root).get(identifier)
    if not entry:
        return None
    target = Path(main_root) / CACHE_DIR / identifier
    fetch_commit(target, entry['repository'], entry['revision'])
    return target.resolve()


def ensure_plugins(main_root, identifiers=None):
    """按 manifest 基线确保所有（或指定）官方插件已检出，返回 {ID: 路径}。"""
    entries = plugin_entries(main_root)
    selected = list(identifiers) if identifiers else list(entries)
    result = {}
    for identifier in selected:
        if identifier not in entries:
            raise RuntimeError(f'manifest 基线未登记插件：{identifier}')
        result[identifier] = materialize(identifier, main_root)
    return result
