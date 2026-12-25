"""主仓与插件仓测试共用的轻量夹具（不含插件内部实现依赖）。"""
import struct
import sys


def tool_files(directory):
    """生成假的继电器工具目录，供插件权限与远程目录用例复用。"""
    directory.mkdir(parents=True, exist_ok=True)
    data = bytearray(128)
    data[:2] = b'MZ'
    struct.pack_into('<I', data, 60, 80)
    data[80:84] = b'PE\0\0'
    struct.pack_into('<H', data, 84, 0x14c)
    for name in ('CommandApp_USBRelay.exe', 'usb_relay_device.dll'):
        (directory / name).write_bytes(data)


class EmptyWorker:
    """无设备的最小 ADB worker 替身。"""

    terminal_hub = None

    def get_state(self):
        return [], []

    def start(self):
        pass

    def stop(self):
        return True


def db_flash_fixture(root):
    """生成 DB Flash 烧写目录夹具，文件名取自插件当前规格表。"""
    from plugin_sources import plugin_dir
    plugin = plugin_dir('db-flash')
    if str(plugin) not in sys.path:
        sys.path.insert(0, str(plugin))
    from db_flash import SPECS
    for name in (['flashall.bat', 'flash_all.sh', 'scripts/download_image.py', 'images/u-boot/u-boot.bin']
                 + [spec.default for spec in SPECS]):
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b'fake image and tools; no hardware')
