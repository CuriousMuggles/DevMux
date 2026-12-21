"""PairClock v2：字段校验、滑窗估计、纪元/探针/单调锚点、未知钟差重试与 legacy 兼容。"""
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import relay
from relay import relay_clock, relay_file_io, relay_heartbeat
from relay import relay_node, relay_protocol, relay_session_clock as sc, relay_store


class FakeClock:
    def __init__(self, wall=1_700_000_000.0, mono=100.0):
        self.wall = float(wall)
        self.mono = float(mono)

    def wall_clock(self):
        return self.wall

    def monotonic_clock(self):
        return self.mono

    def advance(self, seconds=0.0, wall_delta=None):
        self.mono += float(seconds)
        self.wall += float(seconds) if wall_delta is None else float(wall_delta)

    def jump_wall(self, delta):
        self.wall += float(delta)


class CountingFileOps(relay.FileOps):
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

    def append_bytes(self, path, data):
        self._hit('append_bytes')
        return super().append_bytes(path, data)

    def write_atomic(self, path, data, *, fsync=False):
        self._hit('write_atomic')
        return super().write_atomic(path, data, fsync=fsync)

    def write_bytes(self, path, data):
        self._hit('write_bytes')
        return super().write_bytes(path, data)

    def replace(self, src, dst):
        self._hit('replace')
        return super().replace(src, dst)

    def unlink(self, path, *, missing_ok=False):
        self._hit('unlink')
        return super().unlink(path, missing_ok=missing_ok)

    def scandir(self, path):
        self._hit('scandir')
        return super().scandir(path)

    def open_append(self, path):
        self._hit('open_append')
        return super().open_append(path)


def test_protocol_fields(check):
    legacy = relay_protocol.new_request('exec', 'p', wall_clock=lambda: 1000.0)
    legacy_dict = legacy.to_dict()
    check('legacy 请求不带 clockSynced 键', 'clockSynced' not in legacy_dict)
    restored = relay_protocol.Request.from_dict(legacy_dict)
    check('legacy 请求 has_clock_fields=False', restored.has_clock_fields is False)

    v2 = relay_protocol.new_request('exec', 'p', wall_clock=lambda: 1000.0)
    v2.clockSynced = False
    v2.clockEpoch = 3
    v2._clock_key_present = True
    data = v2.to_dict()
    check('v2 带 clockSynced=False 键与纪元', data.get('clockSynced') is False and data.get('clockEpoch') == 3)
    parsed = relay_protocol.Request.from_dict(data)
    check('v2 解析保留 clockSynced 键存在性', parsed.has_clock_fields and parsed.clockSynced is False)
    check('v2 请求字段不泄漏内部标记', '_clock_key_present' not in data)

    check('clockOffsetMs 校验 NaN 非法', relay.valid_clock_offset(float('nan')) is False)
    check('clockOffsetMs 校验 bool 非法', relay.valid_clock_offset(True) is False)
    check('clockOffsetMs 校验 ±366 天边界', relay.valid_clock_offset(366 * 86400 * 1000) is True
          and relay.valid_clock_offset(366 * 86400 * 1000 + 1) is False)
    check('clockEpoch 校验正整数值', relay.valid_clock_epoch(1) is True
          and relay.valid_clock_epoch(0) is False and relay.valid_clock_epoch(True) is False)
    check('clockEpoch 校验整数上限', relay.valid_clock_epoch(relay.CLOCK_EPOCH_MAX + 1) is False)

    estimate_ok = relay_clock.ClockEstimate(offset_ms=12000.0, synced=True, degraded=False, epoch=2)
    check('v2 且 synced 时按 estimate 判时效',
          v2.is_expired(now=990.0, estimate=estimate_ok) is False)
    estimate_bad = relay_clock.ClockEstimate(offset_ms=None, synced=False, degraded=True, epoch=2)
    check('未知/降级钟差 fail-closed 判为过期',
          v2.is_expired(now=0.0, estimate=estimate_bad) is True)


