import { icon } from './kb-ui.js';
import { internalPath, publicPath, requestApi } from './vendor/secondary-runtime.js';
import {
  VIEW_FRAGMENTS, VIEW_MODULES, canSearch, resolveAppRoute, settingsViewsFor, viewBodyClass,
} from './app-shell-routes.mjs';
import {
  loadMe, loadSession, resetSession, setActiveView, setNavigator,
} from './app-shell-runtime.mjs';

const $ = (id) => document.getElementById(id);
const root = $('view-root');
const workspacePanel = $('workspace-view');
const body = document.body;
const localIdentity = body.dataset.localIdentity !== 'false';
const fragmentCache = new Map();
let current = null;
let session = null;
let me = null;
let workspaceImport = null;
let workspaceModule = null;
let workspaceReady = null;
let routeTask = Promise.resolve();
let routeGeneration = 0;
let importSequence = 0;

function resolveRouteUrl(url) {
  const path = internalPath(url.pathname);
  return resolveAppRoute(path, { localIdentity });
}

function normalizeInternalPath(path) {
  if (localIdentity && path === '/kb') return '/kb/workspace';
  return path;
}

function closeAccount() {
  const account = $('account');
  if (account) account.open = false;
}

function markHeaderCurrent() {
  const path = internalPath(location.pathname);
  const section = new URLSearchParams(location.search).get('view');
  const states = {
    'account-link': path === '/kb/account' || /^\/kb\/items\//i.test(path),
    'dingtalk-workspace': path === '/kb/dingtalk',
    'user-admin-link': path === '/kb/admin/users',
    'workspace-settings': path === '/kb/workspace' && section === 'settings',
  };
  for (const [id, active] of Object.entries(states)) {
    const entry = $(id);
    if (!entry) continue;
    if (active) entry.setAttribute('aria-current', 'page');
    else entry.removeAttribute('aria-current');
  }
}

function renderHeaderUser() {
  $('username').textContent = session.displayName;
  $('avatar').textContent = Array.from(session.displayName)[0] || '';
  $('account').hidden = false;
  $('search-form').hidden = !canSearch(me, { localIdentity });
  $('account-link').hidden = !localIdentity;
  $('dingtalk-workspace').hidden = !localIdentity;
  $('user-admin-link').hidden = !localIdentity || !me.systemAdmin;
  $('workspace-settings').hidden = settingsViewsFor(me, { localIdentity }).length === 0;
  markHeaderCurrent();
}

function renderHeaderGuest() {
  $('account').hidden = true;
  $('account').open = false;
  $('search-form').hidden = true;
  markHeaderCurrent();
}

async function hydrateHeader() {
  const [sessionResult, meResult] = await Promise.allSettled([loadSession(), loadMe()]);
  if (sessionResult.status !== 'fulfilled' || meResult.status !== 'fulfilled') {
    session = null;
    me = null;
    renderHeaderGuest();
    return;
  }
  session = sessionResult.value;
  me = meResult.value;
  renderHeaderUser();
}

async function logout() {
  closeAccount();
  const active = session;
  if (active) {
    try {
      await requestApi(publicPath('/api/v1/session/logout'), {
        method: 'POST', headers: { 'X-CSRF-Token': active.csrfToken },
      });
    } catch {
      // 退出请求失败也返回登录页，避免残留页面继续使用旧会话。
    }
  }
  sessionStorage.removeItem('kb-workspace-return');
  sessionStorage.removeItem('kb-after-login');
  resetSession();
  if (localIdentity) location.replace(publicPath('/kb/login'));
  else location.replace(publicPath('/kb'));
}

function submitSearch() {
  const query = $('query').value.trim();
  if (!query) {
    $('query').focus();
    return;
  }
  if (current?.view === 'workspace' && workspaceModule?.searchFromHeader) {
    void (async () => {
      if (workspaceReady) await workspaceReady;
      await workspaceModule.searchFromHeader();
    })();
    return;
  }
  const params = new URLSearchParams({ q: query });
  if ($('search-from').value) params.set('from', $('search-from').value);
  if ($('search-to').value) params.set('to', $('search-to').value);
  void navigate('/kb/workspace?' + params);
}

function setupHeader() {
  const header = $('site-header');
  for (const slot of header.querySelectorAll('[data-icon]')) slot.replaceWith(icon(slot.dataset.icon));
  $('logout').addEventListener('click', () => void logout());
  $('workspace-settings').addEventListener('click', () => {
    closeAccount();
    void navigate('/kb/workspace?view=settings');
  });
  $('search-form').addEventListener('submit', (event) => {
    event.preventDefault();
    submitSearch();
  });
  document.addEventListener('click', (event) => {
    const account = $('account');
    if (account.open && !account.contains(event.target)) closeAccount();
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && $('account').open) {
      closeAccount();
      $('account').querySelector('summary')?.focus();
    }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k' && !$('search-form').hidden) {
      event.preventDefault();
      $('query').focus();
    }
  });
  window.addEventListener('kb:auth-lost', () => {
    session = null;
    me = null;
    renderHeaderGuest();
  });
}

function loadFragment(name) {
  if (!fragmentCache.has(name)) {
    const pending = fetch(publicPath('/kb/assets/' + name), { credentials: 'same-origin', cache: 'no-store' })
      .then(async (response) => {
        if (!response.ok) throw new Error(`页面资源加载失败（HTTP ${response.status}）。`);
        return (await response.text()).replaceAll('{{KB_URL_PREFIX}}', publicPath(''));
      });
    fragmentCache.set(name, pending);
    pending.catch(() => fragmentCache.delete(name));
  }
  return fragmentCache.get(name);
}

