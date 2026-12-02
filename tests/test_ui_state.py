"""UI 状态持久化与交互开关（AC7 ④⑤，D-3 / D-4 定稿项）。

④ D-3：layout / fontSize / cmdHistory 重载后从 localStorage 恢复、旧值缺失或损坏时
   逐项回落默认；紧凑态 compact / cmdOverride 不写盘（会话内记忆）。
⑤ D-4：DEVMUX_UI_COMPACT 默认启用新交互，精确 '0' 退回旧路径，未设置/非法值回落默认；
   server 把它注入页面（__UI_COMPACT__ -> '1'/'0'）。

实现方式：ui-state.js 是纯逻辑（storage 注入），用 Node 直接执行真实模块做行为断言，
不是源码 grep。开关的 server 侧用子进程设环境变量后导入 server 验证。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI_STATE = ROOT / 'renderer' / 'ui-state.js'

# Node 端场景：在真实模块上跑，输出 JSON 供 Python 断言。
NODE_SCENARIO = r"""
import fs from 'fs';
const src = fs.readFileSync(process.argv[1], 'utf8');
const mod = await import('data:text/javascript;base64,' + Buffer.from(src).toString('base64'));

const makeStore = () => {
  const m = new Map();
  return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), _map: m };
};
const out = {};

// 1) 无存储 -> 默认值
out.empty = mod.loadUiState(makeStore());

// 2) 保存后恢复（layout / fontSize / cmdHistory 三项）
const s1 = makeStore();
mod.saveUiState({ layout: 'vertical', fontSize: 16, cmdHistory: ['ls', 'pwd'] }, s1);
out.restored = mod.loadUiState(s1);

// 3) JSON 损坏 -> 全部回落默认，不抛异常
const s2 = makeStore();
s2.setItem(mod.UI_STATE_KEY, '{not json');
out.corrupt = mod.loadUiState(s2);

// 4) 字段非法 -> 逐项回落
const s3 = makeStore();
s3.setItem(mod.UI_STATE_KEY, JSON.stringify({ layout: 'bogus', fontSize: 99, cmdHistory: [1, 'ok'] }));
out.invalid = mod.loadUiState(s3);

// 5) 紧凑态 / cmdOverride 不写盘
const s4 = makeStore();
mod.saveUiState({ layout: 'grid', compact: true, cmdOverride: 'show', cmdHidden: true }, s4);
out.afterCompactPatch = JSON.parse(s4.getItem(mod.UI_STATE_KEY));

// 6) 命令历史：去重（立即取样）+ 上限 50（溢出单独测）
const s5 = makeStore();
mod.appendCmdHistory('a', s5);
mod.appendCmdHistory('a', s5);   // 连续重复不入库
mod.appendCmdHistory('b', s5);
const dedupHist = mod.loadCmdHistory(s5);
out.historyAfterDedup = dedupHist;
for (let i = 0; i < 60; i++) mod.appendCmdHistory('cmd' + i, s5);
const hist = mod.loadCmdHistory(s5);
out.historyLen = hist.length;
out.historyLast = hist[hist.length - 1];

// 7) 多终端共享同一份历史：先建终端各自 init，再交替 append，互不覆盖
const s6 = makeStore();
const termA = mod.loadCmdHistory(s6);
const termB = mod.loadCmdHistory(s6);
termA.push('fromA'); mod.saveUiState({ cmdHistory: termA }, s6);
const mergedB = mod.appendCmdHistory('fromB', s6);   // append 基于持久化源重建
out.crossTerminal = mergedB;

// 8) 开关语义：只有 '0' 关闭
out.compact = {
  zero: mod.isCompactEnabled('0'),
  one: mod.isCompactEnabled('1'),
  undef: mod.isCompactEnabled(undefined),
  empty: mod.isCompactEnabled(''),
  illegal: mod.isCompactEnabled('abc'),
  spaced: mod.isCompactEnabled(' 0 '),
};

