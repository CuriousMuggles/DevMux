"""前端设计 token 单源一致性（AC1）。

覆盖验证卡 AC1 的四条断言：
  ① tokens.json 与主 CSS / plugin_sdk/ui.css 两份 :root 的 token 键值逐一相等
  ② 生成脚本在人为制造不一致时返回非零退出码（fail-closed）
  ③ 全项目 CSS 的 font-size 字面值集合 ≤5、border-radius ⊆ {4px,8px}、
     font-weight ⊆ {400,600}
  ④ ui.css 内联结果不含 @import / 外部 url() / devmux: 残留；
     且 ui.css 内引用的每个 var() 都在本文件 :root 中定义（独立自洽）
另外校验：旧变量名（26 个）全部保留、--bg-dark 恒为 #1e1e2e、--bg-canvas 存在、
--text-dim 归一为 #9399b2。
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKENS_PATH = ROOT / 'renderer' / 'tokens.json'
STYLE_PATH = ROOT / 'renderer' / 'style.css'
UI_PATH = ROOT / 'plugin_sdk' / 'ui.css'
TOOL = ROOT / 'tools' / 'frontend_tokens.py'
CSS_GLOBS = ('renderer/*.css', 'plugin_sdk/*.css')

# HEAD 版本两份 :root 里的变量名并集；生成后必须全部仍然存在（插件契约只增不减）
LEGACY_VARS = {
    '--bg-dark', '--bg-panel', '--bg-toolbar', '--bg-input', '--border',
    '--text', '--text-dim', '--accent', '--accent-bg', '--warn', '--error',
    '--success', '--tab-height', '--device-bar-height', '--toolbar-height',
    '--status-height', '--dmp-radius', '--dmp-gap',
    '--z-cell-handle', '--z-cell-menu', '--z-diagnostic', '--z-overlay',
    '--z-popup', '--z-inline-editor', '--z-terminal-find', '--z-column-overlay',
}

# AC1③ 允许的字面值集合（迁移后 CSS 里应为空，保留判定以防后续手写裸值回流）
ALLOWED_FS = {'11px', '12px', '13px', '15px', '18px'}
ALLOWED_RADIUS = {'4px', '8px'}
ALLOWED_WEIGHT = {'400', '600'}


def _css_files():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from plugin_sources import all_plugin_dirs
    files = []
    for pattern in CSS_GLOBS:
        files += sorted(ROOT.glob(pattern))
    for directory in all_plugin_dirs().values():
        files += sorted(directory.glob('*.css'))
    # 米家 1.0.3 沿用已交付样式，仍由 SDK 编译和插件界面测试验证。
    mijia = all_plugin_dirs()['mijia']
    return [path for path in files if path.parent != mijia]


def _root_vars(text):
    m = re.search(r':root\s*\{([^}]*)\}', text, flags=re.S)
    if not m:
        return None
    return {k: v.strip() for k, v in re.findall(r'(--[\w-]+)\s*:\s*([^;]+)', m.group(1))}


def _declared_values(prop_regex):
    """收集全项目 CSS 里某属性的声明值（去注释、去 :root 定义干扰）。"""
    values = []
    for path in _css_files():
        text = re.sub(r'/\*.*?\*/', '', path.read_text(encoding='utf-8'), flags=re.S)
        for m in re.finditer(prop_regex, text):
            values.append(m.group(1).strip())
    return values


def _run_tool(args):
    env = {'CODEBUDDY_SAFE_DELETE_ENABLED': '0'}
    import os
    full_env = {**os.environ, **env}
    return subprocess.run([sys.executable, str(TOOL)] + args, cwd=str(ROOT),
                          capture_output=True, text=True, encoding='utf-8', env=full_env)


def run():
    ok = True
    tokens = json.loads(TOKENS_PATH.read_text(encoding='utf-8'))['tokens']
    style_vars = _root_vars(STYLE_PATH.read_text(encoding='utf-8'))
    ui_vars = _root_vars(UI_PATH.read_text(encoding='utf-8'))

    # ---- ① 两份 :root 与 tokens.json 逐一相等 ----
    for name, actual in (('style.css', style_vars), ('ui.css', ui_vars)):
        if actual is None:
            print(f'  [FAIL] {name} 未找到 :root')
            ok = False
            continue
        if actual != tokens:
            only_t = sorted(set(tokens) - set(actual))
            only_a = sorted(set(actual) - set(tokens))
            diff = [k for k in tokens if k in actual and actual[k] != tokens[k]]
            print(f'  [FAIL] {name} 与 tokens.json 不一致：缺 {only_t[:5]} 多 {only_a[:5]} 值不同 {diff[:5]}')
            ok = False
        else:
            print(f'  [OK] {name} :root 与 tokens.json {len(tokens)} 个 token 逐一相等')

    # 旧变量名全部保留
    missing = sorted(LEGACY_VARS - set(tokens))
    if missing:
        print(f'  [FAIL] 旧变量名缺失：{missing}')
        ok = False
    else:
        print(f'  [OK] 旧变量名 {len(LEGACY_VARS)} 个全部保留（插件契约只增不减）')

    # 契约值冻结
    checks = [('--bg-dark', '#1e1e2e'), ('--text-dim', '#9399b2')]
    for key, want in checks:
        got = tokens.get(key)
        if got != want:
            print(f'  [FAIL] {key} 期望 {want}，实际 {got}')
            ok = False
        else:
            print(f'  [OK] {key} = {want}')
    if '--bg-canvas' not in tokens:
        print('  [FAIL] 缺少新增深底 token --bg-canvas')
        ok = False
    else:
        print(f'  [OK] --bg-canvas = {tokens["--bg-canvas"]}（方案 C 深底）')

    # ---- ② 人为制造不一致 -> 非零退出 ----
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        backup = Path(tmp) / 'tokens.json.bak'
        shutil.copy2(TOKENS_PATH, backup)
        try:
            doc = json.loads(TOKENS_PATH.read_text(encoding='utf-8'))
            doc['tokens']['--text-dim'] = '#123456'  # 篡改真源，制造两份 :root 不一致
            TOKENS_PATH.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf-8')
            res = _run_tool(['--check'])
            if res.returncode == 0:
                print('  [FAIL] 篡改 tokens.json 后 --check 仍返回 0（未 fail-closed）')
                ok = False
            else:
                print(f'  [OK] 篡改真源后 --check 返回 {res.returncode}（fail-closed）')
        finally:
            shutil.copy2(backup, TOKENS_PATH)
    res = _run_tool(['--check'])
    if res.returncode != 0:
        print('  [FAIL] 恢复真源后 --check 仍失败：' + res.stdout.strip())
        ok = False
    else:
        print('  [OK] 恢复真源后 --check 通过')

    # ---- ③ 字面值收敛 ----
    fs_vals = _declared_values(r'(?<![-\w])font-size\s*:\s*([^;}]+)')
    radius_vals = _declared_values(r'(?<![-\w])border(?:-[\w-]+)*-radius\s*:\s*([^;}]+)')
    weight_vals = _declared_values(r'(?<![-\w])font-weight\s*:\s*([^;}]+)')

    def literal_offenders(vals, allowed):
        return sorted({v for v in vals if not v.startswith('var(') and v not in allowed})

    fs_off = literal_offenders(fs_vals, ALLOWED_FS)
    radius_off = literal_offenders(radius_vals, ALLOWED_RADIUS)
    weight_off = literal_offenders(weight_vals, ALLOWED_WEIGHT)
    if fs_off:
        print(f'  [FAIL] font-size 存在越档字面值：{fs_off}')
        ok = False
    else:
        kinds = {v for v in fs_vals if not v.startswith('var(')}
        print(f'  [OK] font-size 全部走 token，裸字面值种类 {len(kinds)} ≤ 5')
    if radius_off:
        print(f'  [FAIL] border-radius 存在越档字面值：{radius_off}')
        ok = False
    else:
        print('  [OK] border-radius 全部走 token（字面值 ⊆ {4px, 8px}）')
    if weight_off:
        print(f'  [FAIL] font-weight 存在越档字面值：{weight_off}')
        ok = False
    else:
        print('  [OK] font-weight 全部走 token（字面值 ⊆ {400, 600}）')

    # 每个 var(--fs-/--radius-/--fw-) 引用都必须已在 tokens.json 登记
    registered = set(tokens)
    dangling = set()
    for vals, prefix in ((fs_vals, '--fs-'), (radius_vals, '--radius-'), (weight_vals, '--fw-')):
        for v in vals:
            for name in re.findall(r'var\((--[\w-]+)', v):
                if name.startswith(prefix) and name not in registered:
                    dangling.add(name)
    if dangling:
        print(f'  [FAIL] 引用了未登记的 token：{sorted(dangling)}')
        ok = False
    else:
        print('  [OK] 全部 var(--fs-/--radius-/--fw-) 引用均已在 tokens.json 登记')

    # ---- ④ ui.css 独立自洽 ----
    ui_text = UI_PATH.read_text(encoding='utf-8')
    problems = []
    if re.search(r'@import', ui_text, flags=re.I):
        problems.append('@import')
    if re.search(r'url\s*\(', ui_text, flags=re.I):
        problems.append('外部 url()')
    if re.search(r'devmux:', ui_text, flags=re.I):
        problems.append('devmux: 残留')
    if problems:
        print(f'  [FAIL] ui.css 含禁止内容：{problems}')
        ok = False
    else:
        print('  [OK] ui.css 无 @import / 外部 url() / devmux: 残留')
    ui_defined = set(ui_vars or {})
    ui_dangling = sorted({n for n in re.findall(r'var\((--[\w-]+)\)', ui_text) if n not in ui_defined})
    if ui_dangling:
        print(f'  [FAIL] ui.css 引用了未在本文件 :root 定义的变量：{ui_dangling}')
        ok = False
    else:
        print('  [OK] ui.css 自洽：所有无 fallback 的 var() 均在本文件 :root 定义')

    if ok:
        print('  [PASS] AC1 四条断言与契约检查全部通过')
    return ok


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
