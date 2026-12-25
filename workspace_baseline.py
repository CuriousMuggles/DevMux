"""基线 manifest 解析与工作区校验。

默认由 git-repo 消费 ``devmux-manifest`` 仓的 ``default.xml``；Windows 无法创建符号链接时
可由 ``tools/sync_baseline.py`` 按同一格式同步到 ``<ws>/.baseline``。两种工作区都按本模块
识别、校验与解析发布 tag，保证行为一致。
"""
import json
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

MANIFEST_NAME = 'default.xml'
SHA_RE = re.compile(r'^[0-9a-f]{40}$')


class BaselineError(RuntimeError):
    """工作区基线缺失或不自洽。"""


def _git(cwd, *args, git_dir=None):
    command = ['git']
    if git_dir:
        command += ['--git-dir', str(git_dir)]
    command += [*args]
    result = subprocess.run(command, cwd=None if git_dir else cwd, text=True, encoding='utf-8',
                            capture_output=True)
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def parse_manifest(text, base_dir=None):
    """解析 manifest XML，返回项目列表（名称、路径、固定 SHA、远端地址）。"""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as error:
        raise BaselineError('manifest 不是合法 XML: ' + str(error)) from error
    remotes = {node.get('name'): node.get('fetch', '') for node in root.findall('remote')}
    default = root.find('default')
    default_remote = default.get('remote') if default is not None else None
    default_revision = default.get('revision') if default is not None else None
    projects = []
    for node in root.findall('project'):
        name = node.get('name')
        path = node.get('path') or name
        revision = node.get('revision') or default_revision
        remote = node.get('remote') or default_remote
        fetch = remotes.get(remote, '')
        if not name or not path:
            raise BaselineError('manifest 的 project 缺少 name 或 path')
        if not revision or not SHA_RE.fullmatch(revision):
            raise BaselineError(f'manifest 的 {name} 未固定 40 位提交 SHA：{revision!r}')
        url = node.get('url')
        if not url:
            base = fetch.rstrip('/')
            if base.startswith(('http://', 'https://')):
                url = base + '/' + name + '.git'
            elif base.startswith('file://') or base.startswith('/') or (len(base) > 1 and base[1] == ':'):
                url = base + '/' + name
            else:
                url = (Path(base_dir).resolve() / base / name).as_posix() if base_dir else base + '/' + name
        projects.append({'name': name, 'path': path.replace('\\', '/'), 'revision': revision,
                         'remote': remote, 'url': url})
    if not projects:
        raise BaselineError('manifest 中没有任何 project')
    return projects


def _relative_path(value, field):
    raw = (value or '').replace('\\', '/')
    if not raw or raw.startswith('/') or (len(raw) > 1 and raw[1] == ':'):
        raise BaselineError(f'manifest copyfile 的 {field} 非法：{value!r}')
    parts = [part for part in raw.split('/') if part not in ('', '.')]
    if not parts or '..' in parts:
        raise BaselineError(f'manifest copyfile 的 {field} 非法：{value!r}')
    return '/'.join(parts)


def parse_copyfiles(text):
    """解析各 <project> 下的 <copyfile src dest>；src 相对项目工作树，dest 相对工作区根。"""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as error:
        raise BaselineError('manifest 不是合法 XML: ' + str(error)) from error
    if root.findall('copyfile'):
        raise BaselineError('manifest 的 copyfile 必须位于 project 内')
    copyfiles = []
    for node in root.findall('project'):
        name = node.get('name')
        path = (node.get('path') or name or '').replace('\\', '/')
        for child in node.findall('copyfile'):
            src = child.get('src')
            dest = child.get('dest')
            if not src or not dest:
                raise BaselineError('manifest 的 copyfile 缺少 src 或 dest')
            copyfiles.append({'project': path, 'src': _relative_path(src, 'src'),
                              'dest': _relative_path(dest, 'dest')})
    return copyfiles


def workspace_root(main_root):
    """主仓所在工作区根目录；不在 repo/sync_baseline 工作区时返回 None。"""
    main = Path(main_root).resolve()
    candidate = main.parent
    if (candidate / '.repo' / 'manifest.xml').is_file() or (candidate / '.repo' / 'manifests' / MANIFEST_NAME).is_file():
        return candidate
    if (candidate / '.baseline' / MANIFEST_NAME).is_file():
        return candidate
    return None


