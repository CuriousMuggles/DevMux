"""时钟设施：ClockEstimate / WallJumpMonitor / ServerClock / 从机单调锚点。

三类时钟职责（见设计文档）：
- ``MonotonicLiveness``：本机注入单调钟 + 心跳序号推进，判在线；
- ``PairClock``（``SessionClock`` v2）：握手 + 纪元 + 从机单调锚点，判请求时效；
- ``ServerClock``：本机写共享文件完成时的服务端 mtime + 本机单调外推，判共享目录
  新鲜度、租约与归档。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Optional

from .relay_constants import (
    CLOCK_EPOCH_MAX,
    CLOCK_JUMP_CONFIRM_COUNT,
    CLOCK_JUMP_THRESHOLD_MS,
    CLOCK_PROBE_MAP_KEEP,
    SERVER_CLOCK_FAIL_INVALID_S,
    SERVER_CLOCK_MAX_DRIFT_MS,
    SERVER_CLOCK_RECOVER_OBSERVATIONS,
)


@dataclass(frozen=True)
class ClockEstimate:
    """主控侧对某个对端墙钟的估计（``offset_ms = 对端墙钟 − 本机墙钟``）。"""

    offset_ms: Optional[float] = None
    synced: bool = False
    degraded: bool = False
    epoch: int = 0
    source: str = ''
    age_ms: Optional[float] = None


class WallJumpMonitor:
    """本机墙钟跳变检测：每 250ms tick，|J|>0.5s 连续两次才判定。

    维护一个墙钟/单调钟基准对，未确认的偏差不会被下一拍「重新对齐」吃掉，因此
    一次 5~20s 的 NTP 步进或休眠唤醒（单调停走、墙钟前进）都能被识别。
    """

    def __init__(
        self,
        wall_clock=time.time,
        monotonic_clock=time.monotonic,
        *,
        threshold_ms: float = CLOCK_JUMP_THRESHOLD_MS,
        confirm_count: int = CLOCK_JUMP_CONFIRM_COUNT,
    ) -> None:
        self._wall = wall_clock
        self._mono = monotonic_clock
        self.threshold_ms = float(threshold_ms)
        self.confirm_count = max(1, int(confirm_count))
        self._wall_base_ms = float(wall_clock()) * 1000.0
        self._mono_base = float(monotonic_clock())
        self._pending = 0
        self.jump_counter = 0
        self.last_jump_ms = 0.0

    def poll(self) -> float:
        """推进一拍；判定到跳变时返回跳变量 J（毫秒），否则返回 0.0。"""
        wall_ms = float(self._wall()) * 1000.0
        mono_now = float(self._mono())
        expected = self._wall_base_ms + (mono_now - self._mono_base) * 1000.0
        delta = wall_ms - expected
        if abs(delta) > self.threshold_ms:
            self._pending += 1
            if self._pending >= self.confirm_count:
                self._pending = 0
                self._wall_base_ms = wall_ms
                self._mono_base = mono_now
                self.jump_counter += 1
                self.last_jump_ms = delta
                return delta
            return 0.0
        self._pending = 0
        self._wall_base_ms = wall_ms
        self._mono_base = mono_now
        return 0.0


class ServerClock:
    """共享目录服务器时钟的本机估计（每共享根一份）。

    ``note_write(root, mtime_ms, mono_at_write)``：调用方在本机写入共享文件
    **完成时刻**记录单调钟（``mono_at_write``），随后用 uncached stat 取该文件
    mtime（``mtime_ms``）。估计 = ``mtime_ms + (mono_now - mono_at_write)*1000``。

    失效条件（``valid(root) == False``）：
    - 新观测与既有估计偏差 > 5s（服务端时钟跳变）；
    - 本机墙钟跳变后尚未用新的写入重锚定；
    - 连续写入/心跳失败超过 15s。
    ``valid=False`` 期间所有依赖方走保守分支（不临时在线、不回收租约、不清理归档）。
    """

    def __init__(
        self,
        monotonic_clock=time.monotonic,
        *,
        max_drift_ms: float = SERVER_CLOCK_MAX_DRIFT_MS,
        fail_invalid_s: float = SERVER_CLOCK_FAIL_INVALID_S,
        recover_observations: int = SERVER_CLOCK_RECOVER_OBSERVATIONS,
    ) -> None:
        self._mono = monotonic_clock
        self.max_drift_ms = float(max_drift_ms)
        self.fail_invalid_s = float(fail_invalid_s)
        self.recover_observations = max(1, int(recover_observations))
        self._roots: dict[str, dict] = {}

    def _state(self, root: str) -> dict:
        key = str(root or '')
        state = self._roots.get(key)
        if state is None:
            state = {
                'valid': False,
                'mtime_ms': None,
                'mono_at_write': None,
                'last_ok_mono': None,
                'recover_streak': 0,
                'last_obs_mtime_ms': None,
                'last_obs_mono': None,
                'observations': 0,
            }
            self._roots[key] = state
        return state

    def note_write(self, root: str, mtime_ms: float, mono_at_write: float) -> None:
        """记录一次成功的共享文件写入（完成时单调钟 + stat 得到的 mtime）。"""
        try:
            mtime = float(mtime_ms)
            mono_at = float(mono_at_write)
        except (TypeError, ValueError):
            self.note_failure(root)
            return
        if not math.isfinite(mtime) or mtime <= 0 or not math.isfinite(mono_at):
            self.note_failure(root)
            return
        state = self._state(root)
        now = float(self._mono())
        state['last_ok_mono'] = mono_at if mono_at <= now else now
        previous_valid = bool(state['valid'])
        previous_mtime = state['mtime_ms']
        previous_mono = state['mono_at_write']
        if previous_valid and previous_mtime is not None and previous_mono is not None:
            expected = previous_mtime + (mono_at - previous_mono) * 1000.0
            diff = mtime - expected
            if abs(diff) > self.max_drift_ms:
                # 服务端时钟跳变：立即失效，从下一次观测重新计数恢复。
                state['valid'] = False
                state['recover_streak'] = 0
                state['mtime_ms'] = mtime
                state['mono_at_write'] = mono_at
                state['last_obs_mtime_ms'] = mtime
                state['last_obs_mono'] = mono_at
                state['observations'] += 1
                return
        if previous_valid:
            state['mtime_ms'] = mtime
            state['mono_at_write'] = mono_at
            state['recover_streak'] = 0
            state['last_obs_mtime_ms'] = mtime
            state['last_obs_mono'] = mono_at
            state['observations'] += 1
            return
        # 尚未有效或已失效：首次观测直接锚定；失效后需连续两次观测互差 ≤ 阈值才恢复。
        last_mtime = state['last_obs_mtime_ms']
        last_mono = state['last_obs_mono']
        if last_mtime is None or last_mono is None:
            state['valid'] = True
            state['recover_streak'] = 0
            state['mtime_ms'] = mtime
            state['mono_at_write'] = mono_at
            state['last_obs_mtime_ms'] = mtime
            state['last_obs_mono'] = mono_at
            state['observations'] += 1
            return
        expected = last_mtime + (mono_at - last_mono) * 1000.0
        if abs(mtime - expected) <= self.max_drift_ms:
            state['recover_streak'] += 1
        else:
            state['recover_streak'] = 1
        state['last_obs_mtime_ms'] = mtime
        state['last_obs_mono'] = mono_at
        state['observations'] += 1
        if state['recover_streak'] >= self.recover_observations:
            state['valid'] = True
            state['recover_streak'] = 0
            state['mtime_ms'] = mtime
            state['mono_at_write'] = mono_at

    def note_failure(self, root: str) -> None:
        """记录一次写入/stat 失败；持续失败超过阈值即失效。"""
        state = self._state(root)
        if state['last_ok_mono'] is None:
            state['valid'] = False
            return
        if float(self._mono()) - state['last_ok_mono'] > self.fail_invalid_s:
            state['valid'] = False

    def note_local_jump(self, root: Optional[str] = None) -> None:
        """本机墙钟跳变：已有 mtime 外推不再可信，失效到下一拍写入重锚定。"""
        if root is not None:
            self._state(root)['valid'] = False
            self._state(root)['recover_streak'] = 0
            return
        for state in self._roots.values():
            state['valid'] = False
            state['recover_streak'] = 0

    def invalidate(self, root: str) -> None:
        state = self._state(root)
        state['valid'] = False
        state['recover_streak'] = 0

    def valid(self, root: str) -> bool:
        state = self._roots.get(str(root or ''))
        if not state or not state['valid'] or state['mtime_ms'] is None:
            return False
        if state['last_ok_mono'] is not None:
            if float(self._mono()) - state['last_ok_mono'] > self.fail_invalid_s:
                state['valid'] = False
                state['recover_streak'] = 0
                return False
        return True

    def now_ms(self, root: str) -> Optional[float]:
        if not self.valid(root):
            return None
        state = self._roots[str(root or '')]
        return state['mtime_ms'] + (float(self._mono()) - state['mono_at_write']) * 1000.0

    def age_ms(self, root: str, mtime_ms: float) -> Optional[float]:
        now = self.now_ms(root)
        if now is None:
            return None
        try:
            return max(0.0, now - float(mtime_ms))
        except (TypeError, ValueError):
            return None


def valid_clock_offset(value) -> bool:
    """校验下发/接收的 ``clockOffsetMs``：有限数值且 |v| ≤ 366 天。"""
    if isinstance(value, bool) or value is None:
        return False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(number):
        return False
    return abs(number) <= 366.0 * 86400.0 * 1000.0


def valid_clock_epoch(value) -> bool:
    """校验纪元：整数且 1 ≤ epoch ≤ 上限（bool 不算整数）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        else:
            return False
    return 1 <= int(value) <= CLOCK_EPOCH_MAX