def test_window_and_estimate(check):
    fc = FakeClock()
    clock = sc.SessionClock(wall_clock=fc.wall_clock, monotonic_clock=fc.monotonic_clock)
    empty = clock.estimate('p')
    check('初始 estimate 未知且 offset 为 None',
          empty.synced is False and empty.offset_ms is None and empty.epoch == 0)

    clock.observe_handshake('p', 5000.0, rtt_ms=300.0, sample_mono=100.0, probe_epoch=1)
    first = clock.estimate('p')
    check('首个握手样本同步并提交纪元 1',
          first.synced and abs(first.offset_ms - 5000.0) < 1 and first.epoch == 1)

    # 拒样阈值：window_min=300 -> max(900,200)=900；rtt=950 被拒。
    clock.observe_handshake('p', 9000.0, rtt_ms=950.0, sample_mono=101.0)
    check('v2 拒绝 RTT 超阈值样本',
          abs(clock.estimate('p').offset_ms - 5000.0) < 1)
    # 小 RTT 样本（窗口最小回升后不永久锁死）：rtt=800 也超 900? 800<=900 收下，但非最小。
    clock.observe_handshake('p', 5200.0, rtt_ms=800.0, sample_mono=102.0)
    check('v2 窗口取最小 RTT，较慢样本不替换最优',
          abs(clock.estimate('p').offset_ms - 5000.0) < 1)
    clock.observe_handshake('p', 5300.0, rtt_ms=120.0, sample_mono=103.0)
    best = clock.estimate('p')
    check('v2 新样本 RTT 更小成为当前估计且 measured_mono 取样本时刻',
          abs(best.offset_ms - 5300.0) < 1 and clock.clock('p').measured_mono == 103.0)

    # 样本年龄按 sample_mono 计算：推进单调钟超过 300s -> degraded 且 offset None。
    fc.advance(304.0)
    aged = clock.estimate('p')
    check('v2 TTL 到期降级：degraded=True/synced=False/offset_ms=None',
          aged.degraded is True and aged.synced is False and aged.offset_ms is None)
    check('v2 时钟降级后 clockSynced 不可用', clock.synced('p') is False)
    clock.observe_handshake('p', 5350.0, rtt_ms=110.0, sample_mono=fc.mono, probe_epoch=1)
    recovered = clock.estimate('p')
    check('v2 新样本采纳恢复 synced/degraded=False',
          recovered.synced and recovered.degraded is False)

    # 滑窗最多 8 样本；重选旧最优不刷新 measured_mono。
    clock2 = sc.SessionClock(wall_clock=fc.wall_clock, monotonic_clock=fc.monotonic_clock)
    base = fc.mono
    for index in range(10):
        clock2.observe_handshake('q', float(index), rtt_ms=100.0 + index * 10.0,
                                 sample_mono=base + index, probe_epoch=1)
    check('滑窗最多保留 8 个样本', len(clock2.clock('q').window) == 8)
    check('窗口内最优 RTT 样本对应 offset 2（最早两个被滑出）',
          abs(clock2.estimate('q', now_mono=base + 9).offset_ms - 2.0) < 1)


def test_epoch_and_resync(check):
    fc = FakeClock()
    clock = sc.SessionClock(wall_clock=fc.wall_clock, monotonic_clock=fc.monotonic_clock)
    check('首探针纪元为 1', clock.start_probe('p') == 1)
    clock.observe_handshake('p', 10000.0, rtt_ms=200.0, sample_mono=fc.mono, probe_epoch=1)
    check('握手成功提交纪元 1', clock.estimate('p').epoch == 1 and clock.clock('p').resync_pending is False)
    check('新探针纪元 = 当前 + 1', clock.start_probe('p') == 2)

    # 本机墙钟跳变 +2000ms：offset 精确减 J，窗口样本同步平移，resyncPending 置位。
    fc.jump_wall(2.0)
    clock.note_local_jump(2000.0)
    pending = clock.estimate('p')
    check('跳变后 resyncPending 使 synced=False',
          pending.synced is False and pending.offset_ms is None)
    check('跳变修正 offset = 原值 − J（内部展示值）',
          abs(clock.clock('p').offset_ms - 8000.0) < 1)
    check('跳变后窗口样本同步平移',
          bool(clock.clock('p').window)
          and all(abs(item[1] - 8000.0) < 1 for item in clock.clock('p').window))
    # 重握手提交 probeEpoch=2 后清除 pending。
    probe = clock.start_probe('p')
    check('跳变后探针纪元为 2 且单飞复用', probe == 2 and clock.start_probe('p') == 2)
    clock.observe_handshake('p', 8100.0, rtt_ms=150.0, sample_mono=fc.mono, probe_epoch=probe)
    after = clock.estimate('p')
    check('重握手成功后提交纪元 2 并清 resyncPending',
          after.synced and after.epoch == 2 and abs(after.offset_ms - 8100.0) < 1)


