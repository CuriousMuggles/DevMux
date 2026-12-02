// ============================================================
// 终端紧凑交互：纯逻辑层（阶段 5，方案卡「接口契约」的实现）
// ============================================================
// 与 ui-state.js 同一约定：不读 DOM、不依赖 window，可以用 Node 直接单元
// 测试（tests/test_terminal_context_menu.py / test_tool_container.py /
// test_broadcast_input.py / test_terminal_thresholds.py）。
//
// 覆盖三卡点：
//   ADR-5  粘贴三判定（防误发：把刚自动复制的命令再粘回设备执行）
//   ADR-6  命令行隐藏阈值（xterm 可用高 < 120px 或面板高 < 200px）
//   ADR-7  密度自适应兜底（≥4 台自动紧凑）
// ============================================================

/** 粘贴三判定（ADR-5）。任一不满足即禁用，理由随项展示，点击无副作用。 */
export function pasteGuard({ clipboardText, selectionText, disableStdin, allowSelected = false } = {}) {
  const clipboard = typeof clipboardText === 'string' ? clipboardText : '';
  if (!clipboard.trim()) {
    return { enabled: false, reason: '剪贴板为空或不可读' };
  }
  if (disableStdin) {
    return { enabled: false, reason: '终端当前不接受输入（只读或控制权不在本端）' };
  }
  const selection = typeof selectionText === 'string' ? selectionText : '';
  if (!allowSelected && selection && selection === clipboard) {
    return { enabled: false, reason: '剪贴板内容就是刚选中的文本，自动复制已生效，粘贴会误发' };
  }
  return { enabled: true, reason: '' };
}

export const TERMINAL_TOOLS = Object.freeze([
  { id: 'upload', title: '文件上传', container: 'dialog' },
  { id: 'download', title: '文件下载', container: 'dialog' },
  { id: 'edit', title: '编辑设备文件', container: 'dialog' },
  { id: 'log', title: '日志记录', container: 'popover' },
  { id: 'shortcuts', title: '快捷指令', container: 'popover' },
]);

/**
 * 右键菜单项（ADR-3 用户变体）：粘贴置顶，其后是命令行开关与五个工具。
 */
export function menuItems({ paste, cmdVisible, tools = TERMINAL_TOOLS } = {}) {
  const items = [{
    id: 'paste',
    title: '粘贴',
    enabled: !!(paste && paste.enabled),
    reason: (paste && paste.reason) || '',
  }, {
    id: 'toggle-cmd',
    title: cmdVisible ? '隐藏命令行' : '显示命令行',
    enabled: true,
    reason: '',
  }];
  for (const tool of tools) {
    items.push({
      id: `tool-${tool.id}`, title: tool.title, enabled: tool.enabled !== false,
      reason: tool.reason || '', container: tool.container,
    });
  }
  return items;
}

/** 命令行自动隐藏阈值（ADR-6）。任一命中就隐藏，隐藏而非移除。 */
export const CMD_HIDE_THRESHOLD = Object.freeze({ minXtermHeight: 120, minPanelHeight: 200 });

export function shouldHideCmdInput({ xtermHeight, panelHeight } = {}) {
  const xterm = Number(xtermHeight);
  const panel = Number(panelHeight);
  if (!Number.isFinite(xterm) || !Number.isFinite(panel)) return false;
  if (panel <= 0) return false;
  return xterm < CMD_HIDE_THRESHOLD.minXtermHeight || panel < CMD_HIDE_THRESHOLD.minPanelHeight;
}

/** 手动覆盖优先于自动阈值：'show' 强制显示，'hide' 强制隐藏，其余交给阈值。 */
export function resolveCmdVisibility({ cmdOverride, xtermHeight, panelHeight, compact } = {}) {
  if (cmdOverride === 'show') return { visible: true, reason: 'manual' };
  if (cmdOverride === 'hide') return { visible: false, reason: 'manual' };
  if (!compact) return { visible: true, reason: 'legacy' };
  const hidden = shouldHideCmdInput({ xtermHeight, panelHeight });
  return { visible: !hidden, reason: hidden ? 'threshold' : 'auto' };
}

/** 密度自适应兜底（ADR-7）：≥4 台并入一张画布时自动收紧。 */
export const COMPACT_DEVICE_THRESHOLD = 4;

export function shouldAutoCompact(deviceCount) {
  const count = Number(deviceCount);
  return Number.isFinite(count) && count >= COMPACT_DEVICE_THRESHOLD;
}

/** 广播输入任务拆分：空文本不产生任务，逐设备隔离。 */
export function broadcastPlan(text, deviceIds) {
  const payload = typeof text === 'string' ? text : '';
  const ids = Array.isArray(deviceIds) ? deviceIds.filter(id => typeof id === 'string' && id) : [];
  if (!payload) return [];
  return ids.map(id => ({ key: id, text: payload }));
}

/** 广播结果汇总：单设备失败只记录，不整体回滚，也不重试。 */
export function summarizeBroadcast(results) {
  const list = Array.isArray(results) ? results : [];
  const sent = list.filter(item => item && item.ok).map(item => item.key);
  const failed = list.filter(item => item && !item.ok).map(item => item.key);
  return { sent, failed, total: list.length };
}
