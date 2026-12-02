"""窄窗口布局核对（阶段 2 DoD-3）：600px / 680px 下不留横向溢出。

做法：起真实静态服务，用一个只放样式的探针页（树结构与主界面一致）在真实 Edge 里
按两个视口宽度量几何。不依赖设备与后端，避免「没插设备就什么都不测」。
"""
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.test_relay_row_layout import _edge_executable, _free_port, _start_edge  # noqa: E402

PROBE = ROOT / 'renderer' / '__probe-layout.html'
WIDTHS = (600, 680)

HARNESS = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<link rel="stylesheet" href="style.css">
</head><body>
<div class="tab-bar"><div class="tab active">窗口</div><div class="tab">设置</div></div>
<div class="device-bar"><div class="device-bar-label">设备:</div>
  <div class="device-tabs"><div class="device-tab active"><span class="dot"></span>设备一</div>
  <div class="device-tab"><span class="dot"></span>设备二</div></div></div>
<div id="content-area">
  <div id="panel-terminal" class="content-panel active">
    <div class="layout-toolbar">
      <div class="layout-segment" role="group" aria-label="终端布局">
        <button class="layout-btn active">网格</button><button class="layout-btn">水平</button>
        <button class="layout-btn">垂直</button><button class="layout-btn">单屏</button>
      </div>
      <span class="layout-status">4 台设备</span>
    </div>
    <div id="terminal-container" class="terminal-container layout-grid device-count-4">
%PANELS%
    </div>
    <div id="terminal-empty-state" class="empty-state" hidden>
      <div class="empty-state-title">还没有终端</div>
      <div class="empty-state-desc">连接设备后自动出现。</div>
    </div>
  </div>
