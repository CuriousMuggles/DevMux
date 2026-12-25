"""跨仓门禁：插件测试入口串联、失败传播与主仓测试组清单。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _fake_plugin(root, identifier, exit_code):
    directory = root / identifier
    tests = directory / 'tests'
    tests.mkdir(parents=True, exist_ok=True)
    (directory / 'manifest.json').write_text(json.dumps({'id': identifier, 'name': identifier,
                                                           'version': '1.0.0', 'apiVersion': 1}), encoding='utf-8')
    (tests / 'run_all.py').write_text(
        'import sys\nprint("fake plugin test")\nsys.exit(%d)\n' % exit_code, encoding='utf-8')


class WorkspaceGateTests(unittest.TestCase):
    def _run_gate(self, plugins_root):
        env = {**os.environ, 'DEVMUX_PLUGINS_ROOT': str(plugins_root)}
        return subprocess.run([sys.executable, str(ROOT / 'tools' / 'workspace_gate.py'), '--only-plugins'],
                              cwd=ROOT, env=env, text=True, encoding='utf-8', capture_output=True)

    def test_plugins_pass_and_failure_propagates(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for identifier in ('usb-relay', 'db-flash', 'mijia', 'ebpf'):
                _fake_plugin(root, identifier, 0)
            passed = self._run_gate(root)
            self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
            self.assertIn('门禁全部通过', passed.stdout)
            _fake_plugin(root, 'ebpf', 2)
            failed = self._run_gate(root)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn('ebpf', failed.stderr)

    def test_missing_plugin_manifest_or_runner_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for identifier in ('usb-relay', 'db-flash', 'mijia'):
                _fake_plugin(root, identifier, 0)
            (root / 'ebpf').mkdir()
            (root / 'ebpf' / 'manifest.json').write_text('{"id":"ebpf"}', encoding='utf-8')
            result = self._run_gate(root)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('ebpf', result.stderr)

    def test_repo_manifest_include_wrapper_is_resolved(self):
        import workspace_baseline
        sha = 'a' * 40
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            manifests = workspace / '.repo' / 'manifests'
            manifests.mkdir(parents=True)
            (workspace / '.repo' / 'manifest.xml').write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<manifest>\n  <include name="default.xml" />\n</manifest>\n', encoding='utf-8')
            (manifests / 'default.xml').write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<manifest>\n'
                '  <remote name="github" fetch="https://example.invalid" />\n'
                '  <default revision="master" remote="github" />\n'
                f'  <project name="DevMux" path="DevMux" revision="{sha}" />\n'
                '</manifest>\n', encoding='utf-8')
            (workspace / 'DevMux').mkdir()
            info = workspace_baseline.load_workspace(workspace / 'DevMux')
            self.assertEqual(info['kind'], 'repo')
            self.assertEqual(info['projects'][0]['revision'], sha)
            self.assertEqual(Path(info['manifest']).resolve(), (manifests / 'default.xml').resolve())

    def test_parse_copyfiles_rejects_unsafe_paths(self):
        import workspace_baseline
        manifest = (
            '<?xml version="1.0" encoding="UTF-8"?>\n<manifest>\n'
            f'  <project name="DevMux" path="DevMux" revision="{"a" * 40}">\n'
            '    <copyfile src="workspace-AGENTS.md" dest="AGENTS.md" />\n'
            '  </project>\n'
            '</manifest>\n')
        self.assertEqual(workspace_baseline.parse_copyfiles(manifest),
                         [{'project': 'DevMux', 'src': 'workspace-AGENTS.md', 'dest': 'AGENTS.md'}])
        for bad in ('../AGENTS.md', '/AGENTS.md', 'C:/AGENTS.md', 'a/../../AGENTS.md'):
            broken = manifest.replace('dest="AGENTS.md"', f'dest="{bad}"')
            with self.assertRaises(workspace_baseline.BaselineError):
                workspace_baseline.parse_copyfiles(broken)
        top_level = (
            '<?xml version="1.0" encoding="UTF-8"?>\n<manifest>\n'
            f'  <project name="DevMux" path="DevMux" revision="{"a" * 40}" />\n'
            '  <copyfile src="workspace-AGENTS.md" dest="AGENTS.md" />\n'
            '</manifest>\n')
        with self.assertRaises(workspace_baseline.BaselineError):
            workspace_baseline.parse_copyfiles(top_level)

    def test_repo_copyfile_checked_after_include_resolution(self):
        import workspace_baseline
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            manifests = workspace / '.repo' / 'manifests'
            manifests.mkdir(parents=True)
            (workspace / '.repo' / 'manifest.xml').write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n<manifest>\n  <include name="default.xml" />\n</manifest>\n',
                encoding='utf-8')
            (manifests / 'default.xml').write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n<manifest>\n'
                '  <remote name="github" fetch="https://example.invalid" />\n'
                '  <default revision="master" remote="github" />\n'
                f'  <project name="DevMux" path="DevMux" revision="{"a" * 40}">\n'
                '    <copyfile src="workspace-AGENTS.md" dest="AGENTS.md" />\n'
                '  </project>\n'
                '</manifest>\n', encoding='utf-8')
            (workspace / 'DevMux').mkdir()
            (workspace / 'DevMux' / 'workspace-AGENTS.md').write_text('# 工作区\n', encoding='utf-8')
            (workspace / 'AGENTS.md').write_text('# 工作区\n', encoding='utf-8')
            info = workspace_baseline.load_workspace(workspace / 'DevMux')
            self.assertEqual(info['copyfiles'],
                             [{'project': 'DevMux', 'src': 'workspace-AGENTS.md', 'dest': 'AGENTS.md'}])
            workspace_baseline.verify_copyfiles(info)
            (workspace / 'AGENTS.md').write_text('# 过期\n', encoding='utf-8')
            with self.assertRaises(workspace_baseline.BaselineError):
                workspace_baseline.verify_copyfiles(info)
            (workspace / 'AGENTS.md').unlink()
            with self.assertRaises(workspace_baseline.BaselineError) as caught:
                workspace_baseline.verify_copyfiles(info)
            self.assertIn('AGENTS.md', str(caught.exception))

    def test_sync_copyfiles_writes_and_is_idempotent(self):
        from tools import sync_baseline
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp) / 'ws'
            (workspace / 'DevMux').mkdir(parents=True)
            (workspace / 'DevMux' / 'workspace-AGENTS.md').write_text('# 工作区规则\n', encoding='utf-8')
            copyfiles = [{'project': 'DevMux', 'src': 'workspace-AGENTS.md', 'dest': 'AGENTS.md'}]
            sync_baseline.sync_copyfiles(workspace, copyfiles)
            sync_baseline.sync_copyfiles(workspace, copyfiles)
            self.assertEqual((workspace / 'AGENTS.md').read_text(encoding='utf-8'), '# 工作区规则\n')

    def test_baseline_copyfile_checked_from_project_source(self):
        import workspace_baseline
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            baseline = workspace / '.baseline'
            baseline.mkdir()
            (baseline / 'default.xml').write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n<manifest>\n'
                '  <remote name="github" fetch="https://example.invalid" />\n'
                '  <default revision="master" remote="github" />\n'
                f'  <project name="DevMux" path="DevMux" revision="{"a" * 40}">\n'
                '    <copyfile src="workspace-AGENTS.md" dest="AGENTS.md" />\n'
                '  </project>\n'
                '</manifest>\n', encoding='utf-8')
            (baseline / 'state.json').write_text(json.dumps({'commit': 'a' * 40}), encoding='utf-8')
            (workspace / 'DevMux').mkdir()
            (workspace / 'DevMux' / 'workspace-AGENTS.md').write_text('# 工作区\n', encoding='utf-8')
            info = workspace_baseline.load_workspace(workspace / 'DevMux')
            self.assertEqual(info['kind'], 'baseline')
            (workspace / 'AGENTS.md').write_text('# 工作区\n', encoding='utf-8')
            workspace_baseline.verify_copyfiles(info)
            (workspace / 'AGENTS.md').write_text('# 旧\n', encoding='utf-8')
            with self.assertRaises(workspace_baseline.BaselineError):
                workspace_baseline.verify_copyfiles(info)

    def test_check_baseline_fails_outside_workspace(self):
        import workspace_baseline
        with tempfile.TemporaryDirectory() as temp:
            isolated = Path(temp) / 'DevMux'
            isolated.mkdir()
            with self.assertRaises(workspace_baseline.BaselineError) as caught:
                workspace_baseline.load_workspace(isolated)
            self.assertIn('工作区 manifest', str(caught.exception))

    def test_main_runner_drops_moved_plugin_groups(self):
        from tests import run_all
        modules = {module for _, module in run_all.TESTS}
        moved = {'tests.test_db_flash', 'tests.test_db_flash_p300', 'tests.test_db_flash_p400_ab',
                 'tests.test_db_flash_real', 'tests.test_db_flash_remote', 'tests.test_db_flash_server',
                 'tests.test_db_remote_picker_ui', 'tests.test_usb_relay', 'tests.test_mijia_service',
                 'tests.test_ebpf_plugin', 'tests.test_runner_context'}
        self.assertEqual(modules & moved, set())
        self.assertFalse(hasattr(run_all, 'check_mijia_context'))


def run():
    return unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])).wasSuccessful()


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
