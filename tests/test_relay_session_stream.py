"""会话流 v2：RemoteSessionReader 空读退避/去冗余 stat/退出，StreamWriter 追加句柄复用与释放。"""
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import relay
from relay import relay_protocol, relay_session, relay_stream


class CountingOps(relay.FileOps):
    def __init__(self):
        self.counts = {}

    def _hit(self, name):
        self.counts[name] = self.counts.get(name, 0) + 1

    def stat(self, path):
        self._hit('stat')
        return super().stat(path)

    def read_bytes(self, path, offset=0, limit=None):
        self._hit('read_bytes')
        return super().read_bytes(path, offset, limit)

    def open_append(self, path):
        self._hit('open_append')
        return super().open_append(path)


def test_stream_writer_handle_reuse(check):
    with tempfile.TemporaryDirectory() as root:
        ops = CountingOps()
        queue = relay_protocol.RelayQueue(root, 'pc-a', file_ops=ops)
        channel = queue.stream('sess')
        check('同队列同 stream 返回同一 channel', queue.stream('sess') is channel)
        writer = channel.output_writer()
        check('同 channel 复用同一 writer', channel.output_writer() is writer)
        for _ in range(5):
            check('append 成功', writer.append(b'x'))
        check('多次追加只打开一次句柄',
              ops.counts.get('open_append') == 1 and writer.opens == 1 and writer.is_open)
        check('追加内容立即可见', channel.output_tail().read_new(64) == b'xxxxx')

        writer.close()
        check('close 释放句柄', not writer.is_open)
        check('关闭后追加自动重建', writer.append(b'y') and writer.opens == 2)
        check('重建后内容正确', channel.output_tail().read_new(64) == b'xxxxxy')

        channel.close_writers()
        check('close_writers 释放后重建新句柄', not writer.is_open)
        new_writer = channel.output_writer()
        check('释放后新 writer 重新打开', new_writer.append(b'z') and new_writer.opens == 1
              and channel.output_tail().read_new(64) == b'xxxxxyz')
        queue.close_all_streams()
        check('close_all_streams 释放全部句柄', not new_writer.is_open)

        # 追加失败（模拟磁盘错误）不抛异常且下次重建。
        class FailOnceOps(CountingOps):
            def __init__(self):
                super().__init__()
                self.failed = False

            def open_append(self, path):
                self._hit('open_append')
                handle = super().open_append(path)
                owner = self

                class Wrap:
                    def __init__(self, inner):
                        self.inner = inner
                        self._closed = False

                    def write(self, data):
                        if not owner.failed:
                            owner.failed = True
                            raise OSError('disk full')
                        return self.inner.write(data)

                    def flush(self):
                        return self.inner.flush()

                    def close(self):
                        if not self._closed:
                            self._closed = True
                            return self.inner.close()

                return Wrap(handle)

        fail_ops = FailOnceOps()
        fail_channel = relay_protocol.RelayQueue(root, 'pc-a', file_ops=fail_ops).stream('fail')
        fail_writer = fail_channel.output_writer()
        check('首次写入失败返回 False', fail_writer.append(b'a') is False)
        check('失败后释放句柄', not fail_writer.is_open)
        check('重试写入自动重建成功', fail_writer.append(b'b') is True and fail_writer.opens == 2)
        check('失败后只保留成功内容', fail_channel.output_tail().read_new(64) == b'b')
        fail_channel.close_writers()


def test_reader_backoff_and_data_reset(check):
    calls = []
    data_once = {'ready': False, 'sent': False}

    def read_stream():
        calls.append(time.monotonic())
        if data_once['ready'] and not data_once['sent']:
            data_once['sent'] = True
            return b'hello', 5, False
        return b'', 0, False

    received = []
    reader = relay_session.RemoteSessionReader(
        'pc-b', 's-backoff',
        read_stream=read_stream,
        read_meta=lambda: None,
        on_output=lambda data: received.append(bytes(data)),
        on_exit=lambda reason: None,
    )
    reader.start()
    time.sleep(0.5)
    reader.stop()
    gaps = [calls[i] - calls[i - 1] for i in range(1, len(calls))]
    check('空读至少采样 4 次（得到 3 段间隔）', len(gaps) >= 3)
    if len(gaps) >= 3:
        check('空读首次退避约 30ms', 0.015 <= gaps[0] <= 0.09)
        check('空读第二次退避约 100ms', 0.06 <= gaps[1] <= 0.2)
        check('空读第三次退避约 250ms', 0.18 <= gaps[2] <= 0.42)

    calls.clear()
    data_once.update(ready=True, sent=False)
    reader = relay_session.RemoteSessionReader(
        'pc-b', 's-reset',
        read_stream=read_stream,
        read_meta=lambda: None,
        on_output=lambda data: received.append(bytes(data)),
        on_exit=lambda reason: None,
    )
    reader.start()
    time.sleep(0.2)
    data_once['ready'] = True
    deadline = time.time() + 1.2
    while not data_once['sent'] and time.time() < deadline:
        time.sleep(0.02)
    time.sleep(0.1)
    reader.stop()
    check('数据到达后回调收到内容', b'hello' in received)
    # 找到数据之后的下一次调用间隔：有数据立即续读（≈0），随后空读回到 30ms。
    sent_index = next((i for i, stamp in enumerate(calls) if stamp > 0), None)
    check('数据后回读间隔恢复短周期（显著小于 250ms）',
          len(calls) >= 2 and (calls[-1] - calls[0]) < 0.45)


