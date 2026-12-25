"""插件源解析、pack 声明、仓库边界与真实插件打包契约。"""
import ast
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import plugin_fetch  # noqa: E402
import plugin_pack  # noqa: E402
import plugin_sources  # noqa: E402
from plugin_sources import PluginSourceMissing, plugin_dir  # noqa: E402


def _git(directory, *args):
    result = subprocess.run(['git', *args], cwd=directory, text=True, encoding='utf-8', capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


def _make_repo(directory, files):
    directory.mkdir(parents=True, exist_ok=True)
    _git(directory, 'init', '-q', '-b', 'master')
    _git(directory, 'config', 'user.name', 'Fixture')
    _git(directory, 'config', 'user.email', 'fixture@example.invalid')
    for name, content in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding='utf-8')
    _git(directory, 'add', '-A')
    _git(directory, 'commit', '-q', '-m', 'fixture')
    return _git(directory, 'rev-parse', 'HEAD')


def _manifest_fixture(base, names=('usb-relay',)):
    """构造本地 manifest 仓与插件仓，返回 (manifest_url, plugin_commits)。"""
    commits = {}
    repos = base / 'repos'
    for identifier in names:
        commits[identifier] = _make_repo(repos / ('devmux-plugin-' + identifier), {
            'manifest.json': json.dumps({'id': identifier, 'name': identifier,
                                         'version': '9.9.9', 'apiVersion': 1}) + '\n'})
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<manifest>',
             f'  <remote name="local" fetch="{repos.as_uri()}" />',
             '  <default revision="master" remote="local" sync-j="4" />',
             f'  <project name="DevMux" path="DevMux" revision="{"a" * 40}" />']
    for identifier in names:
        lines.append(f'  <project name="devmux-plugin-{identifier}" path="plugins/{identifier}" '
                     f'revision="{commits[identifier]}" />')
    lines.append('</manifest>')
    _make_repo(base / 'manifest', {'default.xml': '\n'.join(lines) + '\n'})
    return (base / 'manifest').as_uri(), commits


def _write_manifest(directory, identifier):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'manifest.json').write_text(json.dumps({
        'id': identifier, 'name': identifier, 'version': '1.0.0', 'apiVersion': 1,
        'backend': 'main.py', 'frontend': 'index.html'}), encoding='utf-8')
    (directory / 'main.py').write_text('from plugin_sdk import Plugin\n\ndef create_plugin(root):\n    return Plugin(root)\n',
                                       encoding='utf-8')
    (directory / 'index.html').write_text('<!doctype html><html><body>ok</body></html>', encoding='utf-8')


