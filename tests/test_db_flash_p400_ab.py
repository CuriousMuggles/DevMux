"""p400 A/B 分区变体：识别、计划顺序、data 动态步骤与只读回归；假文件不连接任何设备。"""
from pathlib import Path
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from db_flash import (DATA_BLOCKS_PLACEHOLDER, DATA_IMAGE_PLACEHOLDER, MKE2FS_ARGS,
                      DBFlashService, RealExecutor, SimulationExecutor, build_plan, catalog,
                      detect_platform, detect_variant)

AB_FLASHALL = """@echo on
@setlocal EnableDelayedExpansion
set bootrom_buf_sel=0
python scripts/download_image.py -i images/spl/spl_im_burn_signed.img -m bootrom_download -d %bootrom_buf_sel% -p 2 -v 0x3902 -u 0x7734
python scripts/download_image.py -i images/u-boot/u-boot.bin -m bootrom_download -d %bootrom_buf_sel% -v 0x3902 -u 0x7634
%FB% oem run:"im_verify set none"
%FB% getvar is-secure-chip
%FB% flash mmc0boot0 images/spl/spl_im_signed.img
%FB% flash mmc0boot1 images/spl/spl_im_signed.img
%FB% flash gpt images/gpt/gpt.bin
%FB% oem gpt_resize
%FB% flash preboot_a images/preboot.itb
%FB% flash preboot_b images/preboot.itb
%FB% flash env images/u-boot/uboot_env.img
%FB% flash ddr_a images/lpddr_fw/lpddr5_fw.bin
%FB% flash ddr_b images/lpddr_fw/lpddr5_fw.bin
%FB% erase ddr_param_a
%FB% erase ddr_param_b
%FB% flash boot_a images/boot.itb
%FB% flash boot_b images/boot.itb
%FB% flash rootfs_a images/rootfs.img
::%FB% flash rootfs_b images/rootfs.img
%FB% flash system_a images/system.img
::%FB% flash system_b images/system.img
call :make_img data
%FB% flash data %part_image%
%FB% reboot
"""

STANDARD_FLASHALL = """@echo on
python scripts/download_image.py -i images/spl/spl_im_burn_signed.img -m bootrom_download -d 0 -p 2 -v 0x3902 -u 0x7734
python scripts/download_image.py -i images/u-boot/u-boot.bin -m bootrom_download -d 0 -v 0x3902 -u 0x7634
fastboot oem run:"im_verify set none"
fastboot getvar is-secure-chip
fastboot flash mmc0boot0 images/spl/spl_im_signed.img
fastboot flash mmc0boot1 images/spl/spl_im_signed.img
fastboot flash gpt images/gpt/gpt.bin
fastboot oem gpt_resize
fastboot erase env
fastboot flash ddr images/lpddr_fw/lpddr5_fw.bin
fastboot flash preboot images/preboot.itb
fastboot flash boot images/boot.itb
fastboot flash rootfs images/rootfs.img
fastboot flash system images/system.img
fastboot flash data images/userdata.img
fastboot format data
fastboot reboot
"""

P300_FLASHALL = """@echo on
python scripts/download_image.py -i images/spl/spl_im_burn_signed.img -m bootrom_download -d 0 -p 2 -v 0x696d -u 0x7633
fastboot getvar is-secure-chip
fastboot flash env images/u-boot/uboot_env.img
fastboot flash ddr images/lpddr_fw/lpddr5_fw.bin
"""

FILES = [
    'flashall.bat', 'scripts/download_image.py',
    'images/spl/spl_im_burn_signed.img', 'images/spl/spl_im_signed.img',
    'images/spl/spl_im_signed.img.pro.enc', 'images/gpt/gpt.bin',
    'images/u-boot/u-boot.bin', 'images/u-boot/uboot_env.img',
    'images/lpddr_fw/lpddr5_fw.bin', 'images/preboot.itb', 'images/preboot_sign.itb',
    'images/boot.itb', 'images/rootfs.img', 'images/system.img', 'images/userdata.img',
]


