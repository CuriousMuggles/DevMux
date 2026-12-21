"""批量确认与断开：WS 路由结果/一次广播、pending 清理、UI 纯函数与队列行为。"""
import asyncio
import concurrent.futures
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import relay
from relay import relay_app_pairing  # noqa: F401 - 确认模块可导入
import server


class FakeRelay:
    def __init__(self):
        self.calls = []
        self.confirm_results = {}
        self.disconnect_results = {}

    def confirm_peers(self, node_ids, accept=True):
        self.calls.append(('confirm', list(node_ids), accept))
        return {str(key): self.confirm_results.get(str(key), {
            'success': True, 'message': '已确认', 'nodeId': str(key), 'peerId': f'peer-{key}',
        }) for key in node_ids}

    def disconnect_peers(self, node_ids):
        self.calls.append(('disconnect', list(node_ids)))
        return {str(key): self.disconnect_results.get(str(key), {
            'success': True, 'message': '已断开连接（保留配对）', 'nodeId': str(key), 'peerId': f'peer-{key}',
        }) for key in node_ids}

    def status(self):
        return {'role': 'master', 'running': True, 'pairing': []}


def _manager(fake_relay):
    manager = server.ManagerServer.__new__(server.ManagerServer)
    manager._executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    manager.relay = fake_relay
    manager._relay_lock = threading.RLock()
    manager._relay_pending_requests = {
        'n1': {'peerId': 'peer-n1'}, 'peer-n1': {'peerId': 'peer-n1'},
        'n2': {'peerId': 'peer-n2'}, 'peer-n2': {'peerId': 'peer-n2'},
        'unrelated': {'peerId': 'peer-x'},
    }
    sent = []
    broadcasts = []

    async def fake_send(ws, payload):
        sent.append(payload)

    manager._send = fake_send
    manager._broadcast_async = lambda payload: broadcasts.append(payload)
    manager._broadcast_devices = lambda: broadcasts.append({'type': 'devices-updated'})
    return manager, sent, broadcasts


def _run_ws_tests(check):
    async def main():
        fake = FakeRelay()
        manager, sent, broadcasts = _manager(fake)
        try:
            await manager._handle_message(None, {
                'type': 'relay-confirm-peers', 'id': 'req-1',
                'nodeIds': ['n1', 'n2'], 'accept': True,
            })
            result = sent[-1]
            check('relay-confirm-peers 返回 exec-result 且带 results',
                  result.get('type') == 'exec-result' and result.get('id') == 'req-1'
                  and set(result.get('results', {})) == {'n1', 'n2'})
            check('全部成功时 success=true', result.get('success') is True)
            status_broadcasts = [item for item in broadcasts if item.get('type') == 'relay-status']
            check('批量确认只广播一次 relay-status', len(status_broadcasts) == 1)
            check('批量确认清理对应 pending 请求（nodeId 与 peerId 双键）',
                  not any(key in manager._relay_pending_requests for key in ('n1', 'n2', 'peer-n1', 'peer-n2'))
                  and 'unrelated' in manager._relay_pending_requests)
            check('确认调用携带 nodeIds 与 accept', fake.calls[-1] == ('confirm', ['n1', 'n2'], True))

            # 部分失败：整体 success=false，逐项结果保留。
            fake.confirm_results['n2'] = {'success': False, 'message': '尚未发现在线实例',
                                          'reasonCode': relay.REASON_PEER_NOT_READY}
            await manager._handle_message(None, {
                'type': 'relay-confirm-peers', 'id': 'req-2',
                'nodeIds': ['n1', 'n2'], 'accept': True,
            })
            result = sent[-1]
            check('部分失败时整体 success=false', result.get('success') is False)
            check('部分失败逐项结果字段完整',
                  result['results']['n1']['success'] is True
                  and result['results']['n2']['success'] is False
                  and result['results']['n2'].get('reasonCode') == relay.REASON_PEER_NOT_READY)

            # 主动断开批量路由：逐项 results 与一次广播。
            broadcasts.clear()
            fake.disconnect_results['d2'] = {'success': False, 'message': '仅主控可主动断开对端',
                                             'reasonCode': 'not-master'}
            await manager._handle_message(None, {
                'type': 'relay-disconnect-peers', 'id': 'req-3', 'nodeIds': ['d1', 'd2'],
            })
            result = sent[-1]
            check('relay-disconnect-peers 返回逐项 results',
                  result.get('type') == 'exec-result' and set(result.get('results', {})) == {'d1', 'd2'}
                  and result.get('success') is False)
            check('主动断开只广播一次 relay-status',
                  len([item for item in broadcasts if item.get('type') == 'relay-status']) == 1)
        finally:
            manager._executor.shutdown(wait=True)

    asyncio.run(main())