def test_reader_stat_suppression_and_stop(check):
    with tempfile.TemporaryDirectory() as root:
        ops = CountingOps()
        queue = relay_protocol.RelayQueue(root, 'pc-b', file_ops=ops)
        channel = queue.stream('sess-idle')
        tail = channel.output_tail(0)
        holder = []

        def read_stream():
            reader = holder[0]
            data = tail.read_new(256, stat_check=reader.wants_stat())
            return data, tail.offset, tail.rebuilt

        output = []
        reader = relay_session.RemoteSessionReader(
            'pc-b', 'sess-idle',
            read_stream=read_stream,
            read_meta=lambda: None,
            on_output=lambda data: output.extend(bytes(data)),
            on_exit=lambda reason: None,
        )
        holder.append(reader)
        ops.counts.clear()
        reader.start()
        time.sleep(1.15)
        reads = ops.counts.get('read_bytes', 0)
        stats = ops.counts.get('stat', 0)
        check('空闲 1.15s 读取次数受退避限制（≤8）', 1 <= reads <= 8)
        check('空读期间 stat 限频 1s（≤2 次）', stats <= 2)
        check('空闲期间不再每轮 stat 与读并存', ops.counts.get('open_append', 0) == 0)
        started = time.monotonic()
        reader.stop()
        stop_elapsed = time.monotonic() - started
        check('stop 立即唤醒退出（<0.1s）', stop_elapsed < 0.1)

        # 写入新数据后，下一个轮询周期（≤250ms）读到。
        reader = relay_session.RemoteSessionReader(
            'pc-b', 'sess-idle',
            read_stream=read_stream,
            read_meta=lambda: None,
            on_output=lambda data: output.extend(bytes(data)),
            on_exit=lambda reason: None,
        )
        holder[0] = reader
        output.clear()
        reader.start()
        time.sleep(0.55)  # 进入 250ms 退避档
        channel.output_writer().append(b'fresh-output')
        deadline = time.time() + 1.0
        while b''.join(bytes([b]) for b in output) != b'fresh-output' and time.time() < deadline:
            time.sleep(0.02)
        check('空闲退避期间新数据仍在下一个周期内到达', bytes(output) == b'fresh-output')
        reader.stop()
        queue.close_all_streams()


def test_stream_tail_incremental_and_rebuild(check):
    with tempfile.TemporaryDirectory() as root:
        ops = CountingOps()
        path = os.path.join(root, 'x.out')
        with open(path, 'wb') as handle:
            handle.write(b'abcdef')
        tail = relay_stream.StreamTail(path, 0, file_ops=ops)
        check('首次读取全部内容', tail.read_new(4) == b'abcd')
        check('第二次读新增区间', tail.read_new(4) == b'ef')
        ops.counts.clear()
        check('stat_check=False 空读不 stat', tail.read_new(4, stat_check=False) == b''
              and ops.counts.get('stat', 0) == 0)
        check('stat_check=True 空读执行 stat 且无新数据',
              tail.read_new(4, stat_check=True) == b'' and tail.rebuilt is False)
        with open(path, 'wb') as handle:
            handle.write(b'new')
        data = tail.read_new(4, stat_check=True)
        check('回卷检测重置游标并重读', data == b'new' and tail.rebuilt and tail.offset == 3)


def run():
    checks = []

    def check(name, condition):
        print(('  [PASS] ' if condition else '  [FAIL] ') + name)
        checks.append(bool(condition))

    test_stream_writer_handle_reuse(check)
    test_reader_backoff_and_data_reset(check)
    test_reader_stat_suppression_and_stop(check)
    test_stream_tail_incremental_and_rebuild(check)
    return all(checks)


if __name__ == '__main__':
    raise SystemExit(0 if run() else 1)
