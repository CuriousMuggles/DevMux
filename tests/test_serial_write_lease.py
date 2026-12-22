"""串口自动写租约回归：GUI/Agent 共用、冲突结构化拒绝、租约到期、接管与连接断开释放。"""
import base64
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from extension_tools import ExtensionTools
from serial_terminal import SerialLockError, WRITE_LEASE_S, HOLD_LEASE_S
from tests.test_serial_terminal import service, wait
import server


class WriteLeaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.serial, self.created = service(Path(self.temp.name) / 'serial.json')
        self.registry = ExtensionTools({'serial': self.serial})

    def tearDown(self):
        self.serial.close()
        self.temp.cleanup()

    def call(self, action, args=None, caller='agent', connection=''):
        return self.registry.call('serial', action, args or {}, caller=caller,
                                  connection=connection)['data']

    def open(self, caller='agent', connection='', **kwargs):
        return self.call('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex, **kwargs},
                         caller, connection)

    def test_gui_and_agent_share_one_com_and_output(self):
        gui = self.open('gui')
        agent = self.open(connection='conn-1')
        self.assertEqual(len(self.created), 1)
        self.assertFalse(self.created[0][2].closed)
        # Agent 写入无需前置动作；GUI 仍然看到同一份输出且接入未关闭。
        written = self.call('write', {'sessionId': agent['sessionId'],
            'generation': agent['generation'], 'data': 'AT'}, connection='conn-1')
        self.assertEqual(written['writtenBytes'], 2)
        self.assertEqual(written['writeHolder'], 'agent')
        wait(lambda: self.call('status', {'sessionId': gui['sessionId']}, 'gui')['nextCursor'] == 2)
        output = self.call('read', {'sessionId': gui['sessionId'], 'cursor': 0}, 'gui')
        self.assertEqual(base64.b64decode(output['data']), b'AT')
        self.assertFalse(self.serial.sessions[gui['sessionId']]['closed'])

    def test_locked_write_returns_structured_error_without_bytes(self):
        gui = self.open('gui')
        agent = self.open(connection='conn-1')
        self.call('write', {'sessionId': agent['sessionId'], 'generation': agent['generation'],
                            'data': 'A'}, connection='conn-1')
        state = self.call('status', {'sessionId': gui['sessionId']}, 'gui')
        self.assertEqual((state['writeHolder'], state['writeLocked'], state['writable']), ('agent', True, False))
        with self.assertRaises(SerialLockError) as denied:
            self.call('write', {'sessionId': gui['sessionId'], 'generation': state['generation'],
                                'data': 'NO'}, 'gui')
        fields = denied.exception.lock_fields()
        self.assertEqual(fields['code'], 'write-locked')
        self.assertEqual(fields['holder'], 'agent')
        self.assertEqual(fields['generation'], state['generation'])
        self.assertGreater(fields['retryAfterMs'], 0)
        self.assertEqual(self.created[0][2].writes, [b'A'])

    def test_lease_expiry_returns_write_to_gui(self):
        gui = self.open('gui')
        agent = self.open(connection='conn-1')
        self.call('write', {'sessionId': agent['sessionId'], 'generation': agent['generation'],
                            'data': 'A'}, connection='conn-1')
        slot = self.serial.ports['COM3']
        self.assertLessEqual(slot['leaseUntil'] - time.monotonic(), WRITE_LEASE_S + .5)
        with self.serial._lock:
            slot['leaseUntil'] = time.monotonic() - .01
        state = self.call('status', {'sessionId': gui['sessionId']}, 'gui')
        self.assertTrue(state['writable'])
        self.assertEqual(state['writeHolder'], '')
        self.call('write', {'sessionId': gui['sessionId'], 'generation': state['generation'], 'data': 'B'}, 'gui')
        self.assertEqual(self.call('status', {'sessionId': gui['sessionId']}, 'gui')['writeHolder'], 'gui')
        self.assertEqual(self.created[0][2].writes, [b'A', b'B'])

    def test_gui_takeover_preempts_agent(self):
        gui = self.open('gui')
        agent = self.open(connection='conn-1')
        self.call('write', {'sessionId': agent['sessionId'], 'generation': agent['generation'],
                            'data': 'A'}, connection='conn-1')
        state = self.call('status', {'sessionId': gui['sessionId']}, 'gui')
        taken = self.call('control', {'sessionId': gui['sessionId'], 'generation': state['generation'],
                                      'operation': 'take'}, 'gui')
        self.assertEqual((taken['writeHolder'], taken['writeLocked'], taken['writable']), ('gui', False, True))
        self.assertNotEqual(taken['generation'], state['generation'])
        slot = self.serial.ports['COM3']
        self.assertGreater(slot['leaseUntil'] - time.monotonic(), WRITE_LEASE_S)
        self.assertLessEqual(slot['leaseUntil'] - time.monotonic(), HOLD_LEASE_S + .5)
        with self.assertRaises(PermissionError):
            self.call('write', {'sessionId': agent['sessionId'], 'generation': agent['generation'],
                                'data': 'OLD'}, connection='conn-1')
        fresh = self.call('status', {'sessionId': agent['sessionId']})
        with self.assertRaises(SerialLockError) as denied:
            self.call('write', {'sessionId': agent['sessionId'], 'generation': fresh['generation'],
                                'data': 'OLD2'}, connection='conn-1')
        self.assertEqual(denied.exception.holder, 'gui')
        self.assertEqual(self.created[0][2].writes, [b'A'])

    def test_agent_disconnect_releases_only_its_own_lock(self):
        manager = server.ManagerServer.__new__(server.ManagerServer)
        manager.extension_tools = self.registry
        gui = self.open('gui')
        sessions = set()
        agent = self.open(connection='conn-1')
        manager._track_agent_serial(sessions, {'name': 'extension_call', 'arguments': {'target': 'computer:local', 'tool': 'serial', 'action': 'open'}},
                                    {'success': True, 'target': 'computer:local', 'data': agent})
        self.assertIn((True, '', agent['sessionId']), sessions)
        self.call('write', {'sessionId': agent['sessionId'], 'generation': agent['generation'],
                            'data': 'A'}, connection='conn-1')
        state = self.call('status', {'sessionId': gui['sessionId']}, 'gui')
        with self.assertRaises(SerialLockError):
            self.call('write', {'sessionId': gui['sessionId'], 'generation': state['generation'], 'data': 'NO'}, 'gui')
        # 其他连接令牌不能释放该锁。
        manager._release_agent_serial(True, '', agent['sessionId'], 'conn-other')
        with self.assertRaises(SerialLockError):
            self.call('write', {'sessionId': gui['sessionId'], 'generation': state['generation'], 'data': 'NO'}, 'gui')
        manager._release_agent_serial(True, '', agent['sessionId'], 'conn-1')
        state = self.call('status', {'sessionId': gui['sessionId']}, 'gui')
        self.assertEqual(state['writeHolder'], '')
        self.call('write', {'sessionId': gui['sessionId'], 'generation': state['generation'], 'data': 'B'}, 'gui')
        self.assertEqual(self.created[0][2].writes, [b'A', b'B'])
        # 断连清理只释放写锁，不关闭接入、不释放物理串口。
        self.assertFalse(self.serial.sessions[agent['sessionId']]['closed'])
        self.assertFalse(self.created[0][2].closed)

    def test_parallel_read_cursors_do_not_consume(self):
        first = self.open()
        second = self.open('gui')
        self.call('write', {'sessionId': first['sessionId'], 'generation': first['generation'], 'data': 'HELLO'})
        wait(lambda: self.call('status', {'sessionId': first['sessionId']})['nextCursor'] == 5)
        a = self.call('read', {'sessionId': first['sessionId'], 'cursor': 1, 'limit': 2})
        b = self.call('read', {'sessionId': second['sessionId'], 'cursor': 0, 'limit': 5}, 'gui')
        self.assertEqual(base64.b64decode(a['data']), b'EL')
        self.assertEqual(base64.b64decode(b['data']), b'HELLO')
        again = self.call('read', {'sessionId': second['sessionId'], 'cursor': 0, 'limit': 5}, 'gui')
        self.assertEqual(again['data'], b['data'])


def run():
    return unittest.TextTestRunner(verbosity=2).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(WriteLeaseTests)).wasSuccessful()


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