def _lock_workspace(main):
    """单仓模式：按 plugins.lock.json 指向的 manifest 组装视图（插件位于 .plugins/）。"""
    lock_path = main / 'plugins.lock.json'
    if not lock_path.is_file():
        return None
    import plugin_fetch
    manifest = plugin_fetch.ensure_manifest(main)
    if not manifest:
        raise BaselineError('plugins.lock.json 缺少 manifest 配置')
    text = plugin_fetch.manifest_text(main, manifest)
    manifest_projects = parse_manifest(text, base_dir=main)
    projects = []
    for project in manifest_projects:
        if project['path'] == 'DevMux' or project['name'] == 'DevMux':
            projects.append({**project, 'path': '.'})
        elif project['path'].startswith('plugins/'):
            identifier = project['path'].split('/', 1)[1]
            projects.append({**project, 'path': plugin_fetch.CACHE_DIR + '/' + identifier,
                             'identifier': identifier})
        elif project['name'].startswith('devmux-plugin-'):
            identifier = project['name'][len('devmux-plugin-'):]
            projects.append({**project, 'path': plugin_fetch.CACHE_DIR + '/' + identifier,
                             'identifier': identifier})
        else:
            projects.append(project)
    return {'root': main, 'kind': 'lock', 'manifest': lock_path, 'manifestGit': manifest['gitDir'],
            'manifestText': text, 'commit': manifest['commit'], 'projects': projects,
            'copyfiles': [], 'main': '.', 'lock': plugin_fetch.load_lock(main)}


def load_workspace(main_root):
    """读取工作区 manifest 与元数据；支持 repo、sync_baseline 与单仓 lock 三种模式。"""
    workspace = workspace_root(main_root)
    if workspace is None:
        lock_workspace = _lock_workspace(Path(main_root).resolve())
        if lock_workspace is not None:
            return lock_workspace
        raise BaselineError('未检测到工作区 manifest（缺少 .repo/manifest.xml 或 .baseline/default.xml），'
                            '也未找到 plugins.lock.json；正式发布必须在 repo/sync_baseline 工作区或主仓单仓模式下执行')
    repo_manifest = workspace / '.repo' / 'manifest.xml'
    repo_manifests = workspace / '.repo' / 'manifests'
    repo_manifests_git = workspace / '.repo' / 'manifests.git'
    baseline_dir = workspace / '.baseline'
    if repo_manifest.is_file() or (repo_manifests / MANIFEST_NAME).is_file():
        kind = 'repo'
        manifest_file = repo_manifest if repo_manifest.is_file() else repo_manifests / MANIFEST_NAME
        commit = None
        for cwd, git_dir in ((repo_manifests, None), (None, repo_manifests_git)):
            code, out, _ = _git(cwd or workspace, 'rev-parse', 'HEAD', git_dir=git_dir)
            if not code and SHA_RE.fullmatch(out):
                commit = out
                break
        manifest_git = repo_manifests if (repo_manifests / '.git').exists() else repo_manifests_git
    else:
        kind = 'baseline'
        manifest_file = baseline_dir / MANIFEST_NAME
        state_file = baseline_dir / 'state.json'
        commit = None
        if state_file.is_file():
            try:
                commit = json.loads(state_file.read_text(encoding='utf-8')).get('commit')
            except ValueError:
                commit = None
        manifest_git = baseline_dir / 'manifest.git'
    text = manifest_file.read_text(encoding='utf-8-sig')
    if repo_manifests.is_dir():
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            root = None
        if root is not None and not root.findall('project'):
            # repo --worktree 生成的 .repo/manifest.xml 只包含 <include name="default.xml" />。
            for include in root.findall('include'):
                name = include.get('name')
                candidate = repo_manifests / name if name else None
                if candidate is not None and candidate.is_file():
                    manifest_file = candidate
                    text = candidate.read_text(encoding='utf-8-sig')
                    break
    projects = parse_manifest(text, base_dir=workspace)
    copyfiles = parse_copyfiles(text)
    main = Path(main_root).resolve()
    main_rel = main.relative_to(workspace).as_posix()
    return {'root': workspace, 'kind': kind, 'manifest': manifest_file, 'manifestGit': manifest_git,
            'commit': commit, 'projects': projects, 'copyfiles': copyfiles, 'main': main_rel}


