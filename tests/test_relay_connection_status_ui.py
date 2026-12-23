"""真实 Edge 页面验证：checking 显示「正在验证（自动重试）」与最近错误，check-failed 保持「验证失败」."""
import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests import test_ui_e2e as base
from tests.edge_test_support import EdgeSession
from relay import relay_app

SCRIPT = r"""
(async () => {
  const delay = ms => new Promise(r => setTimeout(r, ms));
  const wait = async fn => {for (let i = 0; i < 200; i++) {if (fn()) return; await delay(30);} throw new Error('页面等待超时');};
  const $ = id => document.getElementById(id);
  const results = [];
  const record = (name, ok) => {results.push({name, ok: !!ok}); if (!ok) throw new Error(name);};
  await wait(() => typeof ws !== 'undefined' && ws.readyState === 1);
  $('tools-relay').click();
  await wait(() => $('relay-config-overlay').style.display === 'flex' && state.relay.config);
  const baseStatus = state.relay.status || {};
  const status = {
    ...baseStatus,
    enabled: true,
    running: true,
    role: 'master',
    roleLabel: '主控端',
    machineName: 'PC-UI',
    hint: '',
    conflict: false,
    pairingRequired: true,
    peers: [],
    deployments: ['默认部署'],
    events: [],
    servedSessions: [],
    pendingConfirmation: [],
    unpairedPeers: [],
    pairing: [
      {
        nodeId: 'nd-checking', peerId: 'peer-checking', host: '从机甲', deploymentId: '默认部署',
        role: 'slave', roleLabel: '从机', stateLabel: '已配对', paired: true, online: true,
        connectionState: 'checking',
        connectionReason: '等待从机 peer-checking 处理验证请求（第 2 次重试）；最近错误：等待从机 peer-checking 响应超时（4s）',
        lastVerifyError: '等待从机 peer-checking 响应超时（4s）',
        verifyPending: true, verifyAttempts: 2, verifyRetryable: true,
        reasonCode: 'verifying', nextAction: '等待自动验证',
      },
      {
        nodeId: 'nd-failed', peerId: 'peer-failed', host: '从机乙', deploymentId: '默认部署',
        role: 'slave', roleLabel: '从机', stateLabel: '已配对', paired: true, online: true,
        connectionState: 'check-failed', connectionReason: '主控未授权',
        lastVerifyError: '主控未授权', verifyPending: false, verifyAttempts: 0,
        verifyRetryable: false, reasonCode: 'verification-failed',
        nextAction: '检查对端状态和共享目录后等待自动重试',
      },
    ],
  };
  state.relay.status = status;
  renderRelayPool(status);
  renderRelayEffective();
  updateRelayStatusUi();
  const select = $('relay-pairing');
  select.value = 'nd-checking';
  const checkingOption = [...select.options].find(option => option.value === 'nd-checking');
  record('checking 下拉标签为正在验证（自动重试）',
    checkingOption.textContent.includes('正在验证（自动重试）')
    && !checkingOption.textContent.includes('主控已确认'));
  record('checking 下拉详情展示最近错误',
    checkingOption.title.includes('最近错误：等待从机 peer-checking 响应超时（4s）'));
  const rows = [...document.querySelectorAll('#relay-pair-list .relay-pair-item')];
  const checkingRow = rows.find(row => row.dataset.nodeId === 'nd-checking');
  const checkingLabel = checkingRow && checkingRow.querySelector('.relay-pair-item-label');
  record('checking 配对行标签与错误详情',
    !!checkingLabel && checkingLabel.textContent.includes('正在验证（自动重试）')
    && checkingLabel.title.includes('等待从机 peer-checking 响应超时（4s）'));
  const failedOption = [...select.options].find(option => option.value === 'nd-failed');
  record('check-failed 仍显示验证失败且不附最近错误详情',
    failedOption.textContent.includes('验证失败')
    && !failedOption.title.includes('最近错误'));
  select.value = 'nd-checking';
  record('主状态标签 checking 为正在验证（自动重试）',
    relayVisibleState(status) === '正在验证（自动重试）');
  record('当前生效区展示重试次数与最近错误',
    $('relay-effective').textContent.includes('正在验证（自动重试）')
    && $('relay-effective').textContent.includes('第 2 次重试')
    && $('relay-effective').textContent.includes('最近错误：等待从机 peer-checking 响应超时（4s）'));
  record('状态栏同样展示最近错误',
    $('relay-state').textContent.includes('正在验证（自动重试）')
    && $('relay-state').textContent.includes('最近错误'));
  select.value = 'nd-failed';
  record('主状态标签 check-failed 为验证失败',
    relayVisibleState(status) === '验证失败');
  select.value = 'nd-checking';
  return {ok: results.every(item => item.ok), results};
})()
"""


