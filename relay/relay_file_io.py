"""Windows 共享目录读取：绕过 SMB 陈旧数据缓存，保留本地文件普通读取。

所有共享目录 IO 统一经 :class:`FileOps` 收口，测试可注入计数/故障/延迟实现；
默认实现 ``default_file_ops`` 语义与模块级函数一致。
"""
from __future__ import annotations
import json
import os
import time as _time
import uuid

from .relay_constants import (
    FAST_JOURNAL_MAX_BYTES,
    REPLACE_ATTEMPTS,
    REPLACE_BACKOFF_S,
    _TMP_MARKER,
)


def is_remote(path: str) -> bool:
    """UNC 与映射网络盘都走同一读取路径。"""
    if os.name != 'nt':
        return False
    import ctypes
    from ctypes import wintypes
    absolute = os.path.abspath(path)
    if absolute.startswith('\\\\'):
        return True
    drive = os.path.splitdrive(absolute)[0]
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    api.GetDriveTypeW.restype = wintypes.UINT
    return bool(drive and api.GetDriveTypeW(drive + '\\') == 4)


def stat(path: str):
    """网络文件重新打开原生句柄，避免目录枚举缓存把活心跳判离线。"""
    if is_remote(path):
        return _stat_uncached(path)
    return os.stat(path)


def _stat_uncached(path: str):
    import ctypes
    from ctypes import wintypes as w
    from types import SimpleNamespace
    class FileInfo(ctypes.Structure):
        _fields_ = [('attributes', w.DWORD), ('created', w.FILETIME),
                    ('accessed', w.FILETIME), ('written', w.FILETIME),
                    ('volume', w.DWORD), ('sizeHigh', w.DWORD), ('sizeLow', w.DWORD),
                    ('links', w.DWORD), ('indexHigh', w.DWORD), ('indexLow', w.DWORD)]
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    api.CreateFileW.restype = w.HANDLE
    api.GetFileInformationByHandle.argtypes = [w.HANDLE, ctypes.POINTER(FileInfo)]
    api.GetFileInformationByHandle.restype = w.BOOL
    api.CloseHandle.argtypes = [w.HANDLE]
    api.CloseHandle.restype = w.BOOL
    handle = api.CreateFileW(os.path.abspath(path), 0x80, 7, None, 3, 0x20000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = FileInfo()
        if not api.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        stamp = (info.written.dwHighDateTime << 32) | info.written.dwLowDateTime
        return SimpleNamespace(st_size=(info.sizeHigh << 32) | info.sizeLow,
                               st_ino=(info.indexHigh << 32) | info.indexLow,
                               st_mtime=stamp / 10000000 - 11644473600)
    finally:
        api.CloseHandle(handle)


def read_bytes(path: str, offset: int = 0, limit: int | None = None) -> bytes:
    """网络读使用对齐缓冲区；逻辑偏移与长度仍可为任意字节。失败不退回旧缓存。"""
    if not is_remote(path):
        with open(path, 'rb') as handle:
            handle.seek(offset)
            return handle.read() if limit is None else handle.read(limit)
    return _read_uncached(path, offset, limit)


def _read_uncached(path: str, offset: int = 0, limit: int | None = None) -> bytes:
    import ctypes
    from ctypes import wintypes as w
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p,
                               w.DWORD, w.DWORD, w.HANDLE]
    api.CreateFileW.restype = w.HANDLE
    api.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, w.DWORD, w.DWORD]
    api.VirtualAlloc.restype = ctypes.c_void_p
    api.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, w.DWORD]
    api.VirtualFree.restype = w.BOOL
    api.CloseHandle.argtypes = [w.HANDLE]
    api.CloseHandle.restype = w.BOOL
    api.SetFilePointerEx.argtypes = [w.HANDLE, ctypes.c_longlong, ctypes.c_void_p, w.DWORD]
    api.SetFilePointerEx.restype = w.BOOL
    api.ReadFile.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD,
                            ctypes.POINTER(w.DWORD), ctypes.c_void_p]
    api.ReadFile.restype = w.BOOL
    # 允许写入端原子替换文件；64 KiB 地址、长度和起始偏移对齐。
    block = 65536
    skip = offset % block
    handle = api.CreateFileW(os.path.abspath(path), 0x80000000, 7, None, 3, 0x20000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = None
    try:
        buffer = api.VirtualAlloc(None, block, 0x3000, 4)
        if not buffer:
            raise ctypes.WinError(ctypes.get_last_error())
        if not api.SetFilePointerEx(handle, offset - skip, None, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        parts = []
        remaining = None if limit is None else max(0, limit)
        while remaining is None or remaining > 0:
            count = w.DWORD()
            if not api.ReadFile(handle, buffer, block, ctypes.byref(count), None):
                error = ctypes.get_last_error()
                if error == 38:  # ERROR_HANDLE_EOF
                    break
                raise ctypes.WinError(error)
            data = ctypes.string_at(buffer, count.value)[skip:]
            skip = 0
            if remaining is not None:
                data = data[:remaining]
                remaining -= len(data)
            parts.append(data)
            if count.value < block:
                break
        return b''.join(parts)
    finally:
        if buffer:
            api.VirtualFree(buffer, 0, 0x8000)
        api.CloseHandle(handle)


def _replace_with_retry(src: str, dst: str) -> None:
    last_error: BaseException | None = None
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:  # 共享冲突：短暂退避后重试
            last_error = exc
            _time.sleep(REPLACE_BACKOFF_S * (attempt + 1))
    if last_error is not None:
        raise last_error


class FileOps:
    """共享目录 IO 的统一入口。

    默认实现直接走本模块的既有语义（网络文件无缓存读/stat、本地文件普通读）。
    测试可注入子类做计数、故障与延迟；所有生产路径必须经此接口，禁止绕过。
    """

    def stat(self, path: str):
        return stat(path)

    def exists(self, path: str) -> bool:
        try:
            self.stat(path)
            return True
        except OSError:
            return False

    def is_remote(self, path: str) -> bool:
        return is_remote(path)

    def read_bytes(self, path: str, offset: int = 0, limit: int | None = None) -> bytes:
        return read_bytes(path, offset, limit)

    def append_bytes(self, path: str, data: bytes) -> int:
        with open(path, 'ab') as handle:
            return handle.write(data)

    def write_atomic(self, path: str, data: bytes, *, fsync: bool = False) -> None:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        tmp = f'{path}{_TMP_MARKER}{uuid.uuid4().hex[:8]}'
        try:
            with open(tmp, 'wb') as handle:
                handle.write(data)
                handle.flush()
                if fsync:
                    os.fsync(handle.fileno())
            _replace_with_retry(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    def write_bytes(self, path: str, data: bytes) -> int:
        with open(path, 'wb') as handle:
            return handle.write(data)

    def replace(self, src: str, dst: str) -> None:
        _replace_with_retry(src, dst)

    def unlink(self, path: str, *, missing_ok: bool = False) -> None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            if not missing_ok:
                raise

    def scandir(self, path: str):
        return os.scandir(path)

    def open_append(self, path: str):
        return open(path, 'ab')

    def read_json(self, path: str):
        try:
            data = json.loads(self.read_bytes(path).decode('utf-8'))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None


default_file_ops = FileOps()
