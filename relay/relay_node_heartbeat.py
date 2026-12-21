"""RelayNode 的心跳与在线状态（``NodeHeartbeatMixin``）。

三件事：启停后台循环、按拍写心跳并清理自己的旧标识、周期性刷新本机设备列表。
共享目录 IO 全部在后台线程里，``self._io_lock`` 只保护内存状态 —— 慢网络不能
挡住在线判定和界面请求（这条约束见 relay_node 的模块文档）。
"""
from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import relay
from . import relay_adb
from . import relay_carrier
from . import relay_journal
from . import relay_stream
from .relay_node_constants import (
    APP_STARTED_MONOTONIC,
    APP_VERSION,
    DEVICE_MISS_THRESHOLD,
)


class _PeerReadWorker:
    """每 peer 独立串行读线程：最多 1 个在途任务，挂起超 2s 标记 suspect 不再排队。"""

    def __init__(self, node, peer_id: str, root: str):
        self.node = node
        self.peer_id = peer_id
        self.root = root
        self._lock = threading.Lock()
        self._pending = None
        self._busy = False
        self._busy_since = 0.0
        self._suspect = False
        self._failure_reported = False
        self._wake = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=f'relay-peer-read-{peer_id}', daemon=True)
        self._thread.start()

    def offer(self, task) -> bool:
        now = float(self.node.monotonic_clock())
        with self._lock:
            if self._suspect:
                return False
            if self._busy:
                return False
            if self._pending is not None:
                return False
            self._pending = task
        self._wake.set()
        return True

    def check_timeout(self, now: float, *, timeout_s: float = relay.ONLINE_READ_TIMEOUT_S):
        """返回 ``(busy, suspect)``；超时首次触发时报告读失败（不重复计数）。"""
        report = False
        with self._lock:
            if self._busy and now - self._busy_since > timeout_s and not self._suspect:
                self._suspect = True
                if not self._failure_reported:
                    self._failure_reported = True
                    report = True
            return self._busy, self._suspect, report

    def stop(self) -> None:
        self._wake.set()
        self._thread.join(timeout=1.0)

    def _run(self) -> None:
        while not self.node._stop_flag.is_set():
            self._wake.wait(0.2)
            self._wake.clear()
            with self._lock:
                if self._pending is None or self._busy or self._suspect:
                    continue
                task = self._pending
                self._pending = None
                self._busy = True
                self._busy_since = float(self.node.monotonic_clock())
                self._failure_reported = False
            try:
                if task == 'monitor':
                    self.node._monitor_peer_once(self.peer_id, self.root)
                elif task == 'discovery':
                    self.node._read_peer_sequence(self.peer_id, self.root)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._busy = False
                    self._suspect = False
                    self._failure_reported = False


