"""多从机连接：批量确认并行验证、逐项结果、主动断开墓碑、验证退避与单飞。"""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import relay
from relay import relay_adb, relay_app, relay_node, relay_session

FAKE_DEVICES = {
    'adb-b': [{'serial': 'devB', 'state': 'device', 'transportId': 2, 'key': 'devB:tid=2'}],
    'adb-c': [{'serial': 'devC', 'state': 'device', 'transportId': 3, 'key': 'devC:tid=3'}],
    'adb-d': [{'serial': 'devD', 'state': 'device', 'transportId': 4, 'key': 'devD:tid=4'}],
}


def _fake_list_devices(adb_path, timeout=8.0):
    return [dict(item) for item in FAKE_DEVICES.get(str(adb_path), [])], ''


class _Patch:
    def __init__(self, **targets):
        self._targets = targets
        self._saved = {}

    def __enter__(self):
        for name, value in self._targets.items():
            owner = relay_adb if hasattr(relay_adb, name) else relay_node
            self._saved[name] = (owner, getattr(owner, name))
            setattr(owner, name, value)
        return self

    def __exit__(self, *_exc):
        for name, (owner, value) in self._saved.items():
            setattr(owner, name, value)
        return False


def _wait_until(predicate, timeout=8.0, step=0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(step)
    return False


class FakeBackend(relay_session.SessionBackend):
    def __init__(self):
        self._lock = threading.Lock()
        self._seq = 0
        self.handles = {}

    def open(self, device, *, cols, rows, on_output, on_exit):
        with self._lock:
            self._seq += 1
            handle = f'h{self._seq}'
            self.handles[handle] = {'device': dict(device or {}), 'alive': True}
        return handle

    def write(self, handle, data):
        return None

    def resize(self, handle, cols, rows):
        return None

    def close(self, handle):
        with self._lock:
            if handle in self.handles:
                self.handles[handle]['alive'] = False


class MultiHarness:
    def __init__(self, root, slave_ids=('pc-b', 'pc-c', 'pc-d')):
        self.root = os.path.join(root, 'share')
        os.makedirs(self.root, exist_ok=True)
        self.master = self._make('pc-a', 'adb-master', relay.ROLE_MASTER, None, 'fp-pc-a')
        self.slaves = {}
        self.backends = {}
        for peer_id in slave_ids:
            backend = FakeBackend()
            self.backends[peer_id] = backend
            self.slaves[peer_id] = self._make(
                peer_id, f'adb-{peer_id[-1]}', relay.ROLE_SLAVE, backend, f'fp-{peer_id}')

    def _make(self, peer_id, adb_path, role, backend, fingerprint):
        config_path = os.path.join(self.root, '..', f'relay-{peer_id}.json')
        relay_app.save_config(config_path, relay_app.RelayConfig(
            enabled=True, role=role, peerId=peer_id, root=self.root,
            heartbeatIntervalS=0.5,
        ))
        return relay_app.RelayController(
            config_path=config_path,
            adb_path=adb_path,
            session_backend=backend,
            local_devices_enabled=(role != relay.ROLE_MASTER),
            host_label=peer_id,
            host_fingerprint=fingerprint,
        )

    def controllers(self):
        return [self.master, *self.slaves.values()]

    def start(self):
        for controller in self.controllers():
            controller.start()

    def stop(self):
        for controller in reversed(self.controllers()):
            try:
                controller.stop()
            except Exception:
                pass

    def pairing(self, controller):
        return {item['peerId']: item for item in controller.status().get('pairing', [])}


def _test_batch_confirm_and_partial_failure(check, root):
    harness = MultiHarness(root)
    harness.start()
    try:
        check('全部从机被主控发现并在线', _wait_until(lambda: all(
            harness.pairing(harness.master).get(pid, {}).get('online')
            for pid in harness.slaves), 6.0))
        pairing = harness.pairing(harness.master)
        node_by_peer = {pid: pairing[pid]['nodeId'] for pid in harness.slaves
                        if pid in pairing and pairing[pid].get('nodeId')}
        check('每个从机都有独立 nodeId', len(node_by_peer) == len(harness.slaves))
        # 含一个未知 nodeId 的批量确认：逐项结果，部分失败不影响成功项。
        started = time.monotonic()
        results = harness.master.confirm_peers(
            [*node_by_peer.values(), 'unknown-node-xyz'], accept=True)
        check('批量确认返回逐项结果', len(results) == len(node_by_peer) + 1)
        check('未知项失败并带结构化失败码',
              any(not item.get('success') and item.get('message') for item in results.values()))
        check('成功项均为成功', sum(1 for item in results.values() if item.get('success'))
              == len(node_by_peer))
        connected = _wait_until(lambda: all(
            harness.pairing(harness.master).get(pid, {}).get('connectionState') == 'connected'
            for pid in harness.slaves), 3.0)
        elapsed = time.monotonic() - started
        check('多从机并行验证全部进入 connected（≤1.5s 目标区间）', connected)
        check('批量确认到全部 connected 时延受控', elapsed <= 1.5)
        devices = harness.master.devices()
        check('多从机设备均出现在主控设备列表',
              _wait_until(lambda: len(harness.master.devices()) >= len(harness.slaves), 3.0)
              and len(devices) >= len(harness.slaves))

        # 主动断开（保留配对）：写墓碑、清 verified、设备消失、不自动重连。
        target_peer = 'pc-b'
        target_node = node_by_peer[target_peer]
        outcome = harness.master.disconnect_peers([target_node])
        entry = outcome.get(target_node, {})
        check('主动断开返回逐项成功', entry.get('success') is True)
        check('断开后连接状态为 disconnected（保留配对）',
              _wait_until(lambda: harness.pairing(harness.master)[target_peer].get('connectionState')
                          == 'disconnected', 2.0))
        check('断开后该从机设备从主控设备列表移除', _wait_until(lambda: all(
            target_peer not in (device.get('relay') or {}).get('peerId', '')
            and (device.get('relay') or {}).get('peerId') != target_peer
            for device in harness.master.devices()), 2.0))
        tomb_file = os.path.join(os.path.dirname(
            harness.master._pairing_path_for(harness.master.config.nodeId)),
            relay.TOMBSTONE_FILENAME)
        check('墓碑文件已持久化', os.path.exists(tomb_file))
        reloaded = relay.TombstoneStore(tomb_file)
        check('墓碑按 nodeId/peerId 双键记录',
              reloaded.has(node_id=target_node) and reloaded.has(peer_id=target_peer))
        time.sleep(0.8)
        check('主动断开后不会自动重连回 connected',
              harness.pairing(harness.master)[target_peer].get('connectionState') == 'disconnected')
        # 显式再次确认清除墓碑并恢复连接。
        retry = harness.master.confirm_peers([target_node], accept=True)
        check('再次确认清除墓碑并成功', retry.get(target_node, {}).get('success') is True)
        check('再次确认后恢复 connected',
              _wait_until(lambda: harness.pairing(harness.master)[target_peer].get('connectionState')
                          == 'connected', 3.0))
        check('再次确认后墓碑已清除', not relay.TombstoneStore(tomb_file).has(node_id=target_node))
    finally:
        harness.stop()


def _make_bare_node(root, role=relay.ROLE_MASTER):
    node = relay_node.RelayNode(
        root=root, peer_id='pc-a', role=role, adb_path='fake-adb',
        pairing_required=True,
        trust_path=os.path.join(root, 'trust.json'),
        pairing_path=os.path.join(root, 'pairing.json'),
    )
    return node


def _test_verify_backoff_and_events(check):
    class FakeClock:
        def __init__(self):
            self.mono = 1000.0
            self.wall = 1_700_000_000.0

        def monotonic_clock(self):
            return self.mono

        def wall_clock(self):
            return self.wall

    with tempfile.TemporaryDirectory() as root:
        clock = FakeClock()
        node = _make_bare_node(root)
        try:
            node.monotonic_clock = clock.monotonic_clock
            node.wall_clock = clock.wall_clock
            node.wall_jump_monitor = node._wall_jump_monitor
            failure = relay.Result(reqId='', status=relay.STATUS_ERROR,
                                   error='peer offline',
                                   extra={'reasonCode': relay.REASON_PEER_NOT_READY,
                                          'retryable': True})
            node.submit = lambda *args, **kwargs: failure
            beat = relay.PeerHeartbeat(
                peerId='pc-b', role=relay.ROLE_SLAVE, pid=1, nodeId='node-b',
                startedAt='2026-01-01T00:00:00+00:00', heartbeatAt=relay.now_iso(),
                heartbeatSeq=1, devices=[], host='h', fingerprint='fp-b')
            node._peers['pc-b'] = beat
            # 让在线裁决认可该对端（首见即推进）。
            node._online_resolver.observe('pc-b', beat, mono=clock.mono)
            beat.heartbeatSeq = 2
            node._online_resolver.observe('pc-b', beat, mono=clock.mono + 0.01)
            clock.mono += 0.02
            node.pair_peer('node-b', peer_id='pc-b', connection_id='cid-1')
            node._mark_connection_verified('pc-b')
            delays = []
            for _ in range(7):
                clock.mono += 0.01
                node.verify_connection('pc-b')
                delays.append(round(node._connection_check_after['pc-b'] - clock.mono, 2))
            check('失败退避序列 0.15/0.3/0.6/1.2/2.5/5.0 封顶',
                  delays[:6] == [0.15, 0.3, 0.6, 1.2, 2.5, 5.0] and delays[6] == 5.0)
            check('瞬时失败保留 verified 并标记 degraded',
                  node._connection_verified.get('pc-b') is not None
                  and 'pc-b' in node._connection_degraded_set())
            check('瞬时失败 connection_info 仍 connected',
                  node.connection_info('pc-b').get('connectionState') == 'connected')
            # 事件（确认/上线）触发一次性快重试并重置退避。
            clock.mono += 0.01
            node._note_connection_event('pc-b')
            node.verify_connection('pc-b')
            check('事件触发重置退避为 0.15s',
                  round(node._connection_check_after['pc-b'] - clock.mono, 2) == 0.15)
            # 终止类拒绝清除 verified。
            terminal = relay.Result(reqId='', status=relay.STATUS_REJECTED, error='已解除配对',
                                    extra={'reasonCode': relay.REASON_PAIRING_REVOKED,
                                           'retryable': False})
            node.submit = lambda *args, **kwargs: terminal
            clock.mono += 0.01
            node.verify_connection('pc-b')
            check('终止类拒绝清理 verified 与 degraded',
                  'pc-b' not in node._connection_verified and 'pc-b' not in node._connection_degraded_set())
            # 成功：复查 30s + 0~300ms 错峰；清除 failures/degraded。
            node._connection_failures['pc-b'] = 4
            node._connection_degraded_set().add('pc-b')
            ok = relay.Result(reqId='', status=relay.STATUS_OK, extra={'nodeId': 'node-b'})
            node.submit = lambda *args, **kwargs: ok
            clock.mono += 0.01
            node.verify_connection('pc-b')
            after_ok = node._connection_check_after['pc-b'] - clock.mono
            check('验证成功复查 30s + 0~300ms 错峰', 30.0 <= after_ok <= 30.3)
            check('成功后清除失败计数与 degraded',
                  'pc-b' not in node._connection_failures and 'pc-b' not in node._connection_degraded_set())
            # 单飞：并发验证复用同一结果，不重复执行。
            submit_calls = []

            def counting_submit(*args, **kwargs):
                submit_calls.append(1)
                time.sleep(0.1)
                return ok

            node.submit = counting_submit
            threads = [threading.Thread(target=node.verify_connection, args=('pc-b',))
                       for _ in range(3)]
            clock.mono += 1.0
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            check('单飞验证并发调用只执行一次往返', len(submit_calls) == 1)
            # 实例重启（端点变化）自动软验证：不清配对不要求重新确认。
            beat = node._peers['pc-b']
            old_endpoint = node._connection_endpoint('pc-b')
            beat.startedAt = '2027-01-01T00:00:00+00:00'
            check('端点变化使旧验证失效', node._connection_endpoint('pc-b') != old_endpoint
                  and not node.connection_ready('pc-b'))
            clock.mono += 0.01
            node.verify_connection('pc-b', timeout=0.5)
            check('软验证成功恢复 connected 且保留配对',
                  node.connection_ready('pc-b') and node.pairing.is_paired('node-b'))
        finally:
            node.stop()


def run():
    checks = []

    def check(name, condition):
        print(('  [PASS] ' if condition else '  [FAIL] ') + name)
        checks.append(bool(condition))

    with _Patch(list_devices=_fake_list_devices):
        with tempfile.TemporaryDirectory() as root:
            _test_batch_confirm_and_partial_failure(check, root)
        _test_verify_backoff_and_events(check)
    return all(checks)


if __name__ == '__main__':
    raise SystemExit(0 if run() else 1)
