"""多从机功能 soak（≤120s，真时钟）：8 从机×4 设备，无假离线/断链/误过期。

依赖回环 SMB 共享根（DEVMUX_SMB_TEST_ROOT）；缺失环境时打印 ENV-BLOCKED 并令 run() 返回 None。
"""
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import relay
from tests import test_relay_multislave_connect as multi


def _prepare_devices():
    for suffix in 'bcdefghi':
        adb_path = f'adb-{suffix}'
        multi.FAKE_DEVICES[adb_path] = [
            {'serial': f'dev{suffix}{index}', 'state': 'device',
             'transportId': 100 + index, 'key': f'dev{suffix}{index}:tid={100 + index}'}
            for index in range(4)
        ]


def run():
    smb_root = os.environ.get('DEVMUX_SMB_TEST_ROOT', '').strip()
    if os.name != 'nt' or not smb_root or not os.path.isdir(smb_root):
        print('ENV-BLOCKED: 未设置可用的 DEVMUX_SMB_TEST_ROOT（需要回环 SMB 共享根）')
        return None
    _prepare_devices()
    slave_ids = tuple(f'pc-{suffix}' for suffix in 'bcdefghi')
    checks = []

    def check(name, condition):
        print(('  [PASS] ' if condition else '  [FAIL] ') + name, flush=True)
        checks.append(bool(condition))

    with multi._Patch(list_devices=multi._fake_list_devices):
        harness = multi.MultiHarness(smb_root, slave_ids=slave_ids)
        harness.start()
        try:
            online = multi._wait_until(lambda: all(
                harness.pairing(harness.master).get(pid, {}).get('online') for pid in slave_ids), 15.0)
            check('8 从机全部在线', online)
            pairing = harness.pairing(harness.master)
            node_ids = [pairing[pid]['nodeId'] for pid in slave_ids
                        if pid in pairing and pairing[pid].get('nodeId')]
            results = harness.master.confirm_peers(node_ids, accept=True)
            check('批量确认 8 项全部成功',
                  len(results) == 8 and all(item.get('success') for item in results.values()))
            connected = multi._wait_until(lambda: all(
                harness.pairing(harness.master).get(pid, {}).get('connectionState') == 'connected'
                for pid in slave_ids), 10.0)
            check('8 从机全部进入 connected', connected)
            devices_ready = multi._wait_until(
                lambda: len(harness.master.devices()) >= 32, 10.0)
            check('32 个远端设备全部出现', devices_ready)

            # 稳定运行观察窗：持续检查在线/连接不抖动（真时钟，假设备持续存在）。
            deadline = time.monotonic() + 15.0
            stable = True
            failures = []
            while time.monotonic() < deadline:
                pairing = harness.pairing(harness.master)
                for pid in slave_ids:
                    item = pairing.get(pid, {})
                    if not item.get('online') or item.get('connectionState') != 'connected':
                        stable = False
                        failures.append((pid, item.get('online'), item.get('connectionState')))
                if len(harness.master.devices()) < 32:
                    stable = False
                    failures.append(('devices', len(harness.master.devices())))
                time.sleep(0.5)
            check(f'15s 观察窗内 0 假离线/0 断链/0 连接丢失（异常 {len(failures)}）', stable and not failures)
        finally:
            harness.stop()
    return all(checks)


if __name__ == '__main__':
    result = run()
    if result is None:
        raise SystemExit(0)
    raise SystemExit(0 if result else 1)
