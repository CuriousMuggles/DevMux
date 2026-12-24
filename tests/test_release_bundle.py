"""Check actual staged packages and hashes, without building a second executable."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import release_bundle
from release_plugins import OFFICIAL_PLUGINS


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
            try:
                release_bundle.build_plugins_only(output, tag, 'a' * 40, 'stamp')
            finally:
                release_bundle.ROOT = original_root
            info = json.loads((output / 'BUILD-INFO.json').read_text(encoding='utf-8'))
            self.assertEqual((info['kind'], info['status'], info['version'], info['tag']),
                             ('plugins', 'release', version, tag))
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
        import release_publish
        version = release_bundle.APP_VERSION
        tag = f'v{version}-plugin.1'
        head = 'b' * 40
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / 'delivery' / 'plugin').mkdir(parents=True)
            (directory / 'delivery' / 'plugin' / 'db-flash-9.9.9.dmp').write_bytes(b'dmp')
            (directory / 'BUILD-INFO.json').write_text(json.dumps({
                'kind': 'plugins', 'status': 'release', 'dirty': False, 'commit': head,
                'version': version, 'tag': tag}), encoding='utf-8')
            manifest = {'version': version, 'tag': tag, 'status': 'release',
                        'plugins': {'db-flash': {'file': 'db-flash-9.9.9.dmp', 'version': '9.9.9'}}}
            (directory / 'latest.json').write_text(json.dumps(manifest), encoding='utf-8')
            (directory / 'SHA256SUMS.txt').write_text('', encoding='utf-8')
            original_git = release_publish.git
            release_publish.git = lambda *args, capture=False: head
            try:
                result = release_publish.verify(directory)
                self.assertEqual(result, (version, tag, [
                    directory / 'latest.json', directory / 'BUILD-INFO.json',
                    directory / 'SHA256SUMS.txt', directory / 'delivery' / 'plugin' / 'db-flash-9.9.9.dmp'], 'plugins'))
                manifest['tag'] = 'v' + version
                (directory / 'latest.json').write_text(json.dumps(manifest), encoding='utf-8')
                with self.assertRaises(RuntimeError):
                    release_publish.verify(directory)
            finally:
                release_publish.git = original_git
        notes = release_publish.release_body(tag, version, 'plugins', manifest['plugins'])
        self.assertIn('主程序版本保持 DevMux ' + version + ' 不变', notes)
        self.assertIn('db-flash 9.9.9', notes)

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
