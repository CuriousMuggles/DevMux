from tests.terminal_core_driver import ROOT, run_core


def run():
    actual = run_core('''
      const plan = core.broadcastPlan('echo ok', ['device-a', 'device-b', null, '']);
      const empty = core.broadcastPlan('', ['device-a']);
      const invalid = core.broadcastPlan(123, ['device-a']);
      const result = core.summarizeBroadcast([{key:'device-a',ok:true},{key:'device-b',ok:false}]);
      console.log(JSON.stringify({plan, empty, invalid, result}));
    ''')
    assert actual == {
        'plan': [{'key': key, 'text': 'echo ok'} for key in ('device-a', 'device-b')],
        'empty': [], 'invalid': [],
        'result': {'sent': ['device-a'], 'failed': ['device-b'], 'total': 2},
    }, actual
    renderer = ROOT / 'renderer'
    terminal = (renderer / 'terminal.js').read_text(encoding='utf-8')
    assert 'broadcastInput(text, broadcastTargets)' in terminal
    assert "e.key === 'Enter' && !e.isComposing" in terminal
    assert 't.nativeInput(payload) === false' in terminal
    assert 'openBroadcastDialog' in (renderer / 'command-palette.js').read_text(encoding='utf-8')
    html = (renderer / 'index.html').read_text(encoding='utf-8')
    for element in ('broadcast-dialog', 'broadcast-text', 'broadcast-send', 'broadcast-cancel'):
        assert f'id="{element}"' in html, element
    print(f'  [OK] Broadcast plan, isolated failures and dialog wiring: {actual}')
    return True
