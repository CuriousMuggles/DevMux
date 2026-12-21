"""本机墙钟跳变：WallJumpMonitor 判定、主控修正+重同步、从机 jumpSeq/锚点、调度单调性。"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import relay
from relay import relay_clock, relay_node


class FakeClock:
    def __init__(self, wall=1_700_000_000.0, mono=50.0):
        self.wall = float(wall)
        self.mono = float(mono)

    def wall_clock(self):
        return self.wall

    def monotonic_clock(self):
        return self.mono

    def advance(self, seconds=0.0, wall_delta=None):
        self.mono += float(seconds)
        self.wall += float(seconds) if wall_delta is None else float(wall_delta)


def test_wall_jump_monitor(check):
    fc = FakeClock()
    monitor = relay_clock.WallJumpMonitor(fc.wall_clock, fc.monotonic_clock)
    fc.advance(0.25)
    check('正常推进不报跳变', monitor.poll() == 0.0 and monitor.jump_counter == 0)
    # 单次超阈值但未连续两次确认，不判定。
    fc.advance(0.25, wall_delta=0.25 + 1.5)
    check('单次 |J|>阈值不立即判定（需连续两次）', monitor.poll() == 0.0)
    fc.advance(0.25, wall_delta=0.25)
    jumped = monitor.poll()
    check('连续两次 |J|>阈值判定跳变且量值正确',
          abs(jumped - 1500.0) < 1 and monitor.jump_counter == 1)
    fc.advance(0.25)
    check('跳变后基准重置，不重复累加', monitor.poll() == 0.0 and monitor.jump_counter == 1)

    # 休眠唤醒：单调停走、墙钟前进 20s。
    fc.advance(0.0, wall_delta=20.0)
    check('休眠唤醒首拍待确认', monitor.poll() == 0.0)
    fc.advance(0.25, wall_delta=0.25)
    wake = monitor.poll()
    check('休眠唤醒连续判定 20s 跳变',
          abs(wake - 20000.0) < 1 and monitor.jump_counter == 2)

    # 小幅抖动（<0.5s）不触发且不会累积成跳变。
    fc2 = FakeClock()
    mon2 = relay_clock.WallJumpMonitor(fc2.wall_clock, fc2.monotonic_clock)
    for _ in range(4):
        fc2.advance(0.25, wall_delta=0.25 + 0.1)
        check('阈值内抖动不误判', mon2.poll() == 0.0)
    check('阈值内抖动累计不触发', mon2.jump_counter == 0)


def test_master_and_slave_jump_hooks(check):
    fc = FakeClock()
    with tempfile.TemporaryDirectory() as root:
        master = relay_node.RelayNode(
            peer_id='master', role='master', root=root, node_id='node-master',
            local_devices_enabled=False, pairing_required=False,
            trust_path=os.path.join(root, 'trust.json'),
            wall_clock=fc.wall_clock, monotonic_clock=fc.monotonic_clock)
        slave = relay_node.RelayNode(
            peer_id='slave', role='slave', root=root, node_id='node-slave',
            local_devices_enabled=False, pairing_required=False,
            trust_path=os.path.join(root, 'trust-slave.json'),
            wall_clock=fc.wall_clock, monotonic_clock=fc.monotonic_clock)
        try:
            clock = master.session_clock
            clock.observe_handshake('slave', 20000.0, rtt_ms=100.0,
                                    sample_mono=fc.mono, probe_epoch=1)
            resync_calls = []
            master._start_clock_resync = lambda: resync_calls.append(1)
            fc.advance(10.0)
            fc.wall += 3.0
            master._on_local_wall_jump(3000.0)
            internal = clock.clock('slave')
            check('主控跳变精确修正 offset（减 J）', abs(internal.offset_ms - 17000.0) < 1)
            check('主控跳变置 resyncPending 且不立即 +1 epoch',
                  internal.resync_pending is True and internal.epoch == 1)
            check('跳变后请求 clockSynced=false',
                  clock.estimate('slave').synced is False
                  and clock.estimate('slave').offset_ms is None)
            check('主控跳变触发后台重同步且不清 verified',
                  len(resync_calls) == 1)

            # 从机侧：已有锚点不受本机跳变影响，jumpSeq +1。
            store = slave._anchor_store
            endpoint = ('node-master', 100, '2026-01-01T00:00:00.000+08:00')
            store.record_probe(endpoint, 1)
            local_wall = fc.wall_clock() * 1000.0
            check('跳变前建立锚点',
                  store.observe_request(endpoint, 1, 3000.0, clock_synced=True,
                                        local_wall_ms=local_wall) is True)
            expires = local_wall + 3000.0 + 5000.0
            fc.wall += 5.0
            slave._on_local_wall_jump(5000.0)
            check('从机跳变 jumpSeq+1 且已有锚点不失效',
                  store.jump_seq == 1
                  and store.observe_request(endpoint, 1, 3000.0, clock_synced=True,
                                            local_wall_ms=fc.wall_clock() * 1000.0) is True)
            fc.advance(1.0)
            check('从机跳变后过期判定仍按单调锚点（不读本机墙钟）',
                  store.expired(expires, fc.mono) is False)
        finally:
            master.stop()
            slave.stop()


def test_scheduling_uses_injected_monotonic(check):
    fc = FakeClock()
    with tempfile.TemporaryDirectory() as root:
        node = relay_node.RelayNode(
            peer_id='master', role='master', root=root, node_id='node-master',
            local_devices_enabled=False, pairing_required=False,
            trust_path=os.path.join(root, 'trust.json'),
            wall_clock=fc.wall_clock, monotonic_clock=fc.monotonic_clock)
        try:
            request = relay.new_request('exec', 'slave', wall_clock=node.wall_clock)
            check('new_request 使用注入墙钟生成时间戳',
                  request.createdAt.startswith('20'))
            node._connection_check_after['slave'] = fc.mono + 5.0
            check('连接复查截止按注入单调钟判断',
                  node.connection_check_due('slave') is False)
            fc.advance(6.0)
            check('注入单调钟推进后复查到期', node.connection_check_due('slave') is True)
            iso = relay.now_iso(wall_ms=1700000000000.0)
            check('now_iso 支持注入墙钟毫秒', '2023-11-1' in iso and ('+' in iso or 'Z' in iso))
        finally:
            node.stop()


def run():
    checks = []

    def check(name, value):
        print(('  [PASS] ' if value else '  [FAIL] ') + name)
        checks.append(bool(value))

    test_wall_jump_monitor(check)
    test_master_and_slave_jump_hooks(check)
    test_scheduling_uses_injected_monotonic(check)
    return all(checks)


if __name__ == '__main__':
    raise SystemExit(0 if run() else 1)
