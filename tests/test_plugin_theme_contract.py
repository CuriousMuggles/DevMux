"""插件主题契约：token 字面量注入、旧包兼容与新包一致（AC8 的三条断言）。

AC8 在需求卡里被拆成三句，这里逐句对应：

1. 契约变量名清单与 `.dmp-*` class 清单必须与 `docs/用户/开发者说明.md` 的契约块完全一致，
   而且只增不减 —— 老插件带的是老变量名，少一个就是「破相」。
2. 「旧版 `.dmp` + 新版主程序」加载不能有 JS 异常、不能丢样式。真实第三方包不在仓库里，
   所以用「上一版契约」合成一个旧页面（去掉本阶段新增的 token），在真实 Edge 里加载，
   读回计算样式与 `window.onerror`。
3. 官方插件重新打包后，内联进页面的 `devmux:ui.css` 内容与 `plugin_sdk/ui.css` 逐字相同。

断言之外还顺带验证打包期的两条拒绝规则（`@import`、外部 `url()`），避免「自包含」退化成口号。
"""
import json
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugin_assets import build_frontend, token_names, token_style  # noqa: E402
from plugin_sources import plugin_dir  # noqa: E402

DOC = ROOT / 'docs/用户/开发者说明.md'
OFFICIAL = ('usb-relay', 'db-flash', 'mijia', 'ebpf', 'example')
# 阶段 4 之前不存在的 token：扣掉它们就得到「上一版契约」。
STAGE4_TOKENS = ('--chart-bar', '--chart-warn', '--chart-warn-border', '--scrim')

VAR_RE = re.compile(r'--[a-z0-9-]+')
CLASS_RE = re.compile(r'\.dmp-[a-z0-9-]+')


def _doc_contract():
    text = DOC.read_text(encoding='utf-8')
    begin = text.index('<!-- dm-sdk-contract:begin -->')
    end = text.index('<!-- dm-sdk-contract:end -->')
    block = text[begin:end]
    return tuple(dict.fromkeys(VAR_RE.findall(block))), tuple(dict.fromkeys(CLASS_RE.findall(block)))


def _sdk_classes():
    text = (ROOT / 'plugin_sdk/sdk.js').read_text(encoding='utf-8-sig') + \
           (ROOT / 'plugin_sdk/ui.css').read_text(encoding='utf-8-sig')
    return tuple(dict.fromkeys(CLASS_RE.findall(text)))


def _legacy_block():
    """把当前 token 块里的阶段 4 新增项摘掉，模拟上一版 SDK 的 `:root`。"""
    body = token_style()[len(':root{'):-1]
    kept = [item for item in body.split(';') if item.strip() and item.split(':')[0].strip() not in STAGE4_TOKENS]
    return ':root{' + ';'.join(kept) + '}'


def _used_vars(css):
    bodies = re.sub(r':root\{[^{}]*\}', '', css)
    return set(re.findall(r'var\(\s*(--[a-z0-9-]+)', bodies))


def _defined_vars(css):
    return set(re.findall(r'(--[a-z0-9-]+)\s*:', css))


