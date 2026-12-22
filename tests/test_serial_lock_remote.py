"""远程串口写锁：从机裁决、推送模式同步预检、旧从机协议拒绝、Agent 持久连接断连释放。"""
import asyncio
import base64
import json
import sys
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agent_client
import websockets
from serial_terminal import SerialLockError
from tests.test_serial_remote import RemoteTests


class LockRemoteTests(RemoteTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.pushes = []
        self.harness.master.on_serial_data = self.pushes.append
        self.registry.call('serial', 'permission', {'allowed': True})

    def client(self, session_id):
        return self.harness.master._serial_clients[(self.harness.slave.config.nodeId, session_id, 'gui')]

    async def wait_push(self, predicate, timeout=5.0, start=0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for item in list(self.pushes[start:]):
                if predicate(item):
                    return item
            await asyncio.sleep(.02)
        raise AssertionError('等待推送超时')

    def slave_take(self):
        """从机本机 Agent 接入显式抢占写锁（不经过主控请求目录）。"""
        local = self.registry.call('serial', 'open',
            {'port': 'COM3', 'requestId': uuid.uuid4().hex}, caller='agent')['data']
        taken = self.registry.call('serial', 'control', {'sessionId': local['sessionId'],
            'generation': local['generation'], 'operation': 'take'}, caller='agent')['data']
        return local, taken

    async def test_push_write_lock_conflict_is_synchronous_and_not_enqueued(self):
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        client = self.client(sid)
        local, taken = self.slave_take()
        try:
            await self.wait_push(lambda item: item.get('writeHolder') == 'agent'
                                 and item.get('controlRevision') == taken['controlRevision'])
            sequence = client.sequence
            with self.assertRaises(SerialLockError) as denied:
                await self.gui('write', {'sessionId': sid, 'generation': taken['generation'],
                                         'format': 'text', 'data': 'X'})
            fields = denied.exception.lock_fields()
            self.assertEqual(fields['code'], 'write-locked')
            self.assertEqual(fields['holder'], 'agent')
            self.assertEqual(fields['generation'], taken['generation'])
            self.assertGreater(fields['retryAfterMs'], 0)
            self.assertEqual(self.slave_ports[0][2].writes, [], '锁冲突输入不应进入串口')
            self.assertEqual(client.sequence, sequence, '锁冲突写入不应入队')
            self.assertEqual(client.pending_acks, {})
            # 交还后重新可写，正常返回 queued 并真实写入。
            mark = len(self.pushes)
            self.registry.call('serial', 'control', {'sessionId': local['sessionId'],
                'generation': taken['generation'], 'operation': 'release'}, caller='agent')
            frame = await self.wait_push(lambda item: item.get('writeHolder') == ''
                                         and item.get('writable') is True, start=mark)
            result = await self.gui('write', {'sessionId': sid, 'generation': frame['generation'],
                                              'format': 'text', 'data': 'OK'})
            self.assertTrue(result.get('queued'))
            deadline = time.time() + 3
            while time.time() < deadline and b'OK' not in self.slave_ports[0][2].writes:
                await asyncio.sleep(.02)
            self.assertEqual(self.slave_ports[0][2].writes, [b'OK'])
        finally:
            self.registry.call('serial', 'close', {'sessionId': local['sessionId']}, caller='agent')
        await self.gui('close', {'sessionId': sid})

    async def test_agent_sync_write_gets_structured_lock_error(self):
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        taken = await self.gui('control', {'sessionId': sid, 'generation': opened['generation'],
                                           'operation': 'take'})
        agent = await self.agent('open', {'port': 'COM3'})
        try:
            rejected = await agent_client.call('extension_call', {'target': self.target, 'tool': 'serial',
                'action': 'write', 'arguments': {'sessionId': agent['sessionId'],
                'generation': taken['generation'], 'data': 'NO'}})
            self.assertFalse(rejected['data']['success'], rejected)
            self.assertEqual(rejected['data']['lock']['code'], 'write-locked')
            self.assertEqual(rejected['data']['lock']['holder'], 'gui')
            self.assertEqual(rejected['data']['lock']['generation'], taken['generation'])
            self.assertEqual(self.slave_ports[0][2].writes, [])
        finally:
            await self.agent('close', {'sessionId': agent['sessionId']})
            await self.gui('close', {'sessionId': sid})

    async def test_agent_disconnect_releases_write_lock_for_persistent_connection(self):
        """同一 Agent 连接持有写锁后断开，主控自动释放锁且 GUI 立即恢复可写。"""
        gui = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        url = 'ws://127.0.0.1:' + str(self.endpoint.sockets[0].getsockname()[1])
        async with websockets.connect(url) as socket:
            await socket.send(json.dumps({'type': 'agent-auth', 'token': self.manager._agent_token}))
            auth = json.loads(await socket.recv())
            self.assertTrue(auth.get('success'), auth)

            async def call(identifier, args):
                await socket.send(json.dumps({'type': 'agent-call', 'id': identifier,
                                              'name': 'extension_call', 'arguments': args}))
                while True:
                    message = json.loads(await socket.recv())
                    if message.get('id') == identifier:
                        return message

            opened = await call('open', {'target': self.target, 'tool': 'serial', 'action': 'open',
                'arguments': {'port': 'COM3', 'requestId': uuid.uuid4().hex}})
            view = opened['data']['data']
            self.assertTrue(view['sessionId'])
            written = await call('write', {'target': self.target, 'tool': 'serial', 'action': 'write',
                'arguments': {'sessionId': view['sessionId'], 'generation': view['generation'], 'data': 'A'}})
            self.assertTrue(written['data']['success'], written)
            self.assertEqual(written['data']['data']['writeHolder'], 'agent')
            await self.wait_push(lambda item: item.get('writeHolder') == 'agent'
                                 and item.get('writeLocked') is True)
            with self.assertRaises(SerialLockError) as denied:
                await self.gui('write', {'sessionId': gui['sessionId'],
                                         'generation': view['generation'], 'format': 'text', 'data': 'NO'})
            self.assertEqual(denied.exception.holder, 'agent')
            mark = len(self.pushes)
        # 连接已断开：写锁自动释放，GUI 无需等待租约到期即可写入。
        frame = await self.wait_push(lambda item: item.get('writeHolder') == ''
                                     and item.get('writable') is True, start=mark)
        self.assertFalse(self.slave_ports[0][2].closed)
        result = await self.gui('write', {'sessionId': gui['sessionId'],
                                          'generation': frame['generation'], 'format': 'text', 'data': 'B'})
        self.assertTrue(result.get('queued'))
        deadline = time.time() + 3
        while time.time() < deadline and b'B' not in self.slave_ports[0][2].writes:
            await asyncio.sleep(.02)
        self.assertEqual(self.slave_ports[0][2].writes, [b'A', b'B'])
        await self.gui('close', {'sessionId': gui['sessionId']})

    async def test_remote_open_requires_lock_protocol(self):
        from relay import Result, STATUS_OK
        node = self.harness.master.node
        submit = node.submit
        legacy = {'success': True, 'output': '', 'data': {'sessionId': 'd' * 32, 'state': 'running',
            'serialStreamProtocol': 1, 'streamId': 'serial-' + 'd' * 32}}

        def old_slave(peer, kind, payload=None, **kwargs):
            if payload and payload.get('tool') == 'serial' and payload.get('action') == 'open':
                return Result(reqId='legacy', status=STATUS_OK, extra={'data': legacy})
            return submit(peer, kind, payload=payload, **kwargs)

        with patch.object(node, 'submit', side_effect=old_slave):
            with self.assertRaisesRegex(RuntimeError, '从机版本不匹配'):
                await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})


_OWN_TESTS = (
    'test_push_write_lock_conflict_is_synchronous_and_not_enqueued',
    'test_agent_sync_write_gets_structured_lock_error',
    'test_agent_disconnect_releases_write_lock_for_persistent_connection',
    'test_remote_open_requires_lock_protocol',
)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(LockRemoteTests(name) for name in _OWN_TESTS)


def run():
    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.TestSuite(LockRemoteTests(name) for name in _OWN_TESTS))
    return result.wasSuccessful()


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
