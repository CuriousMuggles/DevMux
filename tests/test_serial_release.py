"""Agent 主动释放 COM 占用：按调用者释放、force 释放全部（含 GUI）、端口占用查询与远程路径。"""
import asyncio
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from agent_extensions import describe
from extension_tools import ExtensionTools
from serial_terminal import SerialService
from tests.test_serial_remote import RemoteTests
from tests.test_serial_terminal import service


class ReleaseLocalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.serial, self.created = service(Path(self.temp.name) / 'serial.json')
        self.registry = ExtensionTools({'serial': self.serial})

    def tearDown(self):
        self.serial.close()
        self.temp.cleanup()

    def call(self, action, args=None, caller='agent', owner=None, connection=''):
        return self.registry.call('serial', action, args or {}, caller=caller,
            remote=owner is not None, authorize=(lambda: owner) if owner else None,
            connection=connection)['data']

    def open(self, caller='agent', owner=None, port='COM3', connection=''):
        return self.call('open', {'port': port, 'requestId': uuid.uuid4().hex},
                         caller, owner, connection)

    def test_ports_and_agent_release_own_sessions(self):
        self.call('permission', {'allowed': True})
        gui = self.open('gui')
        first = self.open()
        second = self.open()
        remote = self.open(owner='pc-a:conn-1')
        listed = self.call('ports')['ports'][0]
        self.assertTrue(listed['opened'])
        self.assertEqual(listed['sessions'], 4)
        self.assertEqual(listed['callers'], ['agent', 'gui'])
        # 默认只释放本调用者（owner+caller）在该口的全部接入，不影响 GUI 与其他主控。
        released = self.call('release', {'port': 'com3'})
        self.assertEqual(released, {'port': 'COM3', 'released': 2, 'opened': True,
                                    'sessions': 2, 'callers': ['agent', 'gui']})
        self.assertTrue(self.serial.sessions[first['sessionId']]['closed'])
        self.assertTrue(self.serial.sessions[second['sessionId']]['closed'])
        self.assertFalse(self.serial.sessions[gui['sessionId']]['closed'])
        self.assertFalse(self.serial.sessions[remote['sessionId']]['closed'])
        self.assertFalse(self.created[0][2].closed)
        listed = self.call('ports')['ports'][0]
        self.assertEqual((listed['sessions'], listed['callers']), (2, ['agent', 'gui']))
        # 远程主控身份同样只释放自己名下的接入。
        released = self.call('release', {'port': 'COM3'}, owner='pc-a:conn-1')
        self.assertEqual(released, {'port': 'COM3', 'released': 1, 'opened': True,
                                    'sessions': 1, 'callers': ['gui']})
        self.assertFalse(self.serial.sessions[gui['sessionId']]['closed'])
        # 没有本调用者可释放时返回 released=0，不误关其他接入。
        released = self.call('release', {'port': 'COM3'})
        self.assertEqual(released, {'port': 'COM3', 'released': 0, 'opened': True,
                                    'sessions': 1, 'callers': ['gui']})
        self.call('close', {'sessionId': gui['sessionId']}, 'gui')
        self.assertTrue(self.created[0][2].closed)

    def test_agent_release_force_closes_gui_and_physical_com(self):
        gui = self.open('gui')
        agent = self.open()
        other = self.open(port='COM12')
        released = self.call('release', {'port': 'COM3', 'force': True})
        self.assertEqual(released, {'port': 'COM3', 'released': 2, 'opened': False,
                                    'sessions': 0, 'callers': []})
        self.assertTrue(self.serial.sessions[gui['sessionId']]['closed'])
        self.assertTrue(self.serial.sessions[agent['sessionId']]['closed'])
        self.assertTrue(self.created[0][2].closed)
        self.assertFalse(self.serial.sessions[other['sessionId']]['closed'])
        self.assertFalse(self.created[1][2].closed)
        listed = {item['port']: item for item in self.call('ports')['ports']}
        self.assertEqual((listed['COM3']['opened'], listed['COM3']['sessions'],
                          listed['COM3']['callers']), (False, 0, []))
        self.assertEqual((listed['COM12']['opened'], listed['COM12']['sessions'],
                          listed['COM12']['callers']), (True, 1, ['agent']))
        # 释放后可以用新连接重新打开同一端口。
        reopened = self.open()
        self.assertEqual(reopened['port'], 'COM3')
        self.assertEqual(len(self.created), 3)

    def test_release_validation_and_schema(self):
        with self.assertRaisesRegex(ValueError, '未在 DevMux 中打开'):
            self.call('release', {'port': 'COM3'})
        for port in ('', 'COM0', 'TTY1', 3):
            with self.assertRaisesRegex(ValueError, '请选择有效 COM 端口'):
                self.call('release', {'port': port, 'force': True})
        self.open()
        with self.assertRaisesRegex(ValueError, 'force 必须为布尔值'):
            self.call('release', {'port': 'COM3', 'force': 'true'})
        with self.assertRaisesRegex(ValueError, '串口动作或参数无效'):
            self.call('release', {'port': 'COM3', 'sessionId': uuid.uuid4().hex})
        schema = describe('serial', sorted(SerialService.ACTIONS))['release']['inputSchema']
        self.assertEqual(schema['required'], ['port'])
        self.assertEqual(schema['properties']['force']['type'], 'boolean')


class ReleaseRemoteTests(RemoteTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.registry.call('serial', 'permission', {'allowed': True})
        self.pushes = []
        self.harness.master.on_serial_data = self.pushes.append

    async def wait_push(self, predicate, timeout=3.0, start=0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for item in list(self.pushes[start:]):
                if predicate(item):
                    return item
            await asyncio.sleep(.02)
        raise AssertionError('等待推送超时')

    async def test_agent_release_closes_slave_sessions_and_frees_com(self):
        gui = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        agent_first = await self.agent('open', {'port': 'COM3'})
        agent_second = await self.agent('open', {'port': 'COM3'})
        mark = len(self.pushes)
        # 默认释放：只关闭该主控 Agent 名下的两个接入，GUI 接入与物理 COM 保留。
        released = await self.agent('release', {'port': 'COM3'})
        self.assertEqual(released, {'port': 'COM3', 'released': 2, 'opened': True,
                                    'sessions': 1, 'callers': ['gui']})
        self.assertTrue(self.slave.sessions[agent_first['sessionId']]['closed'])
        self.assertTrue(self.slave.sessions[agent_second['sessionId']]['closed'])
        self.assertFalse(self.slave.sessions[gui['sessionId']]['closed'])
        self.assertFalse(self.slave_ports[0][2].closed)
        # force 释放：关闭 GUI 远程接入并释放物理 COM，推送线程收到关闭状态。
        released = await self.agent('release', {'port': 'COM3', 'force': True})
        self.assertEqual(released, {'port': 'COM3', 'released': 1, 'opened': False,
                                    'sessions': 0, 'callers': []})
        self.assertTrue(self.slave.sessions[gui['sessionId']]['closed'])
        self.assertTrue(self.slave_ports[0][2].closed)
        await self.wait_push(lambda item: item.get('closed') is True, start=mark)
        await self.gui('close', {'sessionId': gui['sessionId']})


_OWN_TESTS = ('test_agent_release_closes_slave_sessions_and_frees_com',)


def load_tests(loader, tests, pattern):
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ReleaseLocalTests)
    suite.addTests(ReleaseRemoteTests(name) for name in _OWN_TESTS)
    return suite


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ReleaseLocalTests)
    suite.addTests(ReleaseRemoteTests(name) for name in _OWN_TESTS)
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