def test_anchor_store(check):
    fc = FakeClock(mono=100.0)
    store = relay_clock.ClockAnchorStore(monotonic_clock=fc.monotonic_clock)
    endpoint = ('node-master', 1234, '2026-01-01T00:00:00.000+08:00')
    local_wall_ms = 1_700_000_000_000.0
    check('无锚点且无探针映射拒绝建立锚点',
          store.observe_request(endpoint, 1, 5000.0, clock_synced=True,
                                local_wall_ms=local_wall_ms) is False)
    store.record_probe(endpoint, 1)
    check('探针映射匹配后建立锚点',
          store.observe_request(endpoint, 1, 5000.0, clock_synced=True,
                                local_wall_ms=local_wall_ms) is True)
    anchor = store.anchor
    check('锚点发送方时间 = 本机墙钟 + offset',
          abs(anchor.sender_now_at_anchor_ms - (local_wall_ms + 5000.0)) < 1)
    # 本机墙钟任意跳变不影响已有锚点的过期判定（只读单调钟）。
    fc.jump_wall(3600.0)
    expires = local_wall_ms + 5000.0 + 10_000.0
    fc.advance(5.0)
    check('本机墙钟跳变不影响单调锚点判过期（5s < 10s 未过期）',
          store.expired(expires, fc.mono) is False)
    fc.advance(6.0)
    check('单调推进超过 expiresAt 即过期', store.expired(expires, fc.mono) is True)

    # 同纪元重复请求不重锚（即使 offset 字段不同）。
    fc.advance(1.0)
    check('同纪元请求不重锚',
          store.observe_request(endpoint, 1, 99999.0, clock_synced=True,
                                local_wall_ms=local_wall_ms + 999999.0) is True
          and store.anchor.epoch == 1
          and abs(store.anchor.sender_now_at_anchor_ms - (local_wall_ms + 5000.0)) < 1)

    # 新纪元请求在无匹配探针时被拒绝（即使存在旧锚点）。
    check('新纪元无探针映射：即使有旧锚点也拒绝',
          store.observe_request(endpoint, 2, 4000.0, clock_synced=True,
                                local_wall_ms=local_wall_ms) is False)
    store.record_probe(endpoint, 2)
    check('新纪元探针映射匹配后更新锚点',
          store.observe_request(endpoint, 2, 4000.0, clock_synced=True,
                                local_wall_ms=local_wall_ms) is True
          and store.anchor.epoch == 2)
    # 从机本机跳变：jumpSeq+1，已有纪元仍有效，新纪元需新探针映射。
    store.note_local_jump()
    check('从机跳变后已有纪元锚点仍有效',
          store.observe_request(endpoint, 2, 0.0, clock_synced=True,
                                local_wall_ms=0.0) is True and store.anchor.epoch == 2)
    check('从机跳变后旧探针映射不再准入新纪元',
          store.observe_request(endpoint, 3, 4000.0, clock_synced=True,
                                local_wall_ms=local_wall_ms) is False)
    store.record_probe(endpoint, 3)
    check('从机跳变后新探针映射准入新纪元',
          store.observe_request(endpoint, 3, 4000.0, clock_synced=True,
                                local_wall_ms=local_wall_ms) is True
          and store.anchor.epoch == 3)

    # 非法字段/未同步直接拒绝。
    check('clockSynced=false 返回未知钟差',
          store.observe_request(endpoint, 3, 4000.0, clock_synced=False,
                                local_wall_ms=local_wall_ms) is False)
    check('非法 offset（NaN）拒绝',
          store.observe_request(endpoint, 3, float('nan'), clock_synced=True,
                                local_wall_ms=local_wall_ms) is False)
    check('非法纪元拒绝',
          store.observe_request(endpoint, 0, 4000.0, clock_synced=True,
                                local_wall_ms=local_wall_ms) is False)
    # 端点代次变化（主控重启）：旧锚点与 probeMap 清空，新代次 epoch 从 1 重新计数。
    new_endpoint = ('node-master', 9999, '2026-01-02T00:00:00.000+08:00')
    store.record_probe(new_endpoint, 1)
    check('主控重启后新端点从 epoch=1 重新可建锚',
          store.observe_request(new_endpoint, 1, 4000.0, clock_synced=True,
                                local_wall_ms=local_wall_ms) is True
          and store.anchor.epoch == 1 and store.anchor.endpoint_key == new_endpoint)