class NodeHeartbeatMixin:
    """启停与心跳。依赖 ``RelayNode.__init__`` 建立的属性，不单独实例化。"""

    # --- 生命周期 ---
    def start(self) -> tuple[bool, str]:
        """打开载体、校验清单、启动后台循环。返回 ``(是否成功, 原因)``。"""
        with self._io_lock:
            if self.control_journal:
                try:
                    self._journal_queue(self.peer_id)
                except (OSError, ValueError, relay_journal.sqlite3.Error) as exc:
                    return False, f'控制日志本机状态库不可用：{exc}'
            if not self.carrier.open():
                status = self.carrier.status()
                reason = status.get('lastError') or status.get('detail') or '载体不可用'
                return False, reason
            self.queue.ensure_layout()
            # 启用池才把池特性写进清单（``manifest_features`` 是这条规则的唯一出口）。
            relay_carrier.ensure_manifest(
                self.queue, self.carrier.kind, relay.manifest_features(self.pool_id)
            )
            ok, reason = relay_carrier.check_manifest(
                relay.read_json_via(self.queue.manifest_path, self.file_ops))
            if not ok:
                # 对端要求本版本不认识的特性时明确拒绝启动，而不是半功能运行。
                self.carrier.close()
                return False, reason
        self._started_at = relay.now_iso(wall_ms=float(self.wall_clock()) * 1000.0)
        # 改过「本机标识」再启动时，旧标识的心跳会留在共享目录里。单写者原则禁止删
        # 别人的文件，但那是**本进程自己**写的，谁写谁清。不清理它，界面就会把本机
        # 显示成一台离线「对端」（角色还是改之前那个），看起来就像对端标识不对。
        # 删不掉（只读共享目录、被占用）也不影响启动：evaluate_health 的幽灵过滤兜底。
        try:
            removed = relay.purge_self_heartbeats(
                self.queue.peers_dir,
                fingerprint=self.host_fingerprint,
                pid=os.getpid(),
                started_at=self._started_at,
                keep_peer_id=self.peer_id,
                file_ops=self.file_ops,
            )
        except Exception:
            removed = []
        if removed:
            self._emit('info', f'已清理本机旧标识的残留心跳：{"、".join(removed)}')
        # 异常退出（崩溃/断电）会在 peers/ 留下本机旧进程的 pulse 日志（1-2MB），
        # 正常退出路径已由 drop_own_pulse 删除；这里按「pid 已不存活」补收。
        try:
            dead_pulses = relay.purge_dead_pulses(self.queue.peers_dir, self.peer_id,
                                                  self_pid=os.getpid(),
                                                  file_ops=self.file_ops)
        except Exception:
            dead_pulses = []
        if dead_pulses:
            self._emit('info', f'已清理本机旧进程的 pulse 心跳日志：{len(dead_pulses)} 个')
        self.queue.prepare_fast_results()
        self._stop_flag.clear()
        self._beat_count = 0
        self._last_snapshot_cleanup_mono = 0.0
        self._load_legacy_peers()
        self._heartbeat_write_lock = threading.Lock()
        # 先同步刷新设备并打第一拍（含首个心跳），保证首个心跳就带设备列表。
        self._beat(refresh_devices=True)
        # 心跳独立于设备枚举、目录扫描和请求处理，未配对也持续公告在线。
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop, name=f'relay-heartbeat-{self.peer_id}', daemon=True)
        self._heartbeat_thread.start()
        self._monitor_thread = threading.Thread(target=self._monitor_heartbeats,
                                                name=f'relay-heartbeat-read-{self.peer_id}', daemon=True)
        self._monitor_thread.start()
        self._thread = threading.Thread(target=self._loop, name=f'relay-{self.peer_id}', daemon=True)
        self._thread.start()
        if self.role == relay.ROLE_SLAVE:
            if self._journal_runtime is not None:
                self._journal_runtime.start_request_watch(self._journal_queue(self.peer_id))
            self._request_thread = threading.Thread(
                target=self._request_loop, name=f'relay-requests-{self.peer_id}', daemon=True)
            self._request_thread.start()
        self._emit('info', f'节点已启动：{self.host_label}，角色 {relay.role_label(self.role)}，'
                          f'载体 {self.carrier.status().get("kindLabel") or self.carrier.kind}')
        return True, 'ok'

    def stop(self) -> None:
        self._stop_flag.set()
        self._notify_state_wakeup()
        if self._journal_runtime is not None:
            try:
                self._journal_runtime.wake_all()
            except Exception:
                pass
        self._stop_peer_workers()
        if self.windows_service is not None:
            self.windows_service.close_sessions()
        if self.extension_tools is not None:
            self.extension_tools.close_owner()
        if self.windows_service is not None:
            if self._owns_windows_service:
                self.windows_service.close()
        self._stop_flag.set()
        with self._windows_stream_lock:
            windows_streams = list(self._windows_streams.values())
            self._windows_streams.clear()
        for stream in windows_streams:
            stream.stop()
        with self._windows_stream_lock:
            serial_streams=list(self._serial_streams.values());self._serial_streams.clear()
        for stream in serial_streams:stream.stop()
        monitor_thread = getattr(self, '_monitor_thread', None)
        if monitor_thread is not None:
            monitor_thread.join(timeout=1.0)
        self._monitor_pool.shutdown(wait=False, cancel_futures=True)
        heartbeat_thread = getattr(self, '_heartbeat_thread', None)
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=3.0)
        # 先停日志流：每条流都会 terminate 自己的 adb 子进程并写一次 meta，
        # 顺序反了会留下「进程已死但 meta 还写着 running」的假状态。
        for stream_id in list(self._streams):
            stream = self._streams.pop(stream_id, None)
            if stream is None:
                continue
            try:
                stream.stop()
            except Exception:  # 清理路径绝不抛出
                pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        if self._request_thread is not None:
            self._request_thread.join(timeout=2.0)
            self._request_thread = None
        # 后台发现仍可能持有共享文件句柄；退出前给它们有限时间完成，避免旧任务
        # 在新实例启动后继续扫描，或让文件清理撞上尚未关闭的读取句柄。
        deadline = self.monotonic_clock() + 3.0
        pending_readers = list(self._monitor_futures.values())
        pending_readers.extend((getattr(self, '_discovery_future', None), getattr(self, '_presence_future', None),
                                getattr(self, '_heartbeat_compat_future', None)))
        for future in pending_readers:
            if future is not None:
                try:
                    future.result(timeout=max(0.0, deadline - self.monotonic_clock()))
                except Exception:
                    pass
        # 远端会话：先停本端读取线程，再回收从机侧 PTY（meta 要写进共享目录，
        # 必须赶在 carrier.close() 之前）。顺序反了会留下「PTY 已死但 meta 还
        # 写着 running」的假状态，主控那边就会一直等一个不会再来的输出。
        for key in list(self._readers):
            reader = self._readers.pop(key, None)
            if reader is not None:
                try:
                    reader.stop()
                except Exception:
                    pass
        if self._sessions is not None:
            try:
                self._sessions.stop_all()
            except Exception:
                pass
        self._device_pool.shutdown(wait=False, cancel_futures=True)
        self._discovery_pool.shutdown(wait=False, cancel_futures=True)
        self._presence_pool.shutdown(wait=False, cancel_futures=True)
        self._heartbeat_compat_pool.shutdown(wait=False, cancel_futures=True)
        self._pool.shutdown(wait=False)
        self._control_pool.shutdown(wait=False, cancel_futures=True)
        self._terminal_pool.shutdown(wait=False, cancel_futures=True)
        self._archive_pool.shutdown(wait=False, cancel_futures=True)
        # 回执到达客户端后仍可能在归档；停止时给读写任务有限时间释放句柄。
        finish_deadline = self.monotonic_clock() + 3.0
        while self._inflight and self.monotonic_clock() < finish_deadline:
            self._stop_flag.wait(.01)
        with self._archive_lock:
            archives = list(self._archive_futures)
        for future in archives:
            try:
                future.result(timeout=max(0.0, finish_deadline-self.monotonic_clock()))
            except Exception:
                pass
        self._shared_release_pool.shutdown(wait=False, cancel_futures=True)
        # 正常退出删除本机自己的 pulse 心跳日志（谁写谁清），避免每次重启在
        # peers/ 里留下一个 1-2MB 的 pulse 文件。
        try:
            relay.drop_own_pulse(self.queue.peers_dir, relay.PeerHeartbeat(
                peerId=self.peer_id, role=self.role, pid=os.getpid(),
                nodeId=self.node_id, startedAt=self._started_at), file_ops=self.file_ops)
        except Exception:
            pass
        queues = [self.queue, *getattr(self, '_stream_queues', {}).values()]
        session_queue = getattr(getattr(self, '_sessions', None), 'queue', None)
        if session_queue is not None:
            queues.append(session_queue)
        for queue in queues:
            try:
                queue.close_all_streams()
            except Exception:
                pass
        try:
            relay_stream.close_writers_under(self.root)
        except Exception:
            pass
        with self._io_lock:
            self.carrier.close()
        if self.pool_id:
            # 谁写谁清：退出时撤掉自己的注册项，槽位立即可复用。
            self.release_registry()
        self._emit('info', '节点已停止')
        if self._journal_runtime is not None and not self._inflight and not self.is_running():
            self._journal_runtime.close()

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # --- 主循环 ---
    def _heartbeat_loop(self) -> None:
        """单独写本机心跳；单次共享目录故障后继续重试。"""
        while not self._stop_flag.is_set():
            started = self.monotonic_clock()
            try:
                self._write_heartbeat(primary_only=True)
            except Exception as exc:
                self._emit('error', f'心跳写入失败：{type(exc).__name__}: {exc}')
            self._stop_flag.wait(max(0.0, self.heartbeat_interval_s - (self.monotonic_clock() - started)))

    def _monitor_heartbeats(self):
        """调度每 peer 独立串行读线程（每 0.25s 各提交一次，最多 1 在途）。"""
        while not self._stop_flag.is_set():
            now = self.monotonic_clock()
            with self._io_lock:
                peers = list(self._peers.items())
            active = set()
            for peer_id, beat in peers:
                if peer_id == self.peer_id or int(beat.heartbeatSeq or 0) <= 0:
                    continue
                active.add(peer_id)
                root = self.channel_root(peer_id)
                with self._peer_workers_lock:
                    worker = self._peer_workers.get(peer_id)
                    if worker is None or worker.root != root:
                        if worker is not None:
                            worker.stop()
                        worker = self._peer_workers[peer_id] = _PeerReadWorker(self, peer_id, root)
                _busy, _suspect, report_failure = worker.check_timeout(now)
                if report_failure:
                    self._record_online_read_failure(peer_id, reason='read-timeout')
                worker.offer('monitor')
            # 清理已消失对端的线程（避免退休 peer 永久占用线程）。
            with self._peer_workers_lock:
                stale_ids = [pid for pid in self._peer_workers if pid not in active]
                workers = [self._peer_workers.pop(pid) for pid in stale_ids]
            for worker in workers:
                worker.stop()
            self._wait_state_tick(0.25)

    def _wait_state_tick(self, timeout: float) -> None:
        """用 state_wakeup Condition 的单调 deadline 等待下一拍；stop 时 notify 唤醒。"""
        deadline = self.monotonic_clock() + max(0.0, float(timeout))
        with self._state_wakeup:
            while not self._stop_flag.is_set():
                remaining = deadline - self.monotonic_clock()
                if remaining <= 0:
                    break
                self._state_wakeup.wait(remaining)

    def _stop_peer_workers(self) -> None:
        with self._peer_workers_lock:
            workers = list(self._peer_workers.values())
            self._peer_workers.clear()
        for worker in workers:
            worker.stop()

    def _monitor_peer_once(self, peer_id: str, root: str) -> None:
        """监测任务：uncached stat + 增量读 pulse；仅在变化时应用。"""
        with self._io_lock:
            beat = self._peers.get(peer_id)
        if beat is None or int(beat.heartbeatSeq or 0) <= 0:
            return
        started = self.monotonic_clock()
        peers_dir = os.path.join(root, relay.SLOT_PEERS)
        pulse_path = os.path.join(peers_dir, os.path.basename(
            relay.heartbeat_pulse_path(peers_dir, beat)))
        with self._smb_semaphore:
            result = self._pulse_cache.read_path(
                pulse_path, expected_peer_id=peer_id, file_ops=self.file_ops)
        elapsed = round((self.monotonic_clock() - started) * 1000)
        self._heartbeat_read_metrics[peer_id] = elapsed
        if result.status == 'failed':
            self._record_online_read_failure(peer_id, reason='read-failed')
            return
        if result.beat is None:
            return
        if result.status == 'unchanged' and result.beat.heartbeatSeq == int(beat.heartbeatSeq or 0):
            # stat/内容未变：仍是成功观测（清除读失败计时，不刷新推进时刻）。
            self._apply_peer_observation(
                peer_id, result.beat, root=root, pulse_mtime_ms=result.mtime_ms,
                from_monitor=True)
            return
        self._apply_peer_observation(
            peer_id, result.beat, root=root, pulse_mtime_ms=result.mtime_ms,
            from_monitor=True)
        self._notice_slow_heartbeat('读取', peer_id, elapsed, result.beat.heartbeatSeq)

    def _read_peer_sequence(self, peer_id, root, legacy_beat=None):
        """读取指定 peer 的 pulse 最新记录并按在线裁决处理（旧调用兼容）。"""
        if legacy_beat is not None and root is None:
            # 旧签名 (_read_peer_sequence(peer_id, beat, root)) 的兼容转接。
            root, legacy_beat = legacy_beat, None
        with self._io_lock:
            beat = legacy_beat or self._peers.get(peer_id)
        if beat is None:
            return
        peers_dir = os.path.join(root, relay.SLOT_PEERS)
        started = self.monotonic_clock()
        with self._smb_semaphore:
            result = relay.read_heartbeat_pulse(
                peers_dir, beat, file_ops=self.file_ops, pulse_cache=self._pulse_cache)
        elapsed = round((self.monotonic_clock() - started) * 1000)
        self._heartbeat_read_metrics[peer_id] = elapsed
        if result is None or getattr(result, 'status', '') == 'failed' or result.beat is None:
            self._record_online_read_failure(peer_id, reason='read-failed')
            return
        self._apply_peer_observation(
            peer_id, result.beat, root=root, pulse_mtime_ms=result.mtime_ms,
            from_monitor=True)
        self._notice_slow_heartbeat('读取', peer_id, elapsed, result.beat.heartbeatSeq)

    def _record_online_read_failure(self, peer_id: str, *, reason: str) -> None:
        """读失败：不覆盖 _peers、不改推进时刻；只在结论变化时重算 health。"""
        now = self.monotonic_clock()
        with self._io_lock:
            before = self._online_resolver.state(peer_id, mono=now)
            after = self._online_resolver.note_read_failure(peer_id, mono=now, reason=reason)
            if (before.state, before.live) != (after.state, after.live):
                self._health = self._compute_health()
                self._notice_state_change()
                changed = True
            else:
                changed = False
        if changed:
            self._notify_state_wakeup()

    def _refresh_peer_on_demand(self, peer_id: str):
        """锁外轻量刷新一次指定对端心跳（主控首次验证时补齐 beat）。"""
        try:
            peers = self._read_shared_peers()
        except Exception:
            return None
        beat = peers.get(peer_id)
        if beat is None:
            return None
        return self._apply_peer_observation(
            peer_id, beat, root=self.root, pulse_mtime_ms=float(beat.fileMtimeMs or 0.0))

    def _peer_identity_key(self, beat) -> tuple:
        return (str(beat.nodeId or ''), int(beat.pid or 0), str(beat.startedAt or ''))

    def _apply_peer_observation(self, peer_id: str, beat, *, root: str,
                                pulse_mtime_ms: float = 0.0, from_monitor: bool = False):
        """应用一次成功读到的对端心跳：更新 resolver/observer/健康状态。"""
        now = self.monotonic_clock()
        with self._io_lock:
            current = self._peers.get(peer_id)
            if current is not None and self._peer_identity_key(current) != self._peer_identity_key(beat):
                # 身份/实例变化：旧推进结论作废，由 resolver 按新身份重新计时。
                self._online_resolver.forget(peer_id)
            before_state = self._online_resolver.state(peer_id, mono=now)
            eligible = False
            if int(beat.heartbeatSeq or 0) > 0:
                age = self._server_clock.age_ms(root, pulse_mtime_ms) if pulse_mtime_ms > 0 else None
                eligible = bool(self._server_clock.valid(root) and age is not None
                                and age <= max(2.0 * self.heartbeat_interval_s, 2.5) * 1000.0)
            observed_beat = self._sequence_observer.observe(beat, channel=root)
            observed_beat.fileMtimeMs = pulse_mtime_ms or observed_beat.fileMtimeMs
            after_state = self._online_resolver.observe(
                peer_id, observed_beat, mono=now, provisional_eligible=eligible)
            devices_changed = current is None or list(current.devices) != list(observed_beat.devices)
            self._peers[peer_id] = observed_beat
            conclusion_changed = (
                (before_state.state, before_state.live, before_state.provisional,
                 before_state.identity)
                != (after_state.state, after_state.live, after_state.provisional,
                    after_state.identity)
            )
            identity_changed = (current is None
                                or self._peer_identity_key(current) != self._peer_identity_key(observed_beat))
            facts_changed = (current is not None and (
                str(current.nodeId or ''), str(current.fingerprint or ''), str(current.role or ''))
                != (str(observed_beat.nodeId or ''), str(observed_beat.fingerprint or ''),
                    str(observed_beat.role or '')))
            if facts_changed:
                self._handle_peer_identity_changed(peer_id, observed_beat)
                identity_changed = True
            if after_state.live and not before_state.live:
                self._note_connection_event(peer_id)
            if conclusion_changed or identity_changed or devices_changed:
                self._health = self._compute_health()
                self._notice_state_change()
            self._note_legacy_peer_if_needed(observed_beat, after_state, now)
        if conclusion_changed or identity_changed or devices_changed:
            self._notify_state_wakeup()
        return observed_beat

    def _notice_slow_heartbeat(self, operation, peer_id, elapsed, sequence, age=None):
        """慢访问限频记录；日志不占共享目录锁，也不改变在线判定。"""
        if elapsed < 1000:
            return
        now = self.monotonic_clock()
        key = (operation, peer_id)
        with self._heartbeat_diagnostics_lock:
            previous = self._heartbeat_slow_notices.get(key)
            if previous is not None and now - previous < 30:
                return
            self._heartbeat_slow_notices[key] = now
        suffix = f'，距最后观测推进 {max(0, round(age))}ms' if age is not None else ''
        self._emit('info', f'心跳{operation}耗时 {elapsed}ms：{peer_id}，序号 {sequence}{suffix}')

    def _beat(self, *, refresh_devices=True) -> None:
        """一次心跳：刷新本机设备 → 写心跳 → 读对端 → 重算状态。

        抽出来是为了让 ``start()`` 也能先打一拍：不这么做，新节点在循环首轮之前
        ``health()`` 还是占位值（``state=unconfigured``），刚保存完配置的界面会先
        闪一下「未启用」，甚至停在那个结论上（状态推送去抖只认变化）。
        """
        # 注册表在共享目录上，不放进 ``_io_lock``：那是网络 IO，占着锁会让界面拉
        # 状态的线程一起卡住。
        if self._stop_flag.is_set():
            return
        if refresh_devices:
            self._refresh_presence()
        # 设备枚举可能等待 adb 超时，不能占用流与控制回执的锁。
        if refresh_devices:
            self._refresh_devices()
        if self._stop_flag.is_set():
            return
        # 慢共享目录扫描不能占住准入及终端请求的锁。
        if refresh_devices:
            heartbeat_thread = getattr(self, '_heartbeat_thread', None)
            if heartbeat_thread is None or not heartbeat_thread.is_alive():
                self._write_heartbeat()
        peers = self._read_shared_peers()
        changed, devices_changed = self._observe_peer_map(peers, root=self.root)
        with self._io_lock:
            if changed or devices_changed:
                self._health = self._compute_health()
                self._notice_state_change()
        if changed or devices_changed:
            self._notify_state_wakeup()

    def _observe_peer_map(self, peers: dict, *, root: str, replace_peers: bool = True):
        """把一次枚举结果喂给唯一在线裁决并替换 _peers（不持锁做文件 IO）。"""
        now = self.monotonic_clock()
        changed = False
        devices_changed = False
        legacy_updates = []
        with self._io_lock:
            old_peers = self._peers
            for peer_id, beat in peers.items():
                current = old_peers.get(peer_id)
                before = self._online_resolver.state(peer_id, mono=now)
                if (current is not None
                        and self._peer_identity_key(current) != self._peer_identity_key(beat)):
                    self._online_resolver.forget(peer_id)
                    before = relay.OnlineState()
                eligible = False
                if int(beat.heartbeatSeq or 0) > 0:
                    age = self._server_clock.age_ms(root, beat.fileMtimeMs)
                    eligible = bool(
                        self._server_clock.valid(root) and age is not None
                        and age <= max(2.5, 2.0 * self.heartbeat_interval_s) * 1000.0)
                after = self._online_resolver.observe(
                    peer_id, beat, mono=now, provisional_eligible=eligible)
                legacy_updates.append((beat, after))
                if (before.state, before.live, before.provisional, before.identity) != (
                        after.state, after.live, after.provisional, after.identity):
                    changed = True
                if current is not None and (
                        str(current.nodeId or ''), str(current.fingerprint or ''), str(current.role or '')) != (
                        str(beat.nodeId or ''), str(beat.fingerprint or ''), str(beat.role or '')):
                    self._handle_peer_identity_changed(peer_id, beat)
                    changed = True
                if after.live and not before.live:
                    self._note_connection_event(peer_id)
                if current is None or list(current.devices) != list(beat.devices):
                    devices_changed = True
            if set(old_peers) != set(peers):
                changed = True
            if replace_peers:
                self._peers = peers
        for beat, after in legacy_updates:
            self._note_legacy_peer_if_needed(beat, after, now)
        self._prune_legacy_peers(now)
        return changed, devices_changed

    def _refresh_presence(self) -> None:
        """刷新池注册项。失败不影响通讯（注册表只是名册），只在流水里报一次。"""
        if self._stop_flag.is_set():
            # 未启用池：目录结构与老版本**逐字节一致**，连 registry/ 都不建。
            # 这是「poolId 为空 = 今天的行为」这条兼容承诺的一部分。
            return
        try:
            if self.pool_id:
                self._refresh_registry()
            roots = relay.deployment_roots(self.base_root)
            # 其他池仍可出现在部署选择器中，但其注册项不能成为当前根的配对候选。
            registries = ({self.pool_id: relay.read_registry(self.root)} if self.pool_id else {})
            if not self._stop_flag.is_set():
                # 完整替换快照，状态线程只读内存；慢名册不能拖住连接状态刷新。
                self._presence_snapshot = (roots, registries)
        except Exception as exc:
            if not self._registry_warned:
                self._registry_warned = True
                self._emit('info', f'池注册表暂不可写（不影响通讯）：{type(exc).__name__}: {exc}')

    def deployment_ids(self) -> list[str]:
        return (list(self._presence_snapshot[0]) if self._presence_snapshot is not None
                else list(relay.deployment_roots(self.base_root)))

    def _request_loop(self) -> None:
        """从机请求处理独立线程：由请求侧 watcher 事件唤醒，不再挂在主循环 tick。"""
        while not self._stop_flag.is_set():
            try:
                self._process_requests()
            except Exception as exc:
                self._emit('error', f'请求处理异常：{type(exc).__name__}: {exc}')
            runtime = self._journal_runtime
            if isinstance(self.queue, relay_journal.JournalQueue) and runtime is not None:
                event = runtime.pending_event
                event.wait(0.5)
                event.clear()
            else:
                self._stop_flag.wait(min(0.25, self.poll_interval_s))

    def _loop(self) -> None:
        next_beat = 0.0
        next_discovery = 0.0
        while not self._stop_flag.is_set():
            try:
                jump = self._wall_jump_monitor.poll()
                if jump:
                    self._on_local_wall_jump(jump)
                now = self.monotonic_clock()
                if now >= next_beat:
                    # 慢 adb devices 不能让控制队列和目录浏览等到下一轮。
                    if self._device_refresh_future is None or self._device_refresh_future.done():
                        self._device_refresh_future = self._device_pool.submit(self._refresh_devices)
                    if self._presence_future is None or self._presence_future.done():
                        self._presence_future = self._presence_pool.submit(self._refresh_presence)
                    next_beat = now + self.heartbeat_interval_s
                if now >= next_discovery:
                    if self._discovery_future is None or self._discovery_future.done():
                        self._discovery_future = self._discovery_pool.submit(self._beat, refresh_devices=False)
                    next_discovery = now + self.discovery_interval_s
                if self.role == relay.ROLE_SLAVE:
                    self._release_shared_on_master_loss()
            except Exception as exc:  # 单次异常不能让循环死掉
                self._emit('error', f'中转循环异常：{type(exc).__name__}: {exc}')
            self._wait_state_tick(self.poll_interval_s)

    def _release_shared_on_master_loss(self):
        sessions = self._sessions
        if sessions is None or not getattr(sessions.backend, 'shared', False):
            return
        # 只在主控**确认离线**（成功读停滞超阈值或连续读失败 >15s）时释放共享会话；
        # unknown/瞬时读失败保持，避免网络抖动断掉已共享终端。
        mono = self.monotonic_clock()
        states = self._online_resolver.states(mono=mono)
        skew = relay.observer_clock_skew_ms(self._peers, self.peer_id)
        masters = [(pid, beat) for pid, beat in self._admissible_peers().items()
                   if beat.role == relay.ROLE_MASTER]
        online = False
        uncertain = False
        for pid, beat in masters:
            if int(beat.heartbeatSeq or 0) > 0:
                state = states.get(pid)
                if state is None:
                    continue
                if state.live:
                    online = True
                elif state.state == 'unknown':
                    uncertain = True
            else:
                if not beat.is_stale(self.heartbeat_interval_s, skew_ms=skew, mono_now=mono):
                    online = True
        if uncertain:
            return
        if online and not self._health.conflict:
            return
        if not sessions.snapshot():
            return
        future = self._shared_release_future
        if future is None or future.done():
            self._shared_release_future = self._shared_release_pool.submit(sessions.stop_all)

    def _refresh_devices(self) -> None:
        with self._device_refresh_lock:
            self._refresh_devices_once()

    def _refresh_devices_once(self) -> None:
        """刷新本机设备列表。

        带**去抖**：``adb devices -l`` 在 adb server 忙碌时会瞬时返回空列表或漏掉
        某台设备（实测首次调用即可复现）。若直接采信，一次抖动就会让「本机设备」
        在心跳里变成 0 台 —— 对端设备栏会凭空少一台再冒出来，从机自己还会把随后
        的请求误判成「没有匹配的设备」。

        所以：设备必须**连续 ``DEVICE_MISS_THRESHOLD`` 次枚举都没出现**才算真的
        离线，与 ``adb_worker.py`` 对离线设备的去抖语义一致。枚举**报错**时不计
        miss —— 列表本身不可信，不该据此丢设备。
        """
        if not self.local_devices_enabled:
            # 屏蔽本机设备：不去枚举，也不保留任何已知设备。否则对端会收到一份
            # 本机根本没打算共享（甚至本机根本不该看见）的设备清单。
            self._devices = []
            self._device_miss.clear()
            self._device_error = ''
            return
        devices, error = relay_adb.list_devices(self.adb_path)
        self._device_error = error
        if error:
            self._emit('error', f'枚举本机设备失败：{error}')
            return

        seen = {str(device.get('key') or ''): device for device in devices if device.get('key')}
        merged: list[dict] = []
        for key, device in seen.items():
            self._device_miss.pop(key, None)
            merged.append(device)
        # 本次没出现的已知设备：累计 miss，够阈值才剔除（保留上一次的字段，
        # 这样对端看到的仍是最后一台已知设备的状态，而不是空白记录）。
        for device in self._devices:
            key = str(device.get('key') or '')
            if not key or key in seen:
                continue
            misses = self._device_miss.get(key, 0) + 1
            self._device_miss[key] = misses
            if misses < DEVICE_MISS_THRESHOLD:
                self._emit('info', f'设备 {key} 未出现在枚举结果中（{misses}/{DEVICE_MISS_THRESHOLD}）')
                merged.append(device)
            else:
                self._emit('info', f'设备 {key} 连续 {misses} 次未出现，按离线移除')
                self._device_miss.pop(key, None)
        self._devices = merged

    def _managed_devices(self) -> list[dict]:
        """本机对外负责的设备。``managed_serials`` 为空表示管全部。"""
        if not self.managed_serials:
            return list(self._devices)
        wanted = set(self.managed_serials)
        return [
            device for device in self._devices
            if device.get('serial') in wanted or device.get('key') in wanted
        ]

    def _write_heartbeat(self, *, primary_only=False) -> None:
        heartbeat_lock = getattr(self, '_heartbeat_write_lock', None)
        if heartbeat_lock is None:
            self._write_heartbeat_once(primary_only=primary_only)
        else:
            with heartbeat_lock:
                self._write_heartbeat_once(primary_only=primary_only)

    def _write_heartbeat_once(self, *, primary_only=False) -> None:
        # 被停止的发现任务不能晚到写回心跳，复活旧实例或干扰退出清理。
        if self._stop_flag.is_set():
            return
        self._heartbeat_sequence += 1
        beat = relay.PeerHeartbeat(
            peerId=self.peer_id,
            role=self.role,
            appVersion=APP_VERSION,
            pid=os.getpid(),
            startedAt=self._started_at,
            heartbeatAt=relay.now_iso(wall_ms=float(self.wall_clock()) * 1000.0),
            heartbeatSeq=self._heartbeat_sequence,
            uptimeSeconds=max(0, int(self.monotonic_clock() - APP_STARTED_MONOTONIC)),
            devices=[dict(device) for device in self._managed_devices()],
            fingerprint=self.host_fingerprint,
            carrier=self.carrier.kind,
            linkRttMs=float(self.carrier.status().get('latencyMs') or 0.0),
            host=self.host_label,
            # 实例级身份：对端靠它做准入门判（配对按实例键匹配，不按可变的 peerId）。
            nodeId=self.node_id,
            nodeSlot=self._slot,
            controlJournal=relay_journal.VERSION if self.control_journal else 0,
            connectionScope=self._connection_scope,
            caps=[] if self._clock_legacy else list(relay.PEER_CAPS),
        )
        started = self.monotonic_clock()
        now = started
        self._beat_count += 1
        legacy_publish = self._legacy_latch_active(now)
        relay.write_heartbeat(self.queue.peers_dir, beat, snapshot=True, pulse_only=True,
                              file_ops=self.file_ops)
        pulse_path = relay.heartbeat_pulse_path(self.queue.peers_dir, beat)
        self._note_shared_write(pulse_path)
        self._notice_slow_heartbeat('写入', self.peer_id,
                                   round((self.monotonic_clock() - started) * 1000), beat.heartbeatSeq)
        if legacy_publish:
            self._submit_or_run(primary_only, self._publish_heartbeat_compat, beat)
        else:
            # 稳态 v2：稳定 JSON 每 2 拍写一次；不写 .beat-* 快照；清理 scandir 每 30s（启动一次）。
            if self._beat_count % 2 == 0:
                self._submit_or_run(primary_only, self._publish_heartbeat_stable, beat)
            last_cleanup = float(getattr(self, '_last_snapshot_cleanup_mono', 0.0))
            if last_cleanup == 0.0 or now - last_cleanup >= relay.ONLINE_WRITE_CLEANUP_INTERVAL_S:
                self._last_snapshot_cleanup_mono = now
                self._submit_or_run(primary_only, self._cleanup_snapshots)

    def _submit_or_run(self, primary_only: bool, func, *args) -> None:
        if primary_only:
            pending = self._heartbeat_compat_future
            if pending is None or pending.done():
                self._heartbeat_compat_future = self._heartbeat_compat_pool.submit(func, *args)
            return
        func(*args)

    def _publish_heartbeat_compat(self, beat) -> None:
        # 旧版 JSON、快照及清理可能慢；不能阻塞真正用于在线判定的追加心跳。
        with self._heartbeat_compat_lock:
            if self._stop_flag.is_set():
                return
            relay.write_heartbeat(self.queue.peers_dir, beat, snapshot=True, publish_pulse=False,
                                  file_ops=self.file_ops)

    def _publish_heartbeat_stable(self, beat) -> None:
        with self._heartbeat_compat_lock:
            if self._stop_flag.is_set():
                return
            relay.write_heartbeat(self.queue.peers_dir, beat, snapshot=False, publish_pulse=False,
                                  file_ops=self.file_ops)

    def _cleanup_snapshots(self) -> None:
        with self._heartbeat_compat_lock:
            if self._stop_flag.is_set():
                return
            keep = 3 if (self._clock_legacy or self._legacy_latch_active()) else 0
            relay.cleanup_own_heartbeat_snapshots(
                self.queue.peers_dir, self.peer_id, keep=keep, file_ops=self.file_ops)

    # --- 旧版心跳兼容门控（legacyPeers.json + 动态 120s）---
    def _load_legacy_peers(self) -> None:
        data = relay.read_json_via(self._legacy_peers_path, self.file_ops)
        records: dict = {}
        if isinstance(data, dict):
            raw = data.get('peers') if isinstance(data.get('peers'), dict) else data
            if isinstance(raw, dict):
                for node_id, item in raw.items():
                    if not isinstance(node_id, str) or not node_id:
                        continue
                    if isinstance(item, dict):
                        try:
                            observed = float(item.get('lastObservedMono') or 0.0)
                        except (TypeError, ValueError):
                            observed = 0.0
                        records[node_id] = {
                            'lastObservedMono': observed,
                            'peerId': str(item.get('peerId') or ''),
                        }
        self._legacy_peers = records

    def _save_legacy_peers(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._legacy_peers_path), exist_ok=True)
            relay.atomic_write_json_via(
                self._legacy_peers_path,
                {'schema': relay.RELAY_SCHEMA, 'peers': dict(self._legacy_peers)},
                self.file_ops,
            )
        except Exception:
            pass

    def clear_legacy_peers_record(self) -> None:
        """手动清除旧版对端记录：清除后若无动态旧对端即恢复精简写。"""
        self._legacy_peers = {}
        try:
            self.file_ops.unlink(self._legacy_peers_path, missing_ok=True)
        except Exception:
            pass

    def _legacy_peer_known_locally(self, node_id: str, peer_id: str = '') -> bool:
        try:
            record = self.pairing.get(node_id)
            if record is not None and getattr(record, 'is_paired', False):
                return True
        except Exception:
            pass
        if peer_id:
            try:
                if self.trust.check(peer_id)[0]:
                    return True
            except Exception:
                pass
        return False

    def _note_legacy_peer_if_needed(self, beat, state, now: float) -> None:
        """观测到不支持 heartbeat-v2 的对端（在线或近期离线 ≤120s）→ 记录持久 latch。"""
        if int(beat.heartbeatSeq or 0) <= 0 or beat.has_cap(relay.CAP_HEARTBEAT_V2):
            return
        recent = bool(state.live) or (
            state.last_advance_mono is not None
            and now - state.last_advance_mono <= relay.LEGACY_QUIET_WINDOW_S)
        if not recent:
            return
        node_id = beat.nodeId or f'legacy:{beat.host or beat.peerId}'
        previous = self._legacy_peers.get(node_id) or {}
        entry = {
            'lastObservedMono': now,
            'peerId': beat.peerId or str(previous.get('peerId') or ''),
        }
        if previous.get('peerId') == entry['peerId'] and abs(
                float(previous.get('lastObservedMono') or 0.0) - now) < 1e-9:
            return
        self._legacy_peers[node_id] = entry
        self._save_legacy_peers()

    def _prune_legacy_peers(self, now: float) -> None:
        changed = False
        for node_id, entry in list(self._legacy_peers.items()):
            if self._legacy_peer_known_locally(node_id, str(entry.get('peerId') or '')):
                continue
            if now - float(entry.get('lastObservedMono') or 0.0) > relay.LEGACY_PEER_FORGET_S:
                self._legacy_peers.pop(node_id, None)
                changed = True
        if changed:
            self._save_legacy_peers()

    def _legacy_latch_active(self, now: Optional[float] = None) -> bool:
        """兼容门控：启动前 2 拍 || clockSyncMode=legacy || 动态/持久 legacy 对端。"""
        if self._clock_legacy:
            return True
        if int(getattr(self, '_beat_count', 0)) <= 2:
            return True
        current = self.monotonic_clock() if now is None else float(now)
        self._prune_legacy_peers(current)
        for node_id, entry in self._legacy_peers.items():
            if self._legacy_peer_known_locally(node_id, str(entry.get('peerId') or '')):
                return True
            if current - float(entry.get('lastObservedMono') or 0.0) <= relay.LEGACY_QUIET_WINDOW_S:
                return True
        states = self._online_resolver.states(mono=current)
        for peer_id, beat in list(self._peers.items()):
            if peer_id == self.peer_id or beat.has_cap(relay.CAP_HEARTBEAT_V2):
                continue
            state = states.get(peer_id)
            if state is not None:
                if state.live or (state.last_advance_mono is not None
                                  and current - state.last_advance_mono <= relay.LEGACY_QUIET_WINDOW_S):
                    return True
            elif beat.heartbeatSeq > 0:
                if not beat.is_stale(self.heartbeat_interval_s, mono_now=current):
                    return True
        return False

    def legacy_publish_active(self) -> bool:
        return self._legacy_latch_active()
