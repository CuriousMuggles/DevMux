let terminalContextMenu = null;

function dismissContextMenu(event) {
  if (event && terminalContextMenu && event.target instanceof Node
      && terminalContextMenu.contains(event.target)) return;
  closeTerminalContextMenu();
}

function contextMenuKeydown(event) {
  if (event.key === 'Escape') closeTerminalContextMenu();
}

function closeTerminalContextMenu() {
  if (!terminalContextMenu) return;
  terminalContextMenu.remove();
  terminalContextMenu = null;
  document.removeEventListener('mousedown', dismissContextMenu, true);
  document.removeEventListener('keydown', contextMenuKeydown, true);
}

function applyMenuItem(item, paste) {
  item.disabled = !paste.enabled;
  item.setAttribute('aria-disabled', paste.enabled ? 'false' : 'true');
  item.title = paste.reason || '';
  item.classList.toggle('disabled', !paste.enabled);
}

export function serialToolbarMenuItems(panel) {
  return Array.from(panel.querySelectorAll('.serial-toolbar [data-serial-menu-action]'), control => {
    const title = control.title;
    return {
      id: control.dataset.serialMenuAction,
      title,
      enabled: !control.disabled,
      activate() {
        // 控件的状态可能在菜单打开后变化。只执行用户刚看到的动作。
        if (control.isConnected && !control.disabled && control.title === title) control.click();
      },
    };
  });
}

function positionMenu(menu, x, y, rect = menu.getBoundingClientRect()) {
  menu.style.left = Math.max(4, Math.min(x, window.innerWidth - rect.width - 8)) + 'px';
  menu.style.top = Math.max(4, Math.min(y, window.innerHeight - rect.height - 8)) + 'px';
}

export function positionUploadPicker(picker) {
  if (!picker) return;
  const menu = picker.querySelector('.fo-local-picker-menu');
  if (!menu || menu.style.display === 'none') return;
  const anchor = picker.getBoundingClientRect();
  if (!anchor.width || !anchor.height) return;
  const size = menu.getBoundingClientRect();
  const above = anchor.top - size.height - 4;
  positionMenu(menu, anchor.left, above >= 4 ? above : anchor.bottom + 4, size);
}

export function showTerminalContextMenu({ x, y, items, readPaste }) {
  closeTerminalContextMenu();
  const menu = document.createElement('div');
  menu.className = 'terminal-context-menu';
  menu.setAttribute('role', 'menu');
  menu.setAttribute('aria-label', '终端操作');
  for (const item of items) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'terminal-context-item';
    button.dataset.menuId = item.id;
    button.setAttribute('role', 'menuitem');
    button.textContent = item.title;
    applyMenuItem(button, item);
    if (item.id !== 'paste' && !item.enabled && item.reason) {
      const reason = document.createElement('small');
      reason.className = 'terminal-context-reason';
      reason.textContent = item.reason;
      button.appendChild(reason);
    }
    button.addEventListener('click', () => {
      closeTerminalContextMenu();
      item.activate();
    });
    menu.appendChild(button);
  }
  document.body.appendChild(menu);
  positionMenu(menu, x, y);
  terminalContextMenu = menu;
  document.addEventListener('mousedown', dismissContextMenu, true);
  document.addEventListener('keydown', contextMenuKeydown, true);
  const paste = menu.querySelector('[data-menu-id="paste"]');
  if (paste) readPaste().then(guard => {
    if (menu.isConnected) applyMenuItem(paste, guard);
  }).catch(() => {});
  return menu;
}
