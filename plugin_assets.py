"""Compile local plugin frontend resources into one portable HTML page."""
from html.parser import HTMLParser
from pathlib import Path
import re

SDK_ROOT = Path(__file__).resolve().parent / 'plugin_sdk'
TOKEN_RULE = re.compile(r':root\{[^{}]*\}')
TOKEN_NAME = re.compile(r'(--[a-z0-9-]+)\s*:')


def local_path(root, name):
    if not isinstance(name, str) or not name or '\\' in name or '?' in name or '#' in name:
        raise ValueError('资源路径无效: ' + str(name))
    if ':' in name or name.startswith('/'):
        raise ValueError('资源必须位于插件目录内: ' + name)
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError('资源不存在或越过插件目录: ' + name)
    return path


def token_style():
    """SDK 里那一段 token `:root{...}`：值已展开为字面量，可单独塞进任意页面。

    插件页在独立 iframe 中运行，`:root` 不会从主窗口继承。页面引了
    `devmux:ui.css` 时它自带这段；没引的（只写自己的 CSS、却用了
    `var(--bg-panel)` 这类变量）由编译期兜底注入，避免整页失去主题。
    """
    css = (SDK_ROOT / 'ui.css').read_text(encoding='utf-8-sig')
    rule = TOKEN_RULE.search(css)
    if not rule:
        raise ValueError('plugin_sdk/ui.css 缺少 token 块，请先运行 py tools/frontend_tokens.py --generate')
    return rule.group(0)


def token_names():
    """对外契约：SDK 提供的变量名清单，供测试与文档比对。"""
    return tuple(TOKEN_NAME.findall(token_style()))


def build_frontend(root, entry):
    root = Path(root).resolve()
    page = local_path(root, entry)
    page_text = page.read_text(encoding='utf-8-sig')
    # 页面自己引了 SDK 样式表就自带 token；否则在 <head> 开头补一段，
    # 位置放在插件自有样式之前，插件若要改主题仍可后写覆盖。
    injected = '' if 'devmux:ui.css' in page_text else token_style()
    output = []
    state = {'tokens': not injected}

    def resource(name, suffix):
        if name.startswith('devmux:'):
            key = name.removeprefix('devmux:')
            if key not in ('sdk.js', 'ui.css'):
                raise ValueError('未知 SDK 资源: ' + key)
            path = SDK_ROOT / key
        else:
            path = local_path(root, (page.parent / name).relative_to(root).as_posix())
        if path.suffix != suffix:
            raise ValueError('资源类型错误: ' + name)
        text = path.read_text(encoding='utf-8-sig')
        if suffix == '.css':
            # Portable plugins contain all resources; leave no relative assets behind.
            if re.search(r'@import\b', text, re.I) or any(not url.strip(' \"\'').startswith(('data:', '#')) for url in re.findall(r'url\((.*?)\)', text, re.I)):
                raise ValueError('样式资源须自包含，不支持 @import 或外部 url(): ' + name)
        return text

    class Compiler(HTMLParser):
        script_depth = False

        def handle_starttag(self, tag, attrs):
            values = dict(attrs)
            if tag == 'script' and values.get('src'):
                if values.get('type') in ('module', 'importmap'):
                    raise ValueError('请先将模块构建为普通脚本再打包')
                text = resource(values['src'], '.js')
                output.append('<script>' + re.sub(r'</script', r'<\\/script', text, flags=re.I) + '</script>')
                self.script_depth = True
            elif tag == 'link' and values.get('rel', '').lower() == 'stylesheet':
                text = resource(values.get('href', ''), '.css')
                output.append('<style>' + re.sub(r'</style', r'<\\/style', text, flags=re.I) + '</style>')
            else:
                if tag in ('iframe', 'object', 'embed', 'base'):
                    raise ValueError('插件界面不支持外部嵌入或 base 标签')
                if tag in ('img', 'source', 'audio', 'video'):
                    for key in ('src', 'srcset', 'poster'):
                        if values.get(key) and not values[key].startswith('data:'):
                            raise ValueError('媒体资源请使用内联 data URL')
                output.append(self.get_starttag_text())
            if tag in ('head', 'body') and not state['tokens']:
                output.append('<style>' + injected + '</style>')
                state['tokens'] = True

        def handle_endtag(self, tag):
            if tag == 'script' and self.script_depth:
                self.script_depth = False
            else:
                output.append('</' + tag + '>')

        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)

        def handle_data(self, data):
            if not self.script_depth:
                output.append(data)

        def handle_entityref(self, name):
            output.append('&' + name + ';')

        def handle_charref(self, name):
            output.append('&#' + name + ';')

        def handle_decl(self, decl):
            output.append('<!' + decl + '>')

        def handle_comment(self, data):
            output.append('<!--' + data + '-->')

    Compiler(convert_charrefs=False).feed(page_text)
    html = ''.join(output)
    if not state['tokens']:
        # 连 <head>/<body> 都没有的极简页面：直接前置，仍然先于页面自有样式。
        html = '<style>' + injected + '</style>' + html
    if len(html.encode('utf-8')) > 4 * 1024 * 1024:
        raise ValueError('插件界面超过 4 MiB，请精简资源')
    return html
