"""按 devmux-manifest 的 default.xml 同步工作区。

Windows 没有创建符号链接的权限时 git-repo 无法初始化，本脚本消费同一份 manifest
（格式完全兼容），把主仓与四个插件仓同步到固定提交，工作区标记为 <workspace>/.baseline。

用法：
  python tools/sync_baseline.py --manifest-url <URL|路径> --revision <tag|branch|SHA> --workspace <目录>
  python tools/sync_baseline.py --manifest-url file:///D:/path/to/manifest --revision v3.3.5-plugin.1

测试或离线镜像可用 --remote-root 指定本地仓库根目录（按仓库名查找）。
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

TOOLS_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOLS_ROOT))

import workspace_baseline  # noqa: E402

DEFAULT_MANIFEST = 'https://github.com/CuriousMuggles/devmux-manifest.git'


def git(cwd, *args, git_dir=None, retries=4):
    command = ['git']
    if git_dir:
        command += ['--git-dir', str(git_dir)]
    command += [*args]
    last = None
    for attempt in range(retries):
        result = subprocess.run(command, cwd=None if git_dir else cwd, text=True, encoding='utf-8',
                                capture_output=True)
        if result.returncode == 0:
            return result.stdout.strip()
        last = (result.stderr or result.stdout).strip()
        if attempt + 1 < retries:
            time.sleep(2 + attempt)
    raise RuntimeError('git ' + ' '.join(args) + ' 失败: ' + str(last))


def _url_for(workspace, url, remote_root):
    if not remote_root:
        return url
    name = url.rstrip('/').rsplit('/', 1)[-1]
    if name.endswith('.git'):
        name = name[:-4]
    for candidate in (Path(remote_root) / name, Path(remote_root) / (name + '.git')):
        if candidate.exists():
            return candidate.resolve().as_uri()
    return url


def sync_project(workspace, project, remote_root):
    directory = workspace / project['path']
    url = _url_for(workspace, project['url'], remote_root)
    revision = project['revision']
    if not (directory / '.git').exists():
        directory.mkdir(parents=True, exist_ok=True)
        git(directory, 'init', '-q')
    remotes = git(directory, 'remote').splitlines()
    if 'origin' in remotes:
        git(directory, 'remote', 'set-url', 'origin', url)
    else:
        git(directory, 'remote', 'add', 'origin', url)
    try:
        git(directory, 'fetch', '--quiet', 'origin', revision)
    except RuntimeError:
        git(directory, 'fetch', '--quiet', 'origin', '+refs/heads/*:refs/remotes/origin/*',
            '+refs/tags/*:refs/tags/*')
        git(directory, 'fetch', '--quiet', 'origin', revision)
    git(directory, 'checkout', '--quiet', '--detach', revision)
    print(f'  {project["name"]}: {revision[:12]} -> {directory}')


def sync_copyfiles(workspace, copyfiles):
    for entry in copyfiles:
        source = workspace / entry['project'] / entry['src']
        dest = workspace / entry['dest']
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(source.read_text(encoding='utf-8-sig'), encoding='utf-8')
        print(f'  copyfile: {entry["project"]}/{entry["src"]} -> {entry["dest"]}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest-url', default=os.environ.get('DEVMUX_MANIFEST_URL', DEFAULT_MANIFEST))
    parser.add_argument('--revision', default='master')
    parser.add_argument('--workspace', default=str(TOOLS_ROOT.parent))
    parser.add_argument('--remote-root', default=os.environ.get('DEVMUX_MANIFEST_REMOTE_ROOT', ''))
    parser.add_argument('--only-checkout', action='store_true', help='复用已有 .baseline/manifest.git，不联网刷新')
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    baseline = workspace / '.baseline'
    manifest_git = baseline / 'manifest.git'
    workspace.mkdir(parents=True, exist_ok=True)
    baseline.mkdir(parents=True, exist_ok=True)
    if not (manifest_git / 'HEAD').exists():
        git(workspace, 'clone', '--quiet', '--bare', args.manifest_url, str(manifest_git))
    elif not args.only_checkout:
        git(workspace, 'fetch', '--quiet', args.manifest_url,
            '+refs/heads/*:refs/heads/*', '+refs/tags/*:refs/tags/*', git_dir=manifest_git)
    commit = git(workspace, 'rev-parse', f'{args.revision}^{{commit}}', git_dir=manifest_git)
    text = git(workspace, 'show', f'{commit}:{workspace_baseline.MANIFEST_NAME}', git_dir=manifest_git)
    (baseline / workspace_baseline.MANIFEST_NAME).write_text(text + '\n', encoding='utf-8')
    state = {'url': args.manifest_url, 'revision': args.revision, 'commit': commit,
             'manifest': workspace_baseline.MANIFEST_NAME}
    (baseline / 'state.json').write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    projects = workspace_baseline.parse_manifest(text, base_dir=workspace)
    copyfiles = workspace_baseline.parse_copyfiles(text)
    print(f'manifest {args.revision} = {commit[:12]}，共 {len(projects)} 个仓库：')
    for project in projects:
        sync_project(workspace, project, args.remote_root)
    sync_copyfiles(workspace, copyfiles)
    return 0


if __name__ == '__main__':
    sys.exit(main())
