const svgNamespace = 'http://www.w3.org/2000/svg';

export function icon(name) {
  const frame = document.createElement('span');
  frame.className = 'icon';
  frame.setAttribute('aria-hidden', 'true');
  const svg = document.createElementNS(svgNamespace, 'svg');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('focusable', 'false');
  const shape = document.createElementNS(svgNamespace, 'use');
  shape.setAttribute('href', new URL(`./kb-icons.svg#reicon-${name}`, import.meta.url).href);
  svg.append(shape);
  frame.append(svg);
  return frame;
}

export function createCommandMenu(trigger, menu, submenu, run) {
  // Bootstrap styles dropdown items. It has no desktop submenu intent handling, so this menu keeps the existing delays and safe triangle.
  const openDelay = 180;
  const closeDelay = 280;
  const entriesByButton = new WeakMap();
  let entries = [];
  let activeTrigger = null;
  let parentButton = null;
  let aimOrigin = null;
  let hoverTarget = null;
  let hoverTimer;

  function menuButton(entry) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'dropdown-item';
    button.tabIndex = -1;
    button.setAttribute('role', 'menuitem');
    if (entry.selected) button.setAttribute('aria-current', 'true');
    if (entry.icon) button.append(icon(entry.icon));
    button.append(document.createTextNode(entry.label));
    if (entry.children) {
      button.setAttribute('aria-haspopup', 'menu');
      button.setAttribute('aria-expanded', 'false');
      button.setAttribute('aria-controls', submenu.id);
      const arrow = icon('right');
      arrow.classList.add('menu-arrow');
      button.append(arrow);
    }
    entriesByButton.set(button, entry);
    return button;
  }

  function place(layer, left, top) {
    const viewport = document.documentElement;
    layer.style.left = `${Math.max(8, Math.min(left, viewport.clientWidth - layer.offsetWidth - 8))}px`;
    layer.style.top = `${Math.max(8, Math.min(top, viewport.clientHeight - layer.offsetHeight - 8))}px`;
  }

  function stopHover() {
    clearTimeout(hoverTimer);
    hoverTarget = null;
  }

  function defer(target, delay, action) {
    if (target === hoverTarget) return;
    stopHover();
    hoverTarget = target;
    hoverTimer = setTimeout(() => {
      hoverTarget = null;
      action();
    }, delay);
  }

  function closeSubmenu(returnFocus = false) {
    const previous = parentButton;
    previous?.setAttribute('aria-expanded', 'false');
    submenu.hidden = true;
    parentButton = null;
    aimOrigin = null;
    if (returnFocus) previous?.focus();
  }

  function close(returnFocus = false) {
    stopHover();
    closeSubmenu();
    menu.hidden = true;
    const previous = activeTrigger;
    activeTrigger = null;
    previous?.setAttribute('aria-expanded', 'false');
    if (returnFocus && previous?.isConnected && !previous.hidden) previous.focus();
  }

  function openFor(anchor, commands, keyboard = false) {
    if (!commands.length) return;
    close();
    activeTrigger = anchor;
    menu.setAttribute('aria-labelledby', anchor.id);
    menu.replaceChildren(...commands.map(menuButton));
    menu.hidden = false;
    const bounds = anchor.getBoundingClientRect();
    place(menu, bounds.right - menu.offsetWidth, bounds.bottom + 8);
    const parent = menu.getBoundingClientRect();
    const width = menu.offsetWidth;
    menu.dataset.side = parent.right + width + 16 <= document.documentElement.clientWidth ? 'right'
      : parent.left >= width + 16 ? 'left' : 'overlap';
    anchor.setAttribute('aria-expanded', 'true');
    if (keyboard) menu.querySelector('button').focus();
  }

  function openSubmenu(button, point = null) {
    if (menu.hidden || !menu.contains(button)) return;
    stopHover();
    closeSubmenu();
    parentButton = button;
    button.setAttribute('aria-expanded', 'true');
    submenu.setAttribute('aria-label', entriesByButton.get(button).label);
    const children = entriesByButton.get(button).children;
    const side = menu.dataset.side;
    const back = { label: '返回', icon: 'left', back: true };
    submenu.replaceChildren(...(side === 'overlap' ? [back, ...children] : children).map(menuButton));
    submenu.hidden = false;
    const parent = menu.getBoundingClientRect();
    const opener = button.getBoundingClientRect();
    const left = side === 'right' ? parent.right + 8 : side === 'left' ? parent.left - submenu.offsetWidth - 8 : parent.left;
    place(submenu, left, side === 'overlap' ? parent.top : opener.top - 8);
    aimOrigin = point;
  }

  function insideSafeTriangle(point) {
    if (!aimOrigin || submenu.hidden || menu.dataset.side === 'overlap') return false;
    const box = submenu.getBoundingClientRect();
    const edge = menu.dataset.side === 'left' ? box.right : box.left;
    if (Math.abs(edge - aimOrigin.x) < 1) return false;
    const upper = { x: edge, y: box.top };
    const lower = { x: edge, y: box.bottom };
    const cross = (a, b) => (point.x - a.x) * (b.y - a.y) - (point.y - a.y) * (b.x - a.x);
    const sides = [cross(aimOrigin, upper), cross(upper, lower), cross(lower, aimOrigin)];
    return sides.every((value) => value >= 0) || sides.every((value) => value <= 0);
  }

  function toggleFor(anchor, commands, keyboard) {
    if (activeTrigger === anchor) close();
    else openFor(anchor, commands, keyboard);
  }

  trigger.addEventListener('click', (event) => toggleFor(trigger, entries, event.detail === 0));

  function handleChoice(event) {
    const button = event.target.closest('button');
    const entry = entriesByButton.get(button);
    if (!entry) return;
    if (entry.children) {
      if (button === parentButton) closeSubmenu();
      else {
        openSubmenu(button);
        submenu.querySelector('button').focus();
      }
    } else if (entry.back) {
      closeSubmenu(true);
    } else {
      close(true);
      run(entry.action);
    }
  }

  menu.addEventListener('click', handleChoice);
  submenu.addEventListener('click', handleChoice);

  document.addEventListener('pointermove', (event) => {
    if (event.pointerType !== 'mouse' || menu.hidden) return;
    const point = { x: event.clientX, y: event.clientY };
    const candidate = event.target.closest('button');
    const button = menu.contains(candidate) ? candidate : null;
    if (submenu.contains(event.target)) {
      stopHover();
      return;
    }
    if (parentButton && button === parentButton) {
      aimOrigin = point;
      stopHover();
      return;
    }
    if (insideSafeTriangle(point)) {
      stopHover();
      return;
    }
    if (entriesByButton.get(button)?.children) defer(button, openDelay, () => openSubmenu(button, point));
    else if (menu.contains(event.target) || activeTrigger?.contains(event.target)) defer('submenu', closeDelay, closeSubmenu);
    else defer('all', closeDelay, close);
  });

  document.addEventListener('pointerout', (event) => {
    if (!menu.hidden && event.pointerType === 'mouse' && event.relatedTarget === null) defer('all', closeDelay, close);
  });
  document.addEventListener('pointerdown', (event) => {
    if (!menu.hidden && ![activeTrigger, menu, submenu].some((layer) => layer?.contains(event.target))) close();
  });
  window.addEventListener('resize', () => close());
  document.addEventListener('scroll', (event) => {
    if (event.target !== menu && event.target !== submenu) close();
  }, { capture: true, passive: true });

  document.addEventListener('keydown', (event) => {
    if (menu.hidden) {
      if (event.key === 'ArrowDown' && event.target === trigger) {
        event.preventDefault();
        openFor(trigger, entries, true);
      }
      return;
    }
    if (event.key === 'Tab') {
      close(true);
      return;
    }
    const inSubmenu = submenu.contains(event.target);
    if (event.key === 'Escape' || (event.key === 'ArrowLeft' && inSubmenu)) {
      event.preventDefault();
      stopHover();
      if (parentButton) closeSubmenu(true);
      else close(true);
      return;
    }
    if (event.key === 'ArrowRight' && entriesByButton.get(event.target)?.children) {
      event.preventDefault();
      openSubmenu(event.target);
      submenu.querySelector('button').focus();
      return;
    }
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const buttons = [...(inSubmenu ? submenu : menu).querySelectorAll('button')];
    const index = buttons.indexOf(event.target);
    const offset = event.key === 'ArrowDown' ? 1 : -1;
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1
      : index < 0 ? (offset === 1 ? 0 : buttons.length - 1) : (index + offset + buttons.length) % buttons.length;
    buttons[next]?.focus();
  });

  function setEntries(value) {
    if (activeTrigger === trigger) close();
    entries = value;
    trigger.hidden = !entries.length;
  }

  return { close, setEntries, openFor, toggleFor };
}
