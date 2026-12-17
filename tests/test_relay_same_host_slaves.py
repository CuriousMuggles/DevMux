"""同机同部署多个从机：主控必须同时看见每个实例，并分别建立连接、操作设备。

现场是一台从机 PC 接两台设备，开了两个从机实例（NodeId 因复制配置相同、
标识也撞名，且一个在默认部署、一个在 2595 池里）。修复后要求：

* 同机同部署允许运行多个从机实例，不再被配置预检挡住；
* 主控按**实例键**去重，同机不同从机各自保留；只有实例键重复才收敛；
* 复制配置导致实例键撞车时，启动阶段自动生成新实例键并写回配置；
* 主控能同时配对并验证两个同机从机，两个设备、两条终端会话都可用；
* 两个同机同部署实例的显示标签不再完全相同。
"""
import os
import sys
import tempfile
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import relay  # noqa: E402
from relay import relay_app  # noqa: E402
from relay import relay_node  # noqa: E402
from tests.test_relay_app import (  # noqa: E402
    FakeBackend,
    _fake_execute,
    _patch,
    _wait_until,
)


def _write_beat(root, *, peer_id, node_id, host='SLAVE-PC', fingerprint='fp-slave',
                device_serial='DEV', pid=1001):
    relay.write_heartbeat(
        os.path.join(root, relay.SLOT_PEERS),
        relay.PeerHeartbeat(
            peerId=peer_id, role=relay.ROLE_SLAVE, appVersion='test', pid=pid,
            startedAt=relay.now_iso(), heartbeatAt=relay.now_iso(),
            devices=[{'serial': device_serial, 'key': f'{device_serial}:tid=1'}],
            fingerprint=fingerprint, carrier='shared-folder', host=host,
            nodeId=node_id, nodeSlot=0, heartbeatSeq=0,
        ),
    )


def _check_master_views_two_same_host_slaves() -> bool:
    with tempfile.TemporaryDirectory(prefix='relay-same-host-') as tmp:
        share = os.path.join(tmp, 'share')
        os.makedirs(share)
        master = relay_node.RelayNode(
            peer_id='master', role=relay.ROLE_MASTER, root=share,
            node_id='node-master', host_label='MASTER-PC', host_fingerprint='fp-master',
            pairing_required=True, local_devices_enabled=False,
            pairing_path=os.path.join(tmp, 'pairing.json'),
            trust_path=os.path.join(tmp, 'trust.json'),
        )
        _write_beat(share, peer_id='SLAVE-1', node_id='node-s1', device_serial='SER-ONE', pid=1101)
        _write_beat(share, peer_id='SLAVE-2', node_id='node-s2', device_serial='SER-TWO', pid=1102)
        # 复制配置留下的重复实例键：必须收敛成一条，不能把两个真实实例都吞掉。
        _write_beat(share, peer_id='SLAVE-1-COPY', node_id='node-s1',
                    device_serial='SER-COPY', pid=1103)

        peers = master._read_shared_peers()
        ok = len(peers) == 2 and {beat.nodeId for beat in peers.values()} == {'node-s1', 'node-s2'}
        master._peers = peers
        for node_id in ('node-s1', 'node-s2'):
            peer_id = next(pid for pid, beat in peers.items() if beat.nodeId == node_id)
            master.pair_peer(node_id, peer_id=peer_id)
        master._health = master._compute_health()
        health = master.health()
        online = sorted(view.peerId for view in health.peers if view.online)
        records = master.pairing_records()
        labels = {view.peerId: view.displayLabel for view in health.peers}
        ok = ok and online == sorted(peers) and health.deviceCount == 2
        ok = ok and {item['nodeId'] for item in records} >= {'node-s1', 'node-s2'}
        ok = ok and len(set(labels.values())) == 2 and all('实例' in label for label in labels.values())
        print('  [%s] 主控同时保留两个同机同部署从机，按实例键去重并分别配对/计数'
              % ('PASS' if ok else 'FAIL'), flush=True)
        return ok


