#!/usr/bin/env python3
"""DevMux 前端设计 token 单源工具。

`renderer/tokens.json` 是唯一真源；本脚本负责：

  --generate          从 tokens.json 生成 renderer/style.css 与 plugin_sdk/ui.css
                      的 :root 块（两份键值逐一相等，均为字面量，不跨文档依赖）
  --check             校验两份 :root 与 tokens.json 一致、旧变量名无缺失、
                      契约值未漂移、ui.css 无 @import / 外部 url() / devmux: 残留。
                      任一不满足 -> 打印差异并非零退出（fail-closed）
  --migrate           一次性值收敛：把 9 个 CSS 里的字号 / 圆角 / 字重 /
                      字体栈 / 主题色裸值替换成 var() 引用（幂等，跳过 :root 块）
  --snapshot-legacy   在 generate 之前捕获两份 CSS 与 tokens.json 的改造前原文，
                      存入 renderer/tokens.legacy.json，供回退实测
  --restore-legacy    用 legacy 快照把两份 CSS 与 tokens.json 整体写回改造前状态
                      （文件级时光机：快照之后对这两份 CSS 的任何后续手工改动
                      也会被一并抹掉，回退后需重新 migrate + generate 再补新改动）

约定：
  * 仓库内 CSS 为 CRLF。本脚本按字节读写，只在生成块内部使用与文件一致的换行。
  * :root 块用 DM TOKENS BEGIN/END 注释包围，migrate 不触碰块内内容。
  * 变量名只增不减、不重命名（插件 SDK 公开契约）。
  * --bg-dark 恒为 #1e1e2e（mijia 断言 + 契约）；深底用新增 --bg-canvas。
"""
import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOKENS_PATH = ROOT / 'renderer' / 'tokens.json'
LEGACY_PATH = ROOT / 'renderer' / 'tokens.legacy.json'
STYLE_PATH = ROOT / 'renderer' / 'style.css'
UI_PATH = ROOT / 'plugin_sdk' / 'ui.css'
CSS_GLOBS = ('renderer/*.css', 'plugin_sdk/*.css')

BEGIN = '/* >>> DM TOKENS BEGIN - 由 tools/frontend_tokens.py 从 renderer/tokens.json 生成，勿手改 <<< */'
END = '/* >>> DM TOKENS END <<< */'

# HEAD 版本两份 :root 里的变量名并集（26 个）。生成后必须全部仍然存在。
LEGACY_VARS = {
    '--bg-dark', '--bg-panel', '--bg-toolbar', '--bg-input', '--border',
    '--text', '--text-dim', '--accent', '--accent-bg', '--warn', '--error',
    '--success', '--tab-height', '--device-bar-height', '--toolbar-height',
    '--status-height', '--dmp-radius', '--dmp-gap',
    '--z-cell-handle', '--z-cell-menu', '--z-diagnostic', '--z-overlay',
    '--z-popup', '--z-inline-editor', '--z-terminal-find', '--z-column-overlay',
}
# 契约值：不可漂移
FROZEN_VALUES = {'--bg-dark': '#1e1e2e'}

