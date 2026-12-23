"""连接状态模型：可重试验证失败归入 checking，显式拒绝保留 check-failed。"""
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import relay
from relay import relay_node_pairing
from relay import relay_session_clock


class _FakeClock:
    def __init__(self, wall=1_700_000_000.0, mono=1000.0):
        self.wall = wall
        self.mono = mono

    def wall_clock(self):
        return self.wall

    def monotonic_clock(self):
        return self.mono


class _Pairing:
    def __init__(self, record):
        self.record = record

    def get(self, _node_id):
        return self.record

    def is_paired(self, _node_id):
        return bool(self.record and self.record.is_paired)


class _StateNode(relay_node_pairing.NodePairingMixin):
    def __init__(self):
        self.peer_id = 'master'
        self.node_id = 'node-master'
        self.role = relay.ROLE_MASTER
        self.passive_slave = False
        self.pairing_required = False
        self.root = '/tmp/relay-state-share'
        self.clock = _FakeClock()
        self.wall_clock = self.clock.wall_clock
        self.monotonic_clock = self.clock.monotonic_clock
        self._io_lock = threading.RLock()
        self.session_clock = relay_session_clock.SessionClock(
            wall_clock=self.wall_clock, monotonic_clock=self.monotonic_clock)
        self._wall_jump_monitor = SimpleNamespace(jump_counter=0)
        self.beat = relay.PeerHeartbeat(
            peerId='slave', role='slave', nodeId='node-slave', fingerprint='fp-slave',
            host='slave-host', startedAt='s1',
            heartbeatAt=relay.now_iso(wall_ms=self.clock.wall * 1000.0),
            devices=[{'key': 'dev:1'}], heartbeatSeq=5, uptimeSeconds=12.0)
        self._peers = {'slave': self.beat}
        self.record = relay.PairRecord(
            nodeId='node-slave', peerId='slave', host='slave-host',
            fingerprint='fp-slave', state=relay.PAIR_CONFIRMED, connectionId='C1')
        self.pairing = _Pairing(self.record)
        self.trust = SimpleNamespace(check=lambda _peer, _fp: (True, ''))
        self._route_conflicts = set()
        self._health = SimpleNamespace(state='', stateText='', hint='', conflict=False)
        self._connection_verify_locks = {}
        self._connection_last_result = {}
        self._connection_checks = {}
        self._connection_check_after = {}
        self._connection_failures = {}
        self._connection_verified = {}
        self._connection_verified_at = {}
        self._connection_degraded = set()
        self._pending_probes = {}
        self._clock_force_after = {}
        self._heartbeat_read_metrics = {}

    def channel_root(self, peer_id):
        return self.root

    def peer_online(self, peer_id):
        return SimpleNamespace(live=bool(self._peers.get(peer_id)))

    def _node_id_for(self, peer_id):
        beat = self._peers.get(peer_id)
        return beat.nodeId if beat else ''

    def _peer_fingerprint(self, peer_id):
        beat = self._peers.get(peer_id)
        return beat.fingerprint if beat else ''

    def _compute_health(self):
        return self._health

    def _now_iso(self):
        return relay.now_iso(wall_ms=float(self.wall_clock()) * 1000.0)