def _check_duplicate_node_id_regenerated() -> bool:
    with tempfile.TemporaryDirectory(prefix='relay-duplicate-node-') as tmp:
        share = os.path.join(tmp, 'share')
        os.makedirs(share)
        config_path = os.path.join(tmp, 'relay.json')
        relay_app.save_config(config_path, relay_app.RelayConfig(
            enabled=True, role=relay.ROLE_SLAVE, peerId='SLAVE-X', root=share,
            nodeId='node-dup', heartbeatIntervalS=0.5,
        ))
        _write_beat(share, peer_id='SLAVE-OLD', node_id='node-dup', pid=999999)
        controller = relay_app.RelayController(
            config_path=config_path, host_label='SLAVE-PC', host_fingerprint='fp-slave',
            local_devices_enabled=False,
        )
        with patch.object(relay_app, '_pid_alive', return_value=True):
            allowed = controller.check_config({})[0]
            ok, reason = controller._ensure_node_identity()
            saved = relay_app.load_config(config_path)
            ok2, reason2 = controller._ensure_node_identity()
            saved2 = relay_app.load_config(config_path)
        refreshed = (
            ok and ok2 and allowed and saved.nodeId != 'node-dup'
            and relay.valid_peer_id(saved.nodeId) and saved.nodeId == controller.config.nodeId
            and saved2.nodeId == saved.nodeId
            and any('检测到同机其他实例' in event.get('text', '') for event in controller.events())
        )
        print('  [%s] 同机同部署多从机允许保存；复制配置导致的实例键撞车自动换新键并持久化'
              % ('PASS' if refreshed else 'FAIL'), flush=True)
        return bool(refreshed)


