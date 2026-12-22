"""COM 交互服务：一个物理连接、字节游标、多接入和自动写租约。"""
import base64
import json
import re
import threading
import time
import uuid

from pathlib import Path

from xmodem_transfer import Transfer, MAX_FILE, CHUNK


DEFAULTS = dict(baudrate=921600, bytesize=8, parity='N', stopbits=1,
                flowcontrol='none', dtr=False, rts=False)
MAX_HISTORY = 1024 * 1024
MAX_PORTS = 8
MAX_SESSIONS = 64
IDLE_SECONDS = 1800
WRITE_LEASE_S = 5.0
HOLD_LEASE_S = 30.0


class SerialLockError(RuntimeError):
    """写锁由其他接入持有；携带结构化字段供界面与 Agent 判断，不静默丢弃输入。"""
    code = 'write-locked'

    def __init__(self, message, *, holder='', retry_after_ms=0, generation=''):
        super().__init__(message)
        self.holder = holder
        self.retry_after_ms = max(0, int(retry_after_ms))
        self.generation = generation

    def lock_fields(self):
        return {'code': self.code, 'holder': self.holder,
                'retryAfterMs': self.retry_after_ms, 'generation': self.generation}


class SerialGenerationError(PermissionError):
    """控制代次已变化；附带最新 generation，便于调用方刷新后重试一次。"""

    def __init__(self, message, generation=''):
        super().__init__(message)
        self.generation = generation


def enumerate_ports():
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        raise RuntimeError('缺少 pyserial，请安装 pyserial 或使用包含串口组件的新版程序') from exc
    return [dict(port=p.device, description=p.description or '', hwid=p.hwid or '',
                 manufacturer=p.manufacturer or '', serialNumber=p.serial_number or '')
            for p in sorted(list_ports.comports(), key=lambda p: (len(p.device), p.device))]


def connect_port(port, config):
    try:
        import serial
    except ImportError as exc:
        raise RuntimeError('缺少 pyserial，请安装 pyserial') from exc
    # 设置线状态后再打开，避免枚举和配置阶段触发串口。
    transport = serial.Serial(port=None, baudrate=config['baudrate'], bytesize=config['bytesize'],
        parity=config['parity'], stopbits=config['stopbits'], timeout=.05, write_timeout=1,
        xonxoff=config['flowcontrol'] == 'xonxoff', rtscts=config['flowcontrol'] == 'rtscts',
        dsrdtr=config['flowcontrol'] == 'dsrdtr')
    transport.dtr, transport.rts = config['dtr'], config['rts']
    transport.port = port
    try:
        transport.open()
    except Exception:
        transport.close()
        raise
    return transport


def validate_config(args):
    config = {key: args.get(key, value) for key, value in DEFAULTS.items()}
    if type(config['baudrate']) is not int or not 1 <= config['baudrate'] <= 12000000:
        raise ValueError('波特率必须为 1～12000000 的整数')
    if type(config['bytesize']) is not int or config['bytesize'] not in (5, 6, 7, 8):
        raise ValueError('数据位必须为 5/6/7/8')
    if config['parity'] not in ('N', 'E', 'O', 'M', 'S'):
        raise ValueError('校验位无效')
    if type(config['stopbits']) not in (int, float) or config['stopbits'] not in (1, 1.5, 2):
        raise ValueError('停止位必须为 1/1.5/2')
    if config['flowcontrol'] not in ('none', 'xonxoff', 'rtscts', 'dsrdtr'):
        raise ValueError('流控无效')
    if any(type(config[key]) is not bool for key in ('dtr', 'rts')):
        raise ValueError('DTR/RTS 必须为布尔值')
    return config