console.log(JSON.stringify(out));
"""


def _node_scenario():
    res = subprocess.run(['node', '--input-type=module', '-e', NODE_SCENARIO, str(UI_STATE)],
                         capture_output=True, text=True, encoding='utf-8',
                         env={**os.environ, 'CODEBUDDY_SAFE_DELETE_ENABLED': '0'})
    if res.returncode != 0:
        raise RuntimeError(f'node 执行失败：{res.stderr.strip()[:800]}')
    return json.loads(res.stdout.strip().splitlines()[-1])


def _server_switch(value):
    """子进程设 DEVMUX_UI_COMPACT 后导入 server，返回 (UI_COMPACT, 注入字符)。"""
    env = {**os.environ, 'CODEBUDDY_SAFE_DELETE_ENABLED': '0'}
    if value is None:
        env.pop('DEVMUX_UI_COMPACT', None)
    else:
        env['DEVMUX_UI_COMPACT'] = value
    code = ('import server;'
            'print(repr(server.UI_COMPACT));'
            "print('1' if server.UI_COMPACT else '0')")
    res = subprocess.run([sys.executable, '-c', code], cwd=str(ROOT),
                         capture_output=True, text=True, encoding='utf-8', env=env)
    if res.returncode != 0:
        raise RuntimeError(f'server 导入失败：{res.stderr.strip()[:800]}')
    lines = [ln.strip() for ln in res.stdout.strip().splitlines() if ln.strip()]
    return lines[-2], lines[-1]


def run():
    ok = True
    try:
        data = _node_scenario()
    except Exception as e:  # noqa: BLE001
        print(f'  [FAIL] 执行 ui-state.js 失败：{e}')
        return False

    def check(label, cond, detail=''):
        nonlocal ok
        print(f'  {"[OK]" if cond else "[FAIL]"} {label}{(" -> " + detail) if detail else ""}')
        if not cond:
            ok = False

    # 1) 缺省回落
    check('旧值缺失 -> 默认 {grid,13,[]}',
          data['empty'] == {'layout': 'grid', 'fontSize': 13, 'cmdHistory': []},
          json.dumps(data['empty'], ensure_ascii=False))

    # 2) 保存后恢复
    check('layout/fontSize/命令历史重载后恢复',
          data['restored'] == {'layout': 'vertical', 'fontSize': 16, 'cmdHistory': ['ls', 'pwd']},
          json.dumps(data['restored'], ensure_ascii=False))

    # 3) 损坏 JSON
    check('损坏 JSON -> 回落默认且不抛异常',
          data['corrupt'] == {'layout': 'grid', 'fontSize': 13, 'cmdHistory': []},
          json.dumps(data['corrupt'], ensure_ascii=False))

    # 4) 字段非法逐项回落（layout 非法 -> grid；fontSize 99 -> 13；非字符串历史被过滤）
    check('非法字段逐项回落默认',
          data['invalid'] == {'layout': 'grid', 'fontSize': 13, 'cmdHistory': ['ok']},
          json.dumps(data['invalid'], ensure_ascii=False))

    # 5) 紧凑态 / cmdOverride 不写盘
    persisted = data['afterCompactPatch']
    check('紧凑态 compact / cmdOverride 不写盘',
          set(persisted) == {'layout', 'fontSize', 'cmdHistory'}
          and 'compact' not in persisted and 'cmdOverride' not in persisted,
          json.dumps(persisted, ensure_ascii=False))

    # 6) 历史去重 + 上限
    check('命令历史上限 50 条', data['historyLen'] == 50, str(data['historyLen']))
    check('连续重复不入库（a,a,b -> a,b）',
          data['historyAfterDedup'] == ['a', 'b'],
          json.dumps(data['historyAfterDedup'], ensure_ascii=False))
    check('历史取最新一条', data['historyLast'] == 'cmd59', data['historyLast'])

    # 7) 多终端共享历史不互相覆盖
    cross = data['crossTerminal']
    check('多终端交替写入不丢条目（fromA 与 fromB 都在）',
          'fromA' in cross and 'fromB' in cross, json.dumps(cross, ensure_ascii=False))

    # 8) 开关语义
    c = data['compact']
    check("DEVMUX_UI_COMPACT='0' -> 关闭", c['zero'] is False)
    check("'1' -> 启用", c['one'] is True)
    check('未设置 -> 启用（默认）', c['undef'] is True)
    check('空串 -> 启用（非法回落）', c['empty'] is True)
    check("'abc' -> 启用（非法回落）", c['illegal'] is True)
    check("' 0 '（带空白）-> 关闭", c['spaced'] is False)

    # 9) server 注入链路：环境变量 -> UI_COMPACT -> '1'/'0'
    for raw, want_bool, want_char, label in (
        ('0', 'False', '0', "DEVMUX_UI_COMPACT=0"),
        ('1', 'True', '1', 'DEVMUX_UI_COMPACT=1'),
        (None, 'True', '1', '未设置'),
        ('abc', 'True', '1', '非法值 abc'),
    ):
        try:
            got_bool, got_char = _server_switch(raw)
        except Exception as e:  # noqa: BLE001
            print(f'  [FAIL] {label}: {e}')
            ok = False
            continue
        check(f'{label} -> server.UI_COMPACT={want_bool}，注入 {want_char}',
              got_bool == want_bool and got_char == want_char,
              f'{got_bool}/{got_char}')

    # 10) 占位符与接入点存在（结构断言，行为在阶段 5 的 e2e 覆盖）
    index_html = (ROOT / 'renderer' / 'index.html').read_text(encoding='utf-8')
    server_py = (ROOT / 'server.py').read_text(encoding='utf-8')
    app_js = (ROOT / 'renderer' / 'app.js').read_text(encoding='utf-8')
    term_js = (ROOT / 'renderer' / 'terminal.js').read_text(encoding='utf-8')
    check('index.html 含 __UI_COMPACT__ 占位符', '__UI_COMPACT__' in index_html)
    check('server.py 用 UI_COMPACT 替换占位符',
          "replace('__UI_COMPACT__'" in server_py)
    check('app.js 把开关写入 state.uiCompact',
          'state.uiCompact = isCompactEnabled(' in app_js)
    check('紧凑模式启用对应的布局样式',
          "document.body.classList.toggle('ui-compact', state.uiCompact)" in app_js)
    check('setLayout 写盘 layout', 'saveUiState({ layout })' in term_js)
    check('字号变更写盘 fontSize', 'saveUiState({ fontSize: v })' in term_js)
    check('命令历史初始化与写盘已接入',
          'loadCmdHistory()' in term_js and 'appendCmdHistory(text)' in term_js)

    if ok:
        print('  [PASS] AC7 ④⑤（D-3 持久化 / D-4 开关）全部通过')
    return ok


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