# ---------------------------------------------------------------------------
# 值收敛映射（--migrate 用）。就近映射到 5 档主尺度；装饰性尺寸用具名 token 保真。
# 功能性圆角（圆形 / 胶囊 / 无圆角）单列具名 token，常规圆角收敛到 4/8 两档。
# ---------------------------------------------------------------------------
FONT_SIZE_MAP = {
    '9px': '--fs-micro', '10px': '--fs-micro',
    '11px': '--fs-xs', '11.5px': '--fs-sm',
    '12px': '--fs-sm', '12.5px': '--fs-md',
    '13px': '--fs-md', '14px': '--fs-lg',
    '15px': '--fs-lg', '16px': '--fs-lg',
    '17px': '--fs-xl', '18px': '--fs-xl', '20px': '--fs-xl',
    '26px': '--fs-display', '30px': '--fs-icon', '40px': '--fs-hero',
}
RADIUS_MAP = {
    '0': '--radius-none', '2px': '--radius-sm', '3px': '--radius-sm',
    '4px': '--radius-sm', '5px': '--radius-sm', '6px': '--radius-sm',
    '7px': '--radius-lg', '8px': '--radius-lg', '9px': '--radius-lg',
    '10px': '--radius-lg', '14px': '--radius-lg', '20px': '--radius-capsule',
    '50%': '--radius-pill',
}
WEIGHT_MAP = {'400': '--fw-normal', '500': '--fw-strong', '600': '--fw-strong', 'bold': '--fw-strong'}
FONT_STACK_MAP = {
    "'Segoe UI', 'Microsoft YaHei', sans-serif": '--font-ui',
    "'Segoe UI','Microsoft YaHei',sans-serif": '--font-ui',
    "'Cascadia Code', 'Consolas', monospace": '--font-mono',
    "'Cascadia Code','Consolas',monospace": '--font-mono',
    "'Cascadia Code', 'Fira Code', 'Consolas', monospace": '--font-mono',
    "'Cascadia Code','Fira Code','Consolas',monospace": '--font-mono',
    "'Consolas', 'Microsoft YaHei', monospace": '--font-mono',
    "'Consolas','Microsoft YaHei',monospace": '--font-mono',
    'Consolas,monospace': '--font-mono',
    'Consolas, monospace': '--font-mono',
    'monospace': '--font-mono',
}
# 主题色裸值 -> var()。功能色 / 阴影 / 蓝灰 / GitHub 色留待阶段 3 语义归一。
COLOR_MAP = {
    '#1e1e2e': '--bg-dark', '#252536': '--bg-panel', '#2a2a42': '--bg-toolbar',
    '#1a1a2e': '--bg-input', '#3a3a52': '--border', '#cdd6f4': '--text',
    '#7f849c': '--text-dim', '#8394ac': '--text-dim', '#9399b2': '--text-dim',
    '#89b4fa': '--accent', '#f9e2af': '--warn', '#f38ba8': '--error',
    '#a6e3a1': '--success',
    'rgba(137, 180, 250, 0.15)': '--accent-bg',
    'rgba(137,180,250,.15)': '--accent-bg',
    'rgba(137,180,250,0.15)': '--accent-bg',
}

# 允许保留的字面值（功能性 / 装饰性，不是"没收敛干净"）
ALLOWED_FS_LITERALS = {'11px', '12px', '13px', '15px', '18px'}
ALLOWED_RADIUS_LITERALS = {'4px', '8px'}
ALLOWED_WEIGHT_LITERALS = {'400', '600'}


def _nl(data: bytes) -> str:
    return '\r\n' if b'\r\n' in data else '\n'


def load_tokens(path: Path = TOKENS_PATH) -> dict:
    with path.open('r', encoding='utf-8') as f:
        return json.load(f)


def render_root(doc: dict, compact: bool, nl: str = '\r\n') -> str:
    """渲染 :root 块。compact=True 产出单行（ui.css），否则多行带分组注释。"""
    tokens = doc['tokens']
    fixed = doc.get('fixed_declarations', {})
    groups = doc.get('groups', [])
    decls = [f'{k}: {v}' for k, v in fixed.items()]
    if compact:
        body = ';'.join(decls + [f'{k}:{v}' for k, v in tokens.items()])
        return f'{BEGIN}:root{{{body};}}{END}'

    lines = [':root {']
    lines += [f'  {d};' for d in decls]
    titled = {g['first']: g['title'] for g in groups}
    for k, v in tokens.items():
        if k in titled:
            lines.append(f'  /* {titled[k]} */')
        lines.append(f'  {k}: {v};')
    lines.append('}')
    return nl.join([BEGIN] + lines + [END])


def _root_span(text: str):
    """返回 (start, end)：优先取 marker 之间的整块；否则取第一个 :root{...}。"""
    m = re.search(re.escape(BEGIN) + r'.*?' + re.escape(END), text, flags=re.S)
    if m:
        return m.start(), m.end()
    m = re.search(r':root\s*\{[^}]*\}', text, flags=re.S)
    if not m:
        raise RuntimeError('未找到 :root 块，也没有 DM TOKENS marker')
    return m.start(), m.end()


def replace_root(path: Path, doc: dict, compact: bool) -> str:
    data = path.read_bytes()
    nl = _nl(data)
    text = data.decode('utf-8')
    start, end = _root_span(text)
    block = render_root(doc, compact, nl)
    new_text = text[:start] + block + text[end:]
    path.write_bytes(new_text.encode('utf-8'))
    return new_text


def parse_root_vars(text: str) -> dict:
    m = re.search(r':root\s*\{([^}]*)\}', text, flags=re.S)
    if not m:
        return {}
    out = {}
    for k, v in re.findall(r'(--[\w-]+)\s*:\s*([^;]+)', m.group(1)):
        out[k] = v.strip()
    return out


