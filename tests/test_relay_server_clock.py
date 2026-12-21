"""ServerClock：写后 stat 锚定、失效/恢复、租约不回收、归档清理与 FileOps 注入。"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import relay
from relay import relay_clock, relay_pool, relay_protocol


class FakeClock:
    def __init__(self, mono=1000.0):
        self.mono = float(mono)

    def monotonic_clock(self):
        return self.mono

    def advance(self, seconds):
        self.mono += float(seconds)


def test_basic_anchor_and_extrapolation(check):
    fc = FakeClock()
    clock = relay_clock.ServerClock(fc.monotonic_clock)
    server_mtime_ms = 1_700_000_000_000.0
    check('初始无写入 estimate 无效', clock.valid('/root') is False and clock.now_ms('/root') is None)
    clock.note_write('/root', server_mtime_ms, fc.mono)
    check('首次写入后有效并锚定', clock.valid('/root') and clock.now_ms('/root') == server_mtime_ms)
    fc.advance(2.0)
    check('单调外推 2s', abs(clock.now_ms('/root') - (server_mtime_ms + 2000.0)) < 1)
    check('age_ms 与 mtime 差值正确',
          abs(clock.age_ms('/root', server_mtime_ms - 500.0) - (2500.0)) < 1)
    # 不同 root 互不影响。
    check('按 root 隔离', clock.valid('/other') is False)
    clock.note_write('/other', server_mtime_ms + 9_000_000.0, fc.mono)
    check('第二个 root 独立有效', clock.valid('/other'))

    # 新观测与估计偏差在 5s 内保持有效并更新锚点。
    fc.advance(1.0)
    expected_now_ms = server_mtime_ms + 3000.0
    clock.note_write('/root', expected_now_ms + 1000.0, fc.mono)
    check('≤5s 偏差接受并更新锚点',
          clock.valid('/root') and abs(clock.now_ms('/root') - (expected_now_ms + 1000.0)) < 1)


def test_drift_invalid_and_recover(check):
    fc = FakeClock()
    clock = relay_clock.ServerClock(fc.monotonic_clock)
    base = 1_700_000_000_000.0
    clock.note_write('/root', base, fc.mono)
    fc.advance(1.0)
    # 新观测与既有估计偏差 6s > 5s：立即失效。
    clock.note_write('/root', base + 1000.0 + 6000.0, fc.mono)
    check('偏差>5s 立即失效', clock.valid('/root') is False and clock.now_ms('/root') is None)
    # 失效期间恰好一次观测不足以恢复（需要连续 2 次互相一致）。
    fc.advance(1.0)
    clock.note_write('/root', base + 13_000.0, fc.mono)
    check('失效后单次观测尚未恢复', clock.valid('/root') is False)
    fc.advance(1.0)
    clock.note_write('/root', base + 14_500.0, fc.mono)
    check('连续两次一致观测恢复有效', clock.valid('/root') is True)
    check('恢复后重新锚定到最新观测',
          abs(clock.now_ms('/root') - (base + 14_500.0)) < 1)
    # 失效期间偏差很大的观测会打断恢复计数。
    fc.advance(1.0)
    clock.note_write('/root', base + 15_500.0 + 60_000.0, fc.mono)
    check('大幅偏差再次失效', clock.valid('/root') is False)
    fc.advance(1.0)
    clock.note_write('/root', base + 76_500.0 + 500.0, fc.mono)
    check('恢复第 1 次一致观测', clock.valid('/root') is False)
    fc.advance(1.0)
    clock.note_write('/root', base + 77_000.0 + 400.0, fc.mono)
    check('恢复第 2 次一致观测转有效', clock.valid('/root') is True)


def test_failure_and_local_jump(check):
    fc = FakeClock()
    clock = relay_clock.ServerClock(fc.monotonic_clock)
    base = 1_700_000_000_000.0
    clock.note_write('/root', base, fc.mono)
    fc.advance(10.0)
    clock.note_failure('/root')
    check('失败 10s 未超阈值保持有效', clock.valid('/root') is True)
    fc.advance(6.0)
    check('连续失败>15s 自动失效', clock.valid('/root') is False)
    fc.advance(1.0)
    clock.note_write('/root', base + 17_000.0, fc.mono)
    check('失败后新观测恢复流程（首次需连续观测）', clock.valid('/root') is False)
    fc.advance(1.0)
    clock.note_write('/root', base + 18_100.0, fc.mono)
    check('失败后第二次一致观测恢复', clock.valid('/root') is True)
    clock.note_local_jump()
    check('本机墙钟跳变立即失效到下一拍写入', clock.valid('/root') is False)
    clock.note_write('/root', base + 19_000.0, fc.mono)
    check('跳变后首次观测不立刻当有效（需连续两次）', clock.valid('/root') is False)
    fc.advance(1.0)
    clock.note_write('/root', base + 20_000.0, fc.mono)
    check('跳变后连续观测恢复有效', clock.valid('/root') is True)


def test_lease_not_recycled_when_invalid(check):
    fc = FakeClock()
    clock = relay_clock.ServerClock(fc.monotonic_clock)
    base = 1_700_000_000_000.0
    server_ms = base
    clock.note_write('/root', server_ms, fc.mono)
    entries = {
        'node-a': relay_pool.RegistryEntry(nodeId='node-a', peerId='a', role='slave', slot=1,
                                           lastSeen='2026-01-01T00:00:00.000+08:00',
                                           fileMtimeMs=base),
        'node-b': relay_pool.RegistryEntry(nodeId='node-b', peerId='b', role='slave', slot=2,
                                           lastSeen='2026-01-01T00:00:00.000+08:00',
                                           fileMtimeMs=base),
    }
    # 用持续写入保持 ServerClock 有效，同时让注册项 mtime 老化超过租约+宽限。
    for _ in range(20):
        fc.advance(5.0)
        server_ms += 5000.0
        clock.note_write('/root', server_ms, fc.mono)
    check('有效时钟下陈旧租约判 stale',
          entries['node-a'].is_stale(server_clock=clock, root='/root') is True)
    # 时钟失效：不回收租约，年龄未知。
    clock.invalidate('/root')
    check('时钟无效时 age unknown', entries['node-a'].age_ms(server_clock=clock, root='/root') < 0)
    check('时钟无效时租约不判 stale（不回收）',
          entries['node-a'].is_stale(server_clock=clock, root='/root') is False)
    slot = relay_pool.allocate_slot(entries, self_node_id='node-c',
                                    server_clock=clock, root='/root')
    check('时钟无效时槽位不被陈旧租约回收（分配新槽）', slot == 3)
    fc.advance(1.0)
    clock.note_write('/root', server_ms + 6000.0, fc.mono)
    fc.advance(1.0)
    clock.note_write('/root', server_ms + 7000.0, fc.mono)
    check('时钟恢复后陈旧租约重新可回收',
          clock.valid('/root') is True
          and entries['node-a'].is_stale(server_clock=clock, root='/root') is True)


def test_prune_archive_server_clock_and_file_ops(check):
    with tempfile.TemporaryDirectory() as root:
        queue = relay_protocol.RelayQueue(root)
        archive_dir = queue.archive_dir
        os.makedirs(archive_dir, exist_ok=True)
        now_wall = 1_700_100_000.0  # 秒
        names = []
        for index in range(7):
            path = os.path.join(archive_dir, f'r-{index}.json')
            with open(path, 'wb') as handle:
                handle.write(b'{}')
            stamp = now_wall - 2 * 86400.0 - (100 - index) * 60.0  # 全部早于 1 天保留期
            os.utime(path, (stamp, stamp))
            names.append(path)

        fc = FakeClock()
        clock = relay_clock.ServerClock(fc.monotonic_clock)
        clock.note_write(root, now_wall * 1000.0, fc.mono)
        removed = queue.prune_archive(retention_days=1, server_clock=clock, root=root)
        remaining = sorted(os.listdir(archive_dir))
        check('有效 ServerClock 下清理过期归档且至少保留最新 5 份',
              removed == 2 and len(remaining) == 5
              and f'r-{0}.json' not in remaining and f'r-{1}.json' not in remaining)
        check('最新的 5 份被保留', all(f'r-{index}.json' in remaining for index in range(2, 7)))
        # 时钟无效时不清理。
        clock.invalidate(root)
        extra = os.path.join(archive_dir, 'r-old.json')
        with open(extra, 'wb') as handle:
            handle.write(b'{}')
        os.utime(extra, (100.0, 100.0))
        check('ServerClock 无效时不清理归档',
              queue.prune_archive(retention_days=1, server_clock=clock, root=root) == 0
              and os.path.exists(extra))


def run():
    checks = []

    def check(name, value):
        print(('  [PASS] ' if value else '  [FAIL] ') + name)
        checks.append(bool(value))

    test_basic_anchor_and_extrapolation(check)
    test_drift_invalid_and_recover(check)
    test_failure_and_local_jump(check)
    test_lease_not_recycled_when_invalid(check)
    test_prune_archive_server_clock_and_file_ops(check)
    return all(checks)


if __name__ == '__main__':
    raise SystemExit(0 if run() else 1)
