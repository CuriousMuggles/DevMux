"""控制面 v2：单 watcher + Condition 等待、头/段缓存、锁内无 SMB IO、批量发布与从机请求线程/池。"""
import os
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import relay
from relay import relay_app, relay_journal, relay_node, relay_protocol


class FakeClock:
    def __init__(self, wall=1_700_000_000.0, mono=1000.0):
        self.wall = float(wall)
        self.mono = float(mono)

    def wall_clock(self):
        return self.wall

    def monotonic_clock(self):
        return self.mono

    def advance(self, seconds=0.0):
        self.mono += float(seconds)
        self.wall += float(seconds)


class CountingAssertOps(relay.FileOps):
    """计数并在每次共享 IO 时断言 Runtime.lock 未被持有（锁内无 SMB IO）。"""

    def __init__(self, runtime_ref):
        self.runtime_ref = runtime_ref
        self.counts = {}
        self.lock_violations = 0

    def _pre(self, name):
        self.counts[name] = self.counts.get(name, 0) + 1
        runtime = self.runtime_ref[0] if self.runtime_ref else None
        if runtime is not None:
            lock = getattr(runtime, 'lock', None)
            if lock is not None and hasattr(lock, '_is_owned') and lock._is_owned():
                self.lock_violations += 1

    def stat(self, path):
        self._pre('stat')
        return super().stat(path)

    def exists(self, path):
        self._pre('exists')
        return super().exists(path)

    def read_bytes(self, path, offset=0, limit=None):
        self._pre('read_bytes')
        return super().read_bytes(path, offset, limit)

    def write_atomic(self, path, data, *, fsync=False):
        self._pre('write_atomic')
        return super().write_atomic(path, data, fsync=fsync)

    def unlink(self, path, *, missing_ok=False):
        self._pre('unlink')
        return super().unlink(path, missing_ok=missing_ok)

    def scandir(self, path):
        self._pre('scandir')
        return super().scandir(path)

    def open_append(self, path):
        self._pre('open_append')
        return super().open_append(path)


def _request(req_id='req-1', source='pc-a'):
    request = relay_protocol.new_request(
        relay.KIND_CHECK_CONNECTION, 'pc-b', payload={'sourceNodeId': source},
        wall_clock=lambda: 1_700_000_000.0)
    return replace(request, reqId=req_id)


def test_lock_free_io_and_batch_publish(check):
    with tempfile.TemporaryDirectory() as root:
        clock = FakeClock()
        ops_ref = [None]
        ops = CountingAssertOps(ops_ref)
        runtime = relay_journal.Runtime(
            os.path.join(root, 'pc-b.state'), 'pc-a', file_ops=ops, monotonic_clock=clock.monotonic_clock)
        ops_ref[0] = runtime
        queue = relay_journal.JournalQueue(root, 'pc-b', runtime, sending=False,
                                           file_ops=ops, wall_clock=clock.wall_clock,
                                           monotonic_clock=clock.monotonic_clock)
        source_dir = Path(queue.requests_dir) / 'journal-v1' / 'pc-a'
        writer = relay_journal.Writer(source_dir, uuid.uuid4().hex, file_ops=ops,
                                      monotonic_clock=clock.monotonic_clock)
        req1 = _request('req-1')
        req2 = _request('req-2')
        writer.append(req1.to_dict())
        writer.append(req2.to_dict())

        pending = queue.pending_requests()
        check('journal 请求被增量消费', len(pending) == 2 and {r.reqId for _, r in pending} == {'req-1', 'req-2'})
        check('单次锁持有期间没有共享目录 IO', ops.lock_violations == 0)

        # 批量完成两条结果后一次锁外 append_many 合并发布。
        for _, request in pending:
            check('claim 一次成功', runtime.claim(request.reqId))
        runtime.finish_many([
            relay.Result(reqId='req-1', status=relay.STATUS_OK),
            relay.Result(reqId='req-2', status=relay.STATUS_OK),
        ])
        calls = []
        real_writer = runtime.writer

        class RecordingWriter:
            def __init__(self, inner):
                self.inner = inner

            def append(self, body):
                calls.append(('append', [body]))
                return self.inner.append(body)

            def append_many(self, bodies):
                calls.append(('append_many', list(bodies)))
                return self.inner.append_many(bodies)

        runtime.writers = {
            os.path.abspath(str(Path(queue.results_dir) / 'journal-v1' / 'pc-a')): RecordingWriter(
                real_writer(Path(queue.results_dir) / 'journal-v1' / 'pc-a'))
        }
        runtime.flush_results('pc-b')
        check('同批多条结果合并为一次 append_many 发布',
              len(calls) == 1 and calls[0][0] == 'append_many' and len(calls[0][1]) == 2)
        check('发布阶段锁内无 IO', ops.lock_violations == 0)
        route = Path(queue.results_dir) / 'journal-v1' / 'pc-a'
        names = [name.name for name in route.iterdir() if name.name.endswith('.jsonl')]
        check('结果已写入路由日志段', len(names) == 1)
        with open(route / names[0], 'rb') as handle:
            lines = handle.read().splitlines()
        check('结果日志包含两条合并记录', len(lines) == 2)
        runtime.close()


