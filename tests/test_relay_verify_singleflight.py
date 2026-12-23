"""主控验证探针单飞复用：reqId 复用、迟到回执对时、TTL/代次/端点清理。"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import relay
from relay import relay_journal as journal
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

    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds


class _PairingStore:
    def __init__(self, record):
        self.record = record

    def get(self, _node_id):
        return self.record

    def is_paired(self, _node_id):
        return bool(self.record and self.record.is_paired)


class _FakeMaster(relay_node_pairing.NodePairingMixin):
    """复用真实 verify_connection；submit 用可控回执替代共享目录往返。"""

    def __init__(self, *, timeout_clock=None):
        self.role = relay.ROLE_MASTER
        self.peer_id = 'master'
        self.node_id = 'node-master'
        self._clock_legacy = False
        self._io_lock = threading.RLock()
        self.root = '/tmp/relay-singleflight-share'
        self._stop_flag = threading.Event()
        self.clock = timeout_clock or _FakeClock()
        self.wall_clock = self.clock.wall_clock
        self.monotonic_clock = self.clock.monotonic_clock
        self.session_clock = relay_session_clock.SessionClock(
            wall_clock=self.wall_clock, monotonic_clock=self.monotonic_clock)
        self._wall_jump_monitor = SimpleNamespace(jump_counter=0)
        self._connection_verify_locks = {}
        self._connection_last_result = {}
        self._connection_checks = {}
        self._connection_check_after = {}
        self._connection_failures = {}
        self._connection_verified = {}
        self._connection_verified_at = {}
        self._route_conflicts = set()
        self._heartbeat_read_metrics = {}
        self._pending_probes = {}
        self._clock_force_after = {}
        self._health = SimpleNamespace(state='', stateText='', hint='', conflict=False)
        self.beat = relay.PeerHeartbeat(
            peerId='slave', role='slave', nodeId='node-slave', fingerprint='fp-slave',
            host='slave-host', startedAt='s1', heartbeatAt=relay.now_iso())
        self._peers = {'slave': self.beat}
        self.record = relay.PairRecord(
            nodeId='node-slave', peerId='slave', host='slave-host',
            fingerprint='fp-slave', state=relay.PAIR_CONFIRMED, connectionId='C1')
        self.pairing = _PairingStore(self.record)
        self.trust = SimpleNamespace(check=lambda _peer, _fp: (True, ''))
        self.pairing_required = False
        self.passive_slave = False
        self.submit_calls = []
        self.requests = []
        self.start_probe_calls = []
        self.responder = None
        original_start = self.session_clock.start_probe

        def spy_start(peer_id):
            self.start_probe_calls.append(peer_id)
            return original_start(peer_id)

        self.session_clock.start_probe = spy_start

    def channel_root(self, peer_id):
        return self.root

    def _node_id_for(self, peer_id):
        beat = self._peers.get(peer_id)
        return beat.nodeId if beat else ''

    def _peer_fingerprint(self, peer_id):
        beat = self._peers.get(peer_id)
        return beat.fingerprint if beat else ''

    def _compute_health(self):
        return SimpleNamespace(state='', stateText='', hint='', conflict=False)

    def _now_iso(self):
        return relay.now_iso(wall_ms=float(self.wall_clock()) * 1000.0)

    def peer_online(self, peer_id):
        return SimpleNamespace(live=bool(self._peers.get(peer_id)))

    def _timeout_result(self, req_id):
        return relay.Result(
            reqId=req_id, status=relay.STATUS_ERROR,
            error='等待从机 slave 响应超时（1s）', agentId='slave',
            finishedAt=self._now_iso(), extra={'localTimeout': True})

    def submit(self, peer_id, kind, *, device=None, payload=None, timeout=10.0,
               ttl_s=None, reuse_request=None, probe_out=None):
        self.submit_calls.append({
            'peer': peer_id, 'kind': kind, 'timeout': float(timeout),
            'reuse': None if reuse_request is None else reuse_request.reqId,
        })
        if reuse_request is None:
            request = relay.new_request(
                kind, self.peer_id,
                payload={'sourceNodeId': self.node_id, 'targetNodeId': 'node-slave',
                         'connectionId': self.record.connectionId},
                ttl_s=30.0, wall_clock=self.wall_clock)
            self.requests.append(request)
            if probe_out is not None:
                probe_out.update({
                    'request': request,
                    'probe_epoch': self.session_clock.start_probe(peer_id),
                    'expires_wall_ms': relay._epoch_ms(request.expiresAt),
                })
            current = request
        else:
            current = reuse_request
        if self.responder is not None:
            outcome = self.responder(current, reuse_request is not None)
            if outcome is None:
                return self._timeout_result(current.reqId)
            return outcome
        return self._timeout_result(current.reqId)

    def ok_reply(self, request, *, delay=1.5, slave_offset=0.0):
        t1 = float(request.createdAt_ms) / 1000.0 if hasattr(request, 'createdAt_ms') else None
        return relay.Result(
            reqId=request.reqId, status=relay.STATUS_OK, agentId='slave',
            finishedAt=relay.now_iso(wall_ms=float(self.wall_clock()) * 1000.0 + 20.0),
            extra={
                'nodeId': 'node-slave',
                'recvAt': relay.now_iso(wall_ms=(float(self.wall_clock()) - 0.4) * 1000.0),
                'ready': True,
            })


class SingleflightTests(unittest.TestCase):
    def make_node(self):
        return _FakeMaster()

    def test_timeout_caches_probe_and_reply_reuses_same_req_id(self):
        node = self.make_node()
        first = node.verify_connection('slave', timeout=1.0)
        self.assertFalse(first.ok)
        self.assertTrue(first.extra.get('localTimeout'))
        self.assertEqual(len(node.requests), 1)
        req_id = node.requests[0].reqId
        self.assertEqual(len(node.start_probe_calls), 1)
        self.assertEqual(len(node._pending_probes), 1)
        info = node.connection_info('slave', 'node-slave')
        self.assertEqual(info['connectionState'], 'checking')
        self.assertTrue(info['verifyPending'])
        self.assertEqual(info['verifyAttempts'], 1)
        self.assertTrue(info['verifyRetryable'])
        self.assertIn('超时', info['lastVerifyError'])
        self.assertIn('第 1 次重试', info['connectionReason'])

        node.clock.advance(0.15)
        second = node.verify_connection('slave', timeout=4.0)
        self.assertFalse(second.ok)
        self.assertTrue(second.extra.get('localTimeout'))
        self.assertEqual(node.submit_calls[-1]['reuse'], req_id)
        self.assertEqual(len(node.requests), 1)
        self.assertEqual(len(node.start_probe_calls), 1)
        self.assertEqual(len(node._pending_probes), 1)
        info = node.connection_info('slave', 'node-slave')
        self.assertEqual(info['verifyAttempts'], 2)
        self.assertIn('第 2 次重试', info['connectionReason'])

        # 退避后复用同一探针，迟到回执到达：用缓存的原始 T1 完成握手对时。
        node.clock.advance(1.4)
        t1 = node._pending_probes[next(iter(node._pending_probes))].t1_wall
        late = relay.Result(
            reqId=req_id, status=relay.STATUS_OK, agentId='slave',
            finishedAt=relay.now_iso(wall_ms=(t1 + 1.02) * 1000.0),
            extra={'nodeId': 'node-slave', 'ready': True,
                   'recvAt': relay.now_iso(wall_ms=(t1 + 1.0) * 1000.0)})
        node.responder = lambda request, reused: late
        third = node.verify_connection('slave', timeout=4.0)
        self.assertTrue(third.ok)
        self.assertEqual(node.submit_calls[-1]['reuse'], req_id)
        self.assertEqual(len(node.requests), 1)
        self.assertEqual(len(node.start_probe_calls), 1)
        self.assertEqual(node._pending_probes, {})
        estimate = node.session_clock.estimate('slave')
        self.assertTrue(estimate.synced)
        self.assertEqual(estimate.epoch, 1)
        info = node.connection_info('slave', 'node-slave')
        self.assertEqual(info['connectionState'], 'connected')
        self.assertEqual(info['verifyAttempts'], 0)
        self.assertEqual(info['lastVerifyError'], '')
        self.assertFalse(info['verifyPending'])

    def test_rejected_reply_clears_cache_and_next_verify_creates_new_probe(self):
        node = self.make_node()
        node.verify_connection('slave', timeout=1.0)
        req_id = node.requests[0].reqId
        node.clock.advance(0.1)
        denied = relay.Result(
            reqId=req_id, status=relay.STATUS_REJECTED,
            error='主控未授权', extra={'reasonCode': relay.REASON_UNAUTHORIZED})
        node.responder = lambda request, reused: denied
        second = node.verify_connection('slave', timeout=1.0)
        self.assertEqual(second.status, relay.STATUS_REJECTED)
        self.assertEqual(node._pending_probes, {})
        info = node.connection_info('slave', 'node-slave')
        self.assertEqual(info['connectionState'], 'check-failed')
        self.assertFalse(info['verifyRetryable'])
        node.responder = None
        node.clock.advance(0.1)
        node.verify_connection('slave', timeout=1.0)
        self.assertEqual(len(node.requests), 2)
        self.assertEqual(len(node.start_probe_calls), 2)
        self.assertNotEqual(node.requests[1].reqId, req_id)

    def test_clock_unsynced_reply_is_terminal_and_clears_cache(self):
        node = self.make_node()
        node.verify_connection('slave', timeout=1.0)
        req_id = node.requests[0].reqId
        errors = {
            'status': relay.STATUS_ERROR,
            'extra': {'clockUnsynced': True, 'reasonCode': relay.REASON_CLOCK_UNSYNCED,
                      'retryable': True},
            'error': relay.CLOCK_UNSYNCED_MESSAGE,
        }
        node.clock.advance(0.1)
        node.responder = lambda request, reused: relay.Result(
            reqId=req_id, status=errors['status'], error=errors['error'],
            extra=dict(errors['extra']), agentId='slave')
        result = node.verify_connection('slave', timeout=1.0)
        self.assertIn('时钟', result.error)
        self.assertEqual(node._pending_probes, {})
        info = node.connection_info('slave', 'node-slave')
        self.assertEqual(info['connectionState'], 'checking')
        self.assertTrue(info['verifyRetryable'])
        self.assertIn('时钟', info['lastVerifyError'])

    def test_ttl_expiry_creates_new_probe(self):
        node = self.make_node()
        node.verify_connection('slave', timeout=1.0)
        first_id = node.requests[0].reqId
        self.assertEqual(len(node.start_probe_calls), 1)
        node.clock.advance(31.0)
        node.verify_connection('slave', timeout=1.0)
        self.assertEqual(len(node.requests), 2)
        self.assertNotEqual(node.requests[1].reqId, first_id)
        self.assertEqual(len(node.start_probe_calls), 2)
        key = next(iter(node._pending_probes))
        self.assertEqual(node._pending_probes[key].reqId, node.requests[1].reqId)

    def test_jump_counter_change_clears_cache(self):
        node = self.make_node()
        node.verify_connection('slave', timeout=1.0)
        node.clock.advance(0.1)
        node._wall_jump_monitor.jump_counter += 1
        node.verify_connection('slave', timeout=1.0)
        self.assertEqual(len(node.requests), 2)
        self.assertEqual(len(node.start_probe_calls), 2)
        probe = node._pending_probes[next(iter(node._pending_probes))]
        self.assertEqual(probe.jump_counter, node._wall_jump_monitor.jump_counter)

    def test_generation_endpoint_change_and_clear_hooks_drop_cache(self):
        node = self.make_node()
        node.verify_connection('slave', timeout=1.0)
        self.assertEqual(len(node.start_probe_calls), 1)
        # 连接代次变化：旧代次缓存清理并生成新探针。
        node.record.connectionId = 'C2'
        node.clock.advance(0.1)
        node.verify_connection('slave', timeout=1.0)
        self.assertEqual(len(node.requests), 2)
        self.assertEqual(len(node.start_probe_calls), 2)
        self.assertEqual(len(node._pending_probes), 1)
        # 端点（从机 startedAt）变化：同样清缓存并生成新探针。
        node.beat.startedAt = 's2'
        node.clock.advance(0.1)
        node.verify_connection('slave', timeout=1.0)
        self.assertEqual(len(node.requests), 3)
        self.assertEqual(len(node.start_probe_calls), 3)
        # 断开 / 身份变化清理缓存。
        node._clear_connection_state('slave', node_id='node-slave')
        self.assertEqual(node._pending_probes, {})
        node.clock.advance(0.1)
        node.verify_connection('slave', timeout=1.0)
        self.assertEqual(len(node._pending_probes), 1)
        node._handle_peer_identity_changed('slave', node.beat)
        self.assertEqual(node._pending_probes, {})


class SingleflightIntegrationTests(unittest.TestCase):
    def test_delayed_reply_reuses_one_logged_probe_and_records_handshake(self):
        from tests import test_relay_node as base_node

        temp = tempfile.TemporaryDirectory(prefix='relay-singleflight-int-')
        self.addCleanup(temp.cleanup)
        root = temp.name
        with base_node._patch(list_devices=base_node._fake_list_devices,
                              execute=base_node._fake_execute):
            master = base_node._make_node(root, 'pc-a', 'master', 'node-a',
                                          local_devices_enabled=False)
            slave = base_node._make_node(root, 'pc-b', 'slave', 'node-b',
                                         local_devices_enabled=False)
            started_m, reason_m = master.start()
            started_s, reason_s = slave.start()
            self.assertTrue(started_m, reason_m)
            self.assertTrue(started_s, reason_s)
            try:
                self.assertTrue(master.wait_for_peers(timeout=8, count=1))
                self.assertTrue(slave.wait_for_peers(timeout=8, count=1))
                master.confirm_peer('pc-b')
                slave.confirm_peer('pc-a')
                self.assertTrue(base_node._wait_until(
                    lambda: master.peer_online('pc-b').live, 4.0))

                original_serve = slave._serve_request
                slept = []

                def delayed_serve(path, request):
                    if request.kind == relay.KIND_CHECK_CONNECTION:
                        slept.append(request.reqId)
                        time.sleep(2.2)
                    return original_serve(path, request)

                slave._serve_request = delayed_serve
                start_calls = []
                original_start = master.session_clock.start_probe

                def spy_start(peer_id):
                    start_calls.append(peer_id)
                    return original_start(peer_id)

                master.session_clock.start_probe = spy_start
                first = master.verify_connection('pc-b', timeout=1.0)
                self.assertFalse(first.ok)
                self.assertTrue(first.extra.get('localTimeout'))
                self.assertEqual(len(master._pending_probes), 1)
                cached = next(iter(master._pending_probes.values()))
                started = time.monotonic()
                second = master.verify_connection('pc-b', timeout=4.0)
                elapsed = time.monotonic() - started
                self.assertTrue(second.ok, second.error)
                self.assertEqual(second.reqId, cached.reqId)
                self.assertLess(elapsed, 4.0)
                self.assertEqual(len(start_calls), 1)
                self.assertEqual(len(slept), 1)
                self.assertEqual(master._pending_probes, {})
                self.assertTrue(master.connection_ready('pc-b'))
                estimate = master.session_clock.estimate('pc-b')
                self.assertTrue(estimate.synced)
                self.assertIsNotNone(estimate.offset_ms)
                self.assertLess(abs(estimate.offset_ms), 5000.0)
                bodies = []
                for path in sorted((Path(root) / 'share' / 'requests').rglob('*.jsonl')):
                    for line in path.read_bytes().splitlines():
                        if line.strip():
                            bodies.append(journal._decode(line))
                probes = [body for body in bodies if body.get('kind') == relay.KIND_CHECK_CONNECTION]
                self.assertEqual([body['reqId'] for body in probes], [cached.reqId])
            finally:
                master.stop()
                slave.stop()


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(SingleflightTests)
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(
        SingleflightIntegrationTests))
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