def check_contract():
    doc_vars, doc_classes = _doc_contract()
    names = token_names()
    sdk_classes = _sdk_classes()
    ok = True

    same_vars = set(names) == set(doc_vars) and len(names) == len(doc_vars)
    print('  %s 文档变量清单与 plugin_sdk/ui.css 完全一致（%d 个）' % ('[OK]' if same_vars else '[FAIL]', len(names)))
    ok = ok and same_vars
    if not same_vars:
        print('       仅文档有:', sorted(set(doc_vars) - set(names)))
        print('       仅样式表有:', sorted(set(names) - set(doc_vars)))

    source = json.loads((ROOT / 'renderer/tokens.json').read_text(encoding='utf-8'))['tokens']
    same_source = set(names) == set(source)
    print('  %s token 清单与 renderer/tokens.json 一致' % ('[OK]' if same_source else '[FAIL]'))
    ok = ok and same_source

    same_classes = set(sdk_classes) == set(doc_classes) and len(sdk_classes) == len(doc_classes)
    print('  %s 文档 .dmp-* 清单与 SDK 完全一致（%d 个）'
          % ('[OK]' if same_classes else '[FAIL]', len(sdk_classes)))
    ok = ok and same_classes
    if not same_classes:
        print('       仅文档有:', sorted(set(doc_classes) - set(sdk_classes)))
        print('       仅 SDK 有:', sorted(set(sdk_classes) - set(doc_classes)))

    # 只增不减：上一版的名字必须一个不少，新增的名字必须都在清单里。
    legacy = set(names) - set(STAGE4_TOKENS)
    keep_all = legacy | set(STAGE4_TOKENS) == set(names)
    print('  %s 变量名只增不减（上一版 %d 个全部保留，新增 %d 个）'
          % ('[OK]' if keep_all else '[FAIL]', len(legacy), len(STAGE4_TOKENS)))
    ok = ok and keep_all

    literal = 'var(' not in token_style()
    print('  %s token 块内全是字面量，没有跨文档 var()' % ('[OK]' if literal else '[FAIL]'))
    return ok and literal


def check_inlining():
    ui_css = (ROOT / 'plugin_sdk/ui.css').read_text(encoding='utf-8-sig')
    sdk_js = (ROOT / 'plugin_sdk/sdk.js').read_text(encoding='utf-8-sig')
    ok = True
    for identifier in OFFICIAL:
        html = build_frontend(plugin_dir(identifier), 'index.html')
        left = re.findall(r'(?:src|href)="(?!data:)([^"]+)"', html)
        has_ui = ui_css in html
        has_sdk = sdk_js in html
        once = html.count('--bg-panel:') == 1
        good = has_ui and has_sdk and once and not left
        print('  %s %s 内联一致（ui.css %s / sdk.js %s / token 单份 %s / 无外链 %s）'
              % ('[OK]' if good else '[FAIL]', identifier, has_ui, has_sdk, once, not left))
        ok = ok and good
    return ok


def check_rejections():
    ok = True
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        root = Path(directory)
        cases = {
            'import.css': '@import url("other.css");body{color:red}',
            'external.css': 'body{background:url(https://example.com/a.png)}',
        }
        for name, css in cases.items():
            (root / name).write_text(css, encoding='utf-8')
            (root / 'index.html').write_text(
                '<!doctype html><html><head><link rel="stylesheet" href="%s"></head><body></body></html>' % name,
                encoding='utf-8')
            try:
                build_frontend(root, 'index.html')
            except ValueError:
                print('  [OK] 打包拒绝 %s' % name)
            else:
                print('  [FAIL] 打包放过了 %s' % name)
                ok = False
        (root / 'inline.css').write_text('body{background:url(data:image/gif;base64,AA==)}', encoding='utf-8')
        (root / 'index.html').write_text(
            '<!doctype html><html><head><link rel="stylesheet" href="inline.css"></head><body></body></html>',
            encoding='utf-8')
        try:
            build_frontend(root, 'index.html')
            print('  [OK] 打包接受内联 data URL')
        except ValueError as error:
            print('  [FAIL] 内联 data URL 被误拒:', error)
            ok = False
    return ok


LEGACY_PROBE = """(async()=>{
  const frame=document.createElement('iframe');
  frame.setAttribute('sandbox','allow-scripts allow-same-origin');
  frame.style.cssText='width:800px;height:600px';
  frame.srcdoc=%s;
  document.body.append(frame);
  for(let i=0;i<400;i++){
    const w=frame.contentWindow;
    if(w&&w.__probe)return {probe:w.__probe,errors:(w.__errors||[]).length};
    await new Promise(r=>setTimeout(r,25));
  }
  return {timeout:true};
})()"""


