"""常量与枚举：版本、槽位、特性、角色、状态、命令类别、结果状态。

由 relay.py 按既有分段拆出；relay.py 只做再导出。
"""

from __future__ import annotations

import re


RELAY_SCHEMA = 1

# 改名重试：Windows 上 os.replace 撞上「另一个进程正在替换同一文件」会抛
# PermissionError（共享冲突），冲突窗口只有毫秒级。
REPLACE_ATTEMPTS = 6
REPLACE_BACKOFF_S = 0.03
# 布局版本：v1 是扁平目录（单从机），v2 起按 peerId 分区（一主多从）。
LAYOUT_VERSION = 2

DEFAULT_REQUEST_TTL_S = 30.0
DEFAULT_HEARTBEAT_INTERVAL_S = 2.0
HEARTBEAT_MISS_COUNT = 3

# 会话级时钟估计（见 relay_session_clock）。跨机比墙钟是不可靠的：从机快 214 秒
# 就能让每条请求一落地即过期，而心跳侧的在线判定走序号 + 单调钟，完全不受影响，
# 于是出现「界面说已连接、命令全废」的误导。这里把两端钟差显式测出来再折算。
# 钟差超过这么久没重测就算老化，退回各机自比（宁可退化也不拿陈旧值判时效）。
CLOCK_SYNC_TTL_S = 300.0
# 钟差倒退（会让已过期请求复活）的限速：每经过 1 秒真实时间最多倒退多少毫秒。
CLOCK_SLEW_RATE_MS_PER_S = 50.0
# 单次观测的最小可倒退预算，避免心跳很快时一步也退不动。
CLOCK_SLEW_FLOOR_MS = 20.0
# 超过这个幅度视为「系统时间被外部改过」，硬跳跟随并告警，不再限速。
CLOCK_JUMP_ALERT_MS = 5000.0
# 握手往返的择优窗口：只在这段时间内的样本里挑 RTT 最小的那次。
CLOCK_HANDSHAKE_WINDOW_S = 120.0
# 两个测量来源（握手 / mtime）相差超过这个值就告警：说明其中一路不可信。
CLOCK_SOURCE_DIVERGE_MS = 2000.0
# 跨机时效判定的额外容差（毫秒）。为什么不把容差并进 MISS_COUNT：这两件事的
# 成因不同 —— MISS_COUNT 是「丢了几拍心跳」，容差是「跨机共享目录的观测延迟」
# （SMB 属性缓存 + 一次慢枚举）。分开写，将来调哪个都说得清。
HEARTBEAT_GRACE_MS = 2000.0
STREAM_READ_CHUNK = 64 * 1024
ARCHIVE_RETENTION_DAYS = 7
# 追加通知日志（.from-*.jsonl / .replies.jsonl）只消费尾部：读端每次只取末尾
# 64KiB（见 _read_fast），日志本身无需无限增长 —— 超过该上限直接回卷为空文件
# 继续追加（文件身份不变，与心跳 pulse 的回卷同一套路），读端按“offset 越界
# 即回退到尾”自然恢复，不需要轮换协议。
FAST_JOURNAL_MAX_BYTES = 2 * 1024 * 1024
# 归档存在性判定：共享目录对“从未打开过”的远端文件有负缓存，普通 isfile 会把
# 刚写好的结果文件误判为缺失（实测 results/ 近 2 万个回执因此从不归档）。
# 用 relay_file_io 的无缓存 stat，并容忍短时传播延迟重试一次。
ARCHIVE_EXISTS_RETRIES = 2
ARCHIVE_EXISTS_RETRY_S = 0.2

# ----------------------------------------------------------------------
# 时钟同步 v2（PairClock：主控握手 + 履约纪元 + 从机单调锚点）
# ----------------------------------------------------------------------
# 心跳能力位（与 manifest 的 BASE_FEATURES/requiredFeatures 完全隔离，禁止并入）。
CAP_HEARTBEAT_V2 = 'heartbeat-v2'
CAP_CLOCK_V2 = 'clock-v2'
CAP_CONN_V2 = 'conn-v2'
PEER_CAPS: tuple[str, ...] = (CAP_HEARTBEAT_V2, CAP_CLOCK_V2, CAP_CONN_V2)