def _check_cloned_machine_identity_backoff() -> bool:
    """克隆机（同主机名、同 MachineGuid）共享指纹但 pid 互不可见时的身份让位。

    现场：两台从机是两台电脑，但由同一镜像克隆，``fingerprint`` 与主机名都相同。
    旧判重依赖本机 ``_pid_alive`` 探对方 pid —— 跨机必然为假，于是两台从机一直
    使用同一套 ``peerId``/``nodeId`` 互相覆盖心跳。修复后按共享目录里心跳是否
    仍在刷新判定存活，后启动的实例自动换成新实例键并把标识退让为 ``-2``；
    上一轮退出遗留的静止心跳不算占用，普通重启不漂移身份。
    """
    import threading
    import time

    checks: list = []

    def check(name, value):
        checks.append(bool(value))
        print(('  [PASS] ' if value else '  [FAIL] ') + name, flush=True)

    # --- 另一台克隆机上的同名实例正在持续心跳（pid 在本机不存活）---
    with tempfile.TemporaryDirectory(prefix='relay-clone-live-') as tmp:
        share = os.path.join(tmp, 'share')
        os.makedirs(share)
        config_path = os.path.join(tmp, 'relay.json')
        relay_app.save_config(config_path, relay_app.RelayConfig(
            enabled=True, role=relay.ROLE_SLAVE, peerId='CN3114001670W', root=share,
            nodeId='node-7ea849fc', heartbeatIntervalS=0.2,
        ))
        peers_dir = os.path.join(share, relay.SLOT_PEERS)
        stop = threading.Event()

        def publish_once(seq):
            relay.write_heartbeat(peers_dir, relay.PeerHeartbeat(
                peerId='CN3114001670W', role=relay.ROLE_SLAVE, appVersion='test',
                pid=777777, startedAt='2026-12-16T00:00:00+08:00',
                heartbeatAt=relay.now_iso(), devices=[],
                fingerprint='fp-clone', carrier='shared-folder',
                host='DESKTOP001', nodeId='node-7ea849fc', heartbeatSeq=seq,
            ))

        # 模拟另一台机器上的同名实例已经在持续心跳（起始一拍先落盘）。
        publish_once(1)

        def publish():
            seq = 1
            while not stop.is_set():
                seq += 1
                publish_once(seq)
                stop.wait(0.1)

        thread = threading.Thread(target=publish, daemon=True)
        thread.start()
        try:
            controller = relay_app.RelayController(
                config_path=config_path, adb_path=os.path.join(tmp, 'no-adb.exe'),
                host_label='DESKTOP001', host_fingerprint='fp-clone',
                local_devices_enabled=False,
            )
            started, reason = controller.start()
            saved = relay_app.load_config(config_path)
            try:
                check('克隆机上同名实例持续心跳时，本实例仍能启动', started)
                check('复制配置得到的重复实例键被自动换新',
                      saved.nodeId != 'node-7ea849fc' and relay.valid_peer_id(saved.nodeId))
                check('后启动实例的本机标识自动退让为 -2',
                      controller._effective_peer_id == 'CN3114001670W-2')
                check('两个实例不再写同一个心跳文件',
                      _wait_until(lambda: os.path.exists(
                          os.path.join(peers_dir, 'CN3114001670W-2.json')), 3))
            finally:
                controller.stop()
        finally:
            stop.set()
            thread.join(timeout=2)

    # --- 上一轮退出遗留的静止心跳：不应导致身份漂移 ---
    with tempfile.TemporaryDirectory(prefix='relay-clone-stale-') as tmp:
        share = os.path.join(tmp, 'share')
        os.makedirs(share)
        config_path = os.path.join(tmp, 'relay.json')
        relay_app.save_config(config_path, relay_app.RelayConfig(
            enabled=True, role=relay.ROLE_SLAVE, peerId='CN3114001670W', root=share,
            nodeId='node-7ea849fc', heartbeatIntervalS=0.2,
        ))
        peers_dir = os.path.join(share, relay.SLOT_PEERS)
        relay.write_heartbeat(peers_dir, relay.PeerHeartbeat(
            peerId='CN3114001670W', role=relay.ROLE_SLAVE, appVersion='test',
            pid=777777, startedAt='2026-12-15T00:00:00+08:00',
            heartbeatAt=relay.now_iso(), devices=[], fingerprint='fp-clone',
            carrier='shared-folder', host='DESKTOP001', nodeId='node-7ea849fc',
            heartbeatSeq=5,
        ))
        controller = relay_app.RelayController(
            config_path=config_path, adb_path=os.path.join(tmp, 'no-adb.exe'),
            host_label='DESKTOP001', host_fingerprint='fp-clone',
            local_devices_enabled=False,
        )
        ok, reason = controller._ensure_node_identity()
        taken = controller._local_taken_peer_ids()
        check('静止的上一轮残留心跳不算占用（重启不漂移身份）',
              ok and controller.config.nodeId == 'node-7ea849fc'
              and 'CN3114001670W' not in taken)
    return all(checks)