def _node_script(script):
    proc = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8', timeout=30,
    )
    return proc.returncode == 0, (proc.stdout or '').strip(), (proc.stderr or '').strip()


def _run_ui_tests(check):
    script = r'''
globalThis.window = globalThis;
const { state } = await import('./renderer/core.js');
const relay = await import('./renderer/relay.js');
const status = {
  role: 'master', conflict: false,
  pairing: [
    { nodeId: 'n1', peerId: 'pc-b', online: true, paired: false, connectionState: 'local-confirmation', roleLabel: '从机' },
    { nodeId: 'n2', peerId: 'pc-c', online: true, paired: true, connectionState: 'disconnected', roleLabel: '从机' },
    { nodeId: 'n3', peerId: 'pc-d', online: true, paired: true, connectionState: 'connected', roleLabel: '从机' },
    { nodeId: 'n4', peerId: 'pc-e', online: false, paired: false, connectionState: 'offline', roleLabel: '从机' },
  ],
};
state.relay.status = status;
state.relay.checkedNodes = new Set(['n1', 'n3']);
const selected = relay.relayBatchTargets(status, 'selected', state.relay.checkedNodes);
const all = relay.relayBatchTargets(status, 'all', state.relay.checkedNodes);
const failures = relay.relayFormatConfirmFailures({
  n1: { success: true }, n2: { success: false, message: '尚未发现在线实例' },
});
// 队列：正在显示 n1 时，新请求入队且不覆盖；重复请求不重复入队。
state.relay.pendingPeer = 'n1';
state.relay.pendingPeers = [];
relay.enqueueRelayPeerRequest({ peerId: 'n2' });
relay.enqueueRelayPeerRequest({ peerId: 'n2' });
relay.enqueueRelayPeerRequest({ peerId: 'n3' });
const queued = state.relay.pendingPeers.map(item => item.peerId);
const active = state.relay.pendingPeer;
console.log(JSON.stringify({
  selected, all, failures, queued, active,
  hasCheckedSet: state.relay.checkedNodes instanceof Set,
}));
'''
    ok, out, err = _node_script(script)
    check('UI 纯函数与队列脚本可在 Node 执行', ok and bool(out))
    if not ok:
        print('   node error:', err[:400])
        return
    data = json.loads(out.splitlines()[-1])
    check('已勾选目标只含在线项', data['selected'] == ['n1', 'n3'])
    check('全部连接待确认只选待确认/断开的在线项',
          set(data['all']) == {'n1', 'n2'})
    check('逐项失败格式化为可读文案', data['failures'] == ['n2：尚未发现在线实例'])
    check('新确认请求入队不覆盖当前显示且不重复', data['queued'] == ['n2', 'n3'] and data['active'] == 'n1')
    check('state.relay.checkedNodes 保持 Set', data['hasCheckedSet'] is True)

    html = (ROOT / 'renderer' / 'index.html').read_text(encoding='utf-8')
    js = (ROOT / 'renderer' / 'relay.js').read_text(encoding='utf-8')
    app_js = (ROOT / 'renderer' / 'app.js').read_text(encoding='utf-8')
    check('HTML 提供配对列表与批量按钮',
          'id="relay-pair-list"' in html and 'id="relay-connect-selected"' in html
          and 'id="relay-connect-all"' in html)
    check('UI 每行复选框 data-node-id 且渲染断开/解除配对动作',
          'checkbox.dataset.nodeId' in js and 'relay-pair-disconnect' in js
          and 'relay-pair-unpair' in js and 'data-node-id' in js)
    check('UI 调用批量确认与断开 WS 路由',
          "'relay-confirm-peers'" in js and "'relay-disconnect-peers'" in js)
    check('逐项失败分别 toast', 'for (const failure of failures) showToast' in js)
    check('app.js 接入 pendingPeers 队列入口', 'enqueueRelayPeerRequest(msg)' in app_js)


def run():
    checks = []

    def check(name, condition):
        print(('  [PASS] ' if condition else '  [FAIL] ') + name)
        checks.append(bool(condition))

    _run_ws_tests(check)
    _run_ui_tests(check)
    return all(checks)


if __name__ == '__main__':
    raise SystemExit(0 if run() else 1)
