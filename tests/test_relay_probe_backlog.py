"""从机侧控制日志积压治理：探针折叠、退役代次丢弃、过期批量写盘与回收。"""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import relay
from relay import relay_journal as journal
from relay import relay_node_requests


class _RecordingPool:
    def __init__(self, harness):
        self.harness = harness
        self.submitted = []

    def submit(self, fn, path, request):
        self.submitted.append(request.reqId)
        fn(path, request)


class _Pairing:
    def __init__(self):
        self.records = {}

    def get(self, node_id):
        return self.records.get(node_id)


class _Harness(relay_node_requests.NodeRequestsMixin):
    """只保留从机请求调度所需的最小节点环境，执行端替换为记录器。"""

    def __init__(self, queue, runtime, *, wall=time.time, pairing=None):
        self.peer_id = 'slave'
        self.control_journal = True
        self.queue = queue
        self._journal_runtime = runtime
        self._journal_notices = set()
        self._peers = {}
        self._inflight = set()
        self._recv_stamps = {}
        self._clock_legacy = True
        self.wall_clock = wall
        self.monotonic_clock = lambda: 0.0
        self._stop_flag = threading.Event()
        self.pairing = pairing or _Pairing()
        self._connection_verified = {}
        self._connection_checks = {}
        self.executed = []
        self.events = []
        self._control_pool = _RecordingPool(self)
        self._terminal_pool = self._control_pool
        self._pool = self._control_pool

    def _emit(self, level, message):
        self.events.append((level, message))

    def _request_clock_offset_ms(self, request):
        return 0.0

    def _now_iso(self):
        return relay.now_iso(wall_ms=float(self.wall_clock()) * 1000.0)

    def _serve_request(self, path, request):
        try:
            self.executed.append(request.reqId)
            self._write_result(relay.Result(
                reqId=request.reqId, status=relay.STATUS_OK,
                agentId=self._journal_runtime.node_id,
                finishedAt=self._now_iso()), path)
        finally:
            self._inflight.discard(request.reqId)


def _decode_results(directory):
    """读取共享 results 自描述日志中的全部 Result 正文。"""
    out = []
    directory = Path(directory)
    if not directory.exists():
        return out
    for path in sorted(directory.rglob('*.jsonl')):
        if 'journal-v1' not in path.parts:
            continue
        for line in path.read_bytes().splitlines():
            if line.strip():
                out.append(journal._decode(line))
    return out


class ProbeBacklogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='relay-backlog-')
        self.root = Path(self.temp.name)
        self.runtimes = []

    def tearDown(self):
        for runtime in self.runtimes:
            runtime.close()
        self.temp.cleanup()

    def harness(self, case='a', wall=time.time):
        base = self.root / case
        source = journal.Runtime(base / 'local' / 'source.sqlite3', 'source')
        target = journal.Runtime(base / 'local' / 'target.sqlite3', 'target')
        self.runtimes.extend((source, target))
        share = str(base / 'share')
        sender = journal.JournalQueue(share, 'slave', source, sending=True)
        receiver = journal.JournalQueue(share, 'slave', target)
        return sender, receiver, target, _Harness(receiver, target, wall=wall)

    def request(self, kind=relay.KIND_CHECK_CONNECTION, *, peer='master',
                source='source', target_node='target', connection_id='',
                wall=None):
        stamp = time.time() if wall is None else float(wall)
        payload = {'sourceNodeId': source, 'targetNodeId': target_node}
        if connection_id:
            payload['connectionId'] = connection_id
        return relay.new_request(kind, peer, payload=payload,
                                 wall_clock=lambda: stamp)

    def test_probe_backlog_folds_to_newest_and_new_probe_succeeds_fast(self):
        sender, receiver, runtime, node = self.harness()
        old_ids = []
        for index in range(200):
            request = self.request(wall=time.time() - 600 - index)
            old_ids.append(request.reqId)
            sender.submit(request)
        newest = self.request()
        sender.submit(newest)
        started = time.monotonic()
        node._process_requests()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        self.assertEqual(node.executed, [newest.reqId])
        rows = {row[0]: row for row in runtime.db.execute(
            'SELECT id,state,result,published FROM inbox').fetchall()}
        for req_id in old_ids:
            _id, state, body, published = rows[req_id]
            self.assertEqual((state, published), ('done', 1))
            result = json.loads(body)
            self.assertEqual(result['status'], relay.STATUS_CANCELLED)
            self.assertIn('未执行', result['error'])
        self.assertEqual(rows[newest.reqId][1], 'done')
        self.assertIsNotNone(sender.read_result(newest.reqId))
        self.assertIsNone(sender.read_result(old_ids[0]))
        self.assertFalse(receiver.pending_requests())
        self.assertTrue(any('折叠过时探针' in msg for _level, msg in node.events))

    def test_probe_fold_keeps_last_log_order_across_check_and_close(self):
        cases = [
            ('a', [relay.KIND_CHECK_CONNECTION, relay.KIND_CLOSE_CONNECTION,
                   relay.KIND_CHECK_CONNECTION]),
            ('b', [relay.KIND_CLOSE_CONNECTION, relay.KIND_CHECK_CONNECTION,
                   relay.KIND_CLOSE_CONNECTION]),
        ]
        for case, kinds in cases:
            with self.subTest(case=case):
                sender, receiver, runtime, node = self.harness(case)
                requests = [self.request(kind) for kind in kinds]
                for request in requests:
                    sender.submit(request)
                node._process_requests()
                last = requests[-1]
                self.assertEqual(node.executed, [last.reqId])
                rows = {row[0]: row for row in runtime.db.execute(
                    'SELECT id,state,result,published FROM inbox').fetchall()}
                for request in requests[:-1]:
                    _id, state, body, published = rows[request.reqId]
                    self.assertEqual((state, published), ('done', 1))
                    self.assertEqual(json.loads(body)['status'], relay.STATUS_CANCELLED)
                receipts = _decode_results(receiver.results_dir)
                receipt_ids = {item.get('reqId') for item in receipts}
                self.assertEqual(receipt_ids, {last.reqId})

    def test_expired_commands_batch_write_once_and_do_not_block_probe(self):
        sender, receiver, runtime, node = self.harness()
        now = time.time()
        expired_ids = []
        for index in range(100):
            request = self.request(relay.KIND_EXEC, wall=now - 300 - index)
            expired_ids.append(request.reqId)
            sender.submit(request)
        probe = self.request()
        sender.submit(probe)
        finish_batches = []
        flush_calls = []
        append_many_calls = []
        written = []
        original_finish_many = runtime.finish_many
        original_flush = runtime.flush_results
        original_append_many = journal.Writer.append_many
        original_write_result = receiver.write_result

        def spy_finish_many(results):
            finish_batches.append([result.reqId for result in results])
            return original_finish_many(results)

        def spy_flush(target):
            flush_calls.append(target)
            return original_flush(target)

        def spy_append_many(self_writer, bodies):
            append_many_calls.append(len(bodies))
            return original_append_many(self_writer, bodies)

        def spy_write_result(result):
            written.append(result.reqId)
            return original_write_result(result)

        started = time.monotonic()
        with patch.object(runtime, 'finish_many', spy_finish_many), \
                patch.object(runtime, 'flush_results', spy_flush), \
                patch.object(journal.Writer, 'append_many', spy_append_many), \
                patch.object(receiver, 'write_result', spy_write_result):
            node._process_requests()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        self.assertEqual(node.executed, [probe.reqId])
        self.assertEqual(len(finish_batches), 1)
        self.assertEqual(set(finish_batches[0]), set(expired_ids))
        self.assertTrue(set(expired_ids).isdisjoint(written))
        self.assertEqual(written, [probe.reqId])
        # Writer.append 单条也委托 append_many([1])；过期 100 条只产生一次批量写盘。
        self.assertEqual(sorted(append_many_calls), [1, 100])
        # 轮询入口 receive_requests 一次空发布 + 探针回执一次 + 过期批一次；
        # 100 条过期结果没有逐条发布。
        self.assertEqual(len(flush_calls), 3)
        rows = {row[0]: row for row in runtime.db.execute(
            'SELECT id,state,result,published FROM inbox').fetchall()}
        for req_id in expired_ids:
            _id, state, body, published = rows[req_id]
            self.assertEqual((state, published), ('done', 1))
            self.assertEqual(json.loads(body)['status'], relay.STATUS_EXPIRED)
        self.assertIsNotNone(sender.read_result(probe.reqId))
        expired_reply = sender.read_result(expired_ids[0])
        self.assertIsNotNone(expired_reply)
        self.assertEqual(expired_reply.status, relay.STATUS_EXPIRED)

    def test_retired_generation_requests_dropped_and_preserve_pairing(self):
        sender, receiver, runtime, node = self.harness()
        record = SimpleNamespace(connectionId='C2', retiredConnectionIds=['C1'])
        node.pairing.records['source'] = record
        c1_probe = self.request(connection_id='C1')
        c1_open = self.request(relay.KIND_OPEN_SESSION, connection_id='C1')
        c2_probe = self.request(connection_id='C2')
        c0_open = self.request(relay.KIND_OPEN_SESSION, connection_id='C0')
        for request in (c1_probe, c1_open, c2_probe, c0_open):
            sender.submit(request)
        node._process_requests()
        # C1 探针先被折叠（同组保留最后一条 C2），C1 普通请求执行前按退役代次丢弃；
        # C0 不在 retiredConnectionIds，保持原授权/执行路径不被折叠阶段误丢。
        self.assertEqual(node.executed, [c2_probe.reqId, c0_open.reqId])
        rows = {row[0]: row for row in runtime.db.execute(
            'SELECT id,state,result,published FROM inbox').fetchall()}
        for request in (c1_probe, c1_open):
            _id, state, body, published = rows[request.reqId]
            self.assertEqual((state, published), ('done', 1))
            self.assertEqual(json.loads(body)['status'], relay.STATUS_CANCELLED)
        self.assertEqual(node._connection_verified, {})
        self.assertEqual(record.connectionId, 'C2')
        self.assertEqual(record.retiredConnectionIds, ['C1'])
        receipts = {item.get('reqId') for item in _decode_results(receiver.results_dir)}
        self.assertNotIn(c1_probe.reqId, receipts)
        self.assertNotIn(c1_open.reqId, receipts)

    def test_fold_advances_cursor_reclaims_confirmed_segments_without_receipts(self):
        sender, receiver, runtime, node = self.harness()
        directory = Path(sender.requests_dir) / 'journal-v1' / 'source'
        writer = sender.runtime.writer(directory)
        writer.segment_bytes = 1
        requests = [self.request() for _ in range(5)]
        for request in requests:
            sender.submit(request)
        self.assertEqual(len(list(directory.glob('*.jsonl'))), 5)
        node._process_requests()
        self.assertEqual(node.executed, [requests[-1].reqId])
        self.assertFalse(receiver.pending_requests())
        self.assertEqual(runtime.db.execute(
            "SELECT count(*) FROM inbox WHERE state='pending'").fetchone()[0], 0)
        latest = writer._path(writer.sequence)
        cursor = runtime.db.execute(
            'SELECT offset FROM cursors WHERE path=?', (str(latest),)).fetchone()
        self.assertIsNotNone(cursor)
        self.assertEqual(cursor[0], latest.stat().st_size)
        writer._collect(force=True)
        remaining = sorted(path.name for path in directory.glob('*.jsonl'))
        self.assertEqual(remaining, [latest.name])
        receipts = _decode_results(receiver.results_dir)
        self.assertEqual({item.get('reqId') for item in receipts}, {requests[-1].reqId})

    def test_old_master_folded_req_times_out_then_next_probe_succeeds(self):
        sender, receiver, runtime, node = self.harness()
        first = self.request()
        second = self.request()
        sender.submit(first)
        sender.submit(second)
        node._process_requests()
        # 旧主控等待的 first 被折叠且未发布回执：按现有逻辑等待超时。
        self.assertEqual(node.executed, [second.reqId])
        self.assertIsNone(sender.read_result(first.reqId))
        self.assertIsNotNone(sender.read_result(second.reqId))
        # 旧主控超时后重发新探针：延续 source 通道继续正常执行。
        retry = self.request()
        sender.submit(retry)
        node._process_requests()
        self.assertEqual(node.executed, [second.reqId, retry.reqId])
        self.assertIsNotNone(sender.read_result(retry.reqId))


