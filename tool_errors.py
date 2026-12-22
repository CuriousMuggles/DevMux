"""远程扩展工具的错误类型。

它原本定义在 extension_tools 里，而 serial_stream 又要用它来拒绝「回执未确认」
的写入 —— 两个模块因此互相延迟导入。把叶子类型下沉到独立模块，两边都只向下
依赖，环消失。
"""
from __future__ import annotations


class RemoteToolError(RuntimeError):
    """远程扩展工具执行失败；uncertain 表示结果未确认，禁止自动重试。"""

    def __init__(self, message, uncertain=False, lock=None, generation=''):
        super().__init__(message)
        self.operation_uncertain = uncertain
        self.lock = dict(lock) if isinstance(lock, dict) else None
        self.generation = generation if isinstance(generation, str) else ''


def lock_fields(exc):
    """提取写锁结构化字段（code/holder/retryAfterMs/generation）；非写锁错误返回 None。"""
    method = getattr(exc, 'lock_fields', None)
    if callable(method):
        fields = method()
        if isinstance(fields, dict):
            return dict(fields)
    lock = getattr(exc, 'lock', None)
    return dict(lock) if isinstance(lock, dict) else None


__all__ = ['RemoteToolError', 'lock_fields']
