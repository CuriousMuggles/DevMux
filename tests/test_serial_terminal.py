"""串口字节/控制权/生命周期验证，所有端口均为注入假设备。"""
import base64
import queue
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from extension_tools import ExtensionTools
from serial_terminal import SerialService, SerialLockError, MAX_HISTORY, WRITE_LEASE_S, HOLD_LEASE_S


class FakeSerial:
    def __init__(self):
        self.rx = queue.Queue()
        self.writes = []
        self.write_times = []
        self.closed = False
        self.partial = False
        self.settings = {}
        self.dtr = self.rts = False

    def read(self, size):
        if self.closed:
            raise OSError('拔出设备')
        try:
            value = self.rx.get(timeout=.01)
        except queue.Empty:
            return b''
        if isinstance(value, Exception):
            raise value
        return value

    def write(self, data):
        if self.closed:
            raise OSError('已关闭')
        self.writes.append(data)
        self.write_times.append(time.monotonic())
        self.rx.put(data)
        return len(data)-1 if self.partial else len(data)

    def apply_settings(self, settings):
        self.settings.update(settings)

    def close(self):
        self.closed = True


def wait(check, seconds=3):
    deadline = time.monotonic()+seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(.01)
    raise AssertionError('等待串口假设备超时')


def service(path, *, config_storage=None):
    created = []
    def connector(port, config):
        serial = FakeSerial(); created.append((port, config, serial)); return serial
    instance = SerialService(path, port_source=lambda: [dict(port='COM3', description='模拟 USB 串口'),
        dict(port='COM12', description='第二个模拟串口')], connector=connector, config_storage=config_storage)
    return instance, created


class SerialTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.serial, self.created = service(Path(self.temp.name)/'serial.json')
        self.registry = ExtensionTools({'serial': self.serial})

    def tearDown(self):
        self.serial.close(); self.temp.cleanup()

    def call(self, action, args=None, caller='agent', owner=None):
        return self.registry.call('serial', action, args or {}, caller=caller,
            remote=owner is not None, authorize=(lambda:owner) if owner else None)['data']

    def open(self, caller='agent', owner=None, **kwargs):
        return self.call('open', {'port':'COM3','requestId':uuid.uuid4().hex, **kwargs},caller,owner)

    def test_bytes_config_and_idempotency(self):
        request = uuid.uuid4().hex
        opened = self.open(requestId=request)
        self.assertEqual(opened['config']['baudrate'],921600)
        self.assertEqual(opened['serialLockProtocol'],2)
        self.assertEqual(self.open(requestId=request)['sessionId'],opened['sessionId'])
        self.assertEqual(len(self.created),1)
        raw = bytes(range(256))
        written = self.call('write', {'sessionId':opened['sessionId'],'generation':opened['generation'],
            'format':'hex','data':raw.hex()})
        self.assertEqual(written['writtenBytes'],256)
        wait(lambda:self.call('status', {'sessionId':opened['sessionId']})['nextCursor']==256)
        output = self.call('read', {'sessionId':opened['sessionId'],'limit':17})
        self.assertEqual(base64.b64decode(output['data']),raw[:17]); self.assertTrue(output['hasMore'])
        rest = self.call('read', {'sessionId':opened['sessionId'],'cursor':17})
        self.assertEqual(base64.b64decode(rest['data']),raw[17:])
        self.assertFalse(rest['hasMore'])
        for mode,data in [('hex','0'),('hex','GG'),('base64','@'),('text','测试')]:
            with self.assertRaises((ValueError,UnicodeError)):
                self.call('write', {'sessionId':opened['sessionId'],'generation':opened['generation'],
                    'format':mode,'data':data,'encoding':'ascii'})
        # 串口参数归属端口：open 忽略旧调用方携带的参数，不因参数不同报错。
        ignored = self.open(baudrate=115200, bytesize=7)
        self.assertEqual(ignored['config']['baudrate'],921600)
        self.assertEqual(ignored['config']['bytesize'],8)
        self.assertEqual(self.call('status',{'sessionId':ignored['sessionId']})['config'], self.call('status',{'sessionId':opened['sessionId']})['config'])
        self.assertEqual(len(self.created),1)
        self.assertEqual(self.open(requestId=request, baudrate=115200)['sessionId'], opened['sessionId'])
        with self.assertRaises((ValueError,RuntimeError)): self.open(port='COM999')
        self.assertEqual(self.open(requestId=uuid.uuid4().hex, port='COM3')['port'], 'COM3')
        with self.assertRaises(ValueError): self.call('open',{'port':'COM3','requestId':uuid.uuid4().hex,'caller':'gui'})

    def test_auto_write_lease_and_shared_handles(self):
        agent = self.open(); another = self.open(); gui = self.open('gui')
        self.assertEqual(len(self.created),1)
        # 空闲时所有接入都可写，open 不占用写锁。
        for view in (agent, another, gui):
            self.assertTrue(view['writable']); self.assertEqual(view['writeHolder'],'')
            self.assertFalse(view['writeLocked'])
        self.assertTrue(gui['shared'])
        self.call('write', {'sessionId':agent['sessionId'],'generation':agent['generation'],'data':'A'})
        held = self.call('status', {'sessionId':agent['sessionId']})
        self.assertEqual((held['writeHolder'], held['writeLocked'], held['writable']), ('agent', False, True))
        blocked = self.call('status', {'sessionId':gui['sessionId']}, 'gui')
        self.assertEqual((blocked['writeHolder'], blocked['writeLocked'], blocked['writable']), ('agent', True, False))
        self.assertGreater(blocked['writeRetryAfterMs'], 0)
        with self.assertRaises(SerialLockError) as denied:
            self.call('write', {'sessionId':gui['sessionId'],'generation':blocked['generation'],'data':'NO'}, 'gui')
        self.assertEqual(denied.exception.holder, 'agent')
        self.assertEqual(denied.exception.generation, blocked['generation'])
        self.assertGreater(denied.exception.retry_after_ms, 0)
        self.assertEqual(denied.exception.lock_fields()['code'], 'write-locked')
        # 其他接入不可读别人的接入；接管后旧代次失效，Agent 被拒。
        with self.assertRaises(PermissionError): self.call('read',{'sessionId':gui['sessionId']})
        taken = self.call('control', {'sessionId':gui['sessionId'],'generation':blocked['generation'],'operation':'take'}, 'gui')
        self.assertEqual((taken['writeHolder'], taken['writeLocked'], taken['writable']), ('gui', False, True))
        self.assertNotEqual(taken['generation'], blocked['generation'])
        with self.assertRaises(PermissionError):
            self.call('write', {'sessionId':agent['sessionId'],'generation':agent['generation'],'data':'OLD'})
        fresh = self.call('status', {'sessionId':agent['sessionId']})
        self.assertTrue(fresh['writeLocked'])
        with self.assertRaises(SerialLockError) as again:
            self.call('write', {'sessionId':agent['sessionId'],'generation':fresh['generation'],'data':'OLD2'})
        self.assertEqual(again.exception.holder, 'gui')
        released = self.call('control', {'sessionId':gui['sessionId'],'generation':taken['generation'],'operation':'release'}, 'gui')
        self.assertEqual((released['writeHolder'], released['writeLocked']), ('', False))
        self.call('write', {'sessionId':agent['sessionId'],'generation':released['generation'],'data':'B'})
        self.assertEqual(self.created[0][2].writes, [b'A', b'B'])
        self.call('close',{'sessionId':gui['sessionId']},'gui'); self.assertFalse(self.created[0][2].closed)
        self.call('close',{'sessionId':agent['sessionId']}); self.assertFalse(self.created[0][2].closed)
        self.call('close',{'sessionId':another['sessionId']}); self.assertTrue(self.created[0][2].closed)
        self.assertFalse(self.serial.ports)

    def test_lease_expiry_takeover_and_disconnect_release(self):
        agent = self.open(); gui = self.open('gui')
        self.call('write', {'sessionId':agent['sessionId'],'generation':agent['generation'],'data':'A'})
        slot = self.serial.ports['COM3']
        self.assertLessEqual(slot['leaseUntil'] - time.monotonic(), WRITE_LEASE_S + .5)
        with self.serial._lock: slot['leaseUntil'] = time.monotonic() - .01
        gui_state = self.call('status', {'sessionId':gui['sessionId']}, 'gui')
        self.assertEqual((gui_state['writeHolder'], gui_state['writeLocked'], gui_state['writable']), ('', False, True))
        self.call('write', {'sessionId':gui['sessionId'],'generation':gui_state['generation'],'data':'B'}, 'gui')
        self.assertEqual(self.call('status', {'sessionId':gui['sessionId']}, 'gui')['writeHolder'], 'gui')
        # 显式 taken 租约使用长租约；连接断开清理只释放该连接令牌自己持有的锁。
        taken = self.call('control', {'sessionId':agent['sessionId'],'generation':gui_state['generation'],'operation':'take'})
        self.assertEqual(taken['writeHolder'], 'agent')
        self.assertGreater(slot['leaseUntil'] - time.monotonic(), WRITE_LEASE_S)
        self.assertLessEqual(slot['leaseUntil'] - time.monotonic(), HOLD_LEASE_S + .5)
        self.assertFalse(self.serial.release_write_lock(agent['sessionId'], connection='other'))
        self.assertTrue(self.serial.release_write_lock(agent['sessionId'], connection=''))
        self.assertEqual(self.call('status', {'sessionId':gui['sessionId']}, 'gui')['writeHolder'], '')
        # 无锁时释放报错，不抢占别人。
        with self.assertRaises(PermissionError):
            self.call('control', {'sessionId':agent['sessionId'],'generation':taken['generation'],'operation':'release'})

    def test_parallel_read_cursors(self):
        first = self.open(); second = self.open('gui')
        self.call('write', {'sessionId':first['sessionId'],'generation':first['generation'],'data':'HELLO'})
        wait(lambda: self.call('status', {'sessionId':first['sessionId']})['nextCursor'] == 5)
        a = self.call('read', {'sessionId':first['sessionId'],'cursor':1,'limit':2})
        b = self.call('read', {'sessionId':second['sessionId'],'cursor':0,'limit':5}, 'gui')
        self.assertEqual(base64.b64decode(a['data']), b'EL')
        self.assertEqual(base64.b64decode(b['data']), b'HELLO')
        again = self.call('read', {'sessionId':second['sessionId'],'cursor':0,'limit':5}, 'gui')
        self.assertEqual(again['data'], b['data'])

    def test_remote_permission_ownership_and_revocation(self):
        with self.assertRaises(PermissionError): self.open(owner='peer:g1')
        self.registry.call('serial','permission',{'allowed':True})
        remote = self.open(owner='peer:g1'); local = self.open('gui')
        with self.assertRaises(PermissionError): self.call('read',{'sessionId':remote['sessionId']},owner='peer:g2')
        self.registry.close_owner('peer')
        self.assertTrue(self.call('status',{'sessionId':remote['sessionId']},owner='peer:g1')['closed'])
        self.assertFalse(self.created[0][2].closed)
        self.call('close',{'sessionId':local['sessionId']},'gui'); self.assertTrue(self.created[0][2].closed)
        remote = self.open(owner='other:g1')
        self.registry.call('serial','permission',{'allowed':False})
        self.assertTrue(self.created[-1][2].closed)
        self.assertFalse(SerialService(self.serial.config_path).remote_allowed)
        with self.assertRaises(PermissionError): self.registry.call('serial','permission',{'allowed':True},remote=True)

    def test_ring_disconnect_partial_write_and_idle(self):
        opened = self.open(); handle = {'sessionId':opened['sessionId']}
        raw = b'X'*(MAX_HISTORY+70000)
        self.created[0][2].rx.put(raw)
        wait(lambda:self.call('status',handle)['nextCursor']==len(raw))
        output = self.call('read',handle)
        self.assertEqual(output['droppedBytes'],70000)
        self.assertEqual(output['nextCursor'],70000+32768)
        self.created[0][2].rx.put(OSError('USB 拔出'))
        wait(lambda:self.call('status',handle)['state']=='disconnected')
        self.assertTrue(self.created[0][2].closed)
        with self.assertRaises(RuntimeError): self.call('write',{**handle,'generation':opened['generation'],'data':'x'})
        next_open = self.open(); self.assertEqual(len(self.created),2)
        self.created[-1][2].partial = True
        with self.assertRaises(RuntimeError): self.call('write',{'sessionId':next_open['sessionId'],
            'generation':next_open['generation'],'data':'ABC'})
        self.assertTrue(self.created[-1][2].closed)
        idle = self.open()
        with self.serial._lock: self.serial.ports['COM3']['activity'] -= 1801
        wait(lambda:self.created[-1][2].closed)
        self.assertIn('闲置',self.call('status',{'sessionId':idle['sessionId']})['error'])
        self.serial.close()
        with self.assertRaises(RuntimeError): self.open()


def run():
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(SerialTests))
    return result.wasSuccessful()


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
