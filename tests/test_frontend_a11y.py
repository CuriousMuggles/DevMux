"""可访问性基线（阶段 2，AC7 的 P0 部分）：焦点可见、减少动效、对话框语义。

这里只做静态断言：焦点环与动效抑制属于「样式表里是否存在且不被覆盖」的问题，
浏览器内的键盘行为由阶段 2 的 e2e（tests/test_ui_e2e.py）覆盖。
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STYLE = ROOT / 'renderer' / 'style.css'
INDEX = ROOT / 'renderer' / 'index.html'
PALETTE = ROOT / 'renderer' / 'command-palette.js'
NOTIFY = ROOT / 'renderer' / 'notify.js'

P0_BANNER = 'P0 可访问性（阶段 1）'
COMMENT = re.compile(r'/\*.*?\*/', re.S)
RULE = re.compile(r'([^{}]+)\{([^{}]*)\}')


def rules(text):
    """剥掉注释后按规则块切分，返回 [(选择器, 声明体)]。"""
    return [(sel.strip(), body) for sel, body in RULE.findall(COMMENT.sub('', text))]


def run():
    ok = True

    def check(label, cond, detail=''):
        nonlocal ok
        print(f'  {"[OK]" if cond else "[FAIL]"} {label}{(" -> " + detail) if detail else ""}')
        if not cond:
            ok = False

    style = STYLE.read_text(encoding='utf-8')
    index = INDEX.read_text(encoding='utf-8')
    palette = PALETTE.read_text(encoding='utf-8')
    notify = NOTIFY.read_text(encoding='utf-8')

    # 1) 焦点环存在且用的是 token 色
    check('存在 :focus-visible 焦点环规则',
          re.search(r':focus-visible\s*\{\s*outline:\s*2px solid var\(--accent\)', style) is not None)

    # 2) 焦点环不被其它 outline:none 覆盖：P0 块之后只允许 :not(:focus-visible) 这种写法。
    banner_at = style.find(P0_BANNER)
    check('P0 块存在', banner_at > 0, f'位置 {banner_at}')
    before, after = style[:banner_at], style[banner_at:]
    check('主线样式里的 outline:none 全部在 P0 块之前', 'outline: none' in before)

    bad = [sel for sel, body in rules(after)
           if re.search(r'outline:\s*none', body) and ':not(:focus-visible)' not in sel]
    check('P0 块之后没有会盖掉焦点环的 outline:none', not bad, '; '.join(bad[:3]))

    # 3) 减少动效
    check('存在 prefers-reduced-motion 抑制块',
          '@media (prefers-reduced-motion: reduce)' in style)
    check('抑制块把动画与过渡压到 0.01ms',
          'animation-duration: 0.01ms !important' in style
          and 'transition-duration: 0.01ms !important' in style)

    # 4) 命令面板与通知中心的对话框语义
    check('命令面板：role=dialog + aria-modal + aria-label',
          "setAttribute('role', 'dialog')" in palette
          and 'aria-modal' in palette and 'aria-label' in palette)
    check('命令面板：列表项带 role=option 与 aria-selected',
          "setAttribute('role', 'option')" in palette and 'aria-selected' in palette)
    check('通知中心：role=dialog + aria-label',
          'role="dialog"' in notify and 'aria-label="通知历史"' in notify)
    check('通知中心按钮声明 type=button',
          notify.count('type=\\"button\\"') + notify.count('type="button"') >= 2)

    # 5) 主界面语义
    check('页面声明语言', '<html lang="zh-CN">' in index)
    check('布局分段控件有分组语义',
          'class="layout-segment" role="group" aria-label="终端布局"' in index)
    check('空状态节点存在且默认隐藏',
          'id="terminal-empty-state"' in index and 'class="empty-state" hidden' in index)

    # 6) 新组件不自造焦点死角：命令面板输入框必须保留可见焦点
    cp_rules = [body for sel, body in rules(after) if '.cp-input' in sel]
    check('命令面板输入框没有 outline:none',
          bool(cp_rules) and all('outline: none' not in body for body in cp_rules),
          f'{len(cp_rules)} 条规则')

    if ok:
        print('  [PASS] 可访问性基线（焦点环 / 减少动效 / 对话框语义）全部通过')
    return ok


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
