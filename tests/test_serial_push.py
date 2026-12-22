"""远程串口推送链路：主控读取线程、异步输入、失败锁存、录制与降级开关。"""
import asyncio
import base64
import os
import sys
from pathlib import Path
import threading
import time
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.test_serial_remote import RemoteTests
from serial_terminal import SerialLockError


class PushTests(RemoteTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.pushes = []
        self.harness.master.on_serial_data = self.pushes.append
        self.registry.call('serial', 'permission', {'allowed': True})

    def client(self, session_id):
        key = (self.harness.slave.config.nodeId, session_id, 'gui')
        return self.harness.master._serial_clients[key]

    async def wait_push(self, predicate, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for item in list(self.pushes):
                if predicate(item):
                    return item
            await asyncio.sleep(.02)
        raise AssertionError('等待推送超时')

    async def test_gui_push_open_write_and_echo(self):
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        self.assertEqual(opened.get('serialPushProtocol'), 1)
        result = await self.gui('write', {'sessionId': sid, 'generation': opened['generation'],
                                          'format': 'text', 'data': 'A'})
        self.assertTrue(result.get('queued'))
        self.assertNotIn('writtenBytes', result)
        message = await self.wait_push(lambda item: item.get('type') == 'serial-data'
                                       and base64.b64decode(item.get('data') or '') == b'A')
        self.assertEqual(message['key'], f'serial:computer:{self.harness.slave.config.nodeId}:{sid}')
        self.assertEqual(message['identity'], [False, self.harness.slave.config.nodeId, sid])
        self.assertEqual(message['state'], 'running')

    async def test_read_uses_memory_buffer_without_consuming_stream(self):
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        await self.gui('write', {'sessionId': sid, 'generation': opened['generation'],
                                 'format': 'text', 'data': 'B'})
        await self.wait_push(lambda item: base64.b64decode(item.get('data') or '') == b'B')
        first = await self.gui('read', {'sessionId': sid, 'cursor': 0})
        again = await self.gui('read', {'sessionId': sid, 'cursor': 0})
        self.assertEqual(first['data'], again['data'])
        self.assertEqual(first['nextCursor'], again['nextCursor'])
        self.assertEqual(base64.b64decode(first['data']), b'B')

    async def test_gui_burst_input_async_ack(self):
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid, generation = opened['sessionId'], opened['generation']
        text = 'ABCDEFGHIJKLMNOPQRST'
        start = time.perf_counter()
        for char in text:
            data = await self.gui('write', {'sessionId': sid, 'generation': generation,
                                           'format': 'text', 'data': char})
            self.assertTrue(data.get('queued'))
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 1.5)
        stream = self.client(sid)
        deadline = time.time() + 3
        while time.time() < deadline and stream.meta.get('ackSeq', 0) < len(text):
            await asyncio.sleep(.02)
        self.assertEqual(stream.meta.get('ackSeq'), len(text))
        self.assertEqual(b''.join(self.slave_ports[0][2].writes), text.encode())

    async def test_ack_failure_latches_and_pushes(self):
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        await self.gui('write', {'sessionId': sid, 'generation': 'stale-generation',
                                 'format': 'text', 'data': 'X'})
        message = await self.wait_push(lambda item: item.get('inputUncertain') is True)
        self.assertTrue(message.get('ackError'))
        self.assertTrue(self.client(sid).uncertain)
        with self.assertRaises(Exception):
            # 锁存后禁止继续输入，避免静默丢失。
            await self.gui('write', {'sessionId': sid, 'generation': opened['generation'],
                                     'format': 'text', 'data': 'Y'})

    async def test_recording_is_fed_by_push(self):
        self.harness.master.on_serial_data = self.manager._on_serial_data
        self.manager.loop = None
        owner = object()
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        identity = (False, self.harness.slave.config.nodeId, sid)
        self.manager._serial_owner_add(identity, owner)
        path = Path(self.root) / 'push.log'
        await asyncio.to_thread(self.manager.serial_recordings.start, owner, identity,
                                str(path), 0, 'text', 'utf-8', False)
        await self.gui('write', {'sessionId': sid, 'generation': opened['generation'],
                                 'format': 'text', 'data': 'C'})
        deadline = time.time() + 3
        while time.time() < deadline and not (path.exists() and path.read_text(encoding='utf-8')):
            await asyncio.sleep(.02)
        self.assertEqual(path.read_text(encoding='utf-8'), 'C')

    async def test_close_stops_reader_thread(self):
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        thread = self.client(sid).thread
        self.assertIsNotNone(thread)
        await self.gui('close', {'sessionId': sid})
        deadline = time.time() + 3
        while thread.is_alive() and time.time() < deadline:
            await asyncio.sleep(.05)
        self.assertFalse(thread.is_alive())

    async def test_env_switch_disables_push(self):
        with patch.dict(os.environ, {'DEVMUX_SERIAL_PUSH': '0'}):
            opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
            self.assertNotIn('serialPushProtocol', opened)
            result = await self.gui('write', {'sessionId': opened['sessionId'],
                                              'generation': opened['generation'],
                                              'format': 'text', 'data': 'D'})
            self.assertNotIn('queued', result)
            self.assertEqual(result.get('writtenBytes'), 1)

    async def test_legacy_slave_is_rejected(self):
        """旧从机不返回写锁协议版本：主控明确报错，不降级回旧行为。"""
        from relay import Result, STATUS_OK
        node = self.harness.master.node
        submit = node.submit
        legacy = {'success': True, 'output': '', 'data': {'sessionId': 'c' * 32, 'state': 'running',
            'serialStreamProtocol': 1, 'streamId': 'serial-' + 'c' * 32}}

        def old_slave(peer, kind, payload=None, **kwargs):
            if payload and payload.get('tool') == 'serial' and payload.get('action') == 'open':
                return Result(reqId='legacy', status=STATUS_OK, extra={'data': legacy})
            return submit(peer, kind, payload=payload, **kwargs)

        with patch.object(node, 'submit', side_effect=old_slave):
            with self.assertRaisesRegex(RuntimeError, '从机版本不匹配'):
                await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})

    async def test_broadcast_filters_by_owner(self):
        sent = {'owner': [], 'other': []}

        class Client:
            def __init__(self, name, sessions):
                self.name, self._serial_gui_sessions = name, sessions

            async def send(self, message):
                sent[self.name].append(message)

        identity = (False, 'node-b', 'a' * 32)
        manager = self.manager
        manager.clients = {Client('owner', {identity}), Client('other', set())}
        await manager._broadcast({'type': 'serial-data', 'identity': list(identity), 'data': ''})
        self.assertEqual(len(sent['owner']), 1)
        self.assertEqual(sent['other'], [])

    async def test_timeout_uncertainty_clears_on_late_success(self):
        """回执超时只是「还没写完」：成功回执迟到后必须自动恢复输入，而不是锁到重开。"""
        import serial_stream
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        client = self.client(sid)
        original = self.registry.call
        def delayed(tool, action, *args, **kwargs):
            if tool == 'serial' and action == 'write':
                time.sleep(.6)
            return original(tool, action, *args, **kwargs)
        with patch.object(self.registry, 'call', side_effect=delayed), \
             patch.object(serial_stream, 'ACK_WAIT_SECONDS', .2):
            result = await self.gui('write', {'sessionId': sid, 'generation': opened['generation'],
                                              'format': 'text', 'data': 'X'})
            self.assertTrue(result.get('queued'))
            await self.wait_push(lambda item: item.get('inputUncertain') is True)
            self.assertEqual(client.uncertain_reason, 'timeout')
            # 回执迟到但明确成功：解除锁存、推解除帧、输入重新可用，且不重发原输入。
            await self.wait_push(lambda item: item.get('inputUncertain') is False, timeout=5)
            self.assertFalse(client.uncertain)
            again = await self.gui('write', {'sessionId': sid, 'generation': opened['generation'],
                                             'format': 'text', 'data': 'Y'})
            self.assertTrue(again.get('queued'))
            deadline = time.time() + 3
            while time.time() < deadline and self.slave_ports[0][2].writes.count(b'X') < 1:
                await asyncio.sleep(.02)
            self.assertEqual(self.slave_ports[0][2].writes.count(b'X'), 1)
        await self.gui('close', {'sessionId': sid})

    def test_ack_deadline_accounts_for_pacing_and_baudrate(self):
        """写入耗时必须计入 deadline：字符间隔 2048 字节约 20 秒，低速 64KB 超过 60 秒。"""
        from serial_stream import ACK_WAIT_SECONDS, ack_deadline_seconds
        self.assertAlmostEqual(ack_deadline_seconds(1, 0, 115200), ACK_WAIT_SECONDS, delta=.01)
        self.assertGreater(ack_deadline_seconds(2048, 10, 115200), 25)
        self.assertGreater(ack_deadline_seconds(65536, 0, 9600), 60)
        self.assertEqual(ack_deadline_seconds(0, 10, 0), ACK_WAIT_SECONDS)

    async def test_paced_write_deadline_covers_following_short_frame(self):
        """第二帧等待慢速长帧执行期间，两帧都在预计回执时间内。"""
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        client = self.client(sid)
        args = {'sessionId': sid, 'generation': opened['generation']}
        with patch('serial_stream.ACK_WAIT_SECONDS', .2):
            await self.gui('write', {**args, 'data': 'A' * 40, 'interCharDelayMs': 20})
            await self.gui('write', {**args, 'data': 'B'})
            await asyncio.sleep(.4)
            self.assertEqual(client.meta.get('ackSeq'), 0)
            self.assertFalse(client.uncertain)
            deadline = time.monotonic() + 5
            while client.meta.get('ackSeq', 0) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(.02)
            self.assertEqual(client.meta.get('ackSeq'), 2)
        self.assertFalse(any(item.get('inputUncertain') is True for item in self.pushes))
        self.assertEqual(b''.join(self.slave_ports[0][2].writes), b'A' * 40 + b'B')
        await self.gui('close', {'sessionId': sid})

    async def test_failed_ack_stays_latched(self):
        """真实写入失败在无控制权变更时锁存，不能被后续回执「自愈」。"""
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        client = self.client(sid)
        await self.gui('write', {'sessionId': sid, 'generation': 'stale-generation',
                                 'format': 'text', 'data': 'X'})
        await self.wait_push(lambda item: item.get('inputUncertain') is True)
        self.assertEqual(client.uncertain_reason, 'failed')
        before = len(self.pushes)
        await asyncio.sleep(.5)
        self.assertTrue(client.uncertain)
        self.assertEqual(client.uncertain_reason, 'failed')
        self.assertFalse(any(item.get('inputUncertain') is False for item in self.pushes[before:]))
        with self.assertRaises(Exception):
            await self.gui('write', {'sessionId': sid, 'generation': opened['generation'],
                                     'format': 'text', 'data': 'Y'})
        await self.gui('close', {'sessionId': sid})

    async def test_control_change_pushes_state_without_output(self):
        """外部会话改变写锁持有者时，即使没有串口输出主控也必须推帧刷新界面。"""
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        # 从机本机会话直接抢占写锁，不经过 GUI 请求：界面只能靠推送帧得知新代次。
        local = self.registry.call('serial', 'open',
                                   {'port': 'COM3', 'requestId': uuid.uuid4().hex},
                                   caller='agent')['data']
        try:
            taken = self.registry.call('serial', 'control', {
                'sessionId': local['sessionId'], 'generation': local['generation'],
                'operation': 'take'}, caller='agent')['data']
            frame = await self.wait_push(
                lambda item: item.get('writeHolder') == 'agent'
                and item.get('controlRevision', 0) >= taken['controlRevision'], timeout=5)
            self.assertFalse(frame['writable'])
            self.assertTrue(frame['writeLocked'])
            self.assertIs(frame.get('inputUncertain'), False)
            self.assertEqual(frame.get('data'), '')
            self.assertNotEqual(frame['generation'], opened['generation'])
        finally:
            self.registry.call('serial', 'close', {'sessionId': local['sessionId']}, caller='agent')
        await self.gui('close', {'sessionId': sid})

    async def test_agent_handback_pushes_state_and_gui_takes_over(self):
        """Agent 交还后主控推帧同步代次，GUI 用新代次接管并可继续输入，全程不锁存。"""
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        local = self.registry.call('serial', 'open',
                                   {'port': 'COM3', 'requestId': uuid.uuid4().hex},
                                   caller='agent')['data']
        try:
            taken = self.registry.call('serial', 'control', {
                'sessionId': local['sessionId'], 'generation': local['generation'],
                'operation': 'take'}, caller='agent')['data']
            claimed = await self.wait_push(
                lambda item: item.get('writeHolder') == 'agent'
                and item.get('controlRevision', 0) >= taken['controlRevision'], timeout=5)
            self.assertFalse(claimed['writable'])
            self.assertEqual(claimed['generation'], taken['generation'])
            released = self.registry.call('serial', 'control', {
                'sessionId': local['sessionId'], 'generation': taken['generation'],
                'operation': 'release'}, caller='agent')['data']
            handed = await self.wait_push(
                lambda item: item.get('writeHolder') == '' and item.get('writable')
                and item.get('controlRevision', 0) >= released['controlRevision'], timeout=5)
            self.assertIs(handed.get('inputUncertain'), False)
            # 界面只能用推送帧里的新代次发控制请求；旧代次曾导致 control 帧失败并锁死输入。
            control = await self.gui('control', {'sessionId': sid, 'generation': handed['generation'],
                                                  'operation': 'take'})
            self.assertTrue(control['writable'])
            self.assertEqual(control['writeHolder'], 'gui')
            result = await self.gui('write', {'sessionId': sid, 'generation': control['generation'],
                                              'format': 'text', 'data': 'Z'})
            self.assertTrue(result.get('queued'))
            self.assertFalse(self.client(sid).uncertain)
            self.assertFalse(any(item.get('inputUncertain') is True for item in self.pushes))
        finally:
            self.registry.call('serial', 'close', {'sessionId': local['sessionId']}, caller='agent')
        await self.gui('close', {'sessionId': sid})

    async def test_control_failure_does_not_latch_input(self):
        """control 被拒没有物理副作用：不锁存输入，也不把界面标记为结果待确认。"""
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        # 无锁时交还：主控会先用从机最新代次覆盖，故这不是过期代次失败，
        # 而是从机明确拒绝「当前接入没有写锁」的无副作用 control 失败。
        with self.assertRaises(Exception) as denied:
            await self.gui('control', {'sessionId': sid, 'generation': 'stale-generation',
                                       'operation': 'release'})
        self.assertFalse(getattr(denied.exception, 'operation_uncertain', False),
                         '控制权被拒不应触发界面 pauseInput')
        client = self.client(sid)
        deadline = time.time() + 3
        while time.time() < deadline and client.meta.get('ackSeq', 0) < 1:
            await asyncio.sleep(.02)
        self.assertFalse(client.uncertain, 'control 帧失败不得按写入失败锁存')
        result = await self.gui('write', {'sessionId': sid, 'generation': client.meta['generation'],
                                          'format': 'text', 'data': 'X'})
        self.assertTrue(result.get('queued'))
        await asyncio.sleep(.3)
        self.assertFalse(any(item.get('inputUncertain') is True for item in self.pushes))
        await self.gui('close', {'sessionId': sid})

    async def test_control_failure_preserves_unobserved_write_failure(self):
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        client = self.client(sid)
        previous = dict(client.meta)
        read_meta = client.channel.read_meta

        def skip_intermediate_receipt(**kwargs):
            meta = read_meta(**kwargs)
            return previous if meta and meta.get('ackSeq') == 1 else meta

        with patch.object(client.channel, 'read_meta', side_effect=skip_intermediate_receipt):
            await self.gui('write', {'sessionId': sid, 'generation': 'stale', 'data': 'X'})
            with self.assertRaisesRegex(Exception, '当前接入没有写锁'):
                await self.gui('control', {'sessionId': sid, 'generation': previous['generation'],
                                           'operation': 'release'})
            frame = await self.wait_push(lambda item: item.get('inputUncertain') is True)
            self.assertEqual(frame['ackSeq'], 2)
            self.assertEqual(frame['failedSeq'], 2)
            self.assertEqual(frame['failedWriteSeq'], 1)
        self.assertEqual(client.uncertain_reason, 'failed')
        self.assertEqual(self.slave_ports[0][2].writes, [])
        await self.gui('close', {'sessionId': sid})

    async def test_rejected_control_still_pushes_new_revision(self):
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        client = self.client(sid)
        previous = dict(client.meta)
        read_meta = client.channel.read_meta

        def hold_push_poll(**kwargs):
            if threading.current_thread() is client.thread:
                return previous
            return read_meta(**kwargs)

        local = self.registry.call('serial', 'open',
                                   {'port': 'COM3', 'requestId': uuid.uuid4().hex},
                                   caller='agent')['data']
        try:
            taken = self.registry.call('serial', 'control', {
                'sessionId': local['sessionId'], 'generation': local['generation'],
                'operation': 'take'}, caller='agent')['data']
            await self.wait_push(lambda item: item.get('writeHolder') == 'agent'
                                 and item.get('controlRevision') == taken['controlRevision'], timeout=5)
            with patch.object(client.channel, 'read_meta', side_effect=hold_push_poll):
                with self.assertRaisesRegex(Exception, '当前接入没有写锁'):
                    await self.gui('control', {'sessionId': sid, 'generation': previous['generation'],
                                               'operation': 'release'})
                frame = await self.wait_push(lambda item: item.get('writeHolder') == 'agent')
                self.assertGreater(frame['controlRevision'], previous['controlRevision'])
                self.assertEqual(frame['generation'], taken['generation'])
                self.assertEqual(frame.get('data'), '')
                self.assertFalse(frame['inputUncertain'])
        finally:
            self.registry.call('serial', 'close', {'sessionId': local['sessionId']}, caller='agent')
        await self.gui('close', {'sessionId': sid})

    async def test_control_uses_latest_generation_when_frontend_stale(self):
        """前端代次过期时，control 必须用从机最新代次覆盖并成功，不报「控制代次已变化」。"""
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        local = self.registry.call('serial', 'open',
                                   {'port': 'COM3', 'requestId': uuid.uuid4().hex},
                                   caller='agent')['data']
        try:
            taken = self.registry.call('serial', 'control', {
                'sessionId': local['sessionId'], 'generation': local['generation'],
                'operation': 'take'}, caller='agent')['data']
            await self.wait_push(lambda item: item.get('writeHolder') == 'agent'
                                 and item.get('controlRevision') == taken['controlRevision'], timeout=5)
            # 界面停留在「打开响应」的旧代次，用户直接点「接管」。
            control = await self.gui('control', {'sessionId': sid,
                                                  'generation': opened['generation'],
                                                  'operation': 'take'})
            self.assertTrue(control.get('writable'))
            self.assertEqual(control['writeHolder'], 'gui')
            self.assertFalse(self.client(sid).uncertain)
        finally:
            self.registry.call('serial', 'close', {'sessionId': local['sessionId']}, caller='agent')
        await self.gui('close', {'sessionId': sid})

    async def test_locked_gui_write_rejected_then_takeover_succeeds(self):
        """Agent 持锁时 GUI 写入同步拒绝并携带结构化 lock；点「接管」后立即恢复可写。"""
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        client = self.client(sid)
        local = self.registry.call('serial', 'open',
                                   {'port': 'COM3', 'requestId': uuid.uuid4().hex},
                                   caller='agent')['data']
        try:
            taken = self.registry.call('serial', 'control', {
                'sessionId': local['sessionId'], 'generation': local['generation'],
                'operation': 'take'}, caller='agent')['data']
            await self.wait_push(lambda item: item.get('writeHolder') == 'agent'
                                 and item.get('controlRevision') == taken['controlRevision'], timeout=5)
            with self.assertRaises(SerialLockError) as denied:
                await self.gui('write', {'sessionId': sid, 'generation': taken['generation'],
                                         'format': 'text', 'data': 'X'})
            self.assertEqual(denied.exception.holder, 'agent')
            self.assertEqual(denied.exception.lock_fields()['code'], 'write-locked')
            self.assertGreater(denied.exception.lock_fields()['retryAfterMs'], 0)
            self.assertFalse(client.uncertain, '写锁冲突不是结果未确认，不应锁存输入')
            self.assertEqual(self.slave_ports[0][2].writes, [])
            # Agent 不归还，用户直接点「接管」立即抢占，随后可继续输入。
            control = await self.gui('control', {'sessionId': sid,
                                                  'generation': client.meta['generation'],
                                                  'operation': 'take'})
            self.assertTrue(control['writable'])
            self.assertEqual(control['writeHolder'], 'gui')
            self.assertFalse(client.uncertain)
            result = await self.gui('write', {'sessionId': sid, 'generation': control['generation'],
                                              'format': 'text', 'data': 'Y'})
            self.assertTrue(result.get('queued'))
            deadline = time.time() + 3
            while time.time() < deadline and b'Y' not in self.slave_ports[0][2].writes:
                await asyncio.sleep(.02)
            self.assertEqual(self.slave_ports[0][2].writes, [b'Y'])
        finally:
            self.registry.call('serial', 'close', {'sessionId': local['sessionId']}, caller='agent')
        await self.gui('close', {'sessionId': sid})

    async def test_control_revision_clears_failed_latch(self):
        """控制权推进是权威状态边界：真失败锁存应复位、推解除帧，且不重放旧输入。"""
        opened = await self.gui('open', {'port': 'COM3', 'requestId': uuid.uuid4().hex})
        sid = opened['sessionId']
        client = self.client(sid)
        await self.gui('write', {'sessionId': sid, 'generation': 'stale-generation',
                                 'format': 'text', 'data': 'X'})
        await self.wait_push(lambda item: item.get('inputUncertain') is True)
        self.assertEqual(client.uncertain_reason, 'failed')
        before = len(self.pushes)
        taken = await self.gui('control', {'sessionId': sid,
                                           'generation': client.meta['generation'],
                                           'operation': 'take'})
        self.assertTrue(taken['writable'])
        self.assertEqual(taken['writeHolder'], 'gui')
        deadline = time.time() + 5
        while time.time() < deadline and not any(
                item.get('inputUncertain') is False for item in self.pushes[before:]):
            await asyncio.sleep(.02)
        self.assertTrue(any(item.get('inputUncertain') is False for item in self.pushes[before:]),
                        '控制权推进后未推送解除帧')
        self.assertFalse(client.uncertain)
        result = await self.gui('write', {'sessionId': sid, 'generation': taken['generation'],
                                          'format': 'text', 'data': 'Y'})
        self.assertTrue(result.get('queued'))
        # 推送模式写入是异步的，等回执落地后再核对没有重放旧输入。
        deadline = time.time() + 3
        while time.time() < deadline and b'Y' not in self.slave_ports[0][2].writes:
            await asyncio.sleep(.02)
        self.assertEqual(self.slave_ports[0][2].writes, [b'Y'], '旧输入不得被重放')
        await self.gui('close', {'sessionId': sid})