class P400AbTests(unittest.TestCase):
    def setUp(self):
        runtime = ROOT / '.agent-runtime/db-flash'
        runtime.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix='test-p400-ab-', dir=runtime)
        self.root = (Path(self.temporary.name) / 'p400 ab 固化包').resolve()
        self.write_package(self.root, AB_FLASHALL)
        self.before = self.snapshot(self.root)
        self.args = {'toolDir': str(self.root)}

    def tearDown(self):
        self.assertEqual(self.before, self.snapshot(self.root), 'p400 A/B 固化包必须保持只读')
        self.temporary.cleanup()

    def write_package(self, root, flashall, config=''):
        for name in FILES:
            file = root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            if name == 'flashall.bat':
                file.write_text(flashall, encoding='utf-8')
            else:
                file.write_bytes(b'fake image')
        if config:
            (root / 'flash_cfg.ini').write_text(config, encoding='utf-8')

    def snapshot(self, root):
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()}

    def path(self, relative):
        return str((self.root / relative).resolve())

    def plan(self, **arguments):
        return build_plan({**self.args, **arguments})

    def test_detect_platform_and_variant(self):
        platform, reason = detect_platform(self.root)
        self.assertEqual(platform, 'p400')
        self.assertIn('A/B', reason)
        self.assertEqual(detect_variant(self.root), 'ab')

    def test_config_declaration_also_identifies_ab_variant(self):
        root = Path(self.temporary.name) / 'config-ab'
        self.write_package(root, STANDARD_FLASHALL.replace('fastboot flash system images/system.img\n', ''),
                           '[FlashInfo]\ncmd="flash",part="ddr_a",param="images/lpddr_fw/lpddr5_fw.bin"\n')
        self.assertEqual(detect_variant(root), 'ab')

    def test_commented_ab_lines_do_not_identify_ab_variant(self):
        root = Path(self.temporary.name) / 'commented-ab'
        self.write_package(root, STANDARD_FLASHALL + '::fastboot flash preboot_a images/preboot.itb\n'
                           '::fastboot flash boot_a images/boot.itb\n'
                           '::fastboot flash ddr_a images/lpddr_fw/lpddr5_fw.bin\n')
        self.assertEqual(detect_platform(root)[0], 'p400')
        self.assertEqual(detect_variant(root), 'standard')

    def test_p300_package_is_not_taken_as_ab_variant(self):
        root = Path(self.temporary.name) / 'p300-package'
        self.write_package(root, P300_FLASHALL)
        self.assertEqual(detect_platform(root)[0], 'p300-udp')
        self.assertEqual(detect_variant(root), 'standard')

    def test_catalog_items_and_data_mode(self):
        model = catalog(str(self.root))
        self.assertEqual(model['platform'], 'p400')
        self.assertEqual(model['platformVariant'], 'ab')
        self.assertTrue(model['platformDetected'])
        self.assertTrue(model['toolValid'])
        self.assertEqual([item['id'] for item in model['items']],
                         ['spl', 'gpt', 'preboot', 'env', 'ddr', 'boot', 'rootfs', 'system', 'data'])
        self.assertTrue(all(item['checked'] for item in model['items']))
        self.assertEqual(model['options']['dataMode'], 'make')
        self.assertEqual([mode['value'] for mode in model['options']['dataModes']], ['make'])
        self.assertEqual(model['options']['secureChip'], 'auto')
        self.assertFalse(model['options']['eraseEnv'])

    def test_manual_platform_keeps_ab_variant(self):
        model = catalog(str(self.root), platform='p400')
        self.assertFalse(model['platformDetected'])
        self.assertEqual(model['platformVariant'], 'ab')

    def test_default_plan_follows_flashall_script(self):
        steps = self.plan()['steps']
        self.assertEqual([step['id'] for step in steps], [
            'prepare-spl', 'prepare-uboot', 'verify-mode', 'secure-check',
            'flash-mmc0boot0', 'flash-mmc0boot1', 'flash-gpt', 'resize-gpt',
            'flash-preboot_a', 'flash-preboot_b', 'flash-env',
            'flash-ddr_a', 'flash-ddr_b', 'erase-ddr_param_a', 'erase-ddr_param_b',
            'flash-boot_a', 'flash-boot_b', 'flash-rootfs_a', 'flash-system_a',
            'data-size', 'make-data', 'flash-data', 'reboot'])
        by_id = {step['id']: step for step in steps}
        self.assertEqual(by_id['prepare-spl']['argv'][-6:], ('-p', '2', '-v', '0x3902', '-u', '0x7734'))
        self.assertEqual(by_id['prepare-uboot']['argv'][-4:], ('-v', '0x3902', '-u', '0x7634'))
        self.assertEqual(by_id['data-size']['argv'], ('fastboot', 'getvar', 'partition-size:data'))
        self.assertEqual(by_id['make-data']['argv'],
                         ('mke2fs', *MKE2FS_ARGS, DATA_IMAGE_PLACEHOLDER, DATA_BLOCKS_PLACEHOLDER))
        self.assertEqual(by_id['flash-data']['argv'], ('fastboot', 'flash', 'data', DATA_IMAGE_PLACEHOLDER))
        self.assertEqual(by_id['flash-preboot_a']['argv'][-3:],
                         ('flash', 'preboot_a', self.path('images/preboot.itb')))
        self.assertEqual(by_id['flash-preboot_b']['secureImage'], self.path('images/preboot_sign.itb'))
        self.assertEqual(by_id['flash-system_a']['argv'][-3:],
                         ('flash', 'system_a', self.path('images/system.img')))
        self.assertEqual(by_id['erase-ddr_param_a']['argv'], ('fastboot', 'erase', 'ddr_param_a'))
        self.assertNotIn('format-data', by_id)
        self.assertNotIn('erase-env', by_id)
        self.assertNotIn('flash-rootfs_b', by_id)
        self.assertNotIn('flash-system_b', by_id)
        self.assertNotIn(self.path('images/userdata.img'), [arg for step in steps for arg in step['argv']])

    def test_download_args_come_from_flashall_bat(self):
        flashall = AB_FLASHALL.replace('-v 0x3902 -u 0x7734', '-v 0x3902 -u 0x6135,0x7734')
        (self.root / 'flashall.bat').write_text(flashall, encoding='utf-8')
        self.before = self.snapshot(self.root)
        steps = {step['id']: step for step in self.plan()['steps']}
        self.assertEqual(steps['prepare-spl']['argv'][-2:], ('-u', '0x6135,0x7734'))

    def test_conflicting_download_args_are_rejected(self):
        flashall = AB_FLASHALL + (
            'python scripts/download_image.py -i images/spl/spl_im_burn_signed.img '
            '-m bootrom_download -d 0 -p 2 -v 0x3902 -u 0x7633\n')
        (self.root / 'flashall.bat').write_text(flashall, encoding='utf-8')
        self.before = self.snapshot(self.root)
        with self.assertRaisesRegex(ValueError, '多个不同的下载参数'):
            self.plan()

    def test_secure_modes(self):
        secure = {step['id']: step for step in self.plan(
            options={'prepare': False, 'reboot': False, 'secureChip': 'secure', 'dataMode': 'make'})['steps']}
        self.assertNotIn('secure-check', secure)
        self.assertEqual(secure['flash-mmc0boot0']['argv'][-1], self.path('images/spl/spl_im_signed.img.pro.enc'))
        self.assertEqual(secure['flash-preboot_a']['argv'][-1], self.path('images/preboot_sign.itb'))
        self.assertEqual(secure['flash-preboot_b']['argv'][-1], self.path('images/preboot_sign.itb'))

        normal = {step['id']: step for step in self.plan(
            options={'prepare': False, 'reboot': False, 'secureChip': 'non-secure', 'dataMode': 'make'})['steps']}
        self.assertEqual(normal['flash-mmc0boot0']['argv'][-1], self.path('images/spl/spl_im_signed.img'))
        self.assertEqual(normal['flash-preboot_a']['argv'][-1], self.path('images/preboot.itb'))

    def test_selected_subset_keeps_script_order(self):
        plan = self.plan(selected=['boot'], options={'prepare': False, 'reboot': False})
        self.assertEqual([step['id'] for step in plan['steps']], ['verify-mode', 'flash-boot_a', 'flash-boot_b'])

    def test_data_image_selection_is_rejected(self):
        external = Path(self.temporary.name) / '外置 userdata.img'
        external.write_bytes(b'external fixture')
        model = catalog(str(self.root), [str(external)])
        self.assertEqual([issue['state'] for issue in model['issues']], ['ignored'])
        with self.assertRaisesRegex(ValueError, '不使用所选 userdata 镜像'):
            self.plan(files=[str(external)])
        with self.assertRaisesRegex(ValueError, '不使用所选 userdata 镜像'):
            self.plan(overrides={'data': str(external)})
        self.assertEqual([item['id'] for item in model['items'] if item['checked']], [])

    def test_other_data_modes_are_rejected(self):
        for mode in ('format', 'flash', 'erase'):
            with self.assertRaisesRegex(ValueError, '用户数据处理方式无效'):
                self.plan(options={'dataMode': mode})

    def test_standard_p400_package_keeps_original_plan(self):
        root = Path(self.temporary.name) / 'p400-standard'
        self.write_package(root, STANDARD_FLASHALL)
        self.assertEqual(detect_platform(root)[0], 'p400')
        self.assertEqual(detect_variant(root), 'standard')
        model = catalog(str(root))
        self.assertEqual(model['platformVariant'], 'standard')
        self.assertEqual(model['options']['dataMode'], 'format')
        ids = [step['id'] for step in build_plan({'toolDir': str(root)})['steps']]
        self.assertEqual(ids, [
            'prepare-spl', 'prepare-uboot', 'verify-mode', 'secure-check',
            'flash-mmc0boot0', 'flash-mmc0boot1', 'flash-gpt', 'resize-gpt', 'erase-env',
            'flash-ddr', 'flash-preboot', 'flash-boot', 'flash-rootfs', 'flash-system',
            'flash-data', 'format-data', 'reboot'])

    def test_data_blocks_parsing(self):
        self.assertEqual(RealExecutor._data_blocks_from('partition-size:data: 0x1f400000'), 0x1f400)
        self.assertEqual(RealExecutor._data_blocks_from('partition-size:data: 524288000'), 128000)
        for text in ('partition-size:data: 0x800', 'partition-size:data: abc', 'no value here'):
            with self.assertRaises(RuntimeError):
                RealExecutor._data_blocks_from(text)

    def test_executor_resolves_data_placeholders_and_cleans_up(self):
        executor = RealExecutor()
        make = {'id': 'make-data', 'label': '', 'cwd': str(self.root),
                'argv': ('mke2fs', *MKE2FS_ARGS, DATA_IMAGE_PLACEHOLDER, DATA_BLOCKS_PLACEHOLDER)}
        flash = {'id': 'flash-data', 'label': '', 'cwd': str(self.root),
                 'argv': ('fastboot', 'flash', 'data', DATA_IMAGE_PLACEHOLDER)}
        with patch.object(RealExecutor, 'mke2fs', return_value='mke2fs'):
            preview = executor.command(make)
        self.assertEqual(preview[-2:], [DATA_IMAGE_PLACEHOLDER, DATA_BLOCKS_PLACEHOLDER])
        executor._data_blocks = 128000
        executor._data_image = str(executor._data_dir() / 'data_ext4_128000.img')
        workdir = executor._workdir
        self.assertTrue(Path(workdir).is_dir())
        self.assertFalse(str(self.root) in executor._data_image)
        with patch.object(RealExecutor, 'mke2fs', return_value='mke2fs'):
            resolved = executor.command(make)
        self.assertEqual(resolved[0], 'mke2fs')
        self.assertEqual(resolved[-2:], [executor._data_image, '128000'])
        with patch.object(RealExecutor, 'fastboot', return_value='fastboot'):
            self.assertEqual(executor.command(flash)[-1], executor._data_image)
        executor.cleanup()
        self.assertFalse(Path(workdir).exists())
        self.assertEqual(executor._data_image, '')

    def test_make_data_uses_bundled_tools_when_frozen(self):
        bundle = Path(self.temporary.name) / 'frozen'
        with patch.object(sys, 'frozen', True, create=True), patch.object(sys, '_MEIPASS', str(bundle), create=True):
            env = RealExecutor._environment('make-data')
            self.assertEqual(env['MKE2FS_CONFIG'], str(bundle / 'adb' / 'mke2fs.conf'))
            self.assertEqual(RealExecutor._environment('flash-data').get('MKE2FS_CONFIG'),
                             os.environ.get('MKE2FS_CONFIG'))

    def test_service_cleans_up_after_job(self):
        class StubExecutor(SimulationExecutor):
            def __init__(self):
                super().__init__(delay=0)
                self.cleaned = False

            def cleanup(self):
                self.cleaned = True

        executor = StubExecutor()
        service = DBFlashService(executor)
        try:
            service.call('start', self.args)
            end = time.monotonic() + 5
            while service.status()['state'] == 'running' and time.monotonic() < end:
                time.sleep(.02)
            self.assertEqual(service.status()['state'], 'succeeded')
            self.assertTrue(executor.cleaned)
        finally:
            service.close()


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(P400AbTests)
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