def test_read_reply_cache_and_wait_condition(check):
    with tempfile.TemporaryDirectory() as root:
        clock = FakeClock()
        runtime = relay_journal.Runtime(
            os.path.join(root, 'master.state'), 'master-node', monotonic_clock=clock.monotonic_clock)
        send_queue = relay_journal.JournalQueue(
            root, 'slave-peer', runtime, sending=True, wall_clock=clock.wall_clock,
            monotonic_clock=clock.monotonic_clock)
        results_dir = Path(send_queue.results_dir) / 'journal-v1' / runtime.node_id
        writer = relay_journal.Writer(results_dir, uuid.uuid4().hex, monotonic_clock=clock.monotonic_clock)

        # 预写结果后 read_reply 命中 sqlite 缓存，不应触发 consume。
        writer.append(relay.Result(reqId='cached', status=relay.STATUS_OK).to_dict())
        consume_calls = []
        real_consume = runtime.consume

        def counting_consume(directory, accept):
            consume_calls.append(str(directory))
            return real_consume(directory, accept)

        runtime.consume = counting_consume
        first = runtime.read_reply(send_queue, 'cached')
        before = len(consume_calls)
        second = runtime.read_reply(send_queue, 'cached')
        check('read_reply 命中本地 sqlite 后不再读共享日志',
              first is not None and second is not None and second.reqId == 'cached'
              and len(consume_calls) == before)
        runtime.consume = real_consume

        # wait_reply：Condition + watcher 在结果到达后立即唤醒。
        got = []
        stop_flag = threading.Event()

        def waiter():
            result = runtime.wait_reply(send_queue, 'late-req', deadline=clock.mono + 5.0,
                                        stop_flag=stop_flag)
            got.append(result)

        clock.mono = time.monotonic()
        thread = threading.Thread(target=waiter)
        thread.start()
        time.sleep(0.1)
        before_append = time.monotonic()
        writer.append(relay.Result(reqId='late-req', status=relay.STATUS_OK,
                                   stdout='ok').to_dict())
        thread.join(2.0)
        elapsed = time.monotonic() - before_append
        check('wait_reply 由 watcher 唤醒并返回对应 reqId 的结果',
              bool(got) and got[0] is not None and got[0].reqId == 'late-req' and got[0].stdout == 'ok')
        check('wait_reply 唤醒延迟在条件等待范围内', elapsed < 1.0)
        runtime.close()


def test_idle_consume_rate_and_cache(check):
    with tempfile.TemporaryDirectory() as root:
        clock = FakeClock()
        ops_ref = [None]
        ops = CountingAssertOps(ops_ref)
        runtime = relay_journal.Runtime(
            os.path.join(root, 'slave.state'), 'pc-a', file_ops=ops,
            monotonic_clock=clock.monotonic_clock)
        ops_ref[0] = runtime
        directory = Path(root) / 'results' / 'slave' / 'journal-v1' / 'pc-a'
        writer = relay_journal.Writer(directory, uuid.uuid4().hex, file_ops=ops,
                                      monotonic_clock=clock.monotonic_clock)
        writer.append(relay.Result(reqId='r0', status=relay.STATUS_OK).to_dict())
        accepted = []
        runtime.consume(directory, lambda body: accepted.append(body))
        check('首次消费到结果', len(accepted) == 1)
        # 模拟空闲 4 次 250ms 轮询（1 秒）：头/段缓存生效，IO 次数受控且无锁内 IO。
        ops.counts.clear()
        for _ in range(4):
            clock.advance(0.25)
            runtime.consume(directory, lambda body: accepted.append(body))
        total = sum(ops.counts.values())
        check('空闲 1 秒（4 次 250ms 消费）总 IO ≤ 10 次', total <= 10)
        check('空闲消费期间锁内无共享 IO', ops.lock_violations == 0 and len(accepted) == 1)
        runtime.close()


def test_slave_request_thread_and_pool_sizes(check):
    # 从机请求处理已移出节点主循环：具备独立线程入口与专用控制池（2 槽）。
    check('节点提供独立请求线程循环', hasattr(relay_node.NodeHeartbeatMixin, '_request_loop'))
    from relay import relay_node_heartbeat
    source = Path(relay_node_heartbeat.__file__).read_text(encoding='utf-8')
    check('主循环不再直接调用 _process_requests',
          '_process_requests()' not in source.split('def _loop(', 1)[1].split('def ', 1)[0])
    with tempfile.TemporaryDirectory() as root:
        node = relay_node.RelayNode(
            root=root, peer_id='pc-b', role=relay.ROLE_SLAVE, adb_path='fake-adb',
            pairing_required=True,
            trust_path=os.path.join(root, 'trust.json'),
            pairing_path=os.path.join(root, 'pairing.json'),
            control_journal=True,
        )
        try:
            check('通用池/控制池/终端池槽位符合规格',
                  node._pool._max_workers == 4 and node._control_pool._max_workers == 2
                  and node._terminal_pool._max_workers == 8)
        finally:
            node.stop()
    return True


def run():
    checks = []

    def check(name, condition):
        print(('  [PASS] ' if condition else '  [FAIL] ') + name)
        checks.append(bool(condition))

    test_lock_free_io_and_batch_publish(check)
    test_read_reply_cache_and_wait_condition(check)
    test_idle_consume_rate_and_cache(check)
    test_slave_request_thread_and_pool_sizes(check)
    return all(checks)


if __name__ == '__main__':
    raise SystemExit(0 if run() else 1)
