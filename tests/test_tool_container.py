from tests.terminal_core_driver import ROOT, run_core


def run():
    actual = run_core('''
      console.log(JSON.stringify(Object.fromEntries(core.TERMINAL_TOOLS.map(
        tool => [tool.id, tool.container]))));
    ''')
    assert actual == dict(upload='dialog', download='dialog', edit='dialog', log='popover', shortcuts='popover'), actual
    renderer = ROOT / 'renderer'
    terminal = (renderer / 'terminal.js').read_text(encoding='utf-8')
    for name in ('openToolDialog', 'openToolPopover', 'setToolResult', 'syncToolShell'):
        assert f'export function {name}(' in terminal, name
    assert "['upload', 'download', 'edit'].includes(kind)" in terminal
    assert "['log', 'shortcuts'].includes(kind)" in terminal
    assert 'new MutationObserver(() => { syncToolShell(key); })' in terminal
    assert "classList.toggle('dm-dialog', dialogOpen)" in terminal
    assert 'if (!state.uiCompact || !t?.toolbar)' in terminal
    assert 'setToolResult(key, text, kind)' in terminal
    assert "showToast(kind === 'error' ? 'error' : 'info'" in terminal
    assert '.cell-toolbar' in (renderer / 'serial-logging.js').read_text(encoding='utf-8')
    css = (renderer / 'style.css').read_text(encoding='utf-8')
    for selector in ('{ display: none; }', '.as-dialog {', '.as-popover {'):
        join = ' ' if selector.startswith('{') else ''
        assert f'.ui-compact .device-terminal-panel .cell-toolbar{join}{selector}' in css
    print(f'  [OK] Terminal tool containers, retained toolbar and result fallback: {actual}')
    return True
