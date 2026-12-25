"""Check actual staged packages and hashes, without building a second executable."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import release_bundle  # noqa: E402
from release_plugins import OFFICIAL_PLUGINS  # noqa: E402
import workspace_baseline  # noqa: E402


def _git(cwd, *args):
    result = subprocess.run(['git', *args], cwd=cwd, text=True, encoding='utf-8', capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


def _make_repo(directory, files, message='init', branch='master'):
    directory.mkdir(parents=True, exist_ok=True)
    _git(directory, 'init', '-q', '-b', branch)
    _git(directory, 'config', 'user.name', 'Fixture')
    _git(directory, 'config', 'user.email', 'fixture@example.invalid')
    for name, content in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
    _git(directory, 'add', '-A')
    _git(directory, 'commit', '-q', '-m', message)
    return _git(directory, 'rev-parse', 'HEAD')


def _make_workspace(base, tag='v3.3.5-plugin.1', dirty_plugin=None, mismatch_plugin=None):
    """创建临时工作区夹具：DevMux + 四个插件仓 + manifest 仓与基线文件。"""
    main = base / 'DevMux'
    main_commit = _make_repo(main, {'app_version.py': "APP_VERSION = '3.3.5'\n"})
    plugin_commits = {}
    for identifier in OFFICIAL_PLUGINS:
        directory = base / 'plugins' / identifier
        commit = _make_repo(directory, {'manifest.json': json.dumps({'id': identifier, 'name': identifier,
                                                                      'version': '1.0.1', 'apiVersion': 1}) + '\n'})
        plugin_commits[identifier] = commit
    if dirty_plugin:
        (base / 'plugins' / dirty_plugin / 'untracked.txt').write_text('dirty', encoding='utf-8')
    revisions = dict(plugin_commits)
    if mismatch_plugin:
        revisions[mismatch_plugin] = '0' * 40
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<manifest>',
             '  <remote name="github" fetch="https://github.com/CuriousMuggles" />',
             '  <default revision="master" remote="github" sync-j="4" />',
             f'  <project name="DevMux" path="DevMux" revision="{main_commit}" />']
    for identifier in OFFICIAL_PLUGINS:
        lines.append(f'  <project name="devmux-plugin-{identifier}" path="plugins/{identifier}" '
                     f'revision="{revisions[identifier]}" />')
    lines.append('</manifest>')
    xml = '\n'.join(lines) + '\n'
    manifest_source = base / 'manifest-source'
    manifest_commit = _make_repo(manifest_source, {'default.xml': xml}, message='baseline')
    _git(manifest_source, 'tag', tag)
    baseline_dir = base / '.baseline'
    baseline_dir.mkdir()
    _git(base, 'clone', '-q', '--bare', str(manifest_source), str(baseline_dir / 'manifest.git'))
    (baseline_dir / 'default.xml').write_text(xml, encoding='utf-8')
    (baseline_dir / 'state.json').write_text(json.dumps({
        'url': manifest_source.as_uri(), 'revision': tag, 'commit': manifest_commit,
        'manifest': 'default.xml'}), encoding='utf-8')
    return {'root': base, 'main': main, 'main_commit': main_commit, 'plugin_commits': plugin_commits,
            'manifest_commit': manifest_commit, 'tag': tag}


class ReleaseBundleTests(unittest.TestCase):
    def test_delivery_allowlist_packages_and_checksums(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            binary = root / 'DevMux.exe'
            binary.write_bytes(b'fixture-binary')
            output = root / 'delivery'
            info = {'commit':'a'*40, 'status':'candidate', 'dirty':True}
            release_bundle.stage_delivery(output, binary, info)
            self.assertEqual(json.loads((output / 'BUILD-INFO.json').read_text(encoding='utf-8')), info)
            identifiers = set()
            for path in (output / 'plugin').glob('*.dmp'):
                with zipfile.ZipFile(path) as archive:
                    manifest = json.loads(archive.read('manifest.json'))
                identifiers.add(manifest['id'])
                self.assertEqual(path.name, manifest['id'] + '-' + manifest['version'] + '.dmp')
            self.assertEqual(identifiers, set(OFFICIAL_PLUGINS))
            listed = set()
            for line in (output / 'SHA256SUMS.txt').read_text(encoding='utf-8').splitlines():
                expected, name = line.split('  ', 1)
                self.assertEqual(hashlib.sha256((output / name).read_bytes()).hexdigest(), expected)
                listed.add(name)
            actual = {p.relative_to(output).as_posix() for p in output.rglob('*') if p.is_file()}
            self.assertEqual(listed, actual - {'SHA256SUMS.txt'})
            self.assertFalse(any('devmux-data' in name or '.log' in name for name in actual))
            self.assertTrue({'README.md','使用说明.md','开发者说明.md','DevMux.exe'} <= actual)

    def test_source_hashes_exclude_runtime_and_build_output(self):
        hashes = release_bundle.source_hashes()
        self.assertIn('agent_api.py', hashes)
        self.assertFalse(any(name.startswith(('dist/', 'build/', 'devmux-data/')) for name in hashes))

    def test_sync_runtime_docs_mirrors_whole_set_and_prunes_stale(self):
        """dist/ 要与发布包同一份文档集：缺的补上、旧的清掉、用户文件不动。"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = root / 'dist'
            (runtime / 'docs').mkdir(parents=True)
            (root / 'doc-a.md').write_text('new a', encoding='utf-8')
            (root / 'doc-b.md').write_text('new b', encoding='utf-8')
            (root / 'docs' / 'sub').mkdir(parents=True)
            (root / 'docs' / 'sub' / 'doc-c.md').write_text('new c', encoding='utf-8')
            (runtime / 'doc-a.md').write_text('stale a', encoding='utf-8')   # 过期 → 覆盖
            (runtime / 'docs' / 'releasing.md').write_text('old', encoding='utf-8')  # 降为内部 → 删除
            (runtime / 'user-note.txt').write_text('keep', encoding='utf-8')  # 用户文件 → 保留
            originals = (release_bundle.ROOT, release_bundle.DOCUMENTS, release_bundle.STALE_RUNTIME_DOCS)
            release_bundle.ROOT = root
            release_bundle.DOCUMENTS = ('doc-a.md', 'doc-b.md', 'docs/sub/doc-c.md')
            release_bundle.STALE_RUNTIME_DOCS = ('docs/releasing.md',)
            try:
                report = release_bundle.sync_runtime_docs()
                self.assertEqual(sorted(report['updated']),
                                 ['doc-a.md', 'doc-b.md', 'docs/sub/doc-c.md'])
                self.assertEqual(report['removed'], ['docs/releasing.md'])
                self.assertEqual(report['problems'], [])
                self.assertEqual((runtime / 'doc-a.md').read_text(encoding='utf-8'), 'new a')
                self.assertTrue((runtime / 'docs' / 'sub' / 'doc-c.md').is_file())
                self.assertFalse((runtime / 'docs' / 'releasing.md').exists())
                self.assertEqual((runtime / 'user-note.txt').read_text(encoding='utf-8'), 'keep')
                again = release_bundle.sync_runtime_docs()
                self.assertEqual((again['updated'], again['removed']), ([], []))  # 幂等
            finally:
                (release_bundle.ROOT, release_bundle.DOCUMENTS,
                 release_bundle.STALE_RUNTIME_DOCS) = originals

    def test_verify_runtime_flags_missing_docs_and_plugins(self):
        """dist/ 自洽性：缺文档、缺官方插件包都要报出来，齐全时为零问题。"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = root / 'dist'
            runtime.mkdir()
            originals = (release_bundle.ROOT, release_bundle.DOCUMENTS)
            release_bundle.ROOT = root
            release_bundle.DOCUMENTS = ('doc-a.md',)
            try:
                problems = release_bundle.verify_runtime()
                self.assertTrue(any('doc-a.md' in item for item in problems))
                self.assertTrue(any('usb-relay' in item for item in problems))
                (root / 'doc-a.md').write_text('a', encoding='utf-8')
                (runtime / 'doc-a.md').write_text('a', encoding='utf-8')
                (runtime / 'plugin').mkdir()
                for identifier in release_bundle.OFFICIAL_PLUGINS:
                    (runtime / 'plugin' / (identifier + '-1.0.0.dmp')).write_bytes(b'x')
                self.assertEqual(release_bundle.verify_runtime(), [])
            finally:
                release_bundle.ROOT, release_bundle.DOCUMENTS = originals

    def test_resolve_release_tag_prefers_full_then_latest_plugin_sequence(self):
        self.assertEqual(release_bundle.resolve_release_tag(['v3.3.5']), ('v3.3.5', 'app'))
        self.assertEqual(release_bundle.resolve_release_tag(['v3.3.5-plugin.1', 'v3.3.5']), ('v3.3.5', 'app'))
        self.assertEqual(release_bundle.resolve_release_tag(['v3.3.5-plugin.1', 'v3.3.5-plugin.2']),
                         ('v3.3.5-plugin.2', 'plugins'))
        self.assertEqual(release_bundle.resolve_release_tag(['v3.3.4-plugin.9', 'v3.4.0', 'v3.3.5-plugin.x']),
                         ('', ''))

    def test_plugin_only_build_keeps_app_asset_and_manifest_version(self):
        version = release_bundle.APP_VERSION
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            previous = root / 'dist' / 'releases' / (version + '-fixture')
            previous.mkdir(parents=True)
            archive = previous / f'DevMux-{version}-windows.zip'
            archive.write_bytes(b'fixture zip')
            (previous / 'latest.json').write_text(json.dumps({
                'schema': 1, 'status': 'release', 'version': version, 'tag': 'v' + version,
                'assets': {'windows': {'name': archive.name, 'size': archive.stat().st_size,
                                       'sha256': hashlib.sha256(b'fixture zip').hexdigest(),
                                       'urls': ['https://example.invalid/old']}}}), encoding='utf-8')
            tag = f'v{version}-plugin.1'
            output = root / 'dist' / 'releases' / 'plugin-fixture'
            original_root = release_bundle.ROOT
            release_bundle.ROOT = root
            sources = {'usb-relay': {'version': '1.0.2', 'repository': 'devmux-plugin-usb-relay',
                                     'commit': 'd' * 40, 'dirty': False}}
            baseline = {'manifest': 'devmux-manifest', 'commit': 'e' * 40}
            try:
                with patch.object(release_bundle, 'plugin_sources_info', return_value=sources), \
                        patch.object(release_bundle, 'baseline_info', return_value=baseline):
                    release_bundle.build_plugins_only(output, tag, 'a' * 40, 'stamp')
            finally:
                release_bundle.ROOT = original_root
            info = json.loads((output / 'BUILD-INFO.json').read_text(encoding='utf-8'))
            self.assertEqual((info['kind'], info['status'], info['version'], info['tag']),
                             ('plugins', 'release', version, tag))
            self.assertEqual(info['pluginSources'], sources)
            self.assertEqual(info['baseline'], baseline)
            manifest = json.loads((output / 'latest.json').read_text(encoding='utf-8'))
            self.assertEqual((manifest['version'], manifest['tag'], manifest['status']),
                             (version, tag, 'release'))
            for entry in manifest['plugins'].values():
                self.assertTrue(all(tag in url for url in entry['urls']))
            windows = manifest['assets']['windows']
            self.assertEqual((windows['name'], windows['size'], windows['sha256']),
                             (archive.name, archive.stat().st_size,
                              hashlib.sha256(b'fixture zip').hexdigest()))
            self.assertTrue(all(f'/download/v{version}/' in url for url in windows['urls']))
            self.assertFalse(any(path.suffix in ('.exe', '.zip') for path in output.rglob('*')))
            listed = set((output / 'SHA256SUMS.txt').read_text(encoding='utf-8').splitlines())
            actual = {p.relative_to(output).as_posix() for p in output.rglob('*') if p.is_file()}
            self.assertEqual({line.split('  ', 1)[1] for line in listed}, actual - {'SHA256SUMS.txt'})

    def test_plugin_only_publish_verifies_tag_manifest_and_assets(self):
        import plugin_sources
        import release_publish
        version = release_bundle.APP_VERSION
        tag = f'v{version}-plugin.1'
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            fixture = _make_workspace(base, tag=tag)
            directory = base / 'publish-entry'
            (directory / 'delivery' / 'plugin').mkdir(parents=True)
            (directory / 'delivery' / 'plugin' / 'db-flash-9.9.9.dmp').write_bytes(b'dmp')
            sources = {identifier: {'version': '1.0.1', 'repository': 'devmux-plugin-' + identifier,
                                    'commit': commit, 'dirty': False}
                       for identifier, commit in fixture['plugin_commits'].items()}
            info = {'kind': 'plugins', 'status': 'release', 'dirty': False, 'commit': fixture['main_commit'],
                    'version': version, 'tag': tag,
                    'baseline': {'manifest': 'devmux-manifest', 'commit': fixture['manifest_commit']},
                    'pluginSources': sources}
            (directory / 'BUILD-INFO.json').write_text(json.dumps(info), encoding='utf-8')
            manifest = {'version': version, 'tag': tag, 'status': 'release',
                        'plugins': {'db-flash': {'file': 'db-flash-9.9.9.dmp', 'version': '9.9.9'}}}
            (directory / 'latest.json').write_text(json.dumps(manifest), encoding='utf-8')
            (directory / 'SHA256SUMS.txt').write_text('', encoding='utf-8')
            originals = (release_publish.ROOT, release_bundle.ROOT, plugin_sources.ROOT, plugin_sources.os.environ.get(plugin_sources.ENV_ROOT))
            release_publish.ROOT = release_bundle.ROOT = fixture['main']
            plugin_sources.ROOT = fixture['main']
            plugin_sources.os.environ.pop(plugin_sources.ENV_ROOT, None)
            try:
                result = release_publish.verify(directory)
                self.assertEqual(result, (version, tag, [
                    directory / 'latest.json', directory / 'BUILD-INFO.json',
                    directory / 'SHA256SUMS.txt', directory / 'delivery' / 'plugin' / 'db-flash-9.9.9.dmp'], 'plugins'))
                info['baseline']['commit'] = 'f' * 40
                (directory / 'BUILD-INFO.json').write_text(json.dumps(info), encoding='utf-8')
                with self.assertRaises(RuntimeError) as caught:
                    release_publish.verify(directory)
                self.assertIn('baseline', str(caught.exception))
                (directory / 'BUILD-INFO.json').write_text(json.dumps({**info, 'baseline': {
                    'manifest': 'devmux-manifest', 'commit': fixture['manifest_commit']}}), encoding='utf-8')
                manifest['tag'] = 'v' + version
                (directory / 'latest.json').write_text(json.dumps(manifest), encoding='utf-8')
                with self.assertRaises(RuntimeError):
                    release_publish.verify(directory)
            finally:
                release_publish.ROOT = originals[0]
                release_bundle.ROOT = originals[1]
                plugin_sources.ROOT = originals[2]
                if originals[3] is None:
                    plugin_sources.os.environ.pop(plugin_sources.ENV_ROOT, None)
                else:
                    plugin_sources.os.environ[plugin_sources.ENV_ROOT] = originals[3]
        notes = release_publish.release_body(tag, version, 'plugins', manifest['plugins'])
        self.assertIn('主程序版本保持 DevMux ' + version + ' 不变', notes)
        self.assertIn('db-flash 9.9.9', notes)

    def test_plugin_sources_info_records_git_and_directory_sources(self):
        import plugin_sources
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            fixture = _make_workspace(base)
            with patch.object(release_bundle, 'ROOT', fixture['main']), \
                    patch.object(plugin_sources, 'ROOT', fixture['main']):
                with patch.dict(plugin_sources.os.environ, {}, clear=False):
                    plugin_sources.os.environ.pop(plugin_sources.ENV_ROOT, None)
                    sources = release_bundle.plugin_sources_info()
            self.assertEqual(set(sources), set(OFFICIAL_PLUGINS))
            for identifier, entry in sources.items():
                self.assertEqual(entry['repository'], 'devmux-plugin-' + identifier)
                self.assertEqual(entry['commit'], fixture['plugin_commits'][identifier])
                self.assertFalse(entry['dirty'])
                self.assertEqual(entry['version'], '1.0.1')
            plain = base / 'plain-root'
            for identifier in OFFICIAL_PLUGINS:
                directory = plain / identifier
                directory.mkdir(parents=True)
                (directory / 'manifest.json').write_text(json.dumps({
                    'id': identifier, 'name': identifier, 'version': '2.0.0', 'apiVersion': 1}), encoding='utf-8')
            with patch.object(release_bundle, 'ROOT', fixture['main']), \
                    patch.object(plugin_sources, 'ROOT', fixture['main']), \
                    patch.dict(plugin_sources.os.environ, {plugin_sources.ENV_ROOT: str(plain)}):
                plain_sources = release_bundle.plugin_sources_info()
            for entry in plain_sources.values():
                self.assertIsNone(entry['repository'])
                self.assertIsNone(entry['commit'])
                self.assertTrue(entry['dirty'])
                self.assertEqual(entry['version'], '2.0.0')

    def test_release_workspace_validates_clean_heads_and_manifest(self):
        import plugin_sources
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            fixture = _make_workspace(base)
            with patch.object(plugin_sources, 'ROOT', fixture['main']), \
                    patch.object(release_bundle, 'ROOT', fixture['main']):
                workspace = release_bundle.release_workspace()
                self.assertEqual(workspace['kind'], 'baseline')
                self.assertIn(fixture['tag'], workspace_baseline.tags_at(workspace, workspace['commit']))
            dirty_base = base / 'dirty'
            fixture_dirty = _make_workspace(dirty_base, dirty_plugin='db-flash')
            with patch.object(plugin_sources, 'ROOT', fixture_dirty['main']), \
                    patch.object(release_bundle, 'ROOT', fixture_dirty['main']):
                with self.assertRaises(workspace_baseline.BaselineError) as caught:
                    release_bundle.release_workspace()
                self.assertIn('db-flash', str(caught.exception))
            mismatch_base = base / 'mismatch'
            fixture_mismatch = _make_workspace(mismatch_base, mismatch_plugin='mijia')
            with patch.object(plugin_sources, 'ROOT', fixture_mismatch['main']), \
                    patch.object(release_bundle, 'ROOT', fixture_mismatch['main']):
                with self.assertRaises(workspace_baseline.BaselineError) as caught:
                    release_bundle.release_workspace()
                self.assertIn('mijia', str(caught.exception))
            outside = base / 'isolated' / 'DevMux'
            outside.mkdir(parents=True)
            with self.assertRaises(workspace_baseline.BaselineError) as caught:
                workspace_baseline.load_workspace(outside)
            self.assertIn('工作区 manifest', str(caught.exception))

    def test_lock_workspace_validates_manifest_and_cached_plugins(self):
        import plugin_sources
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp) / 'single'
            manifest_source = Path(temp) / 'manifest-source'
            plugin_commits = {}
            for identifier in OFFICIAL_PLUGINS:
                plugin_commits[identifier] = _make_repo(base / '.plugins' / identifier, {
                    'manifest.json': json.dumps({'id': identifier, 'name': identifier,
                                                 'version': '1.0.1', 'apiVersion': 1}) + '\n'})
            main = base
            main_commit_files = {'app_version.py': "APP_VERSION = '3.3.5'\n", '.gitignore': '.plugins/\n'}
            _git(main, 'init', '-q', '-b', 'master')
            _git(main, 'config', 'user.name', 'Fixture')
            _git(main, 'config', 'user.email', 'fixture@example.invalid')
            for name, content in main_commit_files.items():
                path = main / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding='utf-8')
            (main / 'plugins.lock.json').write_text(json.dumps({
                'manifestUrl': manifest_source.as_uri(), 'manifestRevision': 'master'}), encoding='utf-8')
            _git(main, 'add', 'app_version.py', 'plugins.lock.json', '.gitignore')
            _git(main, 'commit', '-q', '-m', 'main')
            main_commit = _git(main, 'rev-parse', 'HEAD')
            lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<manifest>',
                     '  <remote name="github" fetch="https://github.com/CuriousMuggles" />',
                     '  <default revision="master" remote="github" sync-j="4" />',
                     f'  <project name="DevMux" path="DevMux" revision="{main_commit}" />']
            for identifier in OFFICIAL_PLUGINS:
                lines.append(f'  <project name="devmux-plugin-{identifier}" path="plugins/{identifier}" '
                             f'revision="{plugin_commits[identifier]}" />')
            lines.append('</manifest>')
            _make_repo(manifest_source, {'default.xml': '\n'.join(lines) + '\n'})
            _git(manifest_source, 'tag', 'v3.3.5-plugin.1')
            originals = (release_bundle.ROOT, plugin_sources.ROOT,
                         plugin_sources.os.environ.get(plugin_sources.ENV_ROOT))
            release_bundle.ROOT = main
            plugin_sources.ROOT = main
            plugin_sources.os.environ.pop(plugin_sources.ENV_ROOT, None)
            try:
                workspace = release_bundle.release_workspace()
                self.assertEqual(workspace['kind'], 'lock')
                self.assertIn('v3.3.5-plugin.1',
                              workspace_baseline.tags_at(workspace, workspace['commit']))
                sources = release_bundle.plugin_sources_info()
                self.assertEqual(sources['mijia']['commit'], plugin_commits['mijia'])
                self.assertEqual(release_bundle.baseline_info()['commit'], workspace['commit'])
                mismatched = base / '.plugins' / 'mijia'
                (mismatched / 'extra.txt').write_text('moved', encoding='utf-8')
                _git(mismatched, 'add', 'extra.txt')
                _git(mismatched, 'commit', '-q', '-m', 'moved')
                with self.assertRaises(workspace_baseline.BaselineError) as caught:
                    release_bundle.release_workspace()
                self.assertIn('mijia', str(caught.exception))
            finally:
                release_bundle.ROOT = originals[0]
                plugin_sources.ROOT = originals[1]
                if originals[2] is None:
                    plugin_sources.os.environ.pop(plugin_sources.ENV_ROOT, None)
                else:
                    plugin_sources.os.environ[plugin_sources.ENV_ROOT] = originals[2]

    def test_sync_runtime_docs_skips_when_runtime_dir_missing(self):
        originals = release_bundle.ROOT
        with tempfile.TemporaryDirectory() as temp:
            release_bundle.ROOT = Path(temp)
            try:
                self.assertEqual(release_bundle.sync_runtime_docs()['updated'], [])
            finally:
                release_bundle.ROOT = originals


def run():
    import sys
    return unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])).wasSuccessful()