class PluginSourceTests(unittest.TestCase):
    def test_missing_official_plugin_reports_paths_and_sync_hint(self):
        with tempfile.TemporaryDirectory() as temp:
            empty = Path(temp) / 'main'
            empty.mkdir()
            original_root = plugin_sources.ROOT
            env = plugin_sources.os.environ.pop(plugin_sources.ENV_ROOT, None)
            plugin_sources.ROOT = empty
            try:
                with self.assertRaises(PluginSourceMissing) as caught:
                    plugin_sources.plugin_dir('usb-relay')
                message = str(caught.exception)
                self.assertIn('usb-relay', message)
                self.assertIn('repo sync', message)
                self.assertIn('已搜索', message)
                with self.assertRaises(PluginSourceMissing):
                    plugin_sources.official_plugin_dirs()
            finally:
                plugin_sources.ROOT = original_root
                if env is not None:
                    plugin_sources.os.environ[plugin_sources.ENV_ROOT] = env

    def test_resolution_priority_env_then_sibling_then_local(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            main = base / 'DevMux'
            main.mkdir()
            sibling = base / 'plugins' / 'usb-relay'
            local = main / 'plugins' / 'usb-relay'
            override = base / 'override' / 'usb-relay'
            _write_manifest(sibling, 'usb-relay')
            _write_manifest(local, 'usb-relay')
            _write_manifest(override, 'usb-relay')
            original_root = plugin_sources.ROOT
            previous_env = plugin_sources.os.environ.get(plugin_sources.ENV_ROOT)
            plugin_sources.ROOT = main
            try:
                plugin_sources.os.environ[plugin_sources.ENV_ROOT] = str(base / 'override')
                self.assertEqual(plugin_sources.plugin_dir('usb-relay'), override.resolve())
                plugin_sources.os.environ.pop(plugin_sources.ENV_ROOT)
                self.assertEqual(plugin_sources.plugin_dir('usb-relay'), sibling.resolve())
                sibling.joinpath('manifest.json').unlink()
                self.assertEqual(plugin_sources.plugin_dir('usb-relay'), local.resolve())
            finally:
                plugin_sources.ROOT = original_root
                if previous_env is None:
                    plugin_sources.os.environ.pop(plugin_sources.ENV_ROOT, None)
                else:
                    plugin_sources.os.environ[plugin_sources.ENV_ROOT] = previous_env


    def test_lock_materializes_manifest_pinned_plugin_into_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            manifest_url, commits = _manifest_fixture(base)
            main = base / 'DevMux'
            main.mkdir()
            (main / 'plugins.lock.json').write_text(json.dumps({
                'manifestUrl': manifest_url, 'manifestRevision': 'master'}), encoding='utf-8')
            original_root = plugin_sources.ROOT
            previous_env = plugin_sources.os.environ.pop(plugin_sources.ENV_ROOT, None)
            plugin_sources.ROOT = main
            try:
                resolved = plugin_sources.plugin_dir('usb-relay')
                self.assertEqual(resolved, (main / '.plugins' / 'usb-relay').resolve())
                self.assertEqual(_git(resolved, 'rev-parse', 'HEAD'), commits['usb-relay'])
                again = plugin_sources.plugin_dir('usb-relay')
                self.assertEqual(again, resolved)
            finally:
                plugin_sources.ROOT = original_root
                if previous_env is not None:
                    plugin_sources.os.environ[plugin_sources.ENV_ROOT] = previous_env

    def test_lock_fetch_failure_reports_manifest_error(self):
        with tempfile.TemporaryDirectory() as temp:
            main = Path(temp) / 'DevMux'
            main.mkdir()
            missing = (Path(temp) / 'missing-manifest').as_uri()
            (main / 'plugins.lock.json').write_text(json.dumps({
                'manifestUrl': missing, 'manifestRevision': 'master'}), encoding='utf-8')
            original_root = plugin_sources.ROOT
            previous_env = plugin_sources.os.environ.pop(plugin_sources.ENV_ROOT, None)
            plugin_sources.ROOT = main
            try:
                with self.assertRaises(PluginSourceMissing) as caught:
                    plugin_sources.plugin_dir('usb-relay')
                message = str(caught.exception)
                self.assertIn('plugins.lock.json', message)
                self.assertIn('DEVMUX_PLUGINS_ROOT', message)
            finally:
                plugin_sources.ROOT = original_root
                if previous_env is not None:
                    plugin_sources.os.environ[plugin_sources.ENV_ROOT] = previous_env

    def test_fetch_entries_follow_manifest_projects(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            manifest_url, commits = _manifest_fixture(base, ('usb-relay', 'db-flash'))
            main = base / 'DevMux'
            main.mkdir()
            (main / 'plugins.lock.json').write_text(json.dumps({
                'manifestUrl': manifest_url, 'manifestRevision': 'master'}), encoding='utf-8')
            entries = plugin_fetch.plugin_entries(main)
            self.assertEqual(set(entries), {'usb-relay', 'db-flash'})
            self.assertEqual(entries['usb-relay']['revision'], commits['usb-relay'])
            self.assertEqual(entries['db-flash']['name'], 'devmux-plugin-db-flash')


class PackSpecTests(unittest.TestCase):
    def _plugin(self, root, pack_spec):
        _write_manifest(root, 'demo')
        (root / 'tools').mkdir()
        (root / 'tools' / 'build.py').write_text(
            'from pathlib import Path\n'
            'out = Path("build") / "generated.bin"\n'
            'out.parent.mkdir(parents=True, exist_ok=True)\n'
            'out.write_bytes(b"built")\n', encoding='utf-8')
        manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
        manifest['pack'] = pack_spec
        (root / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')

    def test_pack_build_and_assets_are_applied(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'plugin'
            self._plugin(root, {'build': 'tools/build.py',
                               'assets': {'native/generated.bin': 'build/generated.bin'}})
            package = plugin_pack.pack(root, Path(temp) / 'out.dmp')
            with zipfile.ZipFile(package) as archive:
                self.assertEqual(archive.read('native/generated.bin'), b'built')
                self.assertIn('manifest.json', archive.namelist())

    def test_pack_build_failure_raises(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'plugin'
            _write_manifest(root, 'demo')
            (root / 'tools').mkdir()
            (root / 'tools' / 'build.py').write_text('import sys\nsys.exit(3)\n', encoding='utf-8')
            manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
            manifest['pack'] = {'build': 'tools/build.py'}
            (root / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
            with self.assertRaises(RuntimeError) as caught:
                plugin_pack.pack(root, Path(temp) / 'out.dmp')
            self.assertIn('build.py', str(caught.exception))

    def test_pack_rejects_escape_and_missing_asset(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'plugin'
            _write_manifest(root, 'demo')
            for spec in ({'build': '../escape.py'}, {'assets': {'../x': 'main.py'}},
                         {'assets': {'a.bin': '../outside.bin'}}, {'unknown': 1}):
                manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
                manifest['pack'] = spec
                (root / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
                with self.assertRaises(ValueError):
                    plugin_pack.pack_spec(root, manifest)
            self._plugin(root, {'assets': {'native/missing.bin': 'build/none.bin'}})
            with self.assertRaises(ValueError):
                plugin_pack.pack(root, Path(temp) / 'out.dmp')

    def test_pack_rejects_asset_target_conflict(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'plugin'
            self._plugin(root, {'assets': {'main.py': 'main.py'}})
            with self.assertRaises(ValueError):
                plugin_pack.pack(root, Path(temp) / 'out.dmp')


class OfficialPluginContractTests(unittest.TestCase):
    def test_usb_relay_packs_native_assets_via_manifest(self):
        source = plugin_dir('usb-relay')
        manifest = json.loads((source / 'manifest.json').read_text(encoding='utf-8-sig'))
        self.assertEqual(manifest['version'], '1.0.2')
        self.assertEqual(manifest['pack']['build'], 'tools/build_native.py')
        with tempfile.TemporaryDirectory() as temp:
            package = plugin_pack.pack(source, Path(temp) / 'usb-relay.dmp')
            with zipfile.ZipFile(package) as archive:
                names = set(archive.namelist())
            self.assertIn('native/RelayProbe.exe', names)
            self.assertIn('native/usb_relay_device.dll', names)
        main = plugin_sources.ROOT
        pack_text = (main / 'plugin_pack.py').read_text(encoding='utf-8')
        self.assertNotIn("manifest['id'] == 'usb-relay'", pack_text)
        self.assertNotIn('relay_probe_build', (main / 'plugin_pack.py').read_text(encoding='utf-8'))
        self.assertNotIn('relay.relay_probe_build', (main / 'build.spec').read_text(encoding='utf-8'))

    def test_plugin_runtime_imports_stay_inside_sdk_and_stdlib_boundary(self):
        stdlib = set(sys.stdlib_module_names) | {'__future__'}
        # 插件已登记的第三方运行期依赖（宿主冻结包或插件辅助进程提供），新增依赖需显式登记。
        third_party = {'usb', 'crcmod', 'websockets', 'mijiaAPI', 'qrcode', 'requests'}
        host_internals = {'crash_diagnostics', 'windows_executor', 'pty_host', 'plugin_pack', 'plugin_manager',
                          'plugin_host', 'plugin_assets', 'adb_worker', 'extension_tools', 'server'}
        for identifier, directory in plugin_sources.official_plugin_dirs().items():
            local_modules = {path.stem for path in directory.glob('*.py')}
            for path in sorted(directory.rglob('*.py')):
                relative = path.relative_to(directory)
                if any(part in ('tests', 'tools', '__pycache__', 'build') for part in relative.parts):
                    continue
                text = path.read_text(encoding='utf-8-sig')
                if identifier == 'usb-relay' and path.name == 'usb_relay.py':
                    self.assertNotIn('crash_diagnostics', text)
                if identifier == 'db-flash' and path.name == 'db_flash_preview.py':
                    self.assertIn('DEVMUX_MAIN_ROOT', text)
                    self.assertNotIn('sys.path.insert(0, str(ROOT.parents[1]))', text)
                tree = ast.parse(text, filename=str(path))
                for node in ast.walk(tree):
                    names = []
                    if isinstance(node, ast.Import):
                        names = [alias.name.split('.')[0] for alias in node.names]
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        names = [node.module.split('.')[0]]
                    for name in names:
                        preview_exception = identifier == 'db-flash' and path.name == 'db_flash_preview.py'
                        if not (preview_exception and name == 'plugin_assets'):
                            self.assertNotIn(name, host_internals,
                                             f'{identifier}/{relative} 依赖主仓内部模块 {name}')
                        allowed = set(stdlib) | set(local_modules) | set(third_party) | {'plugin_sdk'}
                        if preview_exception:
                            allowed.add('plugin_assets')  # 开发预览工具与打包共用内联逻辑
                        self.assertIn(name, allowed, f'{identifier}/{relative} 越界导入 {name}')


def run():
    return unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])).wasSuccessful()


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