def css_files():
    result = []
    for pattern in CSS_GLOBS:
        result += sorted(ROOT.glob(pattern))
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from plugin_sources import all_plugin_dirs
    for directory in all_plugin_dirs().values():
        result += sorted(directory.glob('*.css'))
    return result


# ---------------------------------------------------------------------------
# --check：fail-closed 一致性守门
# ---------------------------------------------------------------------------
def check_problems() -> list:
    doc = load_tokens()
    expected = doc['tokens']
    problems = []

    for k, v in FROZEN_VALUES.items():
        if expected.get(k) != v:
            problems.append(f'契约值漂移：{k} 期望 {v}，实际 {expected.get(k)}')

    missing_legacy = sorted(LEGACY_VARS - set(expected))
    if missing_legacy:
        problems.append('旧变量名缺失（破坏插件契约）：' + ', '.join(missing_legacy))

    for path in (STYLE_PATH, UI_PATH):
        text = path.read_bytes().decode('utf-8')
        if BEGIN not in text or END not in text:
            problems.append(f'{path.name}: 缺少 DM TOKENS marker（可能被手工改过）')
            continue
        actual = parse_root_vars(text)
        for k, v in expected.items():
            if k not in actual:
                problems.append(f'{path.name}: 缺少 token {k}')
            elif actual[k] != v:
                problems.append(f'{path.name}: {k} 期望 {v!r}，实际 {actual[k]!r}')
        for k in actual:
            if k not in expected:
                problems.append(f'{path.name}: 存在未登记的 token {k}')

    ui_text = UI_PATH.read_bytes().decode('utf-8')
    for pat, label in ((r'@import', '@import'), (r'url\s*\(', '外部 url()'), (r'devmux:', 'devmux: 残留')):
        if re.search(pat, ui_text, flags=re.I):
            problems.append(f'ui.css 含禁止的 {label}')
    # ui.css 是独立自洽文档：所有无 fallback 的 var() 必须在本文件 :root 中定义
    ui_vars = set(parse_root_vars(ui_text))
    for name in re.findall(r'var\((--[\w-]+)\)', ui_text):
        if name not in ui_vars:
            problems.append(f'ui.css 引用了未在本文件 :root 定义的变量 {name}')

    return problems


def cmd_check() -> bool:
    problems = check_problems()
    if problems:
        print('[FAIL] token 一致性检查未通过：')
        for p in problems:
            print('  - ' + p)
        return False
    expected = load_tokens()['tokens']
    print(f'[OK] token 一致性通过：{len(expected)} 个 token，两份 :root 键值逐一相等，'
          f'旧变量名 {len(LEGACY_VARS)} 个全部保留')
    return True


def cmd_generate() -> bool:
    doc = load_tokens()
    for path, compact in ((STYLE_PATH, False), (UI_PATH, True)):
        replace_root(path, doc, compact)
        print(f'[OK] 已生成 {path.relative_to(ROOT)} 的 :root 块')
    return cmd_check()


# ---------------------------------------------------------------------------
# --migrate：值收敛（幂等，跳过 :root 块）
# ---------------------------------------------------------------------------
def _migrate_fragment(text: str) -> str:
    # 1) font 简写（字号 + 行高 + 字体栈），先处理，避免被后续规则拆散
    def font_shorthand(m):
        size = m.group(1) + 'px'
        tok = FONT_SIZE_MAP.get(size)
        if not tok:
            return m.group(0)
        stack = m.group(3).strip()
        stack_tok = FONT_STACK_MAP.get(stack)
        if stack_tok:
            return f'font:var({tok})/{m.group(2)} var({stack_tok})'
        return f'font:var({tok})/{m.group(2)} {stack}'

    text = re.sub(r'(?<![-\w])font\s*:\s*(\d+(?:\.\d+)?)px/([^;}\s]+)\s+([^;}]+)',
                  font_shorthand, text)

    # 2) font-family（负向后顾：跳过 --font-* 之类自定义属性定义）
    def font_family(m):
        v = m.group(1).strip()
        tok = FONT_STACK_MAP.get(v)
        return f'font-family:var({tok})' if tok else m.group(0)
    text = re.sub(r'(?<![-\w])font-family\s*:\s*([^;}]+)', font_family, text)

    # 3) font-size
    def font_size(m):
        v = m.group(1).strip()
        tok = FONT_SIZE_MAP.get(v)
        return f'font-size:var({tok})' if tok else m.group(0)
    text = re.sub(r'(?<![-\w])font-size\s*:\s*([^;}]+)', font_size, text)

    # 4) border-*-radius（含多个方向变体）
    def radius(m):
        prop, v = m.group(1), m.group(2).strip()
        tok = RADIUS_MAP.get(v)
        return f'{prop}:var({tok})' if tok else m.group(0)
    text = re.sub(r'(?<![-\w])(border(?:-[\w-]+)*-radius)\s*:\s*([^;}]+)', radius, text)

    # 5) font-weight
    def weight(m):
        v = m.group(1).strip()
        tok = WEIGHT_MAP.get(v)
        return f'font-weight:var({tok})' if tok else m.group(0)
    text = re.sub(r'(?<![-\w])font-weight\s*:\s*([^;}]+)', weight, text)

    # 6) 主题色裸值 -> var()（长值优先，避免 rgba 前缀被短值误伤）
    for color in sorted(COLOR_MAP, key=len, reverse=True):
        text = text.replace(color, f'var({COLOR_MAP[color]})')

    return text