# 请求时钟字段可容忍的钟差上界：±366 天。
CLOCK_MAX_OFFSET_MS = 366.0 * 86400.0 * 1000.0
# 握手样本滑窗：最近 8 个样本 / 120 秒，取 RTT 最小者。
CLOCK_WINDOW_SAMPLES = 8
CLOCK_WINDOW_S = 120.0
# 拒样阈值：rtt > max(3 × window_min_rtt, 200ms)。
CLOCK_RTT_REJECT_FACTOR = 3.0
CLOCK_RTT_REJECT_FLOOR_MS = 200.0
# 老化后补测：age > 60s 且对端在线立即补测，限频 5s。
CLOCK_REMEASURE_AGE_S = 60.0
CLOCK_REMEASURE_MIN_INTERVAL_S = 5.0
# 本机墙钟跳变检测：250ms tick，|J|>0.5s 连续两次判定。
CLOCK_JUMP_THRESHOLD_MS = 500.0
CLOCK_JUMP_TICK_S = 0.25
CLOCK_JUMP_CONFIRM_COUNT = 2
# 单飞握手/重试限制。
CLOCK_HANDSHAKE_TIMEOUT_S = 2.0
CLOCK_RETRY_MAX = 2
CLOCK_UNSYNCED_MESSAGE = '等待时钟同步后重试'
CLOCK_SYNC_FAILED_MESSAGE = '时钟同步失败'
# 从机 probeMap 保留条目数与纪元上限（防御非法值）。
CLOCK_PROBE_MAP_KEEP = 4
CLOCK_EPOCH_MAX = 1_000_000_000

# ServerClock（每共享根一份）
SERVER_CLOCK_MAX_DRIFT_MS = 5000.0
SERVER_CLOCK_FAIL_INVALID_S = 15.0
SERVER_CLOCK_RECOVER_OBSERVATIONS = 2
SERVER_CLOCK_KEEP_ARCHIVES = 5
SERVER_CLOCK_MAX_ARCHIVE_AGE_MS = 15000.0

# ----------------------------------------------------------------------
# 在线裁决（PeerOnlineResolver）
# ----------------------------------------------------------------------
ONLINE_STALE_MIN_MS = 3000.0
ONLINE_STALE_MAX_MS = 15000.0
ONLINE_READ_FAIL_STALE_MS = 15000.0
ONLINE_READ_TIMEOUT_S = 2.0
ONLINE_RECENT_GAPS = 5
ONLINE_PROVISIONAL_MAX_MS = 2500.0
ONLINE_SMB_CONCURRENCY = 24
ONLINE_PARSE_POOL_SIZE = 16
ONLINE_DISCOVERY_INTERVAL_S = 0.5
ONLINE_DISCOVERY_INTERVAL_LEGACY_S = 1.0
ONLINE_MONITOR_INTERVAL_S = 0.25
ONLINE_WRITE_CLEANUP_INTERVAL_S = 30.0
ONLINE_STABLE_WRITE_EVERY_BEATS = 2
LEGACY_QUIET_WINDOW_S = 120.0
LEGACY_PEER_FORGET_S = 3600.0
LEGACY_PEERS_FILENAME = 'legacyPeers.json'

# ----------------------------------------------------------------------
# 拒绝结构化：reasonCode / retryable
# ----------------------------------------------------------------------
REASON_PEER_NOT_READY = 'peer-not-ready'
REASON_CONNECTION_GENERATION_MISMATCH = 'connection-generation-mismatch'
REASON_PAIRING_REVOKED = 'pairing-revoked'
REASON_IDENTITY_MISMATCH = 'identity-mismatch'
REASON_ROUTE_CONFLICT = 'route-conflict'
REASON_ROLE_CONFLICT = 'role-conflict'
REASON_ROLE_REVOKED = 'role-revoked'
REASON_CONNECTION_SUPERSEDED = 'connection-superseded'
REASON_CLOCK_UNSYNCED = 'clock-unsynced'
REASON_CLOCK_SYNC_FAILED = 'clock-sync-failed'
REASON_UNAUTHORIZED = 'unauthorized'
REASON_DISCONNECTED_BY_USER = 'disconnected-by-user'
TOMBSTONE_FILENAME = 'relay-tombstones.json'
REASON_IDENTITY_CHANGED = 'identity-changed'

REASON_RETRYABLE = {
    REASON_PEER_NOT_READY: True,
    REASON_CONNECTION_GENERATION_MISMATCH: True,
    REASON_PAIRING_REVOKED: False,
    REASON_IDENTITY_MISMATCH: False,
    REASON_ROUTE_CONFLICT: True,
    REASON_ROLE_CONFLICT: True,
    REASON_ROLE_REVOKED: False,
    REASON_CONNECTION_SUPERSEDED: False,
    REASON_CLOCK_UNSYNCED: True,
    REASON_CLOCK_SYNC_FAILED: True,
    REASON_UNAUTHORIZED: False,
    REASON_DISCONNECTED_BY_USER: False,
    REASON_IDENTITY_CHANGED: False,
}

