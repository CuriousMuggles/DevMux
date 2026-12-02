// ============================================================
// 命令面板（Ctrl+Shift+P）：把所有入口收进一个可搜索的列表。
// 纯排序逻辑在 palette-core.js；这里只负责 DOM、动作注册与执行。
// ============================================================
import { state } from './core.js';
import { moveSelection, rankActions } from './palette-core.js';
import { openNotificationCenter, showToast } from './notify.js';
import { sendWS } from './net.js';
import {
  loadCommandGroups,
  openBroadcastDialog,
  openTerminalFind,
  selectActiveDevice,
  setLayout,
} from './terminal.js';

let overlay = null;
let input = null;
let list = null;
let actions = [];
let filtered = [];
let selected = 0;
let lastFocus = null;
let quickCommandActions = [];
let quickCommandsLoaded = false;

function clickElement(selector) {
  const el = document.querySelector(selector);
  if (el) el.click();
  else showToast('warn', '命令面板', '这个入口当前不可用');
}

function deviceLabel(key) {
  const panel = state.terminals && state.terminals[key];
  const device = panel && panel.device;
  return (device && (device.serial || device.label)) || key;
}

function buildBaseActions() {
  const list = [
    { id: 'layout-grid', group: '布局', title: '布局：网格', keywords: 'grid 布局 排列', run: () => setLayout('grid') },
    { id: 'layout-horizontal', group: '布局', title: '布局：水平', keywords: 'horizontal 一行 横排', run: () => setLayout('horizontal') },
    { id: 'layout-vertical', group: '布局', title: '布局：垂直', keywords: 'vertical 竖排', run: () => setLayout('vertical') },
    { id: 'layout-single', group: '布局', title: '布局：单屏', keywords: 'single 单窗口 最大化', run: () => setLayout('single') },
    { id: 'terminal-find', group: '终端', title: '终端：查找当前终端', hint: 'Ctrl+F', keywords: 'find 搜索 查找', run: () => openTerminalFind() },
    { id: 'terminal-broadcast', group: '终端', title: '终端：广播输入', hint: '同一行命令写入多台设备', keywords: 'broadcast 广播 并行 input 批量', run: () => openBroadcastDialog() },
    { id: 'window-powershell', group: '终端', title: '终端：打开 PowerShell 窗口', keywords: 'powershell ps 本机', run: () => clickElement('#window-powershell') },
    { id: 'window-serial', group: '终端', title: '终端：打开串口窗口', keywords: 'serial com 串口', run: () => clickElement('#window-serial') },
    { id: 'tool-plugins', group: '插件', title: '插件：插件管理', keywords: 'plugin 安装 启用 更新', run: () => clickElement('#tools-plugins') },
    { id: 'tool-relay', group: '工具', title: '工具：跨机中转配置', keywords: 'relay 中转 远程 跨机', run: () => clickElement('#tools-relay') },
    { id: 'tool-adb-diagnostic', group: '工具', title: '工具：ADB 诊断', keywords: 'diagnostic adb 诊断 检查', run: () => clickElement('#device-diagnostic-btn') },
    { id: 'view-notifications', group: '视图', title: '视图：通知历史', keywords: 'toast 通知 消息 历史', run: () => openNotificationCenter() },
    { id: 'view-settings', group: '视图', title: '视图：设置', keywords: 'setting 设置 字体 设备数', run: () => clickElement('.tab[data-tab="settings"]') },
    { id: 'view-about', group: '视图', title: '视图：关于', keywords: 'about 版本 关于', run: () => clickElement('#help-about') },
  ];
  for (const key of state.knownKeys || []) {
    list.push({
      id: `device:${key}`,
      group: '设备',
      title: `设备：切到 ${deviceLabel(key)}`,
      keywords: `device 设备 ${key}`,
      run: () => selectActiveDevice(key),
    });
  }
  return list;
}

// 快捷指令动作：和命令框里的按钮同一条发送路径（write-terminal + 换行），
// 但只有真正打开过终端列表时才去拉一次指令集，避免面板一开就打后端。
function buildQuickCommandActions(groups) {
  const key = state.activeDevice;
  if (!key) return [];
  const out = [];
  for (const group of groups || []) {
    for (const command of (group && group.commands) || []) {
      if (!command || !command.cmd) continue;
      out.push({
        id: `cmd:${group.name}:${command.name}`,
        group: '快捷指令',
        title: `快捷指令：${command.name}`,
        hint: command.cmd,
        keywords: `command 指令 ${group.name} ${command.cmd}`,
        run: () => {
          sendWS({ type: 'write-terminal', key, data: `${command.cmd}\n` });
          showToast('info', '快捷指令', `发送: ${command.cmd}`);
        },
      });
    }
  }
  return out;
}

