"""心跳 v2：caps 隔离、写瘦身与 legacy latch、PulseCache 增量读、在线裁决与状态去噪。"""
import json
import os
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import relay
from relay import relay_app, relay_clock, relay_health, relay_heartbeat, relay_node


class FakeClock:
    def __init__(self, wall=1_700_000_000.0, mono=1000.0):
        self.wall = float(wall)
        self.mono = float(mono)

    def wall_clock(self):
        return self.wall

    def monotonic_clock(self):
        return self.mono

    def advance(self, seconds=0.0, wall_delta=None):
        self.mono += float(seconds)
        self.wall += float(seconds) if wall_delta is None else float(wall_delta)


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


def _beat(peer_id='pc-a', node_id='node-a', seq=1, caps=None, devices=None, role='slave'):
    return relay.PeerHeartbeat(
        peerId=peer_id, role=role, pid=1234, nodeId=node_id,
        startedAt='2026-01-01T00:00:00.000+08:00',
        heartbeatAt=relay.now_iso(), heartbeatSeq=seq,
        devices=list(devices or []),
        caps=list(caps if caps is not None else relay.PEER_CAPS),
    )


def test_caps_isolation(check):
    check('caps 已定义三项 v2 能力',
          set(relay.PEER_CAPS) == {'heartbeat-v2', 'clock-v2', 'conn-v2'})
    manifest = list(getattr(relay, 'BASE_FEATURES', ()) or ())
    known = list(getattr(relay, 'KNOWN_FEATURES', ()) or ())
    check('新能力位未并入清单 BASE/KNOWN_FEATURES',
          all(cap not in manifest and cap not in known for cap in relay.PEER_CAPS))
    check('心跳 caps 支持缺省为空列表并序列化',
          relay.PeerHeartbeat(peerId='p', role='slave').caps == []
          and 'caps' in relay.PeerHeartbeat(peerId='p', role='slave').to_dict())
    old = relay.PeerHeartbeat.from_dict({'peerId': 'old', 'heartbeatSeq': 3})
    check('旧端心跳无 caps 归入 legacy（has_cap=False）',
          old.has_cap(relay.CAP_HEARTBEAT_V2) is False)


