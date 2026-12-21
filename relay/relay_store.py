"""消息落盘原语：时间戳与原子写 / 读。

由 relay.py 按既有分段拆出；relay.py 只做再导出。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import (
    datetime,
    timezone,
)
from typing import Optional

from .relay_constants import (
    REPLACE_ATTEMPTS,
    REPLACE_BACKOFF_S,
    _CONFLICT_COPY_RE,
    _TMP_MARKER,
)
from . import relay_file_io


# ----------------------------------------------------------------------
# 时间
# ----------------------------------------------------------------------
def now_iso(wall_ms: Optional[float] = None) -> str:
    """本地时区、毫秒精度的 ISO 时间戳。

    ``wall_ms`` 为 ``None`` 时取系统墙钟；注入时钟场景由调用方传入毫秒值。
    """
    if wall_ms is None:
        wall_ms = time.time() * 1000.0
    stamp = datetime.fromtimestamp(float(wall_ms) / 1000.0, tz=timezone.utc)
    return stamp.astimezone().isoformat(timespec='milliseconds')


def _parse_iso(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.fromtimestamp(0).astimezone().tzinfo)
    return parsed


def _epoch_ms(value) -> float:
    parsed = _parse_iso(value)
    return parsed.timestamp() * 1000.0 if parsed else 0.0


# ----------------------------------------------------------------------
# 原子写 / 读
# ----------------------------------------------------------------------
def atomic_write_bytes(path: str, data: bytes, *, fsync: bool = False,
                       file_ops=None) -> None:
    """先写临时文件再改名（经 ``FileOps.write_atomic`` 统一收口）。

    读取方只按正式名匹配，因此永远读不到写到一半的内容。这里依赖的是
    **改名的原子性**，而不是落盘持久性 —— 文件句柄关闭时内容已刷到共享
    服务器，所以默认不做 ``fsync``（SMB 上 fsync 代价明显）。

    改名在 Windows 上会因**另一个进程正好也在替换同一文件**而抛
    ``PermissionError``（WinError 5，共享冲突）。重试逻辑在 ``FileOps`` 内。
    """
    ops = file_ops or relay_file_io.default_file_ops
    ops.write_atomic(path, data, fsync=fsync)


def atomic_write_json(path: str, payload, *, file_ops=None) -> None:
    atomic_write_bytes(
        path,
        json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        file_ops=file_ops,
    )


def read_json(path: str, *, file_ops=None) -> Optional[dict]:
    """读 JSON；文件不存在、瞬时不可读或内容损坏时返回 None。"""
    ops = file_ops or relay_file_io.default_file_ops
    try:
        data = json.loads(ops.read_bytes(path).decode('utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_json_via(path: str, ops=None) -> Optional[dict]:
    """按注入的 FileOps 读 JSON；默认实现保持旧单参调用以兼容测试替身。"""
    if ops is None or ops is relay_file_io.default_file_ops:
        return read_json(path)
    return read_json(path, file_ops=ops)


def atomic_write_json_via(path: str, payload, ops=None) -> None:
    if ops is None or ops is relay_file_io.default_file_ops:
        atomic_write_json(path, payload)
        return
    atomic_write_json(path, payload, file_ops=ops)


def is_provisional(name: str) -> bool:
    """临时文件与云盘冲突副本都不是可消费的正式消息。"""
    return _TMP_MARKER in name or bool(_CONFLICT_COPY_RE.search(name))


def list_messages(directory: str, prefix: str, suffix: str = '.json',
                  *, file_ops=None) -> list[str]:
    """按文件名升序返回正式消息的完整路径。

    文件名里的时间戳是定宽 13 位毫秒，因此**字典序即时间序**。目录不可读时
    返回空列表，让调用方按「本轮没消息」处理。
    """
    ops = file_ops or relay_file_io.default_file_ops
    try:
        with ops.scandir(directory) as entries:
            names = [entry.name for entry in entries]
    except OSError:
        return []
    picked = [
        name for name in names
        if name.startswith(prefix) and name.endswith(suffix) and not is_provisional(name)
    ]
    picked.sort()
    return [os.path.join(directory, name) for name in picked]