def _check_two_same_host_slaves_connect_and_run() -> bool:
    checks: list = []

    def check(name, value):
        checks.append(bool(value))
        print(('  [PASS] ' if value else '  [FAIL] ') + name, flush=True)

    with tempfile.TemporaryDirectory(prefix='relay-same-host-e2e-') as tmp:
        share = os.path.join(tmp, 'share')
        os.makedirs(share)
        adb_paths = {
            'one': os.path.join(tmp, 'slave-one-adb'),
            'two': os.path.join(tmp, 'slave-two-adb'),
        }
        devices = {
            adb_paths['one']: [{'serial': 'SER-ONE', 'state': 'device',
                                'transportId': 1, 'key': 'SER-ONE:tid=1'}],
            adb_paths['two']: [{'serial': 'SER-TWO', 'state': 'device',
                                'transportId': 2, 'key': 'SER-TWO:tid=2'}],
        }

        def fake_list_devices(adb_path, timeout=8.0):
            return [dict(item) for item in devices.get(str(adb_path), [])], ''

        def make_controller(name, role, *, peer_id, node_id, host_label, fingerprint,
                            adb_path='', backend=None, local_devices=True):
            path = os.path.join(tmp, f'relay-{name}.json')
            relay_app.save_config(path, relay_app.RelayConfig(
                enabled=True, role=role, peerId=peer_id, root=share,
                nodeId=node_id, heartbeatIntervalS=0.5,
            ))
            return relay_app.RelayController(
                config_path=path, adb_path=adb_path, session_backend=backend,
                local_devices_enabled=local_devices,
                host_label=host_label, host_fingerprint=fingerprint,
            )

        backend_one = FakeBackend()
        backend_two = FakeBackend()
        master = make_controller(
            'master', relay.ROLE_MASTER, peer_id='master', node_id='node-master',
            host_label='MASTER-PC', fingerprint='fp-master', local_devices=False)
        slave_one = make_controller(
            's1', relay.ROLE_SLAVE, peer_id='SLAVE-1', node_id='node-s1',
            host_label='SLAVE-PC', fingerprint='fp-slave',
            adb_path=adb_paths['one'], backend=backend_one)
        slave_two = make_controller(
            's2', relay.ROLE_SLAVE, peer_id='SLAVE-2', node_id='node-s2',
            host_label='SLAVE-PC', fingerprint='fp-slave',
            adb_path=adb_paths['two'], backend=backend_two)
        try:
            with _patch(list_devices=fake_list_devices, execute=_fake_execute):
                master.start()
                slave_one.start()
                slave_two.start()
                check('主控发现同一台机器上的两个从机实例', _wait_until(lambda: {
                    item.get('nodeId') for item in master.status().get('pairing', [])
                    if item.get('online') and item.get('peerId') in ('SLAVE-1', 'SLAVE-2')
                } >= {'node-s1', 'node-s2'}))
                check('主控分别配对两个从机', master.confirm_peer('SLAVE-1')[0]
                      and master.confirm_peer('SLAVE-2')[0])
                check('两个从机都完成连接验证', _wait_until(lambda: {
                    item.get('peerId') for item in master.status().get('pairing', [])
                    if item.get('connectionState') == 'connected'
                } >= {'SLAVE-1', 'SLAVE-2'}))
                status = master.status()
                check('主控状态同时显示 2 个在线从机和 2 台远端设备',
                      sorted(status.get('onlineSlaves') or []) == ['SLAVE-1', 'SLAVE-2']
                      and '已连接 2 个从机' in status.get('hint', '')
                      and '2 台远端设备' in status.get('hint', ''))
                check('两个从机的设备都在主控设备列表中且互不覆盖', _wait_until(lambda: {
                    (device.get('relay') or {}).get('peerId') for device in master.devices()
                } >= {'SLAVE-1', 'SLAVE-2'}))
                device_list = master.devices()
                keys = {device.get('key') for device in device_list}
                labels = {
                    (device.get('relay') or {}).get('displayLabel') for device in device_list
                }
                check('每台远端设备按所属从机使用独立路由键', keys == {
                    'relay:SLAVE-1:SER-ONE:tid=1', 'relay:SLAVE-2:SER-TWO:tid=2'})
                check('同机同部署两个从机的显示标签可区分',
                      len(labels) == 2 and all('实例' in str(label) for label in labels))
                check('两个从机的远端终端会话都自动开启', _wait_until(lambda: len([
                    item for item in master.sessions_snapshot() if item.get('opened')
                ]) >= 2))
                check('从机不把同机兄弟实例误判成自己的旧身份',
                      not slave_one.status().get('selfGhosts')
                      and not slave_two.status().get('selfGhosts'))
        finally:
            for controller in (slave_two, slave_one, master):
                try:
                    controller.stop()
                except Exception:
                    pass
    return all(checks)


def run() -> bool:
    results = [
        _check_master_views_two_same_host_slaves(),
        _check_duplicate_node_id_regenerated(),
        _check_cloned_machine_identity_backoff(),
        _check_two_same_host_slaves_connect_and_run(),
    ]
    return all(results)


if __name__ == '__main__':
    raise SystemExit(0 if run() else 1)