def test_write_slimming_and_latch(check):
    fc = FakeClock()
    ops = CountingFileOps()
    with tempfile.TemporaryDirectory() as root:
        node = relay_node.RelayNode(
            peer_id='pc-a', role='master', root=root, node_id='node-a',
            local_devices_enabled=False, pairing_required=False,
            trust_path=os.path.join(root, 'trust.json'),
            heartbeat_interval_s=1.0,
            wall_clock=fc.wall_clock, monotonic_clock=fc.monotonic_clock,
            file_ops=ops,
        )
        try:
            node.queue.ensure_layout()
            peers_dir = node.queue.peers_dir
            # 前 2 拍 legacy 兼容（写稳定 JSON + 快照）；第 3 拍起稳态精简。
            for _ in range(10):
                ops.counts.clear()
                node._write_heartbeat_once(primary_only=False)
                beat = node._legacy_latch_active()
                if node._beat_count <= 2:
                    cands = [name for name in os.listdir(peers_dir)
                             if name.startswith('pc-a.json')]
                    check(f'启动第 {node._beat_count} 拍写稳定 JSON', bool(cands))
                if node._beat_count == 3:
                    check('第 3 拍起稳态不再写快照', not any(
                        '.beat-' in name for name in os.listdir(peers_dir)))
                fc.advance(1.0)
            names = os.listdir(peers_dir)
            check('稳态后不存在 .beat-* 快照', not any('.beat-' in name for name in names))
            pulse_files = [name for name in names if name.startswith('pc-a.pulse-')]
            check('pulse 文件保持唯一文件身份', len(pulse_files) == 1)
            # 用计数验证稳态 10 拍里的写入次数：脉冲 10 次 open_append、稳定 JSON 5 次。
            ops.counts.clear()
            for _ in range(10):
                node._write_heartbeat_once(primary_only=False)
                fc.advance(1.0)
            stable_writes = ops.counts.get('write_atomic', 0)
            check('稳态 10 拍稳定 JSON ≤5 次写（每 2 拍一次）', stable_writes <= 5)
            check('稳态每拍追加 pulse（open_append=10）',
                  ops.counts.get('open_append', 0) == 10)
            check('稳态清理 scandir 每 30s ≤1 次（10s 内 ≤1）',
                  ops.counts.get('scandir', 0) <= 1)

            # 动态 legacy latch：发现无 heartbeat-v2 的在线对端 -> 恢复全量写。
            legacy = _beat(peer_id='old-slave', node_id='node-old', seq=3, caps=[])
            legacy.sequenceObserved = True
            legacy.lastSequenceAdvanceMono = fc.mono
            node._peers = {'old-slave': legacy}
            node._online_resolver.observe('old-slave', legacy, mono=fc.mono,
                                          provisional_eligible=True)
            check('存在无 heartbeat-v2 在线对端时 latch 生效',
                  node._legacy_latch_active() is True)
            ops.counts.clear()
            node._write_heartbeat_once(primary_only=False)
            # 全量写会写稳定 JSON 与快照（write_atomic≥2）。
            check('latch 时每拍全量写稳定 JSON+快照',
                  ops.counts.get('write_atomic', 0) >= 2)
            node._peers = {}

            # 持久 legacyPeers.json：仍已配对则持续有效（不因离线切回）。
            state = relay_health.OnlineState('live', True, False, 'live', fc.mono, fc.mono)
            node._note_legacy_peer_if_needed(legacy, state, fc.mono)
            check('观测到旧端后持久记录 nodeId', 'node-old' in node._legacy_peers)
            check('旧端记录落盘 legacyPeers.json', os.path.exists(node._legacy_peers_path))
            # 通过信任表模拟「仍已配对」：本地仍认可该 peerId。
            node.trust.confirm('old-slave', fingerprint='')
            fc.advance(200.0)
            check('仍已配对时离线 >120s 不切回精简',
                  node._legacy_latch_active() is True)
            # 解除配对且从未再观测满 1h -> 移除记录并恢复精简。
            node.trust.revoke('old-slave')
            node._prune_legacy_peers(fc.mono)
            check('解除配对 1h 内记录仍保留', 'node-old' in node._legacy_peers)
            fc.advance(relay.LEGACY_PEER_FORGET_S + 1.0)
            node._prune_legacy_peers(fc.mono)
            check('解除配对且 1h 未再观测后清理记录并恢复精简',
                  'node-old' not in node._legacy_peers
                  and node._legacy_latch_active() is False)
            node.clear_legacy_peers_record()
            check('手动清除记录后恢复精简',
                  node._legacy_peers == {} and node._legacy_latch_active() is False)
        finally:
            node.stop()