class ConnectionStateTests(unittest.TestCase):
    def setUp(self):
        self.node = _StateNode()
        self.endpoint = self.node._connection_endpoint('slave')

    def set_check(self, error, code, retryable):
        self.node._connection_checks['slave'] = (
            self.endpoint, relay.STATUS_ERROR, error, code, retryable)

    def test_local_timeout_is_checking_with_retry_attempts(self):
        self.set_check('等待从机 slave 响应超时（4s）', '', True)
        self.node._connection_failures['slave'] = 2
        info = self.node.connection_info('slave', 'node-slave')
        self.assertEqual(info['connectionState'], 'checking')
        self.assertEqual(info['reasonCode'], 'verifying')
        self.assertFalse(info['verifyPending'])
        self.assertEqual(info['verifyAttempts'], 2)
        self.assertEqual(info['lastVerifyError'], '等待从机 slave 响应超时（4s）')
        self.assertTrue(info['verifyRetryable'])
        self.assertIn('第 2 次重试', info['connectionReason'])
        self.assertIn('最近错误', info['connectionReason'])
        self.assertFalse(info['connectionReady'])

    def test_verify_busy_and_clock_unsynced_are_retryable_checking(self):
        self.set_check('连接验证正在进行，稍后重试', relay.REASON_PEER_NOT_READY, True)
        self.node._connection_failures['slave'] = 1
        busy = self.node.connection_info('slave', 'node-slave')
        self.assertEqual(busy['connectionState'], 'checking')
        self.assertTrue(busy['verifyRetryable'])
        self.assertIn('稍后重试', busy['lastVerifyError'])
        self.assertIn('第 1 次重试', busy['connectionReason'])

        self.set_check(relay.CLOCK_UNSYNCED_MESSAGE, relay.REASON_CLOCK_UNSYNCED, True)
        unsynced = self.node.connection_info('slave', 'node-slave')
        self.assertEqual(unsynced['connectionState'], 'checking')
        self.assertTrue(unsynced['verifyRetryable'])
        self.assertIn('时钟', unsynced['lastVerifyError'])

    def test_pending_probe_is_checking_without_error(self):
        self.node._connection_failures.pop('slave', None)
        now_ms = self.node.clock.wall * 1000.0
        probe = relay_node_pairing.PendingProbe(
            SimpleNamespace(reqId='r1'), 1, now_ms + 30000.0,
            self.node.clock.wall, self.node.clock.mono, 0, now_ms)
        self.node._pending_probes[('slave', self.endpoint, 'C1')] = probe
        info = self.node.connection_info('slave', 'node-slave')
        self.assertEqual(info['connectionState'], 'checking')
        self.assertTrue(info['verifyPending'])
        self.assertEqual(info['lastVerifyError'], '')
        self.assertIn('等待从机处理验证请求', info['connectionReason'])
        # 探针 TTL 到期后不再显示 verifyPending。
        self.node.clock.wall += 40.0
        expired = self.node.connection_info('slave', 'node-slave')
        self.assertFalse(expired['verifyPending'])

    def test_explicit_unauthorized_rejection_stays_check_failed(self):
        self.set_check('主控未授权', relay.REASON_UNAUTHORIZED, False)
        self.node._connection_failures['slave'] = 1
        info = self.node.connection_info('slave', 'node-slave')
        self.assertEqual(info['connectionState'], 'check-failed')
        self.assertEqual(info['reasonCode'], 'verification-failed')
        self.assertFalse(info['verifyRetryable'])
        self.assertEqual(info['lastVerifyError'], '主控未授权')

    def test_terminal_and_role_codes_keep_existing_states(self):
        self.set_check('配对已撤销', relay.REASON_PAIRING_REVOKED, True)
        revoked = self.node.connection_info('slave', 'node-slave')
        self.assertEqual(revoked['connectionState'], 'waiting-peer-confirmation')
        self.assertEqual(revoked['reasonCode'], 'peer-not-confirmed')

        self.set_check('对端身份变化', relay.REASON_IDENTITY_CHANGED, True)
        changed = self.node.connection_info('slave', 'node-slave')
        self.assertEqual(changed['connectionState'], 'waiting-peer-confirmation')

        self.set_check('角色冲突', relay.REASON_ROLE_CONFLICT, True)
        conflict = self.node.connection_info('slave', 'node-slave')
        self.assertEqual(conflict['connectionState'], 'role-mismatch')
        self.assertEqual(conflict['reasonCode'], 'role-conflict')

    def test_connected_state_clears_verify_error_fields(self):
        self.node._mark_connection_verified('slave')
        info = self.node.connection_info('slave', 'node-slave')
        self.assertEqual(info['connectionState'], 'connected')
        self.assertTrue(info['connectionReady'])
        self.assertEqual(info['verifyAttempts'], 0)
        self.assertEqual(info['lastVerifyError'], '')
        self.assertFalse(info['verifyRetryable'])
        self.assertFalse(info['verifyPending'])
        self.assertTrue(info['verifiedAt'])

    def test_offline_state_still_exposes_compatible_verify_fields(self):
        self.node._peers = {}
        info = self.node.connection_info('slave', 'node-slave')
        self.assertEqual(info['connectionState'], 'offline')
        self.assertEqual(info['verifyPending'], False)
        self.assertEqual(info['verifyAttempts'], 0)
        self.assertEqual(info['lastVerifyError'], '')
        self.assertEqual(info['verifyRetryable'], False)


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ConnectionStateTests)
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