class ProbeBacklogIntegrationTests(unittest.TestCase):
    def test_real_nodes_skewed_clock_clear_backlog_and_connect_within_timeout(self):
        from tests import test_relay_node as base_node

        temp = tempfile.TemporaryDirectory(prefix='relay-backlog-int-')
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        share = root / 'share'
        share.mkdir()
        skew = 63.0
        old_ids = []
        preload = journal.Runtime(root / 'local' / 'preload.sqlite3', 'node-master')
        try:
            sender = journal.JournalQueue(str(share), 'pc-b', preload, sending=True)
            for index in range(200):
                old_wall = time.time() + skew - 600 - index
                request = relay.new_request(
                    relay.KIND_CHECK_CONNECTION, 'pc-a',
                    payload={'sourceNodeId': 'node-master', 'targetNodeId': 'node-slave',
                             'connectionId': ''},
                    wall_clock=lambda stamp=old_wall: stamp)
                old_ids.append(request.reqId)
                sender.submit(request)
        finally:
            preload.close()

        with base_node._patch(list_devices=base_node._fake_list_devices,
                              execute=base_node._fake_execute):
            master = base_node._make_node(
                str(root), 'pc-a', 'master', 'node-a', node_id='node-master',
                local_devices_enabled=False, wall_clock=lambda: time.time() + skew)
            slave = base_node._make_node(
                str(root), 'pc-b', 'slave', 'node-b', node_id='node-slave',
                local_devices_enabled=False)
            gate = threading.Event()
            original_process = slave._process_requests

            def gated_process():
                if gate.is_set():
                    original_process()

            slave._process_requests = gated_process
            executed_probes = []
            original_serve = slave._serve_request

            def spy_serve(path, request):
                if request.kind == relay.KIND_CHECK_CONNECTION:
                    executed_probes.append(request.reqId)
                return original_serve(path, request)

            slave._serve_request = spy_serve
            started_m, reason_m = master.start()
            started_s, reason_s = slave.start()
            self.assertTrue(started_m, reason_m)
            self.assertTrue(started_s, reason_s)
            try:
                self.assertTrue(master.wait_for_peers(timeout=8, count=1))
                self.assertTrue(slave.wait_for_peers(timeout=8, count=1))
                master.pair_peer('node-slave', peer_id='pc-b')
                slave.pair_peer('node-master', peer_id='pc-a')
                self.assertTrue(base_node._wait_until(
                    lambda: master.peer_online('pc-b').live, 4.0))

                outcome = {}
                started = time.monotonic()

                def verify():
                    outcome['result'] = master.verify_connection('pc-b', timeout=4.0)

                thread = threading.Thread(target=verify, daemon=True)
                thread.start()

                def pending_count():
                    runtime = slave._journal_runtime
                    with runtime.lock:
                        return runtime.db.execute(
                            "SELECT count(*) FROM inbox WHERE state='pending'").fetchone()[0]

                # 从机 watcher 已把新探针追加进 inbox（旧积压尚未被 gate 放行处理）。
                # 不能数共享日志段：master 写新段时可能已按 ack 回收旧段。
                self.assertTrue(base_node._wait_until(
                    lambda: pending_count() > len(old_ids), 3.0, 0.02),
                    '新验证探针应已写入从机 inbox')
                gate.set()
                thread.join(timeout=8.0)
                elapsed = time.monotonic() - started
                self.assertFalse(thread.is_alive())
                result = outcome.get('result')
                self.assertIsNotNone(result)
                self.assertTrue(result.ok, result.error)
                self.assertLess(elapsed, 4.0)
                self.assertEqual(len(executed_probes), 1)
                self.assertEqual(executed_probes[0], result.reqId)
                self.assertTrue(set(old_ids).isdisjoint(executed_probes))
                info = master.connection_info('pc-b', 'node-slave')
                self.assertEqual(info['connectionState'], 'connected')
                self.assertTrue(info['connectionReady'])
                self.assertEqual(info['verifyAttempts'], 0)
                self.assertGreater(abs(info['clockSkewMs'] or 0.0), 30000.0)
                receipts = _decode_results(Path(share) / 'results')
                receipt_ids = {item.get('reqId') for item in receipts}
                self.assertIn(result.reqId, receipt_ids)
                self.assertTrue(set(old_ids).isdisjoint(receipt_ids))
                runtime = slave._journal_runtime
                with runtime.lock:
                    rows = {row[0]: row[1:] for row in runtime.db.execute(
                        'SELECT id,state,result,published FROM inbox').fetchall()}
                for old_id in old_ids:
                    state, body, published = rows[old_id]
                    self.assertEqual((state, published), ('done', 1))
                    self.assertEqual(json.loads(body)['status'], relay.STATUS_CANCELLED)
            finally:
                gate.set()
                master.stop()
                slave.stop()


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ProbeBacklogTests)
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(
        ProbeBacklogIntegrationTests))
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
