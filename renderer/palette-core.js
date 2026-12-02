// ============================================================
// 命令面板的纯逻辑：动作排序与选中项移动。
// 不碰 DOM、不 import 任何界面模块，便于在 Node 里直接测（见 tests/test_command_palette.py）。
// ============================================================

// 动作分组顺序即面板里的默认呈现顺序；分组名同时用于测试断言「覆盖了哪几类动作」。
export const ACTION_GROUPS = Object.freeze([
  '布局', '设备', '终端', '工具', '插件', '快捷指令', '视图',
]);

export function normalizeQuery(query) {
  return String(query == null ? '' : query).trim().toLowerCase();
}

// 打分只有三档语义：前缀命中 > 子串命中 > 关键词命中 > 子序列命中。
// 同分时保持调用方给的顺序（稳定），避免同一个词在两次输入间跳来跳去。
function scoreOf(action, query) {
  const title = String(action.title || '').toLowerCase();
  if (!title) return -1;
  if (title.startsWith(query)) return 1000 - title.length;
  const at = title.indexOf(query);
  if (at >= 0) return 800 - at * 4 - title.length;
  const keywords = (Array.isArray(action.keywords)
    ? action.keywords.join(' ')
    : String(action.keywords == null ? '' : action.keywords)).toLowerCase();
  if (keywords.includes(query)) return 500 - title.length;
  // 子序列：允许「yjzd」命中「一键诊断」这类跳字输入
  let cursor = 0;
  for (const ch of title) {
    if (ch === query[cursor]) cursor += 1;
    if (cursor === query.length) break;
  }
  return cursor === query.length ? 200 - title.length : -1;
}

export function rankActions(actions, query) {
  const list = (Array.isArray(actions) ? actions : [])
    .filter((action) => action && action.title && action.enabled !== false);
  const normalized = normalizeQuery(query);
  if (!normalized) return list.slice();
  return list
    .map((action, index) => ({ action, index, score: scoreOf(action, normalized) }))
    .filter((item) => item.score >= 0)
    .sort((a, b) => (b.score - a.score) || (a.index - b.index))
    .map((item) => item.action);
}

// 上下移动选中项：到头之后循环，符合命令面板的常见手感。
export function moveSelection(current, delta, total) {
  if (!Number.isInteger(total) || total <= 0) return -1;
  const start = Number.isInteger(current) && current >= 0 && current < total ? current : 0;
  const next = (start + delta) % total;
  return next < 0 ? next + total : next;
}