function buildPanel(route, html) {
  const parsed = new DOMParser().parseFromString(html, 'text/html');
  const panel = document.createElement('div');
  panel.className = 'view-panel';
  panel.dataset.view = route.view;
  panel.append(...Array.from(parsed.body.childNodes));
  return panel;
}

function errorPanel(error) {
  const panel = document.createElement('div');
  panel.className = 'view-panel';
  const message = document.createElement('p');
  message.className = 'shell-view-error alert alert-danger';
  message.setAttribute('role', 'alert');
  message.textContent = error?.message || '页面加载失败，请稍后重试。';
  panel.append(message);
  return panel;
}

function showPanel(panel, route) {
  if (current && current.panel !== panel) {
    window.dispatchEvent(new CustomEvent('kb:viewhide', { detail: { view: current.view } }));
    current.panel.remove();
  }
  if (!panel.isConnected) root.append(panel);
  current = { view: route.view, panel, route };
  body.className = `kb-secondary kb-shell ${viewBodyClass(route.view)}`.trim();
  document.title = route.title;
  setActiveView(route.view);
  markHeaderCurrent();
  window.scrollTo(0, 0);
}

function setPanelError(panel, error) {
  const message = document.createElement('p');
  message.className = 'shell-view-error alert alert-danger';
  message.setAttribute('role', 'alert');
  message.textContent = error?.message || '页面加载失败，请稍后重试。';
  panel.append(message);
}

function loadWorkspaceModule() {
  workspaceImport ??= import(new URL('./kb.js', import.meta.url).href)
    .then((module) => {
      workspaceModule = module;
      workspaceReady = module.ready;
      return module;
    })
    .catch((error) => {
      workspaceImport = null;
      throw error;
    });
  return workspaceImport;
}

async function enterWorkspace(route, { initial = false, isCurrent = () => true } = {}) {
  const firstMount = !workspaceImport;
  showPanel(workspacePanel, route);
  try {
    const module = await loadWorkspaceModule();
    await module.ready;
    if (!isCurrent()) return;
    if (!initial && !firstMount) await module.applyLocation();
  } catch (error) {
    setPanelError(workspacePanel, error);
  }
}

async function enterSubView(route, { isCurrent = () => true } = {}) {
  let panel;
  try {
    const html = await loadFragment(VIEW_FRAGMENTS[route.view]);
    if (!isCurrent()) return;
    panel = buildPanel(route, html);
  } catch (error) {
    if (isCurrent()) showPanel(errorPanel(error), route);
    return;
  }
  showPanel(panel, route);
  const moduleUrl = new URL(VIEW_MODULES[route.view], import.meta.url).href + '?view=' + (++importSequence);
  try {
    await import(moduleUrl);
  } catch (error) {
    setPanelError(panel, error);
  }
}

async function showRoute(route, { initial = false, isCurrent = () => true } = {}) {
  if (route.view === 'workspace') {
    if (current?.view === 'workspace') {
      markHeaderCurrent();
      const module = await loadWorkspaceModule();
      await module.ready;
      if (!isCurrent()) return;
      await module.applyLocation();
      return;
    }
    await enterWorkspace(route, { initial, isCurrent });
    return;
  }
  await enterSubView(route, { isCurrent });
}

function scheduleRoute(route, options = {}) {
  const generation = ++routeGeneration;
  const isCurrent = () => generation === routeGeneration;
  const task = async () => {
    if (!isCurrent()) return;
    try {
      await showRoute(route, { ...options, isCurrent });
    } catch (error) {
      console.error(error);
    }
  };
  routeTask = routeTask.then(task, task);
  return routeTask;
}

async function navigate(target, { replace = false } = {}) {
  if (typeof target !== 'string' || !target.startsWith('/kb')) {
    location.assign(target);
    return;
  }
  const normalized = normalizeInternalPath(target);
  const url = new URL(publicPath(normalized), location.origin);
  const route = resolveRouteUrl(url);
  if (!route) {
    location.assign(url.href);
    return;
  }
  const next = url.pathname + url.search + url.hash;
  const here = location.pathname + location.search + location.hash;
  closeAccount();
  if (next === here) {
    if (route.view === 'workspace') await scheduleRoute(route);
    return;
  }
  if (replace) history.replaceState({ kbView: route.view }, '', next);
  else history.pushState({ kbView: route.view }, '', next);
  await scheduleRoute(route);
}

function setupLinkInterception() {
  document.addEventListener('click', (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const anchor = event.target instanceof Element ? event.target.closest('a[href]') : null;
    if (!anchor || (anchor.target && anchor.target !== '_self') || anchor.hasAttribute('download')) return;
    const raw = anchor.getAttribute('href');
    if (!raw || raw.startsWith('#') || raw.startsWith('javascript:')) return;
    const url = new URL(anchor.href, location.origin);
    if (url.origin !== location.origin) return;
    const internal = internalPath(url.pathname);
    if (!internal) return;
    if (!resolveAppRoute(internal, { localIdentity })) return;
    event.preventDefault();
    closeAccount();
    void navigate(internal + url.search + url.hash);
  });
  window.addEventListener('popstate', () => {
    const route = resolveRouteUrl(new URL(location.href));
    if (route) void scheduleRoute(route);
  });
}

async function boot() {
  setupHeader();
  setupLinkInterception();
  setNavigator(navigate);
  const route = resolveRouteUrl(new URL(location.href));
  if (!route) {
    body.classList.remove('kb-booting');
    return;
  }
  void hydrateHeader();
  if (route.view !== 'workspace') workspacePanel.remove();
  await scheduleRoute(route, { initial: true });
  body.classList.remove('kb-booting');
}

void boot().catch((error) => {
  body.classList.remove('kb-booting');
  console.error(error);
});
