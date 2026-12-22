"""串口参数归属端口：open 不再携带参数，端口配置持久化，仅 GUI 不与他人冲突时才能 configure。"""
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from extension_tools import ExtensionTools
from serial_terminal import SerialService, SerialLockError, DEFAULTS
from tests.test_serial_terminal import FakeSerial


class Storage:
    def __init__(self, initial=None):
        self.value = dict(initial or {})

    def read(self):
        return dict(self.value)

    def write(self, value):
        self.value = dict(value)


class PortConfigTests(unittest.TestCase):
    def make(self, storage=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.created = []
        def connector(port, config):
            wire = FakeSerial()
            self.created.append((port, config, wire))
            return wire
        self.storage = storage or Storage()
        service = SerialService(Path(temporary.name) / 'serial.json',
            port_source=lambda: [{'port': 'COM3'}, {'port': 'COM12'}],
            connector=connector, config_storage=self.storage)
        self.addCleanup(service.close)
        self.service = service
        self.tools = ExtensionTools({'serial': service})

    def call(self, action, caller='gui', **args):
        return self.tools.call('serial', action, args, caller=caller)['data']

    def open(self, caller='gui', **kwargs):
        return self.call('open', caller=caller, port='COM3', requestId=uuid.uuid4().hex, **kwargs)

    def test_open_ignores_params_and_persists_port_config(self):
        self.make()
        opened = self.open(baudrate=115200, bytesize=7)
        self.assertEqual(opened['config'], DEFAULTS)
        self.assertEqual(self.created[0][1], DEFAULTS)
        self.assertEqual(self.call('config')['portConfigs'], {})
        listed = self.call('ports')['ports']
        self.assertEqual(listed[0]['config']['baudrate'], 921600)
        updated = self.call('configure', sessionId=opened['sessionId'], generation=opened['generation'],
                            baudrate=115200, parity='E')
        self.assertEqual(updated['config']['baudrate'], 115200)
        self.assertEqual(updated['config']['parity'], 'E')
        self.assertEqual(self.call('config')['portConfigs']['COM3']['baudrate'], 115200)
        self.assertTrue(self.storage.value['remoteAllowed'] is False)
        self.assertEqual(self.storage.value['ports']['COM3']['baudrate'], 115200)
        self.call('close', sessionId=opened['sessionId'])
        self.assertTrue(self.created[0][2].closed)
        # 重开只带端口，参数取已保存的端口配置；旧调用方携带参数被忽略。
        reopened = self.open(baudrate=9600)
        self.assertEqual(reopened['config']['baudrate'], 115200)
        self.assertEqual(self.created[1][1]['baudrate'], 115200)
        self.assertEqual(self.call('ports')['ports'][0]['config']['parity'], 'E')
        # 新实例从存储恢复端口配置。
        self.make(storage=self.storage)
        restored = self.open()
        self.assertEqual(restored['config']['baudrate'], 115200)
        self.assertEqual(self.created[0][1]['parity'], 'E')

    def test_configure_requires_gui_and_no_other_holder(self):
        self.make()
        gui = self.open()
        agent = self.open(caller='agent')
        # 共享接入不再阻止修改；Agent 不具备配置权限。
        with self.assertRaises(PermissionError):
            self.call('configure', caller='agent', sessionId=agent['sessionId'],
                      generation=agent['generation'], baudrate=115200)
        self.call('write', caller='agent', sessionId=agent['sessionId'],
                  generation=agent['generation'], data='X')
        with self.assertRaises(SerialLockError) as blocked:
            self.call('configure', sessionId=gui['sessionId'], generation=gui['generation'], baudrate=115200)
        self.assertEqual(blocked.exception.holder, 'agent')
        state = self.call('status', sessionId=gui['sessionId'])
        taken = self.call('control', sessionId=gui['sessionId'], generation=state['generation'], operation='take')
        updated = self.call('configure', sessionId=gui['sessionId'], generation=taken['generation'], baudrate=115200)
        self.assertEqual(updated['config']['baudrate'], 115200)
        self.assertEqual(updated['writeHolder'], 'gui')
        self.assertTrue(updated['writable'])
        self.assertFalse(updated['writeLocked'])
        # 相同参数重复应用幂等，不推进代次。
        same = self.call('configure', sessionId=gui['sessionId'], generation=updated['generation'], baudrate=115200)
        self.assertEqual(same['generation'], updated['generation'])
        with self.assertRaises(PermissionError):
            self.call('configure', sessionId=gui['sessionId'], generation=taken['generation'], baudrate=57600)

    def test_legacy_and_invalid_saved_port_config(self):
        self.make(storage=Storage({'remoteAllowed': True}))
        self.assertTrue(self.service.remote_allowed)
        self.assertEqual(self.service.port_configs, {})
        opened = self.open()
        self.assertEqual(opened['config']['baudrate'], 921600)
        self.make(storage=Storage({'remoteAllowed': False, 'ports': {'COM3': {'baudrate': 0}, 'COM12': 'bad'}}))
        self.assertEqual(self.service.port_configs, {})
        self.assertEqual(self.open()['config']['baudrate'], 921600)
        self.call('permission', allowed=True)
        self.assertTrue(self.storage.value['remoteAllowed'] is True)
        self.assertIn('ports', self.storage.value)


def run():
    return unittest.TextTestRunner(verbosity=2).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(PortConfigTests)).wasSuccessful()


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