export function commandPaletteActions() {
  return buildBaseActions().concat(quickCommandActions);
}

function render() {
  if (!list) return;
  list.textContent = '';
  if (!filtered.length) {
    const empty = document.createElement('div');
    empty.className = 'cp-empty';
    empty.textContent = '没有匹配的命令';
    list.appendChild(empty);
    return;
  }
  if (selected >= filtered.length) selected = filtered.length - 1;
  filtered.forEach((action, index) => {
    const item = document.createElement('div');
    item.className = 'cp-item' + (index === selected ? ' selected' : '');
    item.setAttribute('role', 'option');
    item.setAttribute('aria-selected', index === selected ? 'true' : 'false');

    const title = document.createElement('span');
    title.className = 'cp-item-title';
    title.textContent = action.title;
    const group = document.createElement('span');
    group.className = 'cp-item-group';
    group.textContent = action.group || '';
    item.appendChild(title);
    item.appendChild(group);
    if (action.hint) {
      const hint = document.createElement('span');
      hint.className = 'cp-item-hint';
      hint.textContent = action.hint;
      item.appendChild(hint);
    }
    item.addEventListener('mousemove', () => {
      if (selected === index) return;
      selected = index;
      render();
    });
    item.addEventListener('click', () => runAt(index));
    list.appendChild(item);
  });
  const active = list.querySelector('.cp-item.selected');
  if (active && active.scrollIntoView) active.scrollIntoView({ block: 'nearest' });
}

function refresh(query) {
  filtered = rankActions(actions, query);
  selected = 0;
  render();
}

function runAt(index) {
  const action = filtered[index];
  if (!action) return;
  closeCommandPalette();
  try {
    action.run();
  } catch (error) {
    showToast('error', '命令面板', `执行失败：${error && error.message ? error.message : error}`);
  }
}

export function isCommandPaletteOpen() {
  return !!(overlay && !overlay.hidden);
}

export function openCommandPalette() {
  if (!overlay) return;
  actions = commandPaletteActions();
  lastFocus = document.activeElement;
  overlay.hidden = false;
  input.value = '';
  refresh('');
  input.focus();
  // 快捷指令是异步来源：先给界面，拿到数据后再并进列表并保持当前输入。
  if (!quickCommandsLoaded) {
    quickCommandsLoaded = true;
    loadCommandGroups()
      .then((groups) => {
        quickCommandActions = buildQuickCommandActions(groups);
        if (isCommandPaletteOpen()) {
          actions = commandPaletteActions();
          refresh(input.value);
        }
      })
      .catch(() => {});
  }
}

export function closeCommandPalette() {
  if (!overlay) return;
  overlay.hidden = true;
  if (lastFocus && lastFocus.focus) {
    try { lastFocus.focus(); } catch (e) { /* 元素可能已随终端销毁 */ }
  }
  lastFocus = null;
}

function buildDom() {
  overlay = document.createElement('div');
  overlay.className = 'cp-overlay';
  overlay.hidden = true;

  const panel = document.createElement('div');
  panel.className = 'cp-panel';
  panel.setAttribute('role', 'dialog');
  panel.setAttribute('aria-modal', 'true');
  panel.setAttribute('aria-label', '命令面板');

  input = document.createElement('input');
  input.className = 'cp-input';
  input.type = 'text';
  input.placeholder = '输入命令、设备名或工具名…';
  input.spellcheck = false;
  input.autocomplete = 'off';

  list = document.createElement('div');
  list.className = 'cp-list';
  list.setAttribute('role', 'listbox');

  const footer = document.createElement('div');
  footer.className = 'cp-footer';
  footer.innerHTML = '<span>↑↓ 选择</span><span>Enter 执行</span><span>Esc 关闭</span><span class="cp-footer-brand">命令面板</span>';

  panel.appendChild(input);
  panel.appendChild(list);
  panel.appendChild(footer);
  overlay.appendChild(panel);
  document.body.appendChild(overlay);

  input.addEventListener('input', () => refresh(input.value));
  input.addEventListener('keydown', (event) => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      selected = moveSelection(selected, 1, filtered.length);
      render();
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      selected = moveSelection(selected, -1, filtered.length);
      render();
    } else if (event.key === 'Enter') {
      event.preventDefault();
      runAt(selected);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      closeCommandPalette();
    }
  });
  overlay.addEventListener('mousedown', (event) => {
    if (event.target === overlay) closeCommandPalette();
  });
}

export function initCommandPalette() {
  if (overlay) return;
  buildDom();
  window.addEventListener('keydown', (event) => {
    if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
    if (event.key.toLowerCase() !== 'p' || !event.shiftKey) return;
    event.preventDefault();
    event.stopPropagation();
    if (isCommandPaletteOpen()) closeCommandPalette();
    else openCommandPalette();
  }, true);
}
