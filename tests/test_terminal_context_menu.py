"""终端右键菜单与粘贴三判定（阶段 5，ADR-3 / ADR-5，AC4 的可验证部分）。

两层断言：
  * 纯逻辑层用 Node 直接跑真实的 terminal-menu-core.js，验证三判定与菜单结构；
  * 结构层校验右键路径（Ctrl+右键直达粘贴 / 旧开关回退 / 紧凑弹菜单）、
    「剪贴板内容 == 选中文本 → 禁用且点击无终端写入」的防误发链路，
    以及镜像窗（desktop-terminal.js）同一套判定。
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / 'renderer' / 'terminal-menu-core.js'
TERMINAL = ROOT / 'renderer' / 'terminal.js'
DESKTOP = ROOT / 'renderer' / 'desktop-terminal.js'
STYLE = ROOT / 'renderer' / 'style.css'

NODE_SCENARIO = r"""
import fs from 'fs';
const src = fs.readFileSync(process.argv[2], 'utf8');
const mod = await import('data:text/javascript;base64,' + Buffer.from(src).toString('base64'));
const out = {};
out.guard = {
  empty: mod.pasteGuard({clipboardText: '', selectionText: '', disableStdin: false}),
  blank: mod.pasteGuard({clipboardText: '   ', selectionText: '', disableStdin: false}),
  disabled: mod.pasteGuard({clipboardText: 'ls', selectionText: '', disableStdin: true}),
  selfPaste: mod.pasteGuard({clipboardText: 'ls -l', selectionText: 'ls -l', disableStdin: false}),
  explicitSelfPaste: mod.pasteGuard({clipboardText: 'ls -l', selectionText: 'ls -l', allowSelected: true}),
  explicitReadonly: mod.pasteGuard({clipboardText: 'ls -l', selectionText: 'ls -l', disableStdin: true, allowSelected: true}),
  explicitEmpty: mod.pasteGuard({clipboardText: '', allowSelected: true}),
  selfPasteEmptySel: mod.pasteGuard({clipboardText: 'ls -l', selectionText: '', disableStdin: false}),
  ok: mod.pasteGuard({clipboardText: 'ls -l', selectionText: 'ps', disableStdin: false}),
  missing: mod.pasteGuard({}),
};
out.items = mod.menuItems({paste: {enabled: false, reason: 'x'}, cmdVisible: true});
out.itemsHidden = mod.menuItems({paste: {enabled: true, reason: ''}, cmdVisible: false});
out.containers = Object.fromEntries(mod.TERMINAL_TOOLS.map(t => [t.id, t.container]));
console.log(JSON.stringify(out));
"""


def _node():
    with tempfile.TemporaryDirectory(prefix='menu-test-') as tmp:
        driver = Path(tmp) / 'scenario.mjs'
        driver.write_text(NODE_SCENARIO, encoding='utf-8')
        res = subprocess.run(['node', str(driver), str(CORE)],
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

    core = _node()
    guard = core['guard']
    check('空剪贴板禁用', guard['empty']['enabled'] is False and '剪贴板' in guard['empty']['reason'])
    check('纯空白剪贴板禁用', guard['blank']['enabled'] is False)
    check('只读/无控制权禁用', guard['disabled']['enabled'] is False and '输入' in guard['disabled']['reason'])
    check('剪贴板 == 选中文本禁用（防误发）',
          guard['selfPaste']['enabled'] is False and '误发' in guard['selfPaste']['reason'])
    check('菜单可粘贴当前选区复制的内容', guard['explicitSelfPaste']['enabled'] is True)
    check('菜单仍拦截只读和空剪贴板', not guard['explicitReadonly']['enabled'] and not guard['explicitEmpty']['enabled'])
    check('选中文本为空时正常粘贴', guard['selfPasteEmptySel']['enabled'] is True)
    check('普通粘贴放行', guard['ok']['enabled'] is True)
    check('缺参安全回落为禁用', guard['missing']['enabled'] is False)

    items = core['items']
    check('粘贴项置顶', items[0]['id'] == 'paste')
    check('粘贴禁用态进菜单结构', items[0]['enabled'] is False and items[0]['reason'] == 'x')
    check('命令行开关随状态换标题',
          items[1]['id'] == 'toggle-cmd' and '隐藏' in items[1]['title']
          and core['itemsHidden'][1]['title'].startswith('显示'))
    check('五个工具项齐全且分容器',
          [i['id'] for i in items[2:]] == ['tool-' + t for t in ('upload', 'download', 'edit', 'log', 'shortcuts')]
          and core['containers'] == {'upload': 'dialog', 'download': 'dialog', 'edit': 'dialog',
                                     'log': 'popover', 'shortcuts': 'popover'})

    terminal = TERMINAL.read_text(encoding='utf-8')
    # 防误发链路：三判定不通过时必须先返回，不能走到写入。
    guard_pos = terminal.index('export async function pasteIntoTerminal')
    block = terminal[guard_pos:guard_pos + 1200]
    check('粘贴入口先判定后写入',
          'if (!guard.enabled)' in block and block.index('if (!guard.enabled)') < block.index('term.paste'),
          'disabled 时只提示不写入')
    check('Ctrl+右键直达粘贴（同样过三判定）', 'if (e.ctrlKey || !state.uiCompact)' in terminal
          and 'await pasteIntoTerminal(key, term)' in terminal)
    check('紧凑模式右键弹菜单', 'openTerminalContextMenu({ x: e.clientX, y: e.clientY, key, term })' in terminal)
    check('选中文本自动复制保持不变',
          'term.onSelectionChange' in terminal and 'suppressSelectionCopy' in terminal
          and 'copyTextToClipboard(sel)' in terminal)
    shared = (ROOT / 'renderer/terminal-context-menu.js').read_text(encoding='utf-8')
    check('粘贴项先渲染占位、读到剪贴板后按三判定改状态',
          "const paste = { enabled: false, reason: '正在读取剪贴板…' }" in terminal
          and 'readPaste: () => readPasteGuard(term, pasteOptions)' in terminal
          and 'readPaste().then' in shared
          and 'applyMenuItem(paste, guard)' in shared)
    check('设备菜单工具项按可用性过滤',
          'TERMINAL_TOOLS.filter(tool =>' in terminal and 'TOOL_KINDS[tool.id]' in terminal)
    check('菜单可关闭（Escape / 点击别处 / 重开前先关）',
          'closeTerminalContextMenu' in shared and "event.key === 'Escape'" in shared
          and "removeEventListener('mousedown', dismissContextMenu, true)" in shared)

    desktop = DESKTOP.read_text(encoding='utf-8')
    check('镜像窗粘贴同一套三判定（含选中文本比对）',
          'pasteGuard({ clipboardText, selectionText: term.getSelection()' in desktop
          and 'disableStdin: term.options.disableStdin' in desktop)
    check('镜像窗只在判定允许时写入', 'if (guard.enabled) term.paste(guard.clipboardText)' in desktop)
    check('主窗口和独立窗口的菜单都允许粘贴选区',
          'activate: () => paste(pasteOptions)' in desktop
          and 'pasteIntoTerminal(key, term, pasteOptions)' in terminal
          and all('const pasteOptions = { allowSelected: true };' in source for source in (terminal, desktop)))
    check('停靠和独立串口使用同一工具菜单',
          'serialToolbarMenuItems(t.panel)' in terminal and 'serialToolbarMenuItems(panel)' in desktop)
    check('菜单点击重新核对控件状态和动作名称',
          'control.isConnected && !control.disabled && control.title === title' in shared)

    style = STYLE.read_text(encoding='utf-8')
    check('菜单样式走 token 面板表面',
          '.terminal-context-menu' in style and 'var(--bg-panel)' in style and 'var(--shadow-menu)' in style)
    check('禁用项置灰不可误点', '.terminal-context-item.disabled' in style)
    return ok


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