def copyfile_problems(info):
    """返回 manifest copyfile 源/目标缺失或内容不一致的问题列表。"""
    problems = []
    workspace = info['root']
    for entry in info.get('copyfiles') or []:
        source = f'{entry["project"]}/{entry["src"]}'
        dest = workspace / entry['dest']
        if not dest.is_file():
            problems.append(f'缺少 manifest copyfile 目标 {entry["dest"]}')
            continue
        source_file = workspace / entry['project'] / entry['src']
        if not source_file.is_file():
            problems.append(f'manifest copyfile 源文件不存在 {source}')
            continue
        if dest.read_text(encoding='utf-8-sig').strip() != source_file.read_text(encoding='utf-8-sig').strip():
            problems.append(f'manifest copyfile 目标 {entry["dest"]} 与源 {source} 不一致')
    return problems


def verify_copyfiles(info):
    """校验 manifest copyfile 已在工作区落盘且内容一致。"""
    problems = copyfile_problems(info)
    if problems:
        raise BaselineError('工作区基线校验失败：' + '；'.join(problems))
    return info


def tags_at(workspace_info, commit):
    """manifest 仓中指向指定提交的 tag 列表。"""
    if not commit:
        return []
    git_path = workspace_info['manifestGit']
    if workspace_info['kind'] == 'repo':
        code, out, _ = _git(workspace_info['root'], 'tag', '--points-at', commit, git_dir=git_path)
        if code:
            code, out, _ = _git(workspace_info['root'], 'tag', '--points-at', commit,
                                git_dir=workspace_info['root'] / '.repo' / 'manifests.git')
    else:
        code, out, _ = _git(workspace_info['root'], 'tag', '--points-at', commit, git_dir=git_path)
    if code:
        return []
    return [line for line in out.splitlines() if line.strip()]


def verify_workspace(main_root, info=None):
    """校验各仓 HEAD 等于固定提交且工作树干净，manifest 与锁定的主仓/插件提交一致。"""
    info = info or load_workspace(main_root)
    problems = []
    workspace = info['root']
    if info.get('kind') == 'lock':
        code, main_status, _ = _git(workspace, 'status', '--porcelain', '--untracked-files=all')
        if code or main_status:
            problems.append('DevMux 工作树有未提交改动')
        for project in info['projects']:
            if project['path'] == '.':
                code, head, _ = _git(workspace, 'rev-parse', 'HEAD')
                if head != project['revision']:
                    problems.append(f'DevMux HEAD {head} 与 manifest 固定提交 {project["revision"]} 不一致')
                continue
            directory = workspace / project['path']
            if not directory.is_dir():
                problems.append(f"{project['name']} 缺少目录 {directory}")
                continue
            code, head, stderr = _git(directory, 'rev-parse', 'HEAD')
            if code:
                problems.append(f"{project['name']} 不是 git 仓库或无法读取 HEAD：{stderr}")
                continue
            if head != project['revision']:
                problems.append(f"{project['name']} HEAD {head} 与 manifest 固定提交 {project['revision']} 不一致")
            code, status, _ = _git(directory, 'status', '--porcelain', '--untracked-files=all')
            if code or status:
                problems.append(f"{project['name']} 工作树有未提交改动" + (f'：{status.splitlines()[0]}' if status else ''))
        if problems:
            raise BaselineError('工作区基线校验失败：' + '；'.join(problems))
        return info
    for project in info['projects']:
        directory = workspace / project['path']
        if not directory.is_dir():
            problems.append(f"{project['name']} 缺少目录 {directory}")
            continue
        code, head, stderr = _git(directory, 'rev-parse', 'HEAD')
        if code:
            problems.append(f"{project['name']} 不是 git 仓库或无法读取 HEAD：{stderr}")
            continue
        if head != project['revision']:
            problems.append(f"{project['name']} HEAD {head} 与 manifest 固定提交 {project['revision']} 不一致")
        code, status, _ = _git(directory, 'status', '--porcelain', '--untracked-files=all')
        if code or status:
            problems.append(f"{project['name']} 工作树有未提交改动" + (f'：{status.splitlines()[0]}' if status else ''))
    main = Path(main_root).resolve()
    if info.get('main') and main != (workspace / info['main']).resolve():
        problems.append(f'当前主仓 {main} 与工作区 manifest 路径 {info["main"]} 不一致')
    problems.extend(copyfile_problems(info))
    if problems:
        raise BaselineError('工作区基线校验失败：' + '；'.join(problems))
    return info
