from tests.terminal_core_driver import ROOT, run_core


def run():
    actual = run_core('''
      const hide = core.shouldHideCmdInput;
      const resolve = core.resolveCmdVisibility;
      const sizing = {xtermHeight:119, panelHeight:200, compact:true};
      console.log(JSON.stringify({
        thresholds: [[120,200],[119,200],[120,199],[0,200],[NaN,200],[120,NaN]]
          .map(([xtermHeight,panelHeight]) => hide({xtermHeight,panelHeight})),
        override: [resolve({...sizing,cmdOverride:'show'}), resolve({...sizing,cmdOverride:'hide'}),
          resolve({...sizing,compact:false}), resolve(sizing)],
        density: [3,4,5,NaN].map(core.shouldAutoCompact)
      }));
    ''')
    assert actual == {
        'thresholds': [False, True, True, True, False, False],
        'override': [{'visible': value, 'reason': reason} for value, reason in
                     [(True, 'manual'), (False, 'manual'), (True, 'legacy'), (False, 'threshold')]],
        'density': [False, True, True, False],
    }, actual
    renderer = ROOT / 'renderer'
    terminal = (renderer / 'terminal.js').read_text(encoding='utf-8')
    assert 'new ResizeObserver(() => {' in terminal and 'syncCmdVisibility(key);' in terminal
    assert 'xterm.clientHeight - (wasHidden ?' in terminal
    assert 'wasHidden !== !decision.visible && t.fitAddon' in terminal
    reset = terminal.split('export function resetLayout()', 1)[1].split('export function', 1)[0]
    assert "style.height = '34px'" in reset and 'delete cmdInput.dataset.cmdOverride' in reset
    css = (renderer / 'style.css').read_text(encoding='utf-8')
    assert '.terminal-cmd-input.cmd-hidden { display: none; }' in css
    assert '.terminal-container.density-compact { --terminal-gap: 4px; }' in css
    assert '(var(--grid-columns) - 1) * var(--terminal-gap)' in css
    assert '(var(--grid-rows) - 1) * var(--terminal-gap)' in css
    vertical = css.split('.layout-vertical .terminal-panel {', 1)[1].split('}', 1)[0]
    assert 'min-height: 0;' in vertical and 'var(--terminal-count, 2)' in vertical
    print(f'  [OK] Terminal sizing, manual override, reset and compact density: {actual}')
    return True