def run():
    if os.name != 'nt':
        return None
    import server as srv
    edge = base._edge_executable()
    if not edge:
        raise RuntimeError('Edge不可用')
    with tempfile.TemporaryDirectory(prefix='DevMux-status-ui-') as folder:
        directory = Path(folder)
        share = directory / 'share'
        share.mkdir()
        config = directory / 'local' / 'relay.json'
        config.parent.mkdir()
        relay_app.save_config(
            str(config),
            relay_app.RelayConfig(root=str(share), enabled=True, role='master',
                                  peerId='status-ui', nodeId='node-status-ui'))
        process = httpd = manager = thread = None
        old_ports = (srv.HTTP_PORT, srv.WS_PORT, srv._WS_PORT, srv.LOCAL_DEVICES_ENABLED)
        try:
            with patch.dict(os.environ, {
                'RELAY_CONFIG': str(config),
                'ADB_AGENT_RUNTIME_DIR': str(directory / 'runtime'),
            }), patch.object(srv, 'ADBWorker', base._FakeWorker), \
                    patch.object(srv, 'get_all_devices', lambda: []):
                srv.LOCAL_DEVICES_ENABLED = False
                srv.HTTP_PORT = base._free_port(18490)
                srv.WS_PORT = base._free_port(18590)
                srv._WS_PORT = srv.WS_PORT
                httpd = srv.start_http_server()
                manager = srv.ManagerServer()
                manager.plugin_updater.check = lambda force=False: {
                    'updates': [], 'blocked': [], 'checkedAt': None, 'source': None}
                ready = threading.Event()

                def serve():
                    async def loop():
                        task = asyncio.create_task(manager.run())
                        while not getattr(manager, '_ws_port', None):
                            await asyncio.sleep(.01)
                        ready.set()
                        await task
                    asyncio.run(loop())

                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
                if not ready.wait(10):
                    raise RuntimeError('测试服务启动超时')
                url = f'http://127.0.0.1:{httpd.server_address[1]}/?_t=status-ui'
                process = EdgeSession.start(edge, [
                    '--headless=old', '--no-first-run', '--no-default-browser-check',
                    '--remote-allow-origins=*', '--window-size=1200,800', url], directory / 'edge')
                target = process.wait_ready(20)
                result = base._cdp_eval(target, url, SCRIPT)
                for item in result['results']:
                    print(f'  [{"PASS" if item["ok"] else "FAIL"}] {item["name"]}')
                assert result['ok'], result
                return True
        finally:
            if manager:
                manager.stop()
            if thread:
                thread.join(timeout=10)
            if process:
                process.close()
            profile = (directory / 'edge').resolve()
            assert profile.parent == directory.resolve() and directory.name.startswith('DevMux-status-ui-')
            if profile.exists():
                account = os.environ['USERDOMAIN'] + '\\' + os.environ['USERNAME']
                subprocess.run(['icacls', str(profile), '/grant', account + ':(OI)(CI)F', '/T', '/C'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW, check=True)
            for attempt in range(30):
                try:
                    shutil.rmtree(directory / 'edge')
                    break
                except FileNotFoundError:
                    break
                except PermissionError:
                    if attempt == 29:
                        raise
                    time.sleep(.1)
            if httpd:
                httpd.shutdown()
                httpd.server_close()
            srv.HTTP_PORT, srv.WS_PORT, srv._WS_PORT, srv.LOCAL_DEVICES_ENABLED = old_ports


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