def input_bytes(args):
    data, mode = args.get('data'), args.get('format', 'text')
    if not isinstance(data, str) or len(data) > 262144:
        raise ValueError('输入必须为有界字符串')
    if mode == 'hex':
        if not re.fullmatch(r'[0-9a-fA-F\s]*', data):
            raise ValueError('HEX 只能包含十六进制字节和空白')
        try:
            raw = bytes.fromhex(data)
        except ValueError as exc:
            raise ValueError('HEX 必须为完整的字节对') from exc
    elif mode == 'base64':
        try:
            raw = base64.b64decode(data, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError('base64 输入无效') from exc
    elif mode == 'text':
        encoding = args.get('encoding', 'utf-8')
        if encoding not in ('utf-8', 'gbk', 'ascii', 'latin-1'):
            raise ValueError('编码必须为 utf-8/gbk/ascii/latin-1')
        raw = data.encode(encoding)
    else:
        raise ValueError('格式必须为 text/hex/base64')
    if len(raw) > 65536:
        raise ValueError('单次输入不能超过 65536 字节')
    return raw


class SerialService:
    NAME = '串口'
    ACTIONS = {'config', 'ports', 'open', 'read', 'write', 'control', 'configure', 'close', 'status', 'release',
               'xmodem-start', 'xmodem-upload', 'xmodem-run',
               'xmodem-status', 'xmodem-download', 'xmodem-cancel'}
    FIELDS = {
        'config': set(), 'ports': set(),
        'open': {'port', 'requestId'},
        'read': {'sessionId', 'cursor', 'limit'},
        'write': {'sessionId', 'generation', 'data', 'format', 'encoding', 'interCharDelayMs'},
        'control': {'sessionId', 'operation', 'generation'},
        'configure': {'sessionId', 'generation', *DEFAULTS},
        'close': {'sessionId'}, 'status': {'sessionId'},
        'release': {'port', 'force'},
        'xmodem-start': {'sessionId', 'generation', 'requestId', 'direction', 'size', 'blockSize', 'checksum'},
        'xmodem-upload': {'sessionId', 'transferId', 'offset', 'data'},
        'xmodem-run': {'sessionId', 'transferId'},
        'xmodem-status': {'sessionId', 'transferId'},
        'xmodem-download': {'sessionId', 'transferId', 'offset', 'limit'},
        'xmodem-cancel': {'sessionId', 'transferId'},
    }

    def __init__(self, config_path, *, port_source=enumerate_ports, connector=connect_port, config_storage=None):
        self.config_path = Path(config_path)
        self.config_storage = config_storage
        self._lock = threading.RLock()
        self.port_source, self.connector = port_source, connector
        self.ports = {}
        self.sessions = {}
        self.requests = {}
        self._closed = False
        self.port_configs = {}
        config = config_storage.read() if config_storage is not None else None
        try:
            if config is None:
                config = json.loads(self.config_path.read_text(encoding='utf-8'))
            if not isinstance(config, dict):
                config = {}
            self.remote_allowed = config.get('remoteAllowed') is True
            ports = config.get('ports')
            if isinstance(ports, dict):
                for name, values in ports.items():
                    if not isinstance(name, str) or not isinstance(values, dict):
                        continue
                    try:
                        self.port_configs[name.upper()] = validate_config(values)
                    except ValueError:
                        continue
        except (OSError, ValueError, AttributeError):
            self.remote_allowed = False

    def _save_config(self):
        payload = {'remoteAllowed': self.remote_allowed,
                   'ports': {port: dict(values) for port, values in self.port_configs.items()}}
        if self.config_storage is not None:
            self.config_storage.write(payload)
        else:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.config_path.with_suffix('.tmp')
            temporary.write_text(json.dumps(payload), encoding='utf-8')
            temporary.replace(self.config_path)

    def set_remote_permission(self, allowed):
        if type(allowed) is not bool:
            raise ValueError('权限值必须为布尔值')
        self.remote_allowed = allowed
        self._save_config()
        if not allowed:
            self.close_owner(remote_only=True)
        return self._result({'remoteAllowed': allowed})

    @staticmethod
    def _result(data):
        return dict(success=True, output='', data=data)

    def _active_holder(self, slot, now=None):
        """当前有效的写锁持有者接入；无人持有或租约已过期返回 None。"""
        if not slot.get('writeOwner'):
            return None
        if slot['leaseUntil'] <= (time.monotonic() if now is None else now):
            return None
        return self.sessions.get(slot['writeOwner'])

    def _lock_error(self, slot, holder):
        remaining = max(0, int(round((slot['leaseUntil'] - time.monotonic()) * 1000)))
        seconds = max(1, (remaining + 999) // 1000)
        label = 'GUI' if holder['caller'] == 'gui' else 'Agent'
        return SerialLockError(
            f'串口写锁由 {label} 持有，约 {seconds} 秒后可写；可显式接管立即抢占',
            holder=holder['caller'], retry_after_ms=remaining, generation=slot['generation'])

    def _view(self, handle):
        slot = handle['slot']
        holder = self._active_holder(slot)
        locked = bool(holder) and holder['id'] != handle['id']
        remaining = max(0, int(round((slot['leaseUntil'] - time.monotonic()) * 1000))) if locked else 0
        return dict(sessionId=handle['id'], port=slot['port'], config=slot['config'],
            state=slot['state'], error=slot['error'], generation=slot['generation'],
            controlRevision=slot['controlRevision'], firstCursor=slot['total']-len(slot['history']),
            writeHolder=holder['caller'] if holder else '',
            writeLocked=locked, writeRetryAfterMs=remaining,
            writable=not locked, nextCursor=slot['total'],
            shared=sum(h['slot'] is slot and not h['closed'] for h in self.sessions.values()) > 1,
            serialConfigProtocol=1, serialLockProtocol=2, closed=handle['closed'],
            xmodem=slot['transfer'].view() if slot.get('transfer') else None)

    def _handle(self, args, owner, caller, *, allow_closed=False):
        identifier = args.get('sessionId')
        handle = self.sessions.get(identifier) if isinstance(identifier, str) else None
        if not handle or handle['owner'] != owner or handle['caller'] != caller:
            raise PermissionError('串口接入不存在或不属于当前调用者')
        if handle['closed'] and not allow_closed:
            raise RuntimeError('串口接入已关闭')
        handle['slot']['activity'] = time.monotonic()
        return handle

    def call_for_context(self, action, args, *, owner='local', caller='agent', connection=''):
        # 注册表锁覆盖本调用与撤销权限；读线程仅短时持锁更新字节历史。
        if action not in self.FIELDS:
            raise ValueError('串口动作或参数无效，禁止传入 caller/owner 等身份字段')
        unknown = set(args) - self.FIELDS[action]
        if action == 'open':
            # 串口参数归属端口；旧调用方仍可能携带参数，忽略而不报错。
            unknown -= set(DEFAULTS)
        if unknown:
            raise ValueError('串口动作或参数无效，禁止传入 caller/owner 等身份字段')
        if action == 'config':
            return self._result({'defaults': DEFAULTS, 'remoteAllowed': self.remote_allowed,
                'portConfigs': {port: dict(values) for port, values in self.port_configs.items()},
                'formats': ['text', 'hex', 'base64'], 'protocols': ['raw', 'xmodem'], 'xmodem': True,
                'xmodemMaxBytes': MAX_FILE, 'xmodemChunkBytes': CHUNK})
        if action == 'ports':
            ports = self.port_source()
            active = {}
            for handle in self.sessions.values():
                if handle['closed']:
                    continue
                entry = active.setdefault(handle['slot']['port'], [0, set()])
                entry[0] += 1
                entry[1].add(handle['caller'])
            result = []
            for item in ports:
                port = item['port'].upper()
                session_count, callers = active.get(port, (0, set()))
                slot = self.ports.get(port)
                result.append({**item, 'opened': slot is not None,
                    'config': dict(slot['config']) if slot else dict(self.port_configs.get(port) or DEFAULTS),
                    'sessions': session_count, 'callers': sorted(callers)})
            return self._result({'ports': result})
        if action == 'open':
            return self._open(args, owner, caller)
        if action == 'release':
            return self._release(args, owner, caller)
        handle = self._handle(args, owner, caller, allow_closed=action in ('read', 'status', 'close'))
        slot = handle['slot']
        if action.startswith('xmodem-'):
            return self._xmodem(action, args, handle, connection)
        if action == 'status':
            return self._result(self._view(handle))
        if action == 'read':
            cursor, limit = args.get('cursor', 0), args.get('limit', 32768)
            if type(cursor) is not int or cursor < 0 or cursor > slot['total']:
                raise ValueError('输出游标无效')
            if type(limit) is not int or not 1 <= limit <= 65536:
                raise ValueError('读取上限必须为 1～65536')
            start = slot['total'] - len(slot['history'])
            effective = max(cursor, start)
            raw = bytes(slot['history'][effective-start:effective-start+limit])
            return self._result({**self._view(handle), 'data': base64.b64encode(raw).decode('ascii'),
                'nextCursor': effective+len(raw), 'droppedBytes': max(0, start-cursor),
                'hasMore': effective+len(raw) < slot['total']})
        if action == 'close':
            self._detach(handle)
            return self._result(self._view(handle))
        if slot['state'] != 'running':
            raise RuntimeError(slot['error'] or '串口已断开，请重新打开')
        if slot.get('transfer') and slot['transfer'].active:
            raise RuntimeError('XMODEM 正在准备或传输，普通输入和控制暂不可用')
        if action == 'configure':
            return self._configure(args, handle, connection)
        if action == 'control':
            operation = args.get('operation')
            if operation not in ('take', 'release'):
                raise ValueError('控制操作必须为 take/release')
            if operation == 'take':
                if args.get('generation') != slot['generation']:
                    raise SerialGenerationError('控制代次已变化，请先读取状态', slot['generation'])
                self._take_write(handle, connection)
            else:
                self._release_for(handle, connection, args.get('generation'))
            return self._result(self._view(handle))
        raw = input_bytes(args)
        delay_ms = args.get('interCharDelayMs', 0)
        if type(delay_ms) is not int or not 0 <= delay_ms <= 20:
            raise ValueError('字符间隔必须为 0～20 ms 的整数')
        if delay_ms and len(raw) > 2048:
            raise ValueError('启用字符间隔时单次最多发送 2048 字节')
        # 仍须携带当前代次，防止旧窗口的排队输入越过接管/交还边界。
        if args.get('generation') != slot['generation']:
            raise SerialGenerationError('控制代次已变化，请先读取状态，旧输入未发送', slot['generation'])
        self._acquire_write(handle, connection)
        try:
            if delay_ms and len(raw) > 1:
                if args.get('format', 'text') == 'text':
                    # 按字符分段，UTF-8/GBK 多字节序列仍在一次串口写入中发送。
                    chunks = [char.encode(args.get('encoding', 'utf-8')) for char in args['data']]
                else:
                    # HEX/base64 没有字符编码语义，按字节间隔发送。
                    chunks = [raw[index:index+1] for index in range(len(raw))]
                written = 0
                for index, chunk in enumerate(chunks):
                    if index:
                        time.sleep(delay_ms / 1000)
                    count = slot['transport'].write(chunk)
                    if count != len(chunk):
                        raise OSError(f'仅发送 {written+count}/{len(raw)} 字节，结果未确认，禁止自动重发')
                    written += count
            else:
                written = slot['transport'].write(raw)
                if written != len(raw):
                    raise OSError(f'仅发送 {written}/{len(raw)} 字节，结果未确认，禁止自动重发')
        except Exception as exc:
            self._stop_slot(slot, str(exc))
            raise RuntimeError(f'串口写入失败，可能已发送部分字节，不会自动重发：{exc}') from exc
        self._renew_write(slot, connection)
        return self._result({**self._view(handle), 'writtenBytes': written})

    def _acquire_write(self, handle, connection=''):
        """写入前取得写锁：空闲时自动取短租约；被其他接入持有时返回结构化错误。"""
        slot = handle['slot']
        holder = self._active_holder(slot)
        if holder is not None and holder['id'] != handle['id']:
            raise self._lock_error(slot, holder)
        if holder is None:
            # 自动取得不推进代次：同一接入的连续写入必须还能使用原代次。
            slot['writeOwner'] = handle['id']
            slot['leaseKind'] = 'write'
            slot['leaseUntil'] = time.monotonic() + WRITE_LEASE_S
        slot['writeToken'] = connection or ''

    def _renew_write(self, slot, connection=''):
        seconds = HOLD_LEASE_S if slot.get('leaseKind') == 'hold' else WRITE_LEASE_S
        slot['leaseUntil'] = time.monotonic() + seconds
        slot['writeToken'] = connection or ''

    def _take_write(self, handle, connection=''):
        """显式抢占写锁并取长租约；持有者变化时推进代次与控制版本。"""
        slot = handle['slot']
        if slot.get('transfer') and slot['transfer'].active and slot.get('transferOwner') != handle['id']:
            raise PermissionError('XMODEM 传输期间不能抢占写锁')
        holder = self._active_holder(slot)
        changed = holder is None or holder['id'] != handle['id']
        slot['writeOwner'] = handle['id']
        slot['leaseKind'] = 'hold'
        slot['leaseUntil'] = time.monotonic() + HOLD_LEASE_S
        slot['writeToken'] = connection or ''
        if changed:
            slot['generation'] = uuid.uuid4().hex
            slot['controlRevision'] += 1

    def _release_write(self, slot, *, bump=True):
        if not slot.get('writeOwner'):
            return False
        slot['writeOwner'] = ''
        slot['leaseKind'] = ''
        slot['leaseUntil'] = 0.0
        slot['writeToken'] = ''
        if bump:
            slot['generation'] = uuid.uuid4().hex
            slot['controlRevision'] += 1
        return True

    def _release_for(self, handle, connection, generation):
        slot = handle['slot']
        if connection:
            # 连接断开清理：凭连接令牌释放该连接自己持有的写锁，不依赖代次；
            # 锁已被其他连接接管时静默跳过，且不推进代次（避免打断仍有效的写入）。
            if slot.get('writeOwner') == handle['id'] and slot.get('writeToken') == connection:
                self._release_write(slot, bump=False)
            return
        if generation != slot['generation']:
            raise SerialGenerationError('控制代次已变化，请先读取状态', slot['generation'])
        if slot.get('writeOwner') != handle['id']:
            raise PermissionError('当前接入没有写锁')
        self._release_write(slot)

    def release_write_lock(self, session_id, connection=''):
        """Agent 连接断开：仅释放该连接自己持有的写锁，不关闭接入、不释放物理串口。"""
        with self._lock:
            handle = self.sessions.get(session_id)
            if not handle or handle['closed']:
                return False
            slot = handle['slot']
            if slot.get('writeOwner') != handle['id'] or slot.get('writeToken') != (connection or ''):
                return False
            return self._release_write(slot, bump=False)

    @staticmethod
    def _transport_settings(config):
        return {key: config[key] for key in ('baudrate', 'bytesize', 'parity', 'stopbits')} | {
            'xonxoff': config['flowcontrol'] == 'xonxoff',
            'rtscts': config['flowcontrol'] == 'rtscts',
            'dsrdtr': config['flowcontrol'] == 'dsrdtr'}

    def _configure(self, args, handle, connection=''):
        slot = handle['slot']
        if handle['caller'] != 'gui':
            raise PermissionError('仅GUI接入可修改连接参数')
        holder = self._active_holder(slot)
        if holder is not None and holder['id'] != handle['id']:
            raise self._lock_error(slot, holder)
        if args.get('generation') != slot['generation']:
            raise SerialGenerationError('控制代次已变化，连接参数未修改', slot['generation'])
        config = validate_config({**slot['config'], **args})
        if config == slot['config']:
            return self._result(self._view(handle))
        transport, old = slot['transport'], slot['config']
        def apply(values):
            transport.apply_settings(self._transport_settings(values))
            transport.dtr, transport.rts = values['dtr'], values['rts']
        try:
            apply(config)
        except Exception as exc:
            try:
                apply(old)
            except Exception as rollback:
                self._stop_slot(slot, f'连接参数应用失败且无法恢复，串口已关闭：{exc}；{rollback}')
                raise RuntimeError(slot['error']) from exc
            raise RuntimeError(f'连接参数应用失败，已恢复原配置：{exc}') from exc
        slot['config'] = config
        self.port_configs[slot['port']] = dict(config)
        self._save_config()
        slot['generation'] = uuid.uuid4().hex
        slot['controlRevision'] += 1
        if holder is None:
            slot['writeOwner'] = handle['id']
            slot['leaseKind'] = 'write'
            slot['leaseUntil'] = time.monotonic() + WRITE_LEASE_S
            slot['writeToken'] = connection or ''
        return self._result(self._view(handle))

    def _xmodem(self, action, args, handle, connection=''):
        slot = handle['slot']
        transfer = slot.get('transfer')
        if action == 'xmodem-start':
            request = args.get('requestId')
            if not isinstance(request, str) or not re.fullmatch('[a-f0-9]{32}', request):
                raise ValueError('传输必须提供32位requestId')
            signature = {key: args.get(key) for key in ('direction', 'size', 'blockSize', 'checksum')}
            previous = handle['transferRequests'].get(request)
            if previous:
                if previous != signature:
                    raise ValueError('requestId已用于其他传输参数')
                if not transfer or transfer.request_id != request or slot['transferOwner'] != handle['id']:
                    raise RuntimeError('原传输已结束且被替换，不会重复启动')
                return self._result({**transfer.view(), **self._view(handle)})
            if len(handle['transferRequests']) >= 64:
                raise RuntimeError('本接入传输次数已达上限，请关闭重开')
            if transfer and (transfer.active or (transfer.thread and transfer.thread.is_alive())):
                raise RuntimeError('该串口已有XMODEM任务')
            if slot['state'] != 'running' or args.get('generation') != slot['generation']:
                raise SerialGenerationError('连接或控制代次已变化，请读取状态', slot['generation'])
            direction, size = args.get('direction'), args.get('size', 0)
            block, checksum = args.get('blockSize', 128), args.get('checksum', 'crc')
            if direction not in ('send', 'receive') or type(size) is not int or not 0 <= size <= MAX_FILE:
                raise ValueError('方向或文件大小无效（至多64MiB）')
            if type(block) is not int or block not in (128, 1024) or checksum not in ('crc', 'checksum'):
                raise ValueError('分包或校验选项无效')
            if slot['config']['bytesize'] != 8 or slot['config']['flowcontrol'] == 'xonxoff':
                raise ValueError('XMODEM要求8数据位且关闭XON/XOFF软件流控')
            self._take_write(handle, connection)
            next_transfer = Transfer(direction, size, block, checksum, request)
            if transfer:
                transfer.dispose()
            transfer = slot['transfer'] = next_transfer
            slot['transferOwner'] = handle['id']
            handle['transferRequests'][request] = signature
            slot['generation'] = uuid.uuid4().hex
            slot['controlRevision'] += 1
        else:
            if not transfer or args.get('transferId') != transfer.id or slot.get('transferOwner') != handle['id']:
                raise PermissionError('传输不存在或不属于当前接入')
            if transfer.closed:
                raise RuntimeError('传输文件已释放')
            if action == 'xmodem-upload':
                value = args.get('data')
                if not isinstance(value, str) or len(value) > 4*((CHUNK+2)//3):
                    raise ValueError('上传块无效或过大')
                raw = base64.b64decode(value, validate=True)
                if len(raw) > CHUNK:
                    raise ValueError('上传块超过32KiB')
                transfer.upload(args.get('offset'), raw)
            elif action == 'xmodem-run':
                if transfer.state == 'preparing':
                    if transfer.direction == 'send' and transfer.uploaded != transfer.size:
                        raise ValueError('文件尚未上传完整')
                    transfer.state, transfer.phase = 'waiting', '等待协议握手'
                    transfer.thread = threading.Thread(target=self._run_transfer,
                        args=(slot, transfer), daemon=True, name='XMODEM-'+slot['port'])
                    transfer.thread.start()
                # 运行中和已结束均返回原任务，绝不重新启动。
            elif action == 'xmodem-cancel':
                if transfer.active:
                    transfer.cancel.set()
                    if transfer.thread is None:
                        transfer.state, transfer.phase = 'cancelled', '准备已取消'
                        transfer.file.close()
                        slot['generation'] = uuid.uuid4().hex
                        slot['controlRevision'] += 1
                    else:
                        transfer.state, transfer.phase = 'cancelling', '正在取消'
            elif action == 'xmodem-download':
                if transfer.direction != 'receive' or transfer.state != 'succeeded':
                    raise RuntimeError('接收尚未成功，不能下载')
                offset, limit = args.get('offset', 0), args.get('limit', CHUNK)
                if type(offset) is not int or not 0 <= offset <= transfer.transferred or type(limit) is not int or not 1 <= limit <= CHUNK:
                    raise ValueError('下载偏移或块大小无效')
                transfer.file.seek(offset)
                raw = transfer.file.read(limit)
                return self._result({**transfer.view(), 'data': base64.b64encode(raw).decode('ascii'),
                    'nextOffset': offset+len(raw), 'eof': offset+len(raw) == transfer.transferred})
        slot['activity'] = time.monotonic()
        return self._result({**transfer.view(), **self._view(handle)})

    def _run_transfer(self, slot, transfer):
        def write(raw, abort=False):
            with self._lock:
                if slot['stop'].is_set():
                    raise OSError('串口断开')
                if transfer.cancel.is_set() and not abort:
                    from xmodem_transfer import Cancelled
                    raise Cancelled(transfer.error or '已取消')
                try:
                    written = slot['transport'].write(raw)
                except Exception as exc:
                    self._stop_slot(slot, 'XMODEM写入失败：' + str(exc))
                    raise
                if written != len(raw):
                    self._stop_slot(slot, 'XMODEM写入不完整，连接已关闭')
                    raise OSError('XMODEM写入不完整')
        try:
            transfer.execute(write)
        finally:
            with self._lock:
                if slot.get('transfer') is transfer:
                    if transfer.trailing:
                        slot['history'].extend(transfer.trailing)
                        slot['total'] += len(transfer.trailing)
                        del slot['history'][:-MAX_HISTORY]
                        transfer.trailing.clear()
                    slot['generation'] = uuid.uuid4().hex
                    slot['controlRevision'] += 1
                if transfer.closed or transfer.state != 'succeeded' or transfer.direction == 'send':
                    transfer.file.close()

    def _release(self, args, owner, caller):
        """关闭指定 COM 的口上接入：默认释放本调用者的全部接入，force 释放全部接入。"""
        port = args.get('port')
        if not isinstance(port, str) or not re.fullmatch(r'COM[1-9][0-9]*', port, re.I):
            raise ValueError('请选择有效 COM 端口')
        port = port.upper()
        force = args.get('force', False)
        if type(force) is not bool:
            raise ValueError('force 必须为布尔值')
        slot = self.ports.get(port)
        if slot is None:
            raise ValueError('该 COM 未在 DevMux 中打开')
        targets = [handle for handle in self.sessions.values()
                   if not handle['closed'] and handle['slot'] is slot
                   and (force or (handle['owner'] == owner and handle['caller'] == caller))]
        for handle in targets:
            self._detach(handle)
        remaining = [handle for handle in self.sessions.values()
                     if not handle['closed'] and handle['slot'] is slot]
        self._prune()
        return self._result({'port': port, 'released': len(targets),
            'opened': self.ports.get(port) is slot,
            'sessions': len(remaining),
            'callers': sorted({handle['caller'] for handle in remaining})})

    def _open(self, args, owner, caller):
        if self._closed:
            raise RuntimeError('串口服务已停止，请刷新应用')
        port = args.get('port')
        if not isinstance(port, str) or not re.fullmatch(r'COM[1-9][0-9]*', port, re.I):
            raise ValueError('请选择有效 COM 端口')
        port = port.upper()
        request = args.get('requestId')
        if not isinstance(request, str) or not re.fullmatch('[a-f0-9]{32}', request):
            raise ValueError('open 必须提供 32 位十六进制 requestId，超时后查询原请求，不重复打开')
        key = (owner, caller, request)
        if key in self.requests:
            handle = self.sessions[self.requests[key]]
            if handle['slot']['port'] != port:
                raise ValueError('requestId 已用于其他串口')
            return self._result(self._view(handle))
        if sum(not h['closed'] for h in self.sessions.values()) >= MAX_SESSIONS:
            raise RuntimeError('串口接入已达上限')
        slot = self.ports.get(port)
        if not slot:
            config = dict(self.port_configs.get(port) or DEFAULTS)
            if len(self.ports) >= MAX_PORTS:
                raise RuntimeError('串口连接已达上限')
            if port not in {p['port'].upper() for p in self.port_source()}:
                raise RuntimeError('所选 COM 不在当前端口列表，请刷新')
            try:
                transport = self.connector(port, config)
            except Exception as exc:
                raise RuntimeError(f'无法打开 {port}，请检查占用、驱动和参数：{exc}') from exc
            slot = dict(port=port, config=config, transport=transport, state='running', error='',
                history=bytearray(), total=0, activity=time.monotonic(),
                writeOwner='', leaseKind='', leaseUntil=0.0, writeToken='',
                generation=uuid.uuid4().hex, controlRevision=0, stop=threading.Event(), thread=None,
                transfer=None, transferOwner='')
            self.ports[port] = slot
        handle = dict(id=uuid.uuid4().hex, slot=slot, owner=owner, caller=caller, closed=False, transferRequests={})
        self.sessions[handle['id']] = handle
        self.requests[key] = handle['id']
        if slot['thread'] is None:
            slot['thread'] = threading.Thread(target=self._read_loop, args=(slot,), daemon=True,
                                             name='COM-reader-'+port)
            slot['thread'].start()
        self._prune()
        return self._result(self._view(handle))

    def _read_loop(self, slot):
        while not slot['stop'].is_set():
            try:
                transport = slot['transport']
                # 有积压就读取已有字节；空闲只等首字节，短回包不必凑满32KB或等超时。
                available = getattr(transport, 'in_waiting', 0)
                raw = transport.read(max(1, min(32768, available)))
                with self._lock:
                    if slot['stop'].is_set():
                        break
                    transfer = slot.get('transfer')
                    if raw and transfer and transfer.state in ('waiting', 'running', 'cancelling'):
                        transfer.feed(raw)
                        raw = b''
                    if transfer and not transfer.active and transfer.trailing:
                        slot['history'].extend(transfer.trailing)
                        slot['total'] += len(transfer.trailing)
                        transfer.trailing.clear()
                    if raw:
                        slot['history'].extend(raw)
                        slot['total'] += len(raw)
                    if len(slot['history']) > MAX_HISTORY:
                        del slot['history'][:-MAX_HISTORY]
                    # 输出不延长使用租约，无人读取的持续日志仍会被回收。
                    if time.monotonic() - slot['activity'] > IDLE_SECONDS:
                        self._stop_slot(slot, '串口接入闲置超过 30 分钟，已回收')
            except Exception as exc:
                with self._lock:
                    if not slot['stop'].is_set():
                        self._stop_slot(slot, f'串口断开：{exc}')
                break

    def _stop_slot(self, slot, reason=''):
        transfer = slot.get('transfer')
        if transfer:
            if transfer.active and reason:
                transfer.error = '串口断开：' + reason
            transfer.dispose()
        slot['stop'].set()
        slot.update(state='disconnected' if reason else 'closed', error=reason)
        if slot.get('writeOwner'):
            self._release_write(slot)
        if self.ports.get(slot['port']) is slot:
            self.ports.pop(slot['port'])
        try:
            slot['transport'].close()
        except Exception:
            pass

    def _detach(self, handle):
        handle['closed'] = True
        slot = handle['slot']
        if slot.get('transferOwner') == handle['id'] and slot.get('transfer'):
            transfer = slot['transfer']
            transfer.dispose()
            if transfer.thread is None:
                transfer.state, transfer.phase = 'cancelled', '接入已关闭'
        if slot.get('writeOwner') == handle['id']:
            self._release_write(slot, bump=False)
        if not any(not h['closed'] and h['slot'] is slot for h in self.sessions.values()):
            self._stop_slot(slot)

    def _prune(self):
        # 关闭和断开接入也有界，防止保留多个 1MiB 缓冲无限增长。
        inactive = [h for h in self.sessions.values() if h['closed'] or h['slot']['state'] != 'running']
        for handle in inactive[:-64]:
            self.sessions.pop(handle['id'], None)
        self.requests = {key: value for key, value in self.requests.items() if value in self.sessions}

    def close_owner(self, owner=None, *, remote_only=False):
        with self._lock:
            for handle in list(self.sessions.values()):
                matching = owner is None or handle['owner'] == owner or handle['owner'].startswith(owner+':')
                if matching and (not remote_only or handle['owner'] != 'local'):
                    self._detach(handle)
            self._prune()

    def close(self):
        with self._lock:
            self._closed = True
            threads = [slot['thread'] for slot in self.ports.values()]
            threads += [slot['transfer'].thread for slot in self.ports.values() if slot.get('transfer')]
            self.close_owner()
        for thread in threads:
            if thread and thread is not threading.current_thread():
                thread.join(timeout=2)