def test_pulse_cache_incremental(check):
    ops = CountingFileOps()
    cache = relay_heartbeat.PulseCache()
    with tempfile.TemporaryDirectory() as peers_dir:
        beat1 = _beat(peer_id='pc-b', node_id='node-b', seq=1, devices=[
            {'key': 'd1'}])
        beat2 = replace(beat1, heartbeatSeq=2, heartbeatAt=beat1.heartbeatAt + '.1')
        beat3 = replace(beat1, heartbeatSeq=3, heartbeatAt=beat1.heartbeatAt + '.2')
        path = relay_heartbeat.heartbeat_pulse_path(peers_dir, beat1)
        with open(path, 'ab') as handle:
            handle.write((json.dumps(beat1.to_dict()) + '\n').encode('utf-8'))
        first = cache.read_path(path, expected_peer_id='pc-b', file_ops=ops)
        check('首次读 pulse 得到 changed 与序号 1',
              first.status == 'changed' and first.beat.heartbeatSeq == 1)
        ops.counts.clear()
        again = cache.read_path(path, expected_peer_id='pc-b', file_ops=ops)
        check('未变化时返回 unchanged 且不 read_bytes',
              again.status == 'unchanged' and ops.counts.get('read_bytes', 0) == 0)
        # 半行：只追加前半段不解析，保留待下次拼接。
        raw2 = (json.dumps(beat2.to_dict()) + '\n').encode('utf-8')
        with open(path, 'ab') as handle:
            handle.write(raw2[:len(raw2) // 2])
        half = cache.read_path(path, expected_peer_id='pc-b', file_ops=ops)
        check('尾部半行不被解析，保留上次最新序号',
              half.beat is not None and half.beat.heartbeatSeq == 1)
        with open(path, 'ab') as handle:
            handle.write(raw2[len(raw2) // 2:])
        done = cache.read_path(path, expected_peer_id='pc-b', file_ops=ops)
        check('补齐半行后增量读出序号 2',
              done.status == 'changed' and done.beat.heartbeatSeq == 2)
        # 截断回卷：文件被重写为更小内容（写入端 truncate），回退尾部读。
        with open(path, 'wb') as handle:
            handle.write((json.dumps(beat3.to_dict()) + '\n').encode('utf-8'))
        rolled = cache.read_path(path, expected_peer_id='pc-b', file_ops=ops)
        check('截断回卷后重新定位读到序号 3',
              rolled.beat is not None and rolled.beat.heartbeatSeq == 3)
        # 身份重建：新 pid/startedAt 的 pulse 文件为同 peerId 新身份。
        beat_new = replace(beat3, pid=9999, startedAt='2026-02-01T00:00:00.000+08:00',
                           heartbeatSeq=1)
        path_new = relay_heartbeat.heartbeat_pulse_path(peers_dir, beat_new)
        with open(path_new, 'wb') as handle:
            handle.write((json.dumps(beat_new.to_dict()) + '\n').encode('utf-8'))
        rebuilt = cache.read_path(path_new, expected_peer_id='pc-b', file_ops=ops)
        check('新身份 pulse 正确解析新代次序号 1',
              rebuilt.beat is not None and rebuilt.beat.pid == 9999
              and rebuilt.beat.heartbeatSeq == 1)
        future = time.time() + 5
        os.utime(path_new, (future, future))
        # read_peers 发现 pulse-only 候选并取同 peerId 最新 pulse。
        peers = relay_heartbeat.read_peers(peers_dir, file_ops=ops, pulse_cache=cache)
        check('read_peers 识别 pulse-only 候选且选最新 mtime',
              'pc-b' in peers and peers['pc-b'].pid == 9999)
        # 旧版仅 .json 心跳仍兼容。
        old = _beat(peer_id='oldp', node_id='node-old')
        relay_store_path = relay_heartbeat.peer_heartbeat_path(peers_dir, 'oldp')
        with open(relay_store_path, 'w', encoding='utf-8') as handle:
            json.dump(old.to_dict(), handle)
        peers2 = relay_heartbeat.read_peers(peers_dir)
        check('仅 .json 心跳的旧端仍被发现', 'oldp' in peers2)


def test_online_resolver(check):
    fc = FakeClock()
    resolver = relay_health.PeerOnlineResolver(
        monotonic_clock=fc.monotonic_clock, heartbeat_interval_s=1.0)
    beat = _beat(seq=1)
    state = resolver.observe('p', beat, mono=fc.mono)  # 无临时在线资格
    check('首见无临时在线资格为 unknown 等待推进',
          state.state == 'unknown' and state.live is False)
    fc.advance(1.0)
    state = resolver.observe('p', replace(beat, heartbeatSeq=2), mono=fc.mono)
    check('观察到一次序号推进即 live', state.state == 'live' and state.live is True)
    fc.advance(2.0)
    state = resolver.observe('p', replace(beat, heartbeatSeq=2), mono=fc.mono)
    check('2s 未推进仍在阈值内保持 live', state.live is True)
    fc.advance(1.5)
    state = resolver.observe('p', replace(beat, heartbeatSeq=2), mono=fc.mono)
    check('成功读且序号停滞超 3s 阈值 -> stale',
          state.state == 'stale' and state.live is False)
    # 读失败 <15s 保持 unknown 且有效在线延续上次结论。
    fc.advance(1.0)
    state = resolver.observe('p', replace(beat, heartbeatSeq=5), mono=fc.mono)
    check('恢复推进后重新 live', state.live is True)
    fc.advance(1.0)
    fail = resolver.note_read_failure('p', mono=fc.mono)
    check('读失败 <15s 为 unknown 且 effective live 保持',
          fail.state == 'unknown' and fail.live is True)
    fc.advance(16.0)
    stale = resolver.state('p', mono=fc.mono)
    check('连续读失败 >15s -> 确认离线 stale',
          stale.state == 'stale' and stale.live is False)
    # 临时在线：首见身份 + 资格 -> live+provisional；窗口内无推进 -> stale。
    resolver2 = relay_health.PeerOnlineResolver(
        monotonic_clock=fc.monotonic_clock, heartbeat_interval_s=1.0)
    fc.advance(0.0)
    prov = resolver2.observe('q', _beat(peer_id='q', seq=1), mono=fc.mono,
                             provisional_eligible=True)
    check('首见身份 + 新鲜 pulse 资格 -> 临时在线',
          prov.state == 'live' and prov.live is True and prov.provisional is True)
    fc.advance(2.0)
    still = resolver2.state('q', mono=fc.mono)
    check('临时在线窗口内保持 live', still.live is True and still.provisional is True)
    fc.advance(1.0)
    expired = resolver2.state('q', mono=fc.mono)
    check('临时在线窗口结束仍未推进 -> stale',
          expired.state == 'stale' and expired.live is False)
    # 自适应阈值：最近观测间隔变大 -> 阈值上调（上限 15s）。
    resolver3 = relay_health.PeerOnlineResolver(
        monotonic_clock=fc.monotonic_clock, heartbeat_interval_s=1.0)
    mono = 5000.0
    resolver3.observe('r', _beat(peer_id='r', seq=1), mono=mono)
    for index in range(2, 8):
        mono += 4.0  # 4s 间隔
        resolver3.observe('r', _beat(peer_id='r', seq=index), mono=mono)
    entry = resolver3._peers['r']
    check('自适应阈值随最大观测间隔上调且封顶 15s',
          3000.0 + 2.0 * 4000.0 >= 11000.0
          and min(15000.0, max(3000.0, 3000.0 + 2.0 * max(entry['advance_gaps_ms']))) <= 15000.0
          and resolver3._threshold_ms(entry) == 11000.0)


def test_legacy_reader_fixture(check):
    """固定旧读端夹具：复刻旧 read_peers/首心跳时效判定，验证混跑兼容。"""
    with tempfile.TemporaryDirectory() as peers_dir:
        beat = _beat(peer_id='pc-old', node_id='node-old', seq=4, caps=[])
        ops = relay.FileOps()
        relay_heartbeat.write_heartbeat(peers_dir, beat, snapshot=True, file_ops=ops)
        # 旧读端：只按稳定 .json 的 mtime 与旧 is_stale（3s/心跳间隔）判断。
        stable = relay_heartbeat.peer_heartbeat_path(peers_dir, 'pc-old')
        data = json.loads(open(stable, 'rb').read().decode('utf-8'))
        mtime_ms = os.stat(stable).st_mtime * 1000.0
        age = time.time() * 1000.0 - mtime_ms
        legacy_beat = relay.PeerHeartbeat.from_dict(data)
        legacy_beat.fileMtimeMs = mtime_ms
        check('旧读端可解析 v2 写出的稳定 JSON 且首心跳 ≤2s 在线',
              legacy_beat.peerId == 'pc-old' and age <= 2000.0
              and not legacy_beat.is_stale(1.0))
        check('旧读端仍能看到 .beat-* 快照（latch 兼容模式）',
              any('.beat-' in name for name in os.listdir(peers_dir)))
        # 稳态精简不写快照时，pulse 候选也能被 v2 读端识别。
        beat2 = _beat(peer_id='pc-v2', node_id='node-v2', seq=2, caps=list(relay.PEER_CAPS))
        relay_heartbeat.write_heartbeat(peers_dir, beat2, snapshot=True, pulse_only=True, file_ops=ops)
        cache = relay_heartbeat.PulseCache()
        peers = relay_heartbeat.read_peers(peers_dir, file_ops=ops, pulse_cache=cache)
        check('v2 读端可仅凭 pulse 发现无稳定 JSON 的新端', 'pc-v2' in peers)


def test_peer_reader_timeout_isolation(check):
    """慢 peer 任务挂起 >2s 标记 suspect 并拒绝继续排队，不阻塞其他 peer 线程。"""
    import threading
    from relay import relay_node_heartbeat as nh
    fc = FakeClock()

    class DummyNode:
        def __init__(self):
            self._stop_flag = threading.Event()
            self.monotonic_clock = fc.monotonic_clock
            self.calls = 0

        def _monitor_peer_once(self, peer_id, root):
            self.calls += 1

        def _read_peer_sequence(self, peer_id, root):
            return None

    node = DummyNode()
    worker = nh._PeerReadWorker(node, 'slow', '/tmp')
    try:
        # 手工模拟一个占用超过 2s 的在途任务。
        with worker._lock:
            worker._busy = True
            worker._busy_since = fc.mono
        fc.advance(3.0)
        busy, suspect, report = worker.check_timeout(fc.mono)
        check('在途 >2s 标记 suspect 并首次上报读超时',
              busy is True and suspect is True and report is True)
        _busy2, _suspect2, report2 = worker.check_timeout(fc.mono)
        check('同一次挂起不重复上报读超时', report2 is False)
        check('suspect 期间拒绝向该 peer 继续排队任务',
              worker.offer('monitor') is False)
        with worker._lock:
            worker._busy = False
            worker._suspect = False
            worker._failure_reported = False
        check('线程释放后恢复可排队', worker.offer('monitor') is True)
    finally:
        worker.stop()


def test_state_signature_no_idle_push(check):
    with tempfile.TemporaryDirectory() as root:
        share = os.path.join(root, 'share')
        os.makedirs(share, exist_ok=True)
        config_path = os.path.join(root, 'relay.json')
        relay_app.save_config(config_path, relay_app.RelayConfig(
            enabled=True, role=relay.ROLE_MASTER, peerId='solo', root=share,
            heartbeatIntervalS=0.4,
        ))
        statuses = []
        controller = relay_app.RelayController(
            config_path=config_path, adb_path='solo-node',
            local_devices_enabled=False,
            on_status=lambda status: statuses.append(status),
        )
        try:
            controller.start()
            deadline = time.monotonic() + 5.0
            while not statuses and time.monotonic() < deadline:
                time.sleep(0.05)
            check('控制器启动后至少有一次初始状态推送', bool(statuses))
            time.sleep(0.6)
            statuses.clear()
            time.sleep(2.5)  # 心跳序号与 uptime 持续推进，但空闲不应重复推送
            check('空闲 2.5s 状态推送为 0（签名不含 heartbeatSeq/uptime）',
                  len(statuses) == 0)
        finally:
            controller.stop()


def run():
    checks = []

    def check(name, value):
        print(('  [PASS] ' if value else '  [FAIL] ') + name)
        checks.append(bool(value))

    test_caps_isolation(check)
    test_write_slimming_and_latch(check)
    test_pulse_cache_incremental(check)
    test_online_resolver(check)
    test_legacy_reader_fixture(check)
    test_peer_reader_timeout_isolation(check)
    test_state_signature_no_idle_push(check)
    return all(checks)


if __name__ == '__main__':
    raise SystemExit(0 if run() else 1)