def test_file_ops_contract(check):
    ops = CountingFileOps()
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, 'a.json')
        ops.write_atomic(target, b'{"k":1}')
        check('FileOps.write_atomic 可读回', ops.read_bytes(target) == b'{"k":1}')
        check('FileOps.write_atomic 计 1 次调用', ops.counts.get('write_atomic') == 1)
        check('FileOps.stat/exists 正常', ops.stat(target).st_size == 7 and ops.exists(target))
        check('FileOps.exists 对缺失路径为 False', ops.exists(os.path.join(tmp, 'missing')) is False)
        ops.append_bytes(target, b'\n')
        check('FileOps.append_bytes 追加', ops.read_bytes(target).endswith(b'\n'))
        with ops.open_append(target) as handle:
            handle.write(b'line2')
        check('FileOps.open_append 可写', ops.read_bytes(target).endswith(b'line2'))
        staged = os.path.join(tmp, 'staged.json')
        ops.write_bytes(staged, b'{}')
        ops.replace(staged, os.path.join(tmp, 'b.json'))
        check('FileOps.replace 生效且源已移除',
              ops.exists(os.path.join(tmp, 'b.json')) and not ops.exists(staged))
        names = []
        with ops.scandir(tmp) as entries:
            for entry in entries:
                names.append(entry.name)
        check('FileOps.scandir 列出文件', 'a.json' in names and 'b.json' in names)
        ops.unlink(os.path.join(tmp, 'b.json'))
        check('FileOps.unlink 删除文件', not ops.exists(os.path.join(tmp, 'b.json')))
        ops.unlink(os.path.join(tmp, 'b.json'), missing_ok=True)
        check('FileOps.is_remote 本地路径返回 False', ops.is_remote(tmp) is False)
        check('FileOps 所有方法都被计数',
              all(name in ops.counts for name in
                  ('stat', 'read_bytes', 'append_bytes', 'write_atomic', 'write_bytes',
                   'replace', 'unlink', 'scandir', 'open_append')))

    # 心跳读写函数兼容旧单参签名并接受 file_ops 注入。
    with tempfile.TemporaryDirectory() as peers_dir:
        beat = relay.PeerHeartbeat(
            peerId='p1', role='slave', pid=4321, nodeId='node-p1',
            startedAt='2026-01-01T00:00:00.000+08:00',
            heartbeatAt=relay.now_iso(), heartbeatSeq=1, caps=list(relay.PEER_CAPS),
        )
        relay_heartbeat.write_heartbeat(peers_dir, beat, snapshot=True, file_ops=ops)
        legacy_read = relay_heartbeat.read_peers(peers_dir)
        check('read_peers 单参签名兼容', 'p1' in legacy_read)
        check('caps 随心跳持久化', legacy_read['p1'].has_cap(relay.CAP_CLOCK_V2))
        before = dict(ops.counts)
        injected = relay_heartbeat.read_peers(peers_dir, file_ops=ops)
        check('read_peers 注入 file_ops 后经其读取',
              'p1' in injected and ops.counts.get('read_bytes', 0) > before.get('read_bytes', 0))
        pulse = relay_heartbeat.read_heartbeat_pulse(peers_dir, beat, file_ops=ops)
        check('read_heartbeat_pulse 兼容旧单参/注入调用',
              pulse.status in ('changed', 'unchanged') and pulse.beat is not None
              and pulse.beat.heartbeatSeq == 1)


def test_legacy_mode(check):
    with tempfile.TemporaryDirectory() as root:
        node = relay_node.RelayNode(
            peer_id='master', role='master', root=root, node_id='node-master',
            local_devices_enabled=False, pairing_required=False,
            trust_path=os.path.join(root, 'trust.json'),
            clock_sync_mode='legacy')
        try:
            request = relay_protocol.new_request('exec', 'slave', wall_clock=node.wall_clock)
            node._stamp_clock_fields(request, 'slave')
            data = request.to_dict()
            check('clockSyncMode=legacy 不发送新时钟字段',
                  'clockSynced' not in data and 'clockOffsetMs' not in data and 'clockEpoch' not in data)
            check('legacy 模式的 SessionClock 保留旧 TTL→0 规则',
                  node.session_clock.legacy is True)
        finally:
            node.stop()

    with tempfile.TemporaryDirectory() as root:
        node = relay_node.RelayNode(
            peer_id='master', role='master', root=root, node_id='node-master',
            local_devices_enabled=False, pairing_required=False,
            trust_path=os.path.join(root, 'trust.json'))
        try:
            request = relay_protocol.new_request('exec', 'slave', wall_clock=node.wall_clock)
            node._stamp_clock_fields(request, 'slave')
            data = request.to_dict()
            check('auto 模式发送 clockSynced=false 与纪元（未同步时不下发 offset）',
                  data.get('clockSynced') is False and 'clockOffsetMs' not in data
                  and isinstance(data.get('clockEpoch'), int) and data['clockEpoch'] >= 1)
            estimate = node.session_clock.estimate('slave')
            node.session_clock.observe_handshake(
                'slave', 30000.0, rtt_ms=200.0, sample_mono=node.monotonic_clock(), probe_epoch=1)
            request2 = relay_protocol.new_request('exec', 'slave', wall_clock=node.wall_clock)
            node._stamp_clock_fields(request2, 'slave')
            data2 = request2.to_dict()
            check('auto 模式同步后下发 clockSynced=true 与反向 offset（发送方−接收方）',
                  data2.get('clockSynced') is True
                  and abs(data2.get('clockOffsetMs') + 30000.0) < 1
                  and data2.get('clockEpoch') == 1)
        finally:
            node.stop()