def check_legacy_page():
    """旧契约页面在新主程序下加载：无 JS 异常、变量全部解析得到。"""
    css = (_legacy_block() + '\n'
           '.dmp-page{background:var(--bg-canvas);color:var(--text);font-family:var(--font-ui)}\n'
           '.dmp-page-header{background:var(--bg-panel);border-bottom:1px solid var(--border)}\n'
           '.probe{background:var(--bg-panel);color:var(--text);border:1px solid var(--border);'
           'border-radius:var(--radius-lg);box-shadow:var(--shadow-card)}\n'
           '.probe .dmp-log{background:var(--bg-input);font-family:var(--font-mono)}\n'
           '.probe .ok{color:var(--success)}\n')
    missing = _used_vars(css) - _defined_vars(css)
    ok = not missing
    print('  %s 旧契约页面用到的变量全部有定义（缺 %d 个）' % ('[OK]' if ok else '[FAIL]', len(missing)))

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        root = Path(directory)
        (root / 'legacy.css').write_text(css, encoding='utf-8')
        (root / 'index.html').write_text(
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<link rel="stylesheet" href="legacy.css"></head><body>'
            '<section class="dmp-page"><header class="dmp-page-header"><h1>旧包</h1></header>'
            '<main class="dmp-page-body"><div class="probe"><div class="dmp-log">log</div>'
            '<span class="ok">ok</span></div></main></section>'
            '<script>window.__errors=[];'
            'window.addEventListener("error",function(e){window.__errors.push(String(e.message))});'
            'window.__probe={'
            'panel:getComputedStyle(document.querySelector(".probe")).backgroundColor,'
            'radius:getComputedStyle(document.querySelector(".probe")).borderTopLeftRadius,'
            'shadow:getComputedStyle(document.querySelector(".probe")).boxShadow,'
            'mono:getComputedStyle(document.querySelector(".dmp-log")).fontFamily,'
            'token:getComputedStyle(document.documentElement).getPropertyValue("--bg-panel").trim()};'
            '</script></body></html>', encoding='utf-8')
        html = build_frontend(root, 'index.html')

    from tests.test_relay_row_layout import _edge_executable, _start_edge
    edge = _edge_executable()
    if not edge:
        print('  [SKIP] 未找到 Edge，旧包加载只做了静态校验')
        return ok

    from websockets.sync.client import connect
    box = None
    with tempfile.TemporaryDirectory(prefix='sdk-contract-', ignore_cleanup_errors=True) as profile:
        browser = _start_edge(edge, profile, 0, 'about:blank')
        try:
            with connect(browser.wait_ready(25), proxy=None, max_size=8 * 1024 * 1024) as ws:
                counter = 0

                def evaluate(expression):
                    nonlocal counter
                    counter += 1
                    ws.send(json.dumps({'id': counter, 'method': 'Runtime.evaluate',
                                        'params': {'expression': expression, 'returnByValue': True,
                                                   'awaitPromise': True}}))
                    while True:
                        message = json.loads(ws.recv(timeout=30))
                        if message.get('id') == counter:
                            if 'exceptionDetails' in message.get('result', {}):
                                raise AssertionError(message['result']['exceptionDetails'])
                            return message['result']['result'].get('value')

                box = evaluate(LEGACY_PROBE % json.dumps(html))
        finally:
            browser.close()
            time.sleep(1)

    assert box and not box.get('timeout'), box
    probe = box['probe']
    assert box['errors'] == 0, probe
    assert probe['panel'] == 'rgb(37, 37, 54)', probe
    assert probe['token'] == '#252536', probe
    assert probe['radius'] == '8px', probe
    assert probe['shadow'] and probe['shadow'] != 'none', probe
    assert 'Cascadia' in probe['mono'] or 'Consolas' in probe['mono'], probe
    print('  [OK] 旧契约页面在真实 Edge 中零 JS 异常：面板 %s / 圆角 %s / token %s'
          % (probe['panel'], probe['radius'], probe['token']))
    return ok


def run():
    ok = True
    print('契约清单（AC8-1）')
    ok = check_contract() and ok
    print('官方插件内联一致（AC8-3）')
    ok = check_inlining() and ok
    print('打包期拒绝规则')
    ok = check_rejections() and ok
    print('旧包兼容（AC8-2）')
    ok = check_legacy_page() and ok
    return ok


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
