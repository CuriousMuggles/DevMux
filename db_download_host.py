"""在独立辅助进程运行原 USB 下载脚本，不修改固化包。"""
import os
from pathlib import Path
import runpy
import sys


def _unique_device_finder(find, arguments):
    def configured_pids():
        try:
            return {int(pid, 0) for pid in arguments[arguments.index('-u') + 1].split(',')}
        except (ValueError, IndexError):
            return set()

    products = configured_pids()

    def unique_device(*args, **kwargs):
        # 原脚本没有序列号参数。跨候选 PID 检测多板，避免脚本选中错误设备。
        if not kwargs.get('find_all') and kwargs.get('idVendor') in (0x3902, 0x696D):
            product = kwargs.get('idProduct')
            search = {**kwargs, 'find_all':True}
            if product in products and len(products) > 1:
                devices = [device for pid in products
                           for device in find(*args, **{**search, 'idProduct':pid})]
            else:
                devices = list(find(*args, **search))
            if len(devices) > 1:
                print('发现多块 USB 下载设备，请只连接一块测试板', file=sys.stderr)
                raise SystemExit(1)
            if product is None:
                return next(iter(devices), None)
            return next((device for device in devices if device.idProduct == product), None)
        return find(*args, **kwargs)

    return unique_device


def _stdio_stream(name, handle_id, mode):
    """windowed EXE 的 sys.stdout 为 None，重新包装继承的管道句柄。"""
    stream = getattr(sys, name)
    if stream is not None:
        stream.reconfigure(encoding='utf-8', write_through=True)
        return stream
    import ctypes
    from ctypes import wintypes
    import io
    import msvcrt
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel.GetStdHandle.restype = wintypes.HANDLE
    handle = kernel.GetStdHandle(handle_id & 0xffffffff)
    if not handle or handle == wintypes.HANDLE(-1).value:
        raise RuntimeError('下载辅助进程缺少管道句柄')
    flags = os.O_BINARY | (os.O_RDONLY if mode == 'rb' else os.O_WRONLY)
    return io.TextIOWrapper(os.fdopen(msvcrt.open_osfhandle(handle, flags), mode, buffering=0),
                           encoding='utf-8', write_through=True)


def run_host(arguments):
    # windowed EXE 的 sys.stdout 为 None，恢复继承的管道，保证原脚本连续打印。
    if os.name == 'nt':
        sys.stdout = _stdio_stream('stdout', -11, 'wb')
        sys.stderr = _stdio_stream('stderr', -12, 'wb')
    else:
        sys.stdout.reconfigure(encoding='utf-8', write_through=True)
        sys.stderr.reconfigure(encoding='utf-8', write_through=True)
    script = Path(arguments[0]).resolve()
    if script.name != 'download_image.py' or script.parent.name != 'scripts' or not script.is_file():
        raise ValueError('仅允许固化包 scripts/download_image.py 下载入口')
    import usb.core
    import usb.backend.libusb1 as libusb1
    import usb.backend.libusb0 as libusb0
    import crcmod  # noqa: F401，预检原脚本依赖
    # 原包可能仅在 udump 子目录提供 DLL；辅助进程只读加载，无需复制或改名。
    for filename, module in [('libusb-1.0.dll', libusb1), ('libusb0.dll', libusb0)]:
        candidates = [script.parent / filename, script.parent / 'udump' / filename]
        for dll in candidates:
            if dll.is_file():
                backend = module.get_backend(find_library=lambda _name, file=str(dll): file)
                if backend is not None:
                    original = module.get_backend
                    module.get_backend = lambda *a, _original=original, _backend=backend, **kw: _backend if not a and not kw else _original(*a, **kw)
                    break
    usb.core.find = _unique_device_finder(usb.core.find, arguments[1:])
    sys.argv = [str(script), *arguments[1:]]
    sys.dont_write_bytecode = True
    runpy.run_path(str(script), run_name='__main__')


if __name__ == '__main__':
    run_host(sys.argv[1:])
