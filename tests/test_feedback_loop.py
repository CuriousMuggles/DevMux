"""反馈闭环（阶段 2，AC6 的可验证部分）：通知历史 + 断线重连退避。

行为断言用 Node 跑真实模块：
  * notify.js 无 import，可直接按源码求值；
  * net.js 依赖 ./core.js，先把两个文件复制进临时目录再 import，
    这样相对导入能正常解析（不复制就得改写源码，反而测的不是真代码）。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / 'renderer'
NOTIFY = RENDERER / 'notify.js'
NET = RENDERER / 'net.js'
CORE = RENDERER / 'core.js'
STYLE = RENDERER / 'style.css'
PALETTE = RENDERER / 'command-palette.js'

NODE_SCENARIO = r"""
import fs from 'fs';
import path from 'path';
const load = async (file) => {
  const src = fs.readFileSync(file, 'utf8');
  return import('data:text/javascript;base64,' + Buffer.from(src).toString('base64'));
};
const notify = await load(process.argv[2]);
const net = await import('file:///' + process.argv[3].replace(/\\/g, '/'));
const out = {};

// 1) 历史上限裁剪：写 5 条、上限 3 -> 只留最新 3 条
const list = [];
for (let i = 0; i < 5; i += 1) {
  notify.pushNotificationHistory(list, { time: i, kind: 'info', title: 't' + i, body: 'b' + i }, 3);
}
out.trimmed = list.map(e => e.title);
out.limit = notify.HISTORY_LIMIT;

// 2) 默认上限（不传 limit）
const big = [];
for (let i = 0; i < 120; i += 1) notify.pushNotificationHistory(big, { time: i, kind: 'info', title: 't' + i, body: '' });
out.defaultLen = big.length;
out.defaultLast = big[big.length - 1].title;

// 3) 非数组/空条目不炸
out.guard = [notify.pushNotificationHistory(null, {title: 'x'}), notify.pushNotificationHistory([], null).length];

// 4) 取历史返回副本，外部改动不影响内部
const hist = notify.getNotificationHistory();
hist.push({ title: 'injected' });
out.copyIsolated = notify.getNotificationHistory().length === 0;

// 5) 重连退避：0.5s 起翻倍、30s 封顶
out.backoff = {
  first: net.nextBackoff(net.RECONNECT_MIN_MS),
  second: net.nextBackoff(1000),
  cap: net.nextBackoff(20000),
  atCap: net.nextBackoff(net.RECONNECT_MAX_MS),
  undef: net.nextBackoff(undefined),
  zero: net.nextBackoff(0),
  negative: net.nextBackoff(-5),
  min: net.RECONNECT_MIN_MS,
  max: net.RECONNECT_MAX_MS,
};
console.log(JSON.stringify(out));
"""


def _node():
    with tempfile.TemporaryDirectory(prefix='feedback-test-') as tmp:
        # net.js 用相对路径 import './core.js'，复制同目录再导入
        shutil.copy(CORE, Path(tmp) / 'core.js')
        shutil.copy(NET, Path(tmp) / 'net.js')
        driver = Path(tmp) / 'scenario.mjs'
        driver.write_text(NODE_SCENARIO, encoding='utf-8')
        res = subprocess.run(['node', str(driver), str(NOTIFY), str(Path(tmp) / 'net.js')],
                             capture_output=True, text=True, encoding='utf-8',
                             env={**os.environ, 'CODEBUDDY_SAFE_DELETE_ENABLED': '0'})
    if res.returncode != 0:
        raise RuntimeError(f'node 执行失败：{res.stderr.strip()[:800]}')
    return json.loads(res.stdout.strip().splitlines()[-1])


def run():
    ok = True

    def check(label, cond, detail=''):
        nonlocal ok
        print(f'  {"[OK]" if cond else "[FAIL]"} {label}{(" -> " + detail) if detail else ""}')
        if not cond:
            ok = False

    try:
        data = _node()
    except Exception as e:  # noqa: BLE001
        print(f'  [FAIL] 执行反馈模块失败：{e}')
        return False

    # 1) 通知历史
    check('历史上限裁剪（写 5 条、上限 3 -> 留最新 3 条）',
          data['trimmed'] == ['t2', 't3', 't4'], json.dumps(data['trimmed']))
    check('默认上限 100 条', data['limit'] == 100 and data['defaultLen'] == 100,
          f"limit={data['limit']} len={data['defaultLen']}")
    check('裁剪后保留的是最新一条', data['defaultLast'] == 't119', data['defaultLast'])
    check('非数组 / 空条目被忽略且不抛异常',
          data['guard'] == [None, 0], json.dumps(data['guard']))
    check('取历史返回副本（外部改动不影响内部）', data['copyIsolated'] is True)

    # 2) 重连退避
    b = data['backoff']
    check('退避区间 500ms..30s', b['min'] == 500 and b['max'] == 30000, f"{b['min']}..{b['max']}")
    check('首次退避 500 -> 1000', b['first'] == 1000, str(b['first']))
    check('退避连续翻倍 1000 -> 2000', b['second'] == 2000, str(b['second']))
    check('退避封顶 20000 -> 30000', b['cap'] == 30000, str(b['cap']))
    check('已在封顶值不再增长', b['atCap'] == 30000, str(b['atCap']))
    check('非法输入回落最小间隔（undefined/0/负数）',
          [b['undef'], b['zero'], b['negative']] == [1000, 1000, 1000],
          json.dumps([b['undef'], b['zero'], b['negative']]))

    # 3) 结构断言：历史在成功早退之前记录、通知中心接进角标与命令面板
    notify_src = NOTIFY.read_text(encoding='utf-8')
    net_src = NET.read_text(encoding='utf-8')
    style = STYLE.read_text(encoding='utf-8')
    palette_src = PALETTE.read_text(encoding='utf-8')
    push_at = notify_src.index('pushNotificationHistory(notificationHistory')
    success_at = notify_src.index("if (type === 'success') return;")
    check('成功类提示也进历史（先记历史、后早退）', push_at < success_at)
    check('通知中心可从角标打开', 'openNotificationCenter()' in notify_src.split('toastBadge.addEventListener')[0] + notify_src.split('toastBadge.addEventListener')[1][:120])
    check('命令面板提供「通知历史」动作', 'openNotificationCenter' in palette_src)
    check('重连使用退避而非固定间隔',
          'reconnectDelay = nextBackoff(reconnectDelay);' in net_src and '}, 2000);' not in net_src)
    check('连上后归零退避', 'reconnectDelay = RECONNECT_MIN_MS;' in net_src)
    check('通知中心样式走 token', '.nc-panel' in style and 'var(--z-notification)' in style)

    if ok:
        print('  [PASS] 通知历史 / 通知中心 / 重连退避全部通过')
    return ok


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