# 终止态精确集合：清理 verified / 不再自动恢复。
TERMINAL_REASON_CODES = frozenset((
    REASON_DISCONNECTED_BY_USER,
    REASON_IDENTITY_CHANGED,
    REASON_ROLE_REVOKED,
    REASON_CONNECTION_SUPERSEDED,
    REASON_PAIRING_REVOKED,
))

# 验证/会话退避与并发池（阶段 3 使用，常量前置）。
VERIFY_TIMEOUT_S = 4.0
VERIFY_BACKOFF_S = (0.15, 0.3, 0.6, 1.2, 2.5, 5.0)
VERIFY_REFRESH_INTERVAL_S = 30.0
VERIFY_JITTER_MAX_S = 0.3
SESSION_BACKOFF_S = (0.2, 0.4, 0.8, 1.6, 3.2, 5.0)
SESSION_BACKOFF_LONG_S = 60.0
SESSION_BACKOFF_LONG_AFTER = 6
SESSION_EMPTY_READ_BACKOFF_S = (0.03, 0.1, 0.25, 0.25)
CONNECTION_POOL_SIZE = 16
SESSION_POOL_SIZE = 16
TERMINAL_POOL_SIZE = 8
GENERAL_POOL_SIZE = 4
CONTROL_SLOTS = 2
READ_POOL_SIZE = 16

# 共享目录里的槽名（子目录）。载体层把它们映射到具体链路。
SLOT_PEERS = 'peers'
SLOT_REQUESTS = 'requests'
SLOT_RESULTS = 'results'
SLOT_STREAMS = 'streams'
SLOT_ARCHIVE = 'archive'

# 池（pool）与配对（pairing）：一个共享目录服务于多套部署时的隔离机制。
#
# 目录层次（``poolId`` 为空时整体退回今天的行为，老部署零迁移）：
#
#     <root>/                          ← poolId 为空：就是今天的数据根
#     <root>/pool/<poolId>/            ← poolId 非空：池自己的数据根
#         ├── registry/<nodeId>.json   ← 池内实例注册表（谁在这个池子里）
#         └── peers/ requests/ …       ← 与今天完全同构的槽目录
#
# 隔离分三档，本版只做前两档（「能不能说话」「能不能看见」）：
#   ① 能不能说话 —— 未配对的来源一律拒绝（``_authorize`` / 投递前预检）
#   ② 能不能看见 —— 未配对的对端不进对端列表、不进角色仲裁
#   ③ 数据是否同目录 —— **不做**，那需要每条配对一条独立路径（架构级）
# 详细论证见 ``docs/需求与设计/v6-配对池与双端派生路径设计.md`` §9。
SLOT_REGISTRY = 'registry'
POOL_DIR = 'pool'
# 池注册项的租约：注册项靠定时重写刷新，超过这个时长没刷新即视为该实例已退场，
# 它占的槽位可以被后来者复用。判定必须用**共享目录 mtime 时基**，不能信墙上时钟
# （现场实测跨机时钟差几百秒，见 ``PeerHeartbeat.age_ms`` 的注释）。
REGISTRY_LEASE_S = 30.0

# 配对状态机。``confirmed`` 才放行；撤销是单方面立即生效的。
PAIR_DISCOVERED = 'discovered'
PAIR_REQUESTED = 'requested'
PAIR_CONFIRMED = 'confirmed'
PAIR_REVOKED = 'revoked'
PAIR_STATE_LABELS = {
    PAIR_DISCOVERED: '已发现',
    PAIR_REQUESTED: '待确认',
    PAIR_CONFIRMED: '已配对',
    PAIR_REVOKED: '已解除',
}

# 能力协商：清单里要求的特性，本版本必须全部认识才能启动。
FEATURE_MESSAGES = 'messages'
FEATURE_STREAMS = 'streams'
FEATURE_PEER_PARTITION = 'peer-partition'
# 池与配对。**刻意不进** ``BASE_FEATURES``：只有真正启用了池（``poolId`` 非空）
# 才会把它写进清单的 ``requiredFeatures``。这样未启用池的部署清单与老版本逐字节
# 一致（老端照常跑），而启用之后老端读到不认识的特性会**明确拒绝启动**并给出可读
# 原因 —— 把「两端都要换」从诡异故障变成一条提示。
FEATURE_POOL = 'pool-isolation'
BASE_FEATURES: tuple[str, ...] = (FEATURE_MESSAGES, FEATURE_STREAMS, FEATURE_PEER_PARTITION)
KNOWN_FEATURES: tuple[str, ...] = BASE_FEATURES + (FEATURE_POOL,)
# 预留：跨机文件体搬运（blobs）。加入时同时进 BASE_FEATURES 并提升布局版本。
RESERVED_FEATURE_BLOBS = 'blobs'