@dataclass
class ClockAnchor:
    """从机侧由主控下发 offset 建立的发送方单调锚点。"""

    endpoint_key: tuple
    epoch: int
    sender_now_at_anchor_ms: float
    anchor_mono: float

    def sender_now_ms(self, mono_now: float) -> float:
        return self.sender_now_at_anchor_ms + (float(mono_now) - self.anchor_mono) * 1000.0

    def expired(self, expires_ms: float, mono_now: float) -> bool:
        if expires_ms <= 0:
            return True
        return self.sender_now_ms(mono_now) > expires_ms


class ClockAnchorStore:
    """从机侧单调锚点与握手探针映射。

    纪元作用域是主控端点代次 ``(nodeId, pid, startedAt)``：代次变化（主控重启）
    立刻丢弃旧锚点与 probeMap；同代次内 ``epoch == anchor.epoch`` 不重锚，
    ``epoch > anchor.epoch`` 仅当 ``probeMap[epoch] == jumpSeq`` 才建立，
    ``epoch < anchor.epoch`` 视为乱序旧请求、不更新锚点。
    """

    def __init__(self, monotonic_clock=time.monotonic) -> None:
        self._mono = monotonic_clock
        self.anchor: Optional[ClockAnchor] = None
        self._endpoint_key: Optional[tuple] = None
        self.probe_map: dict[int, int] = {}
        self._probe_order: list[int] = []
        self.jump_seq = 0

    def note_local_jump(self) -> None:
        """从机本机墙钟跳变：已有锚点不受影响（单调映射仍正确），只推进跳变序号。"""
        self.jump_seq += 1

    def reset(self) -> None:
        self.anchor = None
        self._endpoint_key = None
        self.probe_map.clear()
        self._probe_order.clear()

    def _reset_endpoint(self, endpoint_key: tuple) -> None:
        self.anchor = None
        self._endpoint_key = endpoint_key
        self.probe_map.clear()
        self._probe_order.clear()

    def record_probe(self, endpoint_key: tuple, probe_epoch: int) -> None:
        """记录一次新纪元握手探针：把 ``probeEpoch`` 映射到当前 ``jumpSeq``。"""
        if self._endpoint_key != endpoint_key:
            self._reset_endpoint(endpoint_key)
        if not valid_clock_epoch(probe_epoch):
            return
        epoch = int(probe_epoch)
        self.probe_map[epoch] = self.jump_seq
        if epoch in self._probe_order:
            self._probe_order.remove(epoch)
        self._probe_order.append(epoch)
        while len(self._probe_order) > CLOCK_PROBE_MAP_KEEP:
            old = self._probe_order.pop(0)
            self.probe_map.pop(old, None)

    def observe_request(
        self,
        endpoint_key: tuple,
        epoch,
        offset_ms,
        *,
        clock_synced: bool,
        local_wall_ms: float,
        mono_now: Optional[float] = None,
    ) -> bool:
        """按 v2 语义处理一条携带时钟字段的请求，返回是否可据此判时效。"""
        if self._endpoint_key != endpoint_key:
            self._reset_endpoint(endpoint_key)
        mono = float(self._mono() if mono_now is None else mono_now)
        if not clock_synced:
            return False
        if not valid_clock_epoch(epoch) or not valid_clock_offset(offset_ms):
            return False
        epoch_value = int(epoch)
        offset = float(offset_ms)
        anchor = self.anchor
        if anchor is None:
            if self.probe_map.get(epoch_value) != self.jump_seq:
                return False
            self.anchor = ClockAnchor(
                endpoint_key=endpoint_key,
                epoch=epoch_value,
                sender_now_at_anchor_ms=float(local_wall_ms) + offset,
                anchor_mono=mono,
            )
            return True
        if epoch_value == anchor.epoch:
            # 同纪元重复/并发请求不重锚，按现有锚点判定。
            return True
        if epoch_value < anchor.epoch:
            # 同代次乱序旧请求：不更新锚点，仍按现有锚点判定。
            return True
        # 新纪元：必须存在与当前 jumpSeq 匹配的探针映射，否则拒绝该新纪元请求。
        if self.probe_map.get(epoch_value) != self.jump_seq:
            return False
        self.anchor = ClockAnchor(
            endpoint_key=endpoint_key,
            epoch=epoch_value,
            sender_now_at_anchor_ms=float(local_wall_ms) + offset,
            anchor_mono=mono,
        )
        return True

    def anchor_sender_now_ms(self, mono_now: Optional[float] = None) -> Optional[float]:
        if self.anchor is None:
            return None
        mono = float(self._mono() if mono_now is None else mono_now)
        return self.anchor.sender_now_ms(mono)

    def expired(self, expires_ms: float, mono_now: Optional[float] = None) -> Optional[bool]:
        """按单调锚点判定是否过期；无锚点返回 None（由调用方走 fail-safe）。"""
        if self.anchor is None:
            return None
        mono = float(self._mono() if mono_now is None else mono_now)
        return self.anchor.expired(expires_ms, mono)