</div>
<div id="status-bar"><span>4 台设备</span><span>布局: 网格</span></div>
</body></html>
"""

PANEL = """      <div class="terminal-panel">
        <div class="terminal-panel-header"><span class="header-title">设备 %N</span>
          <button class="header-btn">↗</button><button class="header-btn close">✕</button></div>
        <div class="terminal-cell">
          <div class="terminal-xterm">输出</div>
          <div class="cell-toolbar-handle"></div>
          <div class="cell-toolbar"><div class="cell-toolbar-row"><button class="file-op-btn">↑</button></div></div>
          <div class="terminal-cmd-input"><textarea class="terminal-cmd-textarea" rows="1">ls -la</textarea></div>
        </div>
      </div>"""

MEASURE = r"""
(() => {
  const doc = document.documentElement;
  const box = document.getElementById('terminal-container');
  const panels = [...document.querySelectorAll('#terminal-container .terminal-panel')];
  const boxRect = box.getBoundingClientRect();
  const style = getComputedStyle(box);
  const innerLeft = boxRect.left + parseFloat(style.paddingLeft);
  const innerRight = boxRect.right - parseFloat(style.paddingRight);
  const rows = new Set();
  const rects = panels.map(p => {
    const r = p.getBoundingClientRect();
    rows.add(Math.round(r.top));
    return { left: +r.left.toFixed(2), right: +r.right.toFixed(2), top: +r.top.toFixed(2), width: +r.width.toFixed(2) };
  });
  return {
    docOverflow: doc.scrollWidth - doc.clientWidth,
    boxOverflow: box.scrollWidth - box.clientWidth,
    innerLeft: +innerLeft.toFixed(2),
    innerRight: +innerRight.toFixed(2),
    rows: rows.size,
    rects,
  };
})()
"""


def _evaluate(ws, number, expression):
    ws.send(json.dumps({'id': number, 'method': 'Runtime.evaluate',
                        'params': {'expression': expression, 'returnByValue': True,
                                   'awaitPromise': True}}))
    while True:
        reply = json.loads(ws.recv(timeout=20))
        if reply.get('id') == number:
            result = reply['result']
            if result.get('exceptionDetails'):
                raise AssertionError(result['exceptionDetails'])
            return result['result'].get('value')


def run():
    import server
    from websockets.sync.client import connect

    ok = True

    def check(label, cond, detail=''):
        nonlocal ok
        print(f'  {"[OK]" if cond else "[FAIL]"} {label}{(" -> " + detail) if detail else ""}')
        if not cond:
            ok = False

    panels = '\n'.join(PANEL.replace('%N', str(i + 1)) for i in range(4))
    PROBE.write_text(HARNESS.replace('%PANELS%', panels), encoding='utf-8')

    old_port = server.HTTP_PORT
    server.HTTP_PORT = _free_port()
    httpd = edge = None
    try:
        httpd = server.start_http_server()
        port = httpd.server_address[1]
        with tempfile.TemporaryDirectory(prefix='layout-probe-', ignore_cleanup_errors=True) as profile:
            edge = _start_edge(_edge_executable(), profile, 0, f'http://127.0.0.1:{port}/__probe-layout.html')
            with connect(edge.wait_ready(25), proxy=None) as ws:
                number = 0
                for _ in range(80):
                    number += 1
                    if _evaluate(ws, number, "document.querySelectorAll('#terminal-container .terminal-panel').length === 4"):
                        break
                    time.sleep(0.1)
                for width in WIDTHS:
                    number += 1
                    ws.send(json.dumps({'id': number, 'method': 'Emulation.setDeviceMetricsOverride',
                                        'params': {'width': width, 'height': 800,
                                                   'deviceScaleFactor': 1, 'mobile': False}}))
                    while json.loads(ws.recv(timeout=20)).get('id') != number:
                        pass
                    number += 1
                    data = _evaluate(ws, number, MEASURE)
                    time.sleep(0.2)
                    number += 1
                    data = _evaluate(ws, number, MEASURE)

                    print(f'  [{width}px] 行数 {data["rows"]}  文档溢出 {data["docOverflow"]}  '
                          f'容器溢出 {data["boxOverflow"]}  面板宽 {[r["width"] for r in data["rects"]]}')
                    check(f'{width}px 文档无横向溢出', data['docOverflow'] <= 0, str(data['docOverflow']))
                    check(f'{width}px 终端容器无横向溢出', data['boxOverflow'] <= 0, str(data['boxOverflow']))
                    check(f'{width}px 4 个终端排成 2 行', data['rows'] == 2, str(data['rows']))
                    # 每行两个：按 top 分组，每行内 left 递增且右边界不越过容器内容区
                    by_row = {}
                    for rect in data['rects']:
                        by_row.setdefault(rect['top'], []).append(rect)
                    per_row_ok = all(len(items) == 2 for items in by_row.values())
                    check(f'{width}px 每行恰好 2 个终端', per_row_ok,
                          ','.join(str(len(v)) for v in by_row.values()))
                    inside = all(rect['right'] <= data['innerRight'] + 0.5 for rect in data['rects'])
                    check(f'{width}px 面板不越过容器右边界', inside,
                          f"最右 {max(r['right'] for r in data['rects'])} / 允许 {data['innerRight']}")
                    gaps = []
                    for items in by_row.values():
                        if len(items) < 2:
                            continue
                        items.sort(key=lambda r: r['left'])
                        gaps.append(round(items[1]['left'] - items[0]['right'], 2))
                    check(f'{width}px 同一行两卡之间留缝 8px', all(abs(g - 8) < 0.6 for g in gaps),
                          json.dumps(gaps))
            edge.close()
            edge = None
            time.sleep(1)
    finally:
        if PROBE.exists():
            PROBE.unlink()
        if edge:
            edge.close()
        if httpd:
            httpd.shutdown()
            httpd.server_close()
        server.HTTP_PORT = old_port

    if ok:
        print('  [PASS] 600px / 680px 无横向溢出，卡片留缝一致')
    return ok


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
