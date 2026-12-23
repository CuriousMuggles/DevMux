"""共享控制通道：分段单写者日志，本机事务收件箱与执行去重。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from . import relay_file_io
from . import relay_constants
from . import relay_protocol
from . import relay_store

VERSION = 1
SEGMENT_BYTES = 1024 * 1024
MAX_RECORD_BYTES = 8 * 1024 * 1024
MAX_SEGMENTS = 32
_NAME = re.compile(r'^([0-9a-f]{32})-([0-9]{8})\.jsonl$')


def _journal_io(operation, path, call):
    # Windows 原生读取的异常不一定带文件名；保留失败步骤以区分权限、网络和确认写入。
    try:
        return call()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise OSError(f'{operation} {path}: {exc}') from exc


def _encode(body):
    raw = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError('控制消息超过日志单条大小限制')
    return json.dumps({'sha256': hashlib.sha256(raw).hexdigest(),
                       'body': raw.decode('utf-8')}, ensure_ascii=False,
                      separators=(',', ':')).encode('utf-8') + b'\n'


def _decode(line):
    envelope = json.loads(line)
    if not isinstance(envelope, dict) or not isinstance(envelope.get('body'), str):
        raise ValueError('控制日志记录格式非法')
    raw = envelope['body'].encode('utf-8')
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError('控制日志记录超过大小限制')
    if hashlib.sha256(raw).hexdigest() != envelope.get('sha256'):
        raise ValueError('控制日志摘要不一致，已停止消费')
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ValueError('控制日志内容不是对象')
    return body


class Writer:
    """一个方向一个写者，轮换和确认只按字节位置，不比较两机时间。"""

    def __init__(self, directory, epoch, *, segment_bytes=SEGMENT_BYTES,
                 max_segments=MAX_SEGMENTS, file_ops=None,
                 monotonic_clock=time.monotonic):
        self.directory = Path(directory)
        self.epoch = epoch
        self.segment_bytes = segment_bytes
        self.max_segments = max_segments
        self._ops = file_ops or relay_file_io.default_file_ops
        self._mono = monotonic_clock
        self.sequence = 0
        self.lock = threading.RLock()
        self.broken = False
        self.announced = -1
        self.last_collect = -1.0
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, sequence):
        return self.directory / f'{self.epoch}-{sequence:08d}.jsonl'

    def _names(self):
        try:
            with self._ops.scandir(str(self.directory)) as entries:
                return [entry.name for entry in entries]
        except OSError:
            return []

    def _collect(self, *, force=False):
        if not force and self._mono() - self.last_collect < 1:
            return
        self.last_collect = self._mono()
        # 确认文件由唯一接收实例写入；不删除未确认、当前仍可追加的段。
        names = self._names()
        for name in names:
            if not name.endswith('.ack'):
                continue
            epoch = name[:-4]
            if not re.fullmatch('[0-9a-f]{32}', epoch):
                continue
            ack = self.directory / name
            try:
                data = json.loads(self._ops.read_bytes(str(ack)))
            except FileNotFoundError:
                continue
            number, offset = data.get('segment', -1), data.get('offset', -1)
            if not isinstance(number, int) or not isinstance(offset, int):
                continue
            remains = False
            for other in names:
                if not other.startswith(epoch + '-') or not other.endswith('.jsonl'):
                    continue
                match = _NAME.fullmatch(other)
                if not match:
                    continue
                path = self.directory / other
                seq = int(match[2])
                sealed = epoch != self.epoch or seq < self.sequence
                try:
                    size = self._ops.stat(str(path)).st_size
                except FileNotFoundError:
                    continue
                if sealed and (seq < number or (seq == number and size == offset)):
                    try:
                        self._ops.unlink(str(path))
                    except OSError:
                        remains = True
                else:
                    remains = True
            if epoch != self.epoch and not remains:
                self._ops.unlink(str(ack), missing_ok=True)

    def append(self, body):
        return self.append_many([body])[-1]

    def append_many(self, bodies):
        """批量追加并合并一次 flush/fsync；返回写入涉及的段路径列表。"""
        lines = [_encode(body) for body in bodies]
        if not lines:
            return []
        written = []
        with self.lock:
            if self.broken:
                raise OSError('日志写入结果不确定，重启前不再追加')
            self._collect()
            index = 0
            while index < len(lines):
                path = self._path(self.sequence)
                try:
                    size = self._ops.stat(str(path)).st_size
                except FileNotFoundError:
                    size = 0
                batch = []
                used = size
                while index < len(lines):
                    line = lines[index]
                    if used and used + len(line) > self.segment_bytes:
                        break
                    batch.append(line)
                    used += len(line)
                    index += 1
                    if used >= self.segment_bytes:
                        break
                if size and not batch:
                    self.sequence += 1
                    self._collect(force=True)
                    continue
                if not self._ops.exists(str(path)):
                    if sum(1 for name in self._names() if name.endswith('.jsonl')) >= self.max_segments:
                        self._collect(force=True)
                        if sum(1 for name in self._names() if name.endswith('.jsonl')) >= self.max_segments:
                            raise OSError('控制日志未确认积压已满，本次未投递；请恢复对端连接')
                # head先发布，读端能按固定路径发现新段；空段/半条不会被确认消费。
                if self.announced != self.sequence:
                    relay_store.atomic_write_json_via(str(self.directory / 'head.json'),
                                            {'writer': self.epoch, 'segment': self.sequence},
                                            self._ops)
                    self.announced = self.sequence
                payload = b''.join(batch)
                try:
                    with self._ops.open_append(str(path)) as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                except OSError:
                    self.broken = True
                    raise
                written.append(str(path))
                # 仍有剩余记录时下一轮按当前段实际大小决定是否换段。
            return written


class _ReplyWatcher(threading.Thread):
    """每个结果目录一个 watcher：按周期增量消费，唤醒等待该 reqId 的线程。"""

    def __init__(self, runtime, directory):
        super().__init__(name=f'relay-reply-watch-{os.path.basename(str(directory))}', daemon=True)
        self.runtime = runtime
        self.directory = Path(directory)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._active_lock = threading.Lock()
        self._waiters = 0
        self._last_data = -1e9

    def wake(self, *, active=None):
        if active is not None:
            with self._active_lock:
                self._waiters = max(0, self._waiters + (1 if active else -1))
        self._wake.set()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def run(self):
        runtime = self.runtime
        directory = self.directory
        while not self._stop.is_set() and not runtime.closed:
            progressed = False
            try:
                def accept(body):
                    result = relay_protocol.Result.from_dict(body)
                    with runtime.lock:
                        runtime.db.execute('INSERT OR REPLACE INTO replies VALUES (?,?)',
                                           (result.reqId, json.dumps(body, ensure_ascii=False)))
                        runtime.db.commit()
                    nonlocal progressed
                    progressed = True

                before = runtime.consume(directory, accept)
                if before:
                    progressed = True
                with runtime.lock:
                    runtime._reply_errors.pop(str(directory), None)
                if progressed:
                    with runtime._cond:
                        runtime._cond.notify_all()
                    self._last_data = runtime._mono()
            except (OSError, ValueError, sqlite3.Error) as exc:
                with runtime.lock:
                    runtime._reply_errors[str(directory)] = exc
                    runtime._cond.notify_all()
            with self._active_lock:
                waiters = self._waiters
            if progressed:
                delay = 0.05
            elif waiters:
                delay = 0.05
            elif runtime._mono() - self._last_data <= 2.0:
                delay = 0.1
            else:
                delay = 0.25
            self._wake.wait(delay)
            self._wake.clear()


class _RequestWatcher(threading.Thread):
    """从机请求侧 watcher：增量消费全部来源，仅新请求时置位事件。"""

    def __init__(self, runtime, queue):
        super().__init__(name=f'relay-request-watch-{queue.peer_id}', daemon=True)
        self.runtime = runtime
        self.queue = queue
        self.base = Path(queue.requests_dir) / 'journal-v1'
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._last_data = -1e9

    def wake(self):
        self._wake.set()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def run(self):
        runtime = self.runtime
        queue = self.queue
        while not self._stop.is_set() and not runtime.closed:
            added = False
            try:
                added = runtime._consume_request_sources(queue, self.base)
                runtime.flush_results(queue.peer_id)
            except Exception as exc:  # 单次失败继续重试，不打死 watcher
                runtime.notices[str(self.base)] = f'控制日志消费暂停：{exc}'
                added = True
            if added:
                self._last_data = runtime._mono()
                runtime._pending_event.set()
            delay = 0.05 if added else (0.1 if runtime._mono() - self._last_data <= 5.0 else 0.25)
            self._wake.wait(delay)
            self._wake.clear()


class Runtime:
    """状态库必须位于本机；共享目录只有消息日志、发现头和消费确认。

    ``lock`` 只保护 sqlite 与内存状态；所有共享目录 IO 在锁外执行。
    """

    def __init__(self, state_path, node_id, *, file_ops=None,
                 monotonic_clock=time.monotonic):
        self.node_id = relay_protocol.check_peer_id(node_id, '实例键')
        self._ops = file_ops or relay_file_io.default_file_ops
        self._mono = monotonic_clock
        if self._ops.is_remote(str(state_path)):
            raise ValueError('控制日志状态库必须位于本机磁盘')
        Path(state_path).parent.mkdir(parents=True, exist_ok=True)
        # 同实例状态库只能有一个活跃执行端；否则重启恢复可能误判仍在运行的请求。
        self.owner = open(str(state_path) + '.owner', 'a+b')
        self.owner.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(self.owner.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                self.owner.close()
                raise OSError('该实例的控制日志状态库正在被其他节点使用')
        else:
            import fcntl
            try:
                fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.owner.close()
                raise
        self.epoch = uuid.uuid4().hex
        self.lock = threading.RLock()
        self._cond = threading.Condition(self.lock)
        self.writers = {}
        self.acknowledged = {}
        self.notices = {}
        self.closed = False
        self.db = sqlite3.connect(str(state_path), check_same_thread=False)
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS inbox (
                id TEXT PRIMARY KEY, target TEXT, body TEXT, route TEXT,
                state TEXT, result TEXT, published INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS replies (id TEXT PRIMARY KEY, body TEXT);
            CREATE TABLE IF NOT EXISTS cursors (path TEXT PRIMARY KEY, offset INTEGER);
        ''')
        # 在副作用发生与回执提交之间退出，不能推断执行失败，更不能再次执行。
        for (req_id,) in self.db.execute("SELECT id FROM inbox WHERE state='running'").fetchall():
            result = relay_protocol.Result(reqId=req_id, status=relay_constants.STATUS_ERROR,
                                  error='执行端重启，原操作结果不确定，不会自动重发执行',
                                  extra={'outcomeUnknown': True}).to_dict()
            self.db.execute("UPDATE inbox SET state='done',result=?,published=0 WHERE id=?",
                            (json.dumps(result), req_id))
        self.db.commit()
        # --- 阶段 3 控制面状态（锁内只放内存/sqlite）---
        self._dir_locks = {}
        self._consume_cache = {}
        self._reply_waiters = set()
        self._reply_watchers = {}
        self._reply_errors = {}
        self._request_watchers = {}
        self._pending_event = threading.Event()
        self._reply_cond = None  # 兼容旧属性名保留
        self._watchers_closed = False

    def writer(self, directory):
        key = os.path.abspath(directory)
        with self.lock:
            if key not in self.writers:
                self.writers[key] = Writer(key, self.epoch, file_ops=self._ops,
                                           monotonic_clock=self._mono)
            return self.writers[key]

    def _dir_lock(self, directory):
        key = os.path.abspath(str(directory))
        with self.lock:
            lock = self._dir_locks.get(key)
            if lock is None:
                lock = self._dir_locks[key] = threading.Lock()
            return lock

    def _head_of(self, directory, cache):
        """读取并缓存发现头；仅在 stat 签名变化或缓存缺失时无缓存读内容。"""
        head_path = directory / 'head.json'
        try:
            stat = _journal_io('检查发现头', head_path,
                               lambda: self._ops.stat(str(head_path)))
        except FileNotFoundError:
            cache['head_sig'] = None
            cache['head'] = None
            return None
        sig = (getattr(stat, 'st_mtime_ns', None), stat.st_size)
        if 'head' in cache and cache.get('head_sig') == sig:
            return cache['head']
        try:
            head = json.loads(_journal_io(
                '读取发现头', head_path, lambda: self._ops.read_bytes(str(head_path))))
        except FileNotFoundError:
            head = None
        cache['head_sig'] = sig
        cache['head'] = head
        return head

    def _consume(self, directory, accept):
        """返回本次是否读到有效记录（用于 watcher 判断活跃度）。"""
        progress = False
        cache = self._consume_cache.setdefault(str(directory), {})
        head = self._head_of(directory, cache)
        paths = set()
        head_changed = False
        if head is not None:
            if not isinstance(head, dict):
                raise ValueError('控制日志发现头格式非法')
            epoch, number = head.get('writer'), head.get('segment')
            if not isinstance(epoch, str) or not re.fullmatch('[0-9a-f]{32}', epoch) or not isinstance(number, int) or not 0 <= number < 100000000:
                raise ValueError('控制日志发现头非法')
            prev_epoch, prev_number = cache.get('head_epoch'), cache.get('head_number')
            head_changed = (prev_epoch != epoch or prev_number != number)
            cache['head_epoch'], cache['head_number'] = epoch, number
            paths.add(directory / f'{epoch}-{number:08d}.jsonl')
        now = self._mono()
        listing = cache.get('listing')
        if (listing is None or head_changed
                or now - cache.get('listing_mono', -1e9) >= 1.0):
            try:
                with self._ops.scandir(str(directory)) as entries:
                    names = [entry.name for entry in entries]
            except OSError:
                names = []
            listing = [directory / name for name in names if name.endswith('.jsonl')]
            cache['listing'] = listing
            cache['listing_mono'] = now
        paths.update(listing)
        # 不能仅消费目录里可见的最新段：SMB枚举可能漏掉前一段。根据段号补齐，
        # 已删除段只有本机持久游标才能证明已消费，缺段绝不能推进确认。
        maxima = {}
        for path in paths:
            match = _NAME.fullmatch(path.name)
            if match:
                maxima[match[1]] = max(maxima.get(match[1], 0), int(match[2]))
        required = set()
        with self.lock:
            cursors = dict(self.db.execute('SELECT path,offset FROM cursors').fetchall())
        for epoch, maximum in maxima.items():
            known = [int(match[2]) for name in cursors
                     if Path(name).parent == directory and (match := _NAME.fullmatch(Path(name).name))
                     and match[1] == epoch]
            first = max(known) if known else 0
            if maximum - first > MAX_SEGMENTS:
                raise ValueError('控制日志缺少连续消费记录，拒绝跳段')
            for number in range(first, maximum + 1):
                path = directory / f'{epoch}-{number:08d}.jsonl'
                required.add(path)
                paths.add(path)
            paths = {path for path in paths if not (match := _NAME.fullmatch(path.name))
                     or match[1] != epoch or int(match[2]) >= first}
        ack_positions = {}
        for path in sorted(paths):
            match = _NAME.fullmatch(path.name)
            if not match:
                continue
            key = str(path)
            with self.lock:
                row = self.db.execute('SELECT offset FROM cursors WHERE path=?', (key,)).fetchone()
            offset = row[0] if row else 0
            segment_cache = cache.setdefault('segments', {}).setdefault(key, {})
            try:
                data = _journal_io('读取日志段', path, lambda: self._ops.read_bytes(
                    key, offset, MAX_RECORD_BYTES * 2 + 1024))
            except FileNotFoundError:
                if path in required and not row and int(match[2]) < maxima[match[1]]:
                    raise OSError('控制日志中间段暂不可见，等待恢复，不跳段消费')
                continue  # 已确认段可由写者回收。
            except OSError as exc:
                # 未变化段的周期性 stat 失败不掩盖真实读取错误
                raise exc
            size = segment_cache.get('size')
            empty = not data
            if empty:
                last_check = segment_cache.get('checked_mono', -1e9)
                need_stat = (size is None or offset > 0 and now - last_check >= 1.0)
                if not need_stat:
                    # 已确认无新数据：保持上次结论，但仍尝试补发未完成的 ack。
                    end = offset
                    ack_path = str(directory / (match[1] + '.ack'))
                    position = (int(match[2]), end)
                    with self.lock:
                        prev = self.acknowledged.get(ack_path, (-1, -1))
                    if end and position > prev:
                        cur = ack_positions.get(ack_path)
                        if cur is None or position > cur:
                            ack_positions[ack_path] = position
                    continue
                try:
                    size = _journal_io('检查日志段', path,
                                       lambda: self._ops.stat(key)).st_size
                except FileNotFoundError:
                    if path in required and not row and int(match[2]) < maxima[match[1]]:
                        raise OSError('控制日志中间段暂不可见，等待恢复，不跳段消费')
                    continue
                segment_cache['size'] = size
                segment_cache['checked_mono'] = now
                if size < offset:
                    raise ValueError('控制日志被截断，已停止消费')
            else:
                size = offset + len(data)
                segment_cache['size'] = size
                segment_cache['checked_mono'] = -1e9
            complete = data.rfind(b'\n') + 1
            if not complete and len(data) > MAX_RECORD_BYTES * 2:
                raise ValueError('控制日志未结束记录超过限制')
            sealed = int(match[2]) < maxima[match[1]]
            if sealed and data:
                try:
                    size = _journal_io('检查日志段', path,
                                       lambda: self._ops.stat(key)).st_size
                except FileNotFoundError:
                    if path in required and not row and int(match[2]) < maxima[match[1]]:
                        raise OSError('控制日志中间段暂不可见，等待恢复，不跳段消费')
                    continue
                segment_cache['size'] = size
            if sealed and size is not None and offset + complete < size:
                raise ValueError('封闭日志段末尾不完整，已停止消费')
            end = offset + complete
            if complete:
                try:
                    bodies = [_decode(line) for line in data[:complete].splitlines()]
                except Exception:
                    raise
                with self.lock:
                    try:
                        for body in bodies:
                            accept(body)
                        self.db.execute('INSERT OR REPLACE INTO cursors VALUES (?,?)', (key, end))
                        self.db.commit()
                    except Exception:
                        self.db.rollback()
                        raise
                progress = True
            # 同一写者旧段不能让确认游标倒退；确认失败后下次仍会补发。
            ack_path = str(directory / (match[1] + '.ack'))
            position = (int(match[2]), end)
            with self.lock:
                prev = self.acknowledged.get(ack_path, (-1, -1))
            if end and position > prev:
                cur = ack_positions.get(ack_path)
                if cur is None or position > cur:
                    ack_positions[ack_path] = position
        for ack_path, position in ack_positions.items():
            with self.lock:
                if position <= self.acknowledged.get(ack_path, (-1, -1)):
                    continue
            _journal_io('写入消费确认', ack_path, lambda: relay_store.atomic_write_json_via(
                ack_path, {'segment': position[0], 'offset': position[1]},
                self._ops))
            with self.lock:
                self.acknowledged[ack_path] = position
        return progress

    def consume(self, directory, accept):
        """先事务提交内容与游标，再确认；失败保持原游标并交由下次轮询恢复。"""
        directory = Path(directory)
        with self._dir_lock(directory):
            return self._consume(directory, accept)

    def _consume_request_sources(self, queue, base):
        """消费一个请求 base 下全部来源；返回是否有新增待处理请求。"""
        added = False
        sources = set()
        cached = self._consume_cache.setdefault(str(base) + '#sources', {})
        now = self._mono()
        if 'names' not in cached or now - cached.get('mono', -1e9) >= 1.0:
            try:
                with self._ops.scandir(str(base)) as entries:
                    names = [entry.name for entry in entries if entry.is_dir()]
            except OSError:
                names = []
            cached['names'] = names
            cached['mono'] = now
        sources.update(cached.get('names', ()))
        # 实例键来自心跳而非目录枚举，新通道首次连接也能按已知固定路径读。
        sources.update(getattr(queue, 'journal_sources', ()))
        for source in sorted(sources):
            if not relay_protocol.valid_peer_id(source):
                continue
            route = str(Path(queue.results_dir) / 'journal-v1' / source)

            def accept(body, source=source):
                request = relay_protocol.Request.from_dict(body)
                if request.payload.get('sourceNodeId') != source:
                    raise ValueError('控制日志来源实例不一致')
                with self.lock:
                    previous = self.db.execute('SELECT body FROM inbox WHERE id=?', (request.reqId,)).fetchone()
                    encoded = json.dumps(body, sort_keys=True, ensure_ascii=False)
                    if previous and previous[0] != encoded:
                        raise ValueError('同一请求标识出现不同正文，已停止消费')
                cursor = self.db.execute(
                    'INSERT OR IGNORE INTO inbox(id,target,body,route,state) VALUES (?,?,?,?,?)',
                    (request.reqId, queue.peer_id, encoded, route, 'pending'))
                nonlocal added
                if cursor.rowcount:
                    added = True

            try:
                self.consume(base / source, accept)
            except (OSError, ValueError, sqlite3.Error) as exc:
                self.notices[str(base / source)] = f'控制日志消费暂停：{exc}'
            else:
                self.notices.pop(str(base / source), None)
        return added

    def receive_requests(self, queue):
        if self.closed:
            return []
        base = Path(queue.requests_dir) / 'journal-v1'
        with self.lock:
            watched = str(base) in self._request_watchers
        if not watched:
            self._consume_request_sources(queue, base)
        self.flush_results(queue.peer_id)
        with self.lock:
            rows = self.db.execute("SELECT id,body FROM inbox WHERE target=? AND state='pending' ORDER BY rowid",
                                   (queue.peer_id,)).fetchall()
        return [('journal:' + req_id, relay_protocol.Request.from_dict(json.loads(body))) for req_id, body in rows]

    def start_request_watch(self, queue):
        """从机请求侧单 watcher：增量消费驱动 ``pending_event``。"""
        base = Path(queue.requests_dir) / 'journal-v1'
        with self.lock:
            if self.closed or str(base) in self._request_watchers:
                return
            watcher = _RequestWatcher(self, queue)
            self._request_watchers[str(base)] = watcher
        watcher.start()

    @property
    def pending_event(self):
        return self._pending_event

    def claim(self, req_id):
        with self.lock, self.db:
            return self.db.execute("UPDATE inbox SET state='running' WHERE id=? AND state='pending'",
                                   (req_id,)).rowcount == 1

    def finish(self, result):
        with self.lock, self.db:
            self.db.execute("UPDATE inbox SET state='done',result=?,published=0 WHERE id=?",
                            (json.dumps(result.to_dict(), ensure_ascii=False), result.reqId))

    def finish_many(self, results):
        with self.lock, self.db:
            for result in results:
                self.db.execute("UPDATE inbox SET state='done',result=?,published=0 WHERE id=?",
                                (json.dumps(result.to_dict(), ensure_ascii=False), result.reqId))

    def drop_pending(self, req_ids):
        """本地取消仍处于 pending 的请求：单事务标记已完成且不发布回执。

        用于从机侧折叠/丢弃过时控制请求。已执行或已有结果的记录保持不变，
        游标不受影响；``published=1`` 阻止 ``flush_results`` 向共享目录回写。
        """
        ids = [str(req_id) for req_id in (req_ids or ()) if req_id]
        if not ids:
            return 0
        updated = 0
        with self.lock, self.db:
            for req_id in ids:
                result = relay_protocol.Result(
                    reqId=req_id, status=relay_constants.STATUS_CANCELLED,
                    error='已折叠或过时的控制请求，未执行',
                    agentId=self.node_id,
                )
                cursor = self.db.execute(
                    "UPDATE inbox SET state='done',result=?,published=1 "
                    "WHERE id=? AND state='pending'",
                    (json.dumps(result.to_dict(), ensure_ascii=False), req_id))
                updated += cursor.rowcount
        return updated

    def flush_results(self, target):
        with self.lock:
            rows = self.db.execute("SELECT id,route,result FROM inbox WHERE target=? AND state='done' AND published=0",
                                   (target,)).fetchall()
        if not rows:
            return
        grouped = {}
        for req_id, route, body in rows:
            grouped.setdefault(route, []).append((req_id, body))
        for route, items in grouped.items():
            try:
                bodies = [json.loads(body) for _req_id, body in items]
                writer = self.writer(route)
                if len(bodies) == 1:
                    writer.append(bodies[0])
                else:
                    writer.append_many(bodies)
            except (OSError, ValueError) as exc:
                with self.lock:
                    self.notices[route] = f'回执发布暂停，原结果已保存在本机：{exc}'
                continue
            with self.lock:
                self.notices.pop(route, None)
                self.db.executemany('UPDATE inbox SET published=1 WHERE id=?',
                                    [(req_id,) for req_id, _body in items])
                self.db.commit()

    def _ensure_reply_watcher(self, directory):
        key = os.path.abspath(str(directory))
        with self.lock:
            watcher = self._reply_watchers.get(key)
            if watcher is None and not self.closed:
                watcher = _ReplyWatcher(self, directory)
                self._reply_watchers[key] = watcher
                watcher.start()
            return watcher

    def _reply_row(self, req_id):
        with self.lock:
            row = self.db.execute('SELECT body FROM replies WHERE id=?', (req_id,)).fetchone()
        return relay_protocol.Result.from_dict(json.loads(row[0])) if row else None

    def read_reply(self, queue, req_id):
        result = self._reply_row(req_id)
        if result is not None:
            return result
        directory = Path(queue.results_dir) / 'journal-v1' / self.node_id

        def accept(body):
            result = relay_protocol.Result.from_dict(body)
            with self.lock:
                self.db.execute('INSERT OR REPLACE INTO replies VALUES (?,?)',
                                (result.reqId, json.dumps(body, ensure_ascii=False)))

        with self.lock:
            if self.closed:
                return None
        try:
            self.consume(directory, accept)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self._reply_errors[str(directory)] = exc
            raise
        result = self._reply_row(req_id)
        if result is not None:
            with self._cond:
                self._cond.notify_all()
        return result

    def wait_reply(self, queue, req_id, *, deadline, stop_flag=None):
        """等待一条回执：先查 sqlite；未命中唤醒 watcher 并用 Condition 等待单调截止。"""
        result = self._reply_row(req_id)
        if result is not None:
            return result
        directory = Path(queue.results_dir) / 'journal-v1' / self.node_id
        key = str(directory)
        watcher = self._ensure_reply_watcher(directory)
        if watcher is None:
            return None
        with self._cond:
            self._reply_waiters.add(req_id)
        watcher.wake(active=True)
        try:
            with self._cond:
                while True:
                    if self.closed:
                        return None
                    result = self._reply_row(req_id)
                    if result is not None:
                        return result
                    error = self._reply_errors.get(key)
                    if error is not None:
                        raise error
                    if stop_flag is not None and stop_flag.is_set():
                        return None
                    remaining = deadline - self._mono()
                    if remaining <= 0:
                        return None
                    self._cond.wait(remaining)
        finally:
            with self._cond:
                self._reply_waiters.discard(req_id)
            watcher.wake(active=False)

    def wake_all(self):
        """节点停止时唤醒所有等待者（配合 stop_flag）。"""
        with self._cond:
            self._cond.notify_all()
        self._pending_event.set()

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            watchers = (list(self._reply_watchers.values())
                        + list(self._request_watchers.values()))
            self._reply_watchers.clear()
            self._request_watchers.clear()
        for watcher in watchers:
            try:
                watcher.stop()
            except Exception:
                pass
        for watcher in watchers:
            try:
                watcher.join(timeout=1.0)
            except Exception:
                pass
        with self._cond:
            self._cond.notify_all()
        self._pending_event.set()
        with self.lock:
            self.db.close()
            self.owner.close()


class JournalQueue(relay_protocol.RelayQueue):
    """接收双协议，发送仅按协商选择一种协议；流相关接口沿用旧队列。"""

    def __init__(self, root, peer_id, runtime, *, sending=False, file_ops=None,
                 wall_clock=time.time, monotonic_clock=time.monotonic):
        super().__init__(root, peer_id, file_ops=file_ops or getattr(runtime, '_ops', None),
                         wall_clock=wall_clock, monotonic_clock=monotonic_clock)
        self.runtime = runtime
        self.sending = sending
        self.journal_sources = ()

    def submit(self, request):
        if not self.sending:
            return super().submit(request)
        directory = Path(self.requests_dir) / 'journal-v1' / self.runtime.node_id
        return self.runtime.writer(directory).append(request.to_dict())

    def pending_requests(self, source_peer_ids=None):
        return super().pending_requests(source_peer_ids) + self.runtime.receive_requests(self)

    def claim_request(self, path, request):
        return not path.startswith('journal:') or self.runtime.claim(request.reqId)

    def has_result(self, req_id):
        with self.runtime.lock:
            row = self.runtime.db.execute('SELECT state FROM inbox WHERE id=?', (req_id,)).fetchone()
        return bool(row and row[0] != 'pending') or super().has_result(req_id)

    def write_result(self, result):
        with self.runtime.lock:
            row = self.runtime.db.execute('SELECT 1 FROM inbox WHERE id=?', (result.reqId,)).fetchone()
        if not row:
            return super().write_result(result)
        self.runtime.finish(result)
        # 本机结果已持久提交，网络发布失败不覆盖原执行结果；轮询会重试发布。
        try:
            self.runtime.flush_results(self.peer_id)
        except OSError:
            pass
        return 'journal:' + result.reqId

    def write_results(self, results):
        """批量提交本机同步产生的终态结果：一次 finish_many + 一次 flush_results。"""
        results = [result for result in (results or ()) if result is not None]
        if not results:
            return
        journal_results, other_results = [], []
        for result in results:
            with self.runtime.lock:
                row = self.runtime.db.execute('SELECT 1 FROM inbox WHERE id=?', (result.reqId,)).fetchone()
            (journal_results if row else other_results).append(result)
        if journal_results:
            self.runtime.finish_many(journal_results)
            # 本机结果已持久提交，网络发布失败不覆盖原执行结果；轮询会重试发布。
            try:
                self.runtime.flush_results(self.peer_id)
            except OSError:
                pass
        for result in other_results:
            super().write_result(result)

    def read_result(self, req_id):
        return self.runtime.read_reply(self, req_id) if self.sending else super().read_result(req_id)

    def wait_result(self, req_id, *, deadline, stop_flag=None):
        """Condition 等待回执（单调截止）；仅发送侧使用。"""
        if not self.sending:
            return None
        return self.runtime.wait_reply(self, req_id, deadline=deadline, stop_flag=stop_flag)

    def archive_file(self, path):
        if str(path).startswith('journal:') or (self.sending and os.path.dirname(path) == self.results_dir):
            return None
        return super().archive_file(path)
