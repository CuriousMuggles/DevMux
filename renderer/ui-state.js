// ============================================================
// UI 状态持久化与交互开关（阶段 1）
// ============================================================
// 这一层是纯逻辑：不读 DOM、不依赖 window，storage 由调用方注入（省略时
// 在浏览器里自动用 localStorage），因此可以用 Node 直接单元测试
// （tests/test_ui_state.py）。
//
// D-3：layout / fontSize / cmdHistory 写 localStorage；
//      紧凑态 compact / cmdOverride 只在内存 state，绝不写盘
//      （避免跨会话恢复与阈值自动隐藏冲突）。
// D-4：DEVMUX_UI_COMPACT 默认启用新交互，=0 退回旧路径，
//      未设置 / 非法值一律回落默认（启用）。
// ============================================================

export const UI_STATE_KEY = 'devmux-ui-state-v1';

// 只有这三个字段允许持久化；紧凑态与命令行覆盖态不在此列。
export const PERSISTED_FIELDS = Object.freeze(['layout', 'fontSize', 'cmdHistory']);

export const UI_DEFAULTS = Object.freeze({
  layout: 'grid',
  fontSize: 13,
  cmdHistory: [],
});

const VALID_LAYOUTS = new Set(['grid', 'horizontal', 'vertical', 'single']);
const HISTORY_LIMIT = 50;

function _storage(storage) {
  // 浏览器环境省略 storage 时用 localStorage；Node 测试必须显式注入。
  if (storage) return storage;
  return (typeof localStorage !== 'undefined') ? localStorage : null;
}

/** D-4：只有精确值 '0' 关闭新交互；其余（含未设置/非法值）一律启用。 */
export function isCompactEnabled(raw) {
  return String(raw).trim() !== '0';
}

function _sanitize(raw) {
  const out = {
    layout: UI_DEFAULTS.layout,
    fontSize: UI_DEFAULTS.fontSize,
    cmdHistory: [],
  };
  if (!raw || typeof raw !== 'object') return out;
  if (VALID_LAYOUTS.has(raw.layout)) out.layout = raw.layout;
  const size = Number(raw.fontSize);
  if (Number.isInteger(size) && size >= 8 && size <= 32) out.fontSize = size;
  if (Array.isArray(raw.cmdHistory)) {
    out.cmdHistory = raw.cmdHistory
      .filter(x => typeof x === 'string')
      .slice(-HISTORY_LIMIT);
  }
  return out;
}

/** 读取持久化状态；旧值缺失 / JSON 损坏 / 字段非法时逐项回落默认，不抛异常。 */
export function loadUiState(storage) {
  const store = _storage(storage);
  try {
    const text = store && store.getItem(UI_STATE_KEY);
    if (!text) return _sanitize(null);
    return _sanitize(JSON.parse(text));
  } catch {
    return _sanitize(null);
  }
}

/**
 * 写回持久化状态。只落 PERSISTED_FIELDS 三个字段：
 * 传入 compact / cmdOverride 等字段会被静默忽略（会话内记忆，不写盘）。
 */
export function saveUiState(patch, storage) {
  const store = _storage(storage);
  if (!store) return false;
  try {
    const current = loadUiState(store);
    const merged = {
      layout: patch && 'layout' in patch ? patch.layout : current.layout,
      fontSize: patch && 'fontSize' in patch ? patch.fontSize : current.fontSize,
      cmdHistory: patch && 'cmdHistory' in patch ? patch.cmdHistory : current.cmdHistory,
    };
    store.setItem(UI_STATE_KEY, JSON.stringify(_sanitize(merged)));
    return true;
  } catch {
    return false;
  }
}

/** 读取当前持久化的命令历史（每个终端面板创建时用它初始化自己的数组副本）。 */
export function loadCmdHistory(storage) {
  return loadUiState(storage).cmdHistory.slice();
}

/**
 * 追加一条命令历史并写盘，返回合并后的数组。
 * 单 key 全局历史：多终端各自 push 后回写不会互相覆盖（都基于同一持久化源重建）。
 */
export function appendCmdHistory(text, storage) {
  const store = _storage(storage);
  const history = loadCmdHistory(store);
  if (typeof text === 'string' && text && history[history.length - 1] !== text) {
    history.push(text);
    if (history.length > HISTORY_LIMIT) history.shift();
  }
  saveUiState({ cmdHistory: history }, store);
  return history;
}