_OWN_TESTS = (
    'test_gui_push_open_write_and_echo',
    'test_read_uses_memory_buffer_without_consuming_stream',
    'test_gui_burst_input_async_ack',
    'test_ack_failure_latches_and_pushes',
    'test_timeout_uncertainty_clears_on_late_success',
    'test_ack_deadline_accounts_for_pacing_and_baudrate',
    'test_paced_write_deadline_covers_following_short_frame',
    'test_failed_ack_stays_latched',
    'test_control_change_pushes_state_without_output',
    'test_agent_handback_pushes_state_and_gui_takes_over',
    'test_control_failure_does_not_latch_input',
    'test_control_failure_preserves_unobserved_write_failure',
    'test_rejected_control_still_pushes_new_revision',
    'test_control_uses_latest_generation_when_frontend_stale',
    'test_locked_gui_write_rejected_then_takeover_succeeds',
    'test_control_revision_clears_failed_latch',
    'test_recording_is_fed_by_push',
    'test_close_stops_reader_thread',
    'test_env_switch_disables_push',
    'test_legacy_slave_is_rejected',
    'test_broadcast_filters_by_owner',
)


def load_tests(loader, tests, pattern):
    """PushTests 继承 RemoteTests 只为复用一主一从夹具，不重复跑基类用例。"""
    return unittest.TestSuite(PushTests(name) for name in _OWN_TESTS)


def run():
    """run_all 入口：只跑本模块自有用例，不重复执行基类用例。"""
    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.TestSuite(PushTests(name) for name in _OWN_TESTS))
    return result.wasSuccessful()


if __name__ == '__main__':
    unittest.main()