def test_clock_unsynced_retry_end_to_end(check):
    """真实两节点：未知钟差 fail-safe → 立即短握手 → 新 reqId 重发且只执行一次。"""
    with tempfile.TemporaryDirectory() as root:
        nodes = []
        try:
            for name, role in [('master', 'master'), ('slave', 'slave')]:
                nodes.append(relay_node.RelayNode(
                    peer_id=name, role=role, root=root, node_id='node-' + name,
                    host_label=name, host_fingerprint=name,
                    local_devices_enabled=False, heartbeat_interval_s=0.2,
                    poll_interval_s=0.03, pairing_required=False,
                    trust_path=os.path.join(root, name + '-trust.json'),
                    pairing_path=os.path.join(root, name + '-pair.json')))
            master, slave = nodes
            seen = []
            original_serve = slave._serve_request

            def counting_serve(path, request):
                if request.kind == relay.KIND_EXEC:
                    seen.append(request.reqId)
                original_serve(path, request)

            slave._serve_request = counting_serve
            for node in nodes:
                node.start()
            check('两节点互相发现', master.wait_for_peers() and slave.wait_for_peers())
            master.confirm_peer('slave')
            slave.confirm_peer('master')
            verified = master.verify_connection('slave', timeout=5.0)
            check('首次握手验证成功', verified.ok and master.connection_ready('slave'))

            # 主控侧强制进入「未知钟差」：请求 clockSynced=false，从机返回 clockUnsynced。
            clock = master.session_clock.clock('slave')
            clock.resync_pending = True
            result = master.submit(
                'slave', relay.KIND_EXEC,
                device={'key': 'serial:fake', 'serial': 'fake'},
                payload={'argv': ['shell', 'echo', 'hi'], 'timeout': 1.0},
                timeout=5.0,
            )
            code = str((result.extra or {}).get('reasonCode') or '')
            check('未知钟差触发自动重握手并重发成功（非 clock-unsynced 错误）',
                  result.status != relay.STATUS_ERROR or code not in (
                      relay.REASON_CLOCK_UNSYNCED, relay.REASON_CLOCK_SYNC_FAILED))
            check('从机只尝试执行一次（未触发 clockUnsynced 时不执行、重试后仅一次）',
                  len(seen) == 1)
            check('重握手后恢复同步状态', master.session_clock.estimate('slave').synced is True)

            # 让探针稳定失败：应返回固定错误「时钟同步失败」。
            def reject_probe(path, request):
                if request.kind == relay.KIND_CHECK_CONNECTION:
                    slave._write_result(relay.Result(
                        reqId=request.reqId, status=relay.STATUS_ERROR,
                        error='模拟探针失败', agentId='slave',
                        finishedAt=relay.now_iso()), path)
                    return
                original_serve(path, request)

            slave._serve_request = reject_probe
            clock.resync_pending = True
            failed = master.submit(
                'slave', relay.KIND_EXEC,
                device={'key': 'serial:fake', 'serial': 'fake'},
                payload={'argv': ['shell', 'echo', 'hi'], 'timeout': 1.0},
                timeout=4.0,
            )
            err_extra = failed.extra or {}
            check('重握手失败返回固定错误「时钟同步失败」',
                  failed.error == relay.CLOCK_SYNC_FAILED_MESSAGE
                  and err_extra.get('reasonCode') == relay.REASON_CLOCK_SYNC_FAILED)
            check('重试耗尽/握手失败时不会重复执行请求', len(seen) == 1)
        finally:
            for node in nodes:
                node.stop()
                runtime = getattr(node, '_journal_runtime', None)
                if runtime is not None:
                    try:
                        runtime.close()
                    except Exception:
                        pass


def run():
    checks = []

    def check(name, value):
        print(('  [PASS] ' if value else '  [FAIL] ') + name)
        checks.append(bool(value))

    test_protocol_fields(check)
    test_window_and_estimate(check)
    test_epoch_and_resync(check)
    test_anchor_store(check)
    test_file_ops_contract(check)
    test_legacy_mode(check)
    test_clock_unsynced_retry_end_to_end(check)
    return all(checks)


if __name__ == '__main__':
    raise SystemExit(0 if run() else 1)