def _migrate_text(text: str) -> str:
    # 只有 style.css / ui.css 有 :root 块；其余 7 个 CSS 整文件都是规则体，
    # 直接迁移即可（也避免把 --xxx 自定义属性定义误当成声明处理）。
    if BEGIN in text and END in text:
        m = re.search(re.escape(BEGIN) + r'.*?' + re.escape(END), text, flags=re.S)
        start, end = m.start(), m.end()
        return (_migrate_fragment(text[:start]) + text[start:end]
                + _migrate_fragment(text[end:]))
    return _migrate_fragment(text)


def cmd_migrate() -> bool:
    changed = []
    for path in css_files():
        data = path.read_bytes()
        new_text = _migrate_text(data.decode('utf-8'))
        new_data = new_text.encode('utf-8')
        if new_data != data:
            path.write_bytes(new_data)
            changed.append(str(path.relative_to(ROOT)))
    for name in changed:
        print(f'[OK] 已收敛 {name}')
    if not changed:
        print('[OK] 全部 CSS 已处于收敛态，无需改动（幂等）')
    return True


# ---------------------------------------------------------------------------
# 旧快照 / 回退
# ---------------------------------------------------------------------------
def cmd_snapshot_legacy() -> bool:
    snap = {}
    for path in (STYLE_PATH, UI_PATH):
        text = path.read_bytes().decode('utf-8')
        if BEGIN in text:
            print(f'[FAIL] {path.name} 已有生成块，快照必须在 --generate 之前捕获')
            return False
        start, end = _root_span(text)
        snap[str(path.relative_to(ROOT))] = {
            'root_block': text[start:end],
            'full_text': text,
        }
    # tokens.json 是本次新增文件：改造前不存在，回退时应删除而不是写回
    snap['tokens.json'] = None
    LEGACY_PATH.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'[OK] 已保存改造前快照 -> {LEGACY_PATH.relative_to(ROOT)}')
    return True


def cmd_restore_legacy() -> bool:
    if not LEGACY_PATH.exists():
        print('[FAIL] 未找到 legacy 快照，无法回退')
        return False
    snap = json.loads(LEGACY_PATH.read_text(encoding='utf-8'))
    for rel, entry in snap.items():
        if rel == 'tokens.json':
            if entry is None and TOKENS_PATH.exists():
                TOKENS_PATH.unlink()
            elif entry is not None:
                TOKENS_PATH.write_text(entry, encoding='utf-8')
            continue
        (ROOT / rel).write_bytes(entry['full_text'].encode('utf-8'))
    print('[OK] 已按 legacy 快照回退两份 CSS；新增 token 文件已移除（回到改造前状态）')
    return True


def main():
    parser = argparse.ArgumentParser(description='DevMux 前端设计 token 单源工具')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--generate', action='store_true')
    group.add_argument('--check', action='store_true')
    group.add_argument('--migrate', action='store_true')
    group.add_argument('--snapshot-legacy', action='store_true')
    group.add_argument('--restore-legacy', action='store_true')
    args = parser.parse_args()

    if args.snapshot_legacy:
        ok = cmd_snapshot_legacy()
    elif args.generate:
        ok = cmd_generate()
    elif args.check:
        ok = cmd_check()
    elif args.migrate:
        ok = cmd_migrate()
    else:
        ok = cmd_restore_legacy()
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