def manifest_features(pool_id: str = '') -> tuple[str, ...]:
    """本实例应当写进清单 ``requiredFeatures`` 的特性集合。

    集中一处，是因为「按需声明」是兼容承诺的一半：未启用池时必须与老版本**逐字节
    一致**（老端照常跑），启用之后才把池特性加进去（老端读到未知特性明确拒绝启动）。
    任何调用点自己拼一遍都可能漏掉或多写。
    """
    if str(pool_id or '').strip():
        return BASE_FEATURES + (FEATURE_POOL,)
    return BASE_FEATURES

# 主从角色。角色是本机配置对外声明，写进心跳供对端读取。
ROLE_MASTER = 'master'
ROLE_SLAVE = 'slave'
ROLE_LABELS = {ROLE_MASTER: '主控', ROLE_SLAVE: '从机'}
# 旧称别名（操作端 / 设备端），语义等价，保留以免散落各处的引用失效。
ROLE_OPERATOR = ROLE_MASTER
ROLE_AGENT = ROLE_SLAVE

# 连接状态。UI 直接渲染 STATE_LABELS，不做二次拼装。
STATE_UNCONFIGURED = 'unconfigured'
STATE_CONNECTING = 'connecting'
STATE_CONNECTED = 'connected'
STATE_DEGRADED = 'degraded'
STATE_DISCONNECTED = 'disconnected'
STATE_ROLE_CONFLICT = 'role-conflict'
STATE_WAITING_PEER = 'waiting-peer'
STATE_PENDING_CONFIRM = 'pending-confirm'
STATE_LABELS = {
    STATE_UNCONFIGURED: '未启用',
    STATE_CONNECTING: '连接中',
    STATE_CONNECTED: '已连接',
    STATE_DEGRADED: '已连接（降级）',
    STATE_DISCONNECTED: '连接断开',
    STATE_ROLE_CONFLICT: '角色冲突',
    STATE_WAITING_PEER: '等待对端',
    STATE_PENDING_CONFIRM: '等待确认对端',
}


def role_label(role: str) -> str:
    return ROLE_LABELS.get(normalize_role(role), str(role or ''))


def normalize_role(value) -> str:
    """把配置里的角色写法归一。

    只认 ``master`` / ``主控`` / ``主`` 为主控，**其余一律视为从机**：这是
    fail-closed 的方向选择 —— 配置写错时宁可不是主控，也不要误变成一个可以
    向别人设备下发命令的主控。
    """
    text = str(value or '').strip().lower()
    if text in ('master', '主控', '主', 'operator', '主机'):
        return ROLE_MASTER
    return ROLE_SLAVE

# 命令类别
KIND_EXEC = 'exec'
KIND_WINDOWS = 'windows-control'
KIND_EXTENSION_TOOL = 'extension-tool'
KIND_WINDOWS_TRANSFER = 'windows-file-transfer'
KIND_CHECK_CONNECTION = 'check-connection'
KIND_CLOSE_CONNECTION = 'close-connection'
KIND_OPEN_SESSION = 'open-session'
KIND_SESSION_RESIZE = 'session-resize'
KIND_SESSION_TAKE = 'session-take-control'
KIND_CLOSE_SESSION = 'close-session'
KIND_START_LOG = 'start-log'
KIND_STOP_LOG = 'stop-log'

# 不判过期（时效）的探针请求。这两条**不执行任何设备操作**：``check-connection``
# 只回一条状态并置位验证，``close-connection`` 只解除配对。它们本身就是建链和
# 撤链的通道：建链前钟差尚未测出，若让它们参与过期判定，就会陷入「要建链先对时、
# 要对时先建链」的死循环；撤链若被判过期，断电恢复后旧连接永远解不掉。
CLOCK_EXEMPT_KINDS = frozenset((KIND_CHECK_CONNECTION, KIND_CLOSE_CONNECTION))

# 结果状态
STATUS_OK = 'ok'
STATUS_ERROR = 'error'
STATUS_EXPIRED = 'expired'
STATUS_REJECTED = 'rejected'
STATUS_CANCELLED = 'cancelled'

# 正式文件之外的两种名字：本模块写的临时文件，以及云盘同步产生的冲突副本。
_TMP_MARKER = '.tmp-'
_CONFLICT_COPY_RE = re.compile(r' \(\d+\)(\.\w+)?$')
