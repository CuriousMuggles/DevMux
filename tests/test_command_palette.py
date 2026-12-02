"""命令面板（阶段 2，AC2 的可验证部分）。

两层断言：
  * 纯逻辑层用 Node 直接跑真实的 palette-core.js，验证排序 / 选中移动 / 分组覆盖；
  * 结构层校验 Ctrl+Shift+P 绑定、接入点、动作来源与样式自包含。
不用源码 grep 代替行为断言——排序规则这里是真的执行出来的。
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PALETTE_CORE = ROOT / 'renderer' / 'palette-core.js'
PALETTE = ROOT / 'renderer' / 'command-palette.js'
APP = ROOT / 'renderer' / 'app.js'
STYLE = ROOT / 'renderer' / 'style.css'

ACTIONS = [
    {'id': 'a1', 'title': '布局：网格', 'group': '布局'},
    {'id': 'a2', 'title': '布局：水平', 'group': '布局'},
    {'id': 'a3', 'title': '终端：查找当前终端', 'group': '终端', 'keywords': 'find 搜索'},
    {'id': 'a4', 'title': '工具：ADB 诊断', 'group': '工具', 'keywords': 'diagnostic 检查'},
    {'id': 'a5', 'title': '设备：切到 alice', 'group': '设备'},
    {'id': 'a6', 'title': '插件：插件管理', 'group': '插件'},
    {'id': 'a7', 'title': '视图：通知历史', 'group': '视图'},
    {'id': 'a8', 'title': '已禁用项', 'group': '视图', 'enabled': False},
]

NODE_SCENARIO = r"""
import fs from 'fs';
const src = fs.readFileSync(process.argv[2], 'utf8');
const mod = await import('data:text/javascript;base64,' + Buffer.from(src).toString('base64'));
const actions = JSON.parse(process.argv[3]);
const out = {};

out.groups = mod.ACTION_GROUPS;
out.empty = mod.rankActions(actions, '').map(a => a.id);
out.prefix = mod.rankActions(actions, '布局').map(a => a.id);
out.keyword = mod.rankActions(actions, 'diag').map(a => a.id);
out.subsequence = mod.rankActions(actions, '布网').map(a => a.id);
out.none = mod.rankActions(actions, '不存在的命令').map(a => a.id);
out.normalize = [mod.normalizeQuery('  Grid  '), mod.normalizeQuery(null), mod.normalizeQuery(undefined)];
out.disabledHidden = mod.rankActions(actions, '').some(a => a.id === 'a8');

out.move = {
  down: mod.moveSelection(0, 1, 3),
  upWrap: mod.moveSelection(0, -1, 3),
  downWrap: mod.moveSelection(2, 1, 3),
  empty: mod.moveSelection(0, 1, 0),
  clampStart: mod.moveSelection(9, 1, 3),
};
console.log(JSON.stringify(out));
"""


def _node():
    # 用临时 .mjs 驱动而不是 `-e`：Windows 下把长脚本和多参数塞进命令行，
    # 引号与路径转义容易出岔子（实测踩过），落成文件最稳。
    with tempfile.TemporaryDirectory(prefix='palette-test-') as tmp:
        driver = Path(tmp) / 'scenario.mjs'
        driver.write_text(NODE_SCENARIO, encoding='utf-8')
        res = subprocess.run(['node', str(driver), str(PALETTE_CORE), json.dumps(ACTIONS)],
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

    try:
        data = _node()
    except Exception as e:  # noqa: BLE001
        print(f'  [FAIL] 执行 palette-core.js 失败：{e}')
        return False

    # 1) 空查询：全部返回、保持声明顺序、禁用项不出现
    check('空查询返回全部启用的动作并保持顺序',
          data['empty'] == ['a1', 'a2', 'a3', 'a4', 'a5', 'a6', 'a7'],
          ','.join(data['empty']))
    check('enabled=false 的动作不出现在结果里', data['disabledHidden'] is False)

    # 2) 前缀命中优先
    check('“布局”前缀命中排在最前且只命中布局项',
          data['prefix'] == ['a1', 'a2'], ','.join(data['prefix']))

    # 3) 关键词命中
    check('关键词 diag 命中 ADB 诊断', data['keyword'] == ['a4'], ','.join(data['keyword']))

    # 4) 子序列命中
    check('子序列「布网」命中「布局：网格」', data['subsequence'] == ['a1'], ','.join(data['subsequence']))

    # 5) 无匹配
    check('无匹配返回空列表', data['none'] == [], ','.join(data['none']))

    # 6) 查询归一化
    check('查询归一化（去空白 + 小写 + 空值兜底）',
          data['normalize'] == ['grid', '', ''], json.dumps(data['normalize']))

    # 7) 选中项移动含循环
    move = data['move']
    check('↓ 移动', move['down'] == 1, str(move['down']))
    check('首项 ↑ 循环到末项', move['upWrap'] == 2, str(move['upWrap']))
    check('末项 ↓ 循环到首项', move['downWrap'] == 0, str(move['downWrap']))
    check('空列表返回 -1', move['empty'] == -1, str(move['empty']))
    check('越界起始位置归零后移动', move['clampStart'] == 1, str(move['clampStart']))

    # 8) 分组覆盖：交付卡要求覆盖设备 / 工具 / 快捷指令 / 布局 / 插件
    groups = set(data['groups'])
    check('动作分组覆盖布局/设备/终端/工具/插件/快捷指令/视图',
          {'布局', '设备', '终端', '工具', '插件', '快捷指令', '视图'} <= groups,
          ','.join(sorted(groups)))

    # 9) 结构断言
    palette = PALETTE.read_text(encoding='utf-8')
    app = APP.read_text(encoding='utf-8')
    style = STYLE.read_text(encoding='utf-8')
    check('快捷键绑定 Ctrl+Shift+P',
          "event.key.toLowerCase() !== 'p'" in palette and 'event.shiftKey' in palette)
    check('面板 DOM 具备对话框语义',
          "setAttribute('role', 'dialog')" in palette and 'aria-modal' in palette)
    check('app.js 在启动流程里初始化命令面板',
          'initCommandPalette' in app and 'initCommandPalette();' in app)
    check('动作来源覆盖设备与快捷指令',
          'state.knownKeys' in palette and 'loadCommandGroups' in palette)
    check('面板样式走 token 且建了自己的层叠层级',
          '.cp-panel' in style and 'var(--z-command-palette)' in style)
    tail = style.split('.cp-panel', 1)[1]
    check('新样式不含外部资源引用（@import / http）',
          '@import' not in tail and 'http://' not in tail)

    if ok:
        print('  [PASS] 命令面板（排序 / 选中 / 分组 / 接入）全部通过')
    return ok


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
