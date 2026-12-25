"""弹窗与子窗口统一（阶段 3，AC3）。

断言三件事：
  1. 8 个主弹窗 + JS 生成的弹窗都带 .dm-dialog 外壳类；
  2. 外壳与标题规格来自 token，不再有各弹窗自说自话的字号/底色；
  3. 蓝灰、GitHub 配色、成功绿、primary 字色都收敛到 token，源文件里不留裸值。
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
R = ROOT / 'renderer'

TOKEN_BLOCK = re.compile(r'/\* >>> DM TOKENS BEGIN.*?DM TOKENS END <<< \*/', re.S)

# index.html 里静态声明的 8 个主弹窗（含广播输入）
STATIC_DIALOGS = 8
# JS 里生成的弹窗（关于 / 快捷指令编辑 ×3 处 / 行内编辑 / 串口快捷指令编辑 / 更新说明）
JS_DIALOG_FILES = ('terminal.js', 'serial-shortcuts.js', 'update.js')


def css_without_tokens(path):
    return TOKEN_BLOCK.sub('', path.read_text(encoding='utf-8'))


def run():
    ok = True

    def check(label, cond, detail=''):
        nonlocal ok
        print(f'  {"[OK]" if cond else "[FAIL]"} {label}{(" -> " + detail) if detail else ""}')
        if not cond:
            ok = False

    index = (R / 'index.html').read_text(encoding='utf-8')
    style = (R / 'style.css').read_text(encoding='utf-8')

    # 1) 外壳类覆盖
    static_count = index.count('class="dm-dialog')
    check(f'index.html 的 {STATIC_DIALOGS} 个主弹窗都带 .dm-dialog', static_count == STATIC_DIALOGS,
          f'{static_count} 处')
    js_hits = {}
    for name in JS_DIALOG_FILES:
        text = (R / name).read_text(encoding='utf-8')
        js_hits[name] = len(re.findall(r'class="dm-dialog|className = \'dm-dialog', text))
    check('JS 生成的弹窗也带 .dm-dialog（关于/快捷指令编辑/行内编辑/更新说明）',
          sum(js_hits.values()) == 6, json_detail(js_hits))

    # 2) 外壳规格走 token
    check('.dm-dialog 外壳存在并读 token',
          re.search(r'\.dm-dialog\s*\{[^}]*background:\s*var\(--bg-panel\)', style) is not None
          and re.search(r'\.dm-dialog\s*\{[^}]*border-radius:\s*var\(--radius-lg\)', style) is not None
          and re.search(r'\.dm-dialog\s*\{[^}]*box-shadow:\s*var\(--shadow-menu\)', style) is not None)
    h3 = re.search(r'\.dm-dialog h3\s*\{([^}]*)\}', style)
    check('弹窗标题统一为 --fs-lg', h3 is not None and 'var(--fs-lg)' in h3.group(1),
          h3.group(1).replace('\n', ' ') if h3 else '未找到')
    check('插件管理弹窗标题不再用 --fs-xl（跟随统一规格）',
          '.plugin-dialog .diagnostic-header h3{font-size:var(--fs-lg)' in (R / 'plugins.css').read_text(encoding='utf-8'))

    # 3) 蓝灰 / GitHub / 成功绿 / primary 字色：裸值清零
    leftovers = {}
    for name in ('style.css', 'tool-floating-window.css', 'update.css', 'plugins.css'):
        text = css_without_tokens(R / name)
        found = sorted(set(re.findall(r'#(?:223044|4d6077|425469|79c0ff|3fb950|388bfd|51cd80|94d88f|e67a94|e5534b|7fa4ea)\b',
                                       text, re.I)))
        if found:
            leftovers[name] = found
    check('主界面/子窗口样式里蓝灰与配色裸值清零', not leftovers, json_detail(leftovers))

    plugins = (R / 'plugins.css').read_text(encoding='utf-8')
    check('primary 按钮字色统一为 --on-accent',
          'color:var(--on-accent)' in plugins and 'color:white' not in plugins and 'color: #fff' not in plugins)
    check('成功态颜色统一走 --success',
          'var(--success)' in plugins and 'var(--success)' in (R / 'style.css').read_text(encoding='utf-8'))

    # 4) 等宽字体栈只有 token（不允许再出现裸 monospace）
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from plugin_sources import all_plugin_dirs
    plugin_css = []
    for directory in all_plugin_dirs().values():
        plugin_css += sorted(directory.glob('*.css'))
    bad_stacks = []
    for path in sorted(R.glob('*.css')) + plugin_css:
        text = css_without_tokens(path)
        for value in re.findall(r'font-family:\s*([^;}]+)', text):
            value = value.strip()
            if value in ('inherit', 'var(--font-ui)', 'var(--font-mono)'):
                continue
            bad_stacks.append(f'{path.name}: {value}')
    check('所有样式表只用 --font-ui / --font-mono / inherit', not bad_stacks,
          '; '.join(bad_stacks[:3]))

    if ok:
        print('  [PASS] 弹窗统一模板与配色归一全部通过')
    return ok


def json_detail(mapping):
    from json import dumps
    return dumps(mapping, ensure_ascii=False)


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
