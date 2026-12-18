import { extractNamingValues } from './naming-extract.js';
import { createCommandMenu, icon } from './kb-ui.js';
import { createIngestWorkspace } from './kb-ingest.js';
import { createItemPolicyEditor } from './item-policy.js';
import { showSuggestions } from './upload-tags.js';
import { createPersonalTags } from './personal-tags.js';
import { createWriteAttempt } from './write-attempt.mjs';
import { settingsViews, settingsViewsFor } from './app-shell-routes.mjs';
import { createSpaceAdmin } from './space-admin.js';
import {
  checkpointId, clearCheckpoint, clearCheckpoints, manifestDigest, planResume, planUnknownCompletion,
  readCheckpoint, writeCheckpoint,
} from './upload-checkpoint.mjs';
import { toSearchPeriod } from './search-period.mjs';
import { catalogKinds, fileTypes, isTreeType, kindsForType } from './catalog-tree.mjs';
import { acceptsUploadFolder, canChooseUploadFolder, defaultUploadFolder } from './upload-folder.mjs';
import {
  getActiveView, loadMe, loadSession, navigate as shellNavigate, notifyAuthLost, resetSession,
} from './app-shell-runtime.mjs';
import { createStore, internalPath, publicPath, requestApi, requestApiEnvelope } from './vendor/secondary-runtime.js';

const $ = (id) => document.getElementById(id);
const resourcePattern = /^\/kb\/items\/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/i;
const idPattern = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const localWorkspace = internalPath(location.pathname) === '/kb/workspace';
const returnKey = 'kb-after-login';
const BATCH_MOVE_LIMIT = 50;
const FAVORITES_PAGE_SIZE = 24;
const PERSONAL_PUBLICATION_MODULES = ['personal', 'preview', 'upload', 'publishing'];
const mimeTypes = {
  pdf: 'application/pdf', png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp', bmp: 'image/bmp',
  mp3: 'audio/mpeg', wav: 'audio/wav', amr: 'audio/amr', mp4: 'video/mp4', m4a: 'audio/mp4', webm: 'video/webm', zip: 'application/zip',
  txt: 'text/plain', log: 'text/plain', md: 'text/markdown', csv: 'text/csv', tsv: 'text/tab-separated-values', json: 'application/json',
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
};
const kindNames = { FOLDER: '文件夹', DOCUMENT: '文档', CHAT_MESSAGE: '聊天', CHAT_ATTACHMENT: '聊天附件',
  MEETING_RECORDING: '会议录像', MEETING_TRANSCRIPT: '会议转写', MEETING_MINUTES: '会议纪要', MEETING_ATTACHMENT: '会议附件' };
const stateNames = { ACTIVE: '已上架', PENDING: '待审核', TRASHED: '已删除', PURGING: '清理中', PURGED: '已清理' };
const viewTitles = { all: '全部资料', directory: '资料目录', starred: '我的收藏', trash: '已删除', manage: '资料管理', audit: '审计记录', search: '搜索结果', jobs: '采集任务' };
const sourceNames = { DINGTALK: '钉钉', DINGTALK_MEETING: '钉钉会议', WECOM: '企业微信', TENCENT_MEETING: '腾讯会议',
  FEISHU: '飞书', FEISHU_MEETING: '飞书会议' };
const declaredSourceNames = { ...sourceNames, OTHER: '其他平台' };
const centeredListHeaders = new Set(['所属空间', '空间', '来源', '更新时间', '时间', '平台']);
const jobNames = { BACKFILL: '历史回补', INCREMENTAL: '增量采集', IMPORT: '授权导入' };
const jobStates = { QUEUED: '待执行', RUNNING: '执行中', COMPLETED: '已完成', FAILED: '失败', NEEDS_ATTENTION: '待处理',
  WAITING_SOURCE: '等待来源产物', PENDING: '待归档', STORED: '已归档', BLOCKED: '授权受限', NOT_GENERATED: '源端未生成' };
const workspaceUi = createStore(() => ({
  view: 'all', query: '', type: 'all', favorites: new Set(), selecting: false, selected: new Set(),
  searchFrom: '', searchTo: '',
}));
const viewState = workspaceUi.getState;
const model = {
  session: null, spaces: [], space: null, folders: [], cursor: null, collection: 0,
  personalSpace: null, personalSpaceRequest: null, modules: null, navigating: false,
  details: 0, preview: 0, upload: null, uploadBusy: false, systemAdmin: false,
  modalPreview: null, ingestSpaces: [],
  movable: new Map(), batchBusy: false, batchAttempt: null,
  expandedFolders: new Set(),
  detail: null,
};
const itemMenu = createCommandMenu($('item-menu-trigger'), $('item-menu'), $('item-submenu'), run);
let editorAttempt = null;

function releaseEditorAttempt() {
  editorAttempt?.clear();
  editorAttempt = null;
}

class RequestFailure extends Error {
  constructor(message, { code, traceId, status, ossStatus } = {}) {
    super(message);
    Object.assign(this, { code, traceId, status, ossStatus });
  }
}

const ingest = createIngestWorkspace({ $, model, viewState, button, node, input, field, edit, request, notice, allows: (module) => allows(module),
  closeDetails, loadCollection, openJob, upload, RequestFailure });
const policyEditor = createItemPolicyEditor({
  node, field, button, edit, request, notice, RequestFailure, loadCollection, viewState,
});

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function button(label, action, style = '', glyph = null) {
  const element = node('button', label);
  element.type = 'button';
  element.className = style;
  if (element.classList.contains('space')) element.classList.add('list-group-item', 'list-group-item-action');
  else if (!element.classList.contains('link-button') && !element.classList.contains('icon-button')) {
    element.classList.add('btn', element.classList.contains('primary') ? 'btn-primary' : 'btn-outline-secondary');
  }
  if (glyph) element.prepend(icon(glyph));
  element.addEventListener('click', () => run(action));
  return element;
}

function link(label, path) {
  const element = node('a', label);
  element.href = path;
  element.className = 'action btn btn-outline-secondary';
  return element;
}

function notice(message, kind = 'info') {
  const target = $('notice');
  if (!target) return;
  target.textContent = message;
  target.hidden = !message;
  target.dataset.kind = kind;
  target.classList.toggle('alert-danger', kind === 'error');
  target.classList.toggle('alert-light', kind !== 'error');
}

function loggedOut() {
  const previousUser = model.session?.userId;
  if (previousUser) clearCheckpoints(previousUser);
  ++model.collection;
  model.session = null;
  model.spaces = [];
  model.space = null;
  model.personalSpace = null;
  model.personalSpaceRequest = null;
  model.navigating = false;
  model.systemAdmin = false;
  model.folders = [];
  model.expandedFolders.clear();
  workspaceUi.setState({ query: '', favorites: new Set(), searchFrom: '', searchTo: '' });
  $('query').value = '';
  $('search-from').value = '';
  $('search-to').value = '';
  model.upload = null;
  model.batchAttempt = null;
  model.batchBusy = false;
  model.detail = null;
  notifyAuthLost();
  // 离开工作台视图时 DOM 已缓存到内存，仅在挂载状态下更新页面。
  if (!$('workspace')) return;
  setCollectionBusy(false);
  personalTags.reset();
  resetSelection();
  closeDetails();
  for (const id of ['list', 'list-head', 'spaces', 'folder-path']) $(id).replaceChildren();
  for (const id of ['transfer-title', 'transfer-status']) $(id).textContent = '';
  if ($('editor').open) $('editor').close();
  releaseEditorAttempt();
  $('transfer').hidden = true;
  $('workspace').hidden = true;
  $('entry').hidden = false;
  $('login').hidden = false;
}

function failure(error) {
  if (error.status === 401) loggedOut();
  const context = [error.code, error.traceId && `追踪号 ${error.traceId}`].filter(Boolean).join(' · ');
  notice(context ? `${error.message}（${context}）` : error.message, 'error');
}

async function run(action) {
  try { await action(); } catch (error) { failure(error); }
}

async function request(path, { method = 'GET', body, key, revision, connectionRevision, query, headers: extraHeaders } = {}) {
  const headers = new Headers();
  if (method !== 'GET') headers.set('X-CSRF-Token', model.session.csrfToken);
  if (body !== undefined) headers.set('Content-Type', 'application/json');
  if (key) headers.set('Idempotency-Key', key);
  if (revision !== undefined) headers.set('If-Match', `"${revision}"`);
  if (connectionRevision !== undefined) headers.set('X-Source-Connection-Revision', String(connectionRevision));
  if (extraHeaders) {
    for (const [name, value] of Object.entries(extraHeaders)) {
      if (value !== undefined && value !== null) headers.set(name, String(value));
    }
  }
  return (await requestApiEnvelope(publicPath(path), { method, headers, body, query })) ?? {};
}

const itemUrl = (id) => `/api/v1/items/${id}`;
const spaceUrl = (view = '', space = model.space) => `/api/v1/${view ? 'admin/' : ''}spaces/${space.id}`;
const currentFolder = () => model.folders.at(-1);
const readableDate = (iso) => new Date(iso).toLocaleString('zh-CN', { dateStyle: 'medium', timeStyle: 'short' });
const shortDate = new Intl.DateTimeFormat('sv-SE', { dateStyle: 'short' });
const isAdmin = () => model.space?.role === 'SPACE_ADMIN';
const isPersonal = () => model.space?.kind === 'PERSONAL';
const allows = (module) => !localWorkspace || model.modules.has(module);
const canManageLifecycle = () => isPersonal() ? allows('personal') : isAdmin() && allows('lifecycle');
const findSpace = (id) => model.personalSpace?.id === id ? model.personalSpace : model.spaces.find((space) => space.id === id);
const delay = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));
const favoritesKey = () => `kb-favorites:${model.session.userId}`;
function sourceName(item, version = item) {
  const platform = item.sourcePlatform ?? version.declaredSourcePlatform;
  return declaredSourceNames[platform] ?? platform ?? '知识库';
}

const personalTags = createPersonalTags({
  $, model, viewState, node, request, notice, failure, publicPath, localWorkspace,
  findSpace: (id) => findSpace(id),
  run: (action) => run(action),
  loadCollection: (options) => loadCollection(options),
  reloadForTagFilter: () => reloadForTagFilter(),
  restoreAfterTagFilter: (saved) => restoreAfterTagFilter(saved),
  captureViewState: () => captureViewState(),
  onVersionTagsSaved: (item, response) => onVersionTagsSaved(item, response),
  afterFilteredRowRemoved: () => afterFilteredRowRemoved(),
});

async function loadFavoriteItems(start, type) {
  const ids = [...viewState().favorites];
  const items = [];
  while (start < ids.length && items.length < FAVORITES_PAGE_SIZE) {
    const batch = ids.slice(start, start + FAVORITES_PAGE_SIZE - items.length);
    const results = await Promise.all(batch.map(async (id) => {
      try {
        return (await request(itemUrl(id))).data;
      } catch (error) {
        if (error.status !== 404) throw error;
        return null;
      }
    }));
    items.push(...results.filter((item) => item && (type === 'all' || fileTypes[item.kind] === type)));
    start += batch.length;
  }
  return { data: { items, nextCursor: start < ids.length ? String(start) : null } };
}

function renderFavorite(control, item) {
  const saved = viewState().favorites.has(item.id);
  control.replaceChildren(icon(saved ? 'star-filled' : 'star'));
  control.setAttribute('aria-pressed', String(saved));
  control.setAttribute('aria-label', `${saved ? '取消收藏' : '收藏'} ${item.title}`);
}

function renderSpaces() {
  $('space-admin-link').hidden = !hasSettingsView('spaces');
  $('space-hint').hidden = Boolean(model.spaces.length) || hasSettingsView('spaces');
  $('spaces').replaceChildren(...model.spaces.map((space) => {
    const entry = button(space.name, () => switchSpace(space), 'space', 'building');
    entry.dataset.spaceId = space.id;
    return entry;
  }));
}

function directoryUrl(space, folder = null) {
  if (folder && !localWorkspace) return `/kb/items/${folder.id}`;
  const base = localWorkspace ? '/kb/workspace' : '/kb';
  if (!folder && space.kind === 'PERSONAL') return `${base}?view=personal`;
  const query = new URLSearchParams({ spaceId: space.id });
  if (folder) query.set('itemId', folder.id);
  return `${base}?${query}`;
}

const spaceAdmin = createSpaceAdmin({ node, cell, button, field, input, edit, notice, request,
  async refresh() {
    resetSession();
    const profile = await loadMe();
    model.spaces = profile.spaces;
    model.modules = new Set(profile.modules);
    model.systemAdmin = profile.systemAdmin;
    renderSpaces();
    await openSettings('spaces');
  },
});
const settingsDescriptions = {
  spaces: '管理集团和景区空间。点击「成员」可按姓名或登录名分配权限。个人空间由员工本人管理。',
  manage: '查看你管理的企业空间中的文件、文件夹和采集资料。可按权限发布新版本、管理授权、删除或恢复资料。个人空间的文件不在这里显示。',
  audit: '按时间查看企业空间的操作记录，包括操作人、结果和追踪号。同一份资料可能有多条记录，个人空间的操作不在这里显示。',
  jobs: '查看外部来源的采集进度、时间范围和结果。点击任务查看明细。普通文件上传不产生采集任务。',
  ops: '这里只列出失败或需要处理的采集任务。可按权限重试、补传原件或补跑。点击「来源与范围」查看采集配置。',
};
const ingestView = (view) => view === 'jobs' || view === 'ops';
function settingsSpaces(view) {
  if (view === 'spaces') return [];
  if (ingestView(view) && model.systemAdmin) return model.ingestSpaces;
  return model.spaces.filter((space) => space.role === 'SPACE_ADMIN');
}

function hasSettingsView(view) {
  return settingsViewsFor({ spaces: model.spaces, systemAdmin: model.systemAdmin, modules: [...(model.modules ?? [])] },
    { localIdentity: localWorkspace }).includes(view);
}

function openSettings(view = settingsViews.find(hasSettingsView), spaceId = null) {
  if (!settingsViews.includes(view) || !hasSettingsView(view)) throw new RequestFailure('当前账号没有该设置栏目的权限。');
  const query = new URLSearchParams({ view: 'settings', section: view });
  if (spaceId) query.set('spaceId', spaceId);
  notice('');
  personalTags.resetFilter();
  return loadCollection({ target: { view, settingsSpaceId: spaceId, space: null, folders: [], searchQuery: '',
    url: (localWorkspace ? '/kb/workspace?' : '/kb?') + query } });
}

function renderNavigation() {
  if (!document.getElementById('workspace-content')) return;
  const folder = currentFolder();
  const { view, type } = viewState();
  const directory = view === 'directory';
  $('workspace-content').classList.toggle('directory-view', directory);
  const inTrash = view === 'trash';
  const settings = settingsViews.includes(view);
  $('heading').textContent = settings ? '设置' : inTrash ? model.space.name : directory ? (folder?.title || model.space?.name || '知识空间') : viewTitles[view];
  const scoped = model.space && view === 'search';
  $('view-space').textContent = scoped ? model.space.name : '';
  $('view-space').hidden = !scoped;
  const inFolder = directory && model.space && folder;
  $('folder-navigation').hidden = !inFolder;
  const path = inFolder ? [model.space.name, ...model.folders.map((entry) => entry.title)] : [];
  $('folder-path').replaceChildren(...path.map((name, depth) => {
    const crumb = node('li');
    if (depth) crumb.append(icon('right'));
    if (depth === path.length - 1) {
      const current = node('span', name);
      current.setAttribute('aria-current', 'page');
      crumb.append(current);
    } else {
      crumb.append(button(name, () => navigateFolder(model.folders.slice(0, depth)), 'quiet'));
    }
    return crumb;
  }));
  const write = directory && (isPersonal() || isAdmin())
    && (!folder || folder.actions.includes('CREATE_FOLDER'));
  for (const page of ['tags', 'naming']) {
    const link = $('space-' + page);
    link.hidden = !(localWorkspace && directory && (isPersonal() || isAdmin()));
    if (!link.hidden) link.href = publicPath('/kb/workspace/' + page + '?spaceId=' + encodeURIComponent(model.space.id));
  }
  $('create-folder').hidden = !write || !allows('create_folder');
  $('upload').hidden = !write || !allows('upload');
  $('upload').disabled = model.uploadBusy;
  $('source-settings').hidden = !localWorkspace || view !== 'ops' || !hasSettingsView('ops');
  $('source-reviews').hidden = !localWorkspace || view !== 'ops' || !hasSettingsView('ops')
    || !allows('source_acl') || !model.space;
  $('tabs').querySelector('[data-view="all"]').hidden = !allows('browse');
  $('tabs').querySelector('[data-view="starred"]').hidden = !allows('favorites') || !allows('browse');
  $('new-space').hidden = view !== 'spaces';
  $('settings-panel').hidden = !settings;
  $('admin-tabs').hidden = !settings;
  if (settings) {
    $('settings-scope').hidden = view === 'spaces';
    $('settings-description').textContent = settingsDescriptions[view];
    for (const tab of $('admin-tabs').children) {
      tab.hidden = !hasSettingsView(tab.dataset.view);
      tab.setAttribute('aria-pressed', String(tab.dataset.view === view));
    }
    $('settings-space').replaceChildren(new Option('全部', ''), ...settingsSpaces(view).map((s) => new Option(s.name, s.id)));
    $('settings-space').value = model.space?.id || '';
    $('settings-section').hidden = view !== 'ops' || !(allows('source_tasks') || allows('source_acl'));
  }
  $('filters').hidden = !(model.space && directory) && !inTrash && !['all', 'search', 'starred'].includes(view);
  $('personal-trash').hidden = !(model.space && canManageLifecycle() && (directory || inTrash));
  $('personal-trash').setAttribute('aria-pressed', String(inTrash));
  $('personal-trash-hint').hidden = !inTrash || !isPersonal();
  $('clear-search').hidden = view !== 'search';
  $('personal-files').setAttribute('aria-current', String(isPersonal() && (directory || inTrash || view === 'search')));
  for (const entry of $('spaces').children) entry.setAttribute('aria-current', String(!settings && entry.dataset.spaceId === model.space?.id));
  for (const tab of document.querySelectorAll('.sidebar [data-view]')) {
    tab.setAttribute('aria-pressed', String(tab.dataset.view === view));
  }
  for (const tab of $('filters').querySelectorAll('[data-type]')) tab.setAttribute('aria-pressed', String(!inTrash && tab.dataset.type === type));
  personalTags.render();
}

function switchSpace(space, folders = [], url = directoryUrl(space, folders.at(-1))) {
  notice('');
  $('query').value = '';
  personalTags.resetFilter();
  return loadCollection({ target: { space, folders, view: 'directory', searchQuery: '', url } });
}

function showOverview(view = 'all') {
  $('query').value = '';
  notice('');
  personalTags.resetFilter();
  const url = localWorkspace ? '/kb/workspace' : '/kb';
  return loadCollection({ target: { space: null, folders: [], view, searchQuery: '', url } });
}

async function navigateFolder(folders) {
  personalTags.resetFilter();
  if (await switchSpace(model.space, folders)) $('heading').focus();
}

async function loadFolderTrail(item) {
  const folders = item.kind === 'FOLDER' ? [item] : [];
  let parentId = item.parentId;
  while (parentId) {
    const parent = (await request(itemUrl(parentId))).data;
    folders.unshift(parent);
    parentId = parent.parentId;
    if (folders.length > 100) throw new RequestFailure('资料目录层级无效。');
  }
  return folders;
}

function openSpaceTrash(space) {
  notice('');
  $('query').value = '';
  personalTags.resetFilter();
  return loadCollection({target: {space, folders: [], view: 'trash', searchQuery: '', url: directoryUrl(space) + '&tab=trash'}});
}

function openPersonalSpace(view = 'directory') {
  notice('');
  $('query').value = '';
  personalTags.resetFilter();
  const url = '/kb/workspace?view=personal' + (view === 'trash' ? '&tab=trash' : '');
  const target = { personal: true, space: null, folders: [], view, searchQuery: '', url };
  return loadCollection({ target });
}

async function resolvePersonalSpace() {
  if (model.personalSpace) return model.personalSpace;
  const session = model.session;
  model.personalSpaceRequest ??= request('/api/v1/me/personal-space', { method: 'POST' });
  const pending = model.personalSpaceRequest;
  try {
    const { data } = await pending;
    if (model.session === session) model.personalSpace = data;
    return data;
  } finally {
    if (model.personalSpaceRequest === pending) model.personalSpaceRequest = null;
  }
}

function cell(row, value) {
  const element = node('td');
  if (typeof value === 'string') element.textContent = value;
  else element.append(value);
  row.append(element);
}

function setFolderDepth(row, depth) {
  row.dataset.depth = depth;
  row.style.setProperty('--folder-depth', depth);
}

function collapseFolder(row) {
  row.querySelector('.folder-toggle').setAttribute('aria-expanded', 'false');
  model.expandedFolders.delete(row.dataset.itemId);
  const selected = new Set(viewState().selected);
  while (Number(row.nextElementSibling?.dataset.depth) > Number(row.dataset.depth)) {
    const child = row.nextElementSibling;
    if (child.classList.contains('selected')) closeDetails();
    const id = child.dataset.itemId;
    model.expandedFolders.delete(id);
    model.movable.delete(id);
    selected.delete(id);
    child.remove();
  }
  workspaceUi.setState({ selected });
  renderSelection();
}

function restoreFolders(rows, items) {
  for (const [index, row] of rows.entries()) {
    if (model.expandedFolders.has(row.dataset.itemId)) expandFolder(row, items[index]);
  }
}

function expandFolder(row, folder) {
  const parentId = folder.id;
  const space = folder.space ?? model.space;
  const depth = Number(row.dataset.depth) + 1;
  row.querySelector('.folder-toggle').setAttribute('aria-expanded', 'true');
  model.expandedFolders.add(parentId);
  // Each open branch owns its own paging row. Removing it also invalidates pending responses.
  const marker = node('tr', undefined, 'folder-status');
  setFolderDepth(marker, depth);
  const status = node('div');
  status.setAttribute('role', 'status');
  cell(marker, status);
  // Keep the same cells as file rows when narrow layouts hide metadata columns.
  while (marker.cells.length < row.cells.length) cell(marker, '');
  row.after(marker);

  async function loadChildren(cursor) {
    status.textContent = '正在加载…';
    const query = new URLSearchParams({ parentId });
    if (cursor) query.set('cursor', cursor);
    for (const kind of catalogKinds(viewState().type)) query.append('kinds', kind);
    let result;
    try {
      result = await request(`${spaceUrl('', space)}/items?${query}`);
    } catch (error) {
      if (!marker.isConnected) return;
      if (error.status === 401) throw error;
      status.replaceChildren(node('span', error.message), button('重试', () => loadChildren(cursor), 'quiet'));
      return;
    }
    if (!marker.isConnected) return;
    const { nextCursor } = result.data;
    // Space-specific listings omit the location columns shown in the cross-space overview.
    const items = folder.space
      ? result.data.items.map(item => ({ ...item, space, folderPath: [...folder.folderPath, folder.title] }))
      : result.data.items;
    const rows = items.map(item => directoryRow(item, depth));
    alignListRows(rows);
    marker.before(...rows);
    if (nextCursor) {
      status.replaceChildren(button('加载更多', () => loadChildren(nextCursor), 'quiet'));
    } else if (!cursor && !rows.length) {
      status.textContent = '此文件夹为空';
    } else {
      marker.remove();
    }
    renderSelection();
    restoreFolders(rows, items);
  }
  run(() => loadChildren(null));
}

function directoryRow(item, depth = 0) {
  const row = node('tr');
  row.dataset.itemId = item.id;
  const view = viewState().view;
  const overview = view === 'all';
  const personalDirectory = view === 'directory' && isPersonal();
  const filtered = view === 'directory' && Boolean(personalTags.filterQuery(model.space));
  const tree = isTreeType(viewState().type) && !filtered && (overview || view === 'directory');
  if (tree) setFolderDepth(row, depth);
  const folderToggle = tree && item.kind === 'FOLDER';
  function open() {
    if (item.kind !== 'FOLDER') return openItem(item);
    if (folderToggle) return openButton.getAttribute('aria-expanded') === 'true' ? collapseFolder(row) : expandFolder(row, item);
    return navigateFolder([...model.folders, item]);
  }
  const entry = node('div');
  entry.className = 'directory-entry';
  if (tree && !overview && allows('move') && item.actions.includes('MOVE')) {
    model.movable.set(item.id, item);
    const check = Object.assign(node('input'), { type: 'checkbox', className: 'row-select', value: item.id });
    check.setAttribute('aria-label', '选择 ' + item.title);
    check.addEventListener('change', () => {
      const selected = new Set(viewState().selected);
      if (check.checked && selected.size === BATCH_MOVE_LIMIT) notice('单次最多移动 50 项。');
      else if (check.checked) selected.add(item.id);
      else selected.delete(item.id);
      workspaceUi.setState({ selected });
      renderSelection();
    });
    entry.append(check);
  }
  const openButton = button('', open, 'link-button', fileTypes[item.kind] ?? 'file');
  if (folderToggle) {
    openButton.classList.add('folder-toggle');
    openButton.setAttribute('aria-expanded', 'false');
    openButton.prepend(icon('right'));
  }
  const title = node('span', item.title);
  title.className = 'file-name';
  openButton.title = item.title;
  openButton.append(title);
  entry.append(openButton);
  if (filtered) {
    const location = node('div', item.folderPath?.length ? item.folderPath.join(' / ') : '根目录', 'tag-result-location');
    location.title = location.textContent;
    entry.append(location);
  }
  const source = sourceName(item);
  const changedAt = node('time', shortDate.format(new Date(item.updatedAt)));
  changedAt.dateTime = item.updatedAt;
  changedAt.title = readableDate(item.updatedAt);

  const summary = node('div');
  summary.className = 'catalog-mobile-location';
  if (overview) summary.append(catalogLocation(item));
  const metadata = node('div');
  metadata.className = 'catalog-mobile-meta';
  metadata.append(node('span', source), changedAt.cloneNode(true));
  summary.append(metadata);
  entry.append(summary);

  cell(row, entry);
  if (personalDirectory) row.append(personalTags.createTagCell(item));
  if (overview) cell(row, catalogLocation(item));
  cell(row, source);
  cell(row, changedAt);
  const actions = node('div');
  actions.className = 'file-row-actions';
  if (item.kind !== 'FOLDER' && allows('favorites')) {
    const favorite = button('', async () => {
      const favorites = new Set(viewState().favorites);
      if (!favorites.delete(item.id)) favorites.add(item.id);
      localStorage.setItem(favoritesKey(), JSON.stringify([...favorites]));
      workspaceUi.setState({ favorites: favorites });
      if (viewState().view === 'starred') await loadCollection({ type: viewState().type });
      else renderFavorite(favorite, item);
    }, 'icon-button favorite intent');
    renderFavorite(favorite, item);
    actions.append(favorite);
  }
  const commands = ['all', 'directory'].includes(view) ? [...organizeEntries(item), ...tagEditEntries(item), ...personalPublicationEntries(item)] : [];
  if (folderToggle && item.actions.includes('CREATE_FOLDER')) {
    if (allows('create_folder')) commands.push({ label: '新建子文件夹', icon: 'folder-add', action: () => editFolder(item) });
    if (allows('upload')) commands.push({ label: '上传到此文件夹', icon: 'upload', action: () => editUpload(null, item) });
  }
  if (item.actions.includes('TRASH')) commands.push(deleteCommand(item));
  if (commands.length) {
    const more = node('button');
    more.type = 'button';
    more.id = 'file-actions-' + item.id;
    more.className = 'icon-button row-more intent';
    more.setAttribute('aria-label', '更多操作 ' + item.title);
    more.setAttribute('aria-haspopup', 'menu');
    more.setAttribute('aria-controls', 'item-menu');
    more.setAttribute('aria-expanded', 'false');
    more.append(icon('more'));
    more.addEventListener('click', event => itemMenu.toggleFor(more, commands, event.detail === 0));
    more.addEventListener('keydown', event => {
      if (event.key !== 'ArrowDown' || more.getAttribute('aria-expanded') === 'true') return;
      event.preventDefault();
      event.stopPropagation();
      itemMenu.openFor(more, commands, true);
    });
    actions.append(more);
  }
  cell(row, actions);
  return row;
}

function catalogLocation(item) {
  const location = node('div');
  location.className = 'catalog-location';
  const badge = node('span', item.space.name);
  badge.className = 'badge rounded-pill catalog-space';
  badge.dataset.kind = item.space.kind;
  location.append(badge);
  if (item.folderPath.length) {
    const path = node('span', item.folderPath.join(' / '));
    path.className = 'catalog-folder-path';
    path.title = path.textContent;
    location.append(path);
  }
  return location;
}

// Batch moves accept siblings only. The first selected row determines the source folder.
function selectionSiblings() {
  const first = model.movable.get(viewState().selected.values().next().value);
  const parentId = first ? first.parentId : currentFolder()?.id ?? null;
  return new Set(Array.from(model.movable.values()).filter(item => item.parentId === parentId).map(item => item.id));
}

function renderSelection() {
  const { movable, batchBusy } = model;
  const { selected, selecting } = viewState();
  $('selection-toggle').hidden = viewState().view !== 'directory' || !movable.size;
  $('selection-actions').hidden = !selecting;
  $('selection-label').textContent = selecting ? '取消多选' : '多选';
  $('selection-toggle').setAttribute('aria-pressed', String(selecting));
  $('selection-toggle').disabled = batchBusy;
  $('selection-count').textContent = '已选 ' + selected.size + ' 项';
  const siblings = selectionSiblings();
  $('select-loaded').disabled = batchBusy || siblings.size > BATCH_MOVE_LIMIT || selected.size === siblings.size;
  $('select-loaded').textContent = model.expandedFolders.size ? '全选同级已加载项' : '全选已加载';
  $('move-selected').disabled = batchBusy || !selected.size;
  $('list-container').classList.toggle('selecting', selecting);
  for (const box of $('list').querySelectorAll('.row-select')) {
    box.checked = selected.has(box.value);
    box.disabled = batchBusy || (selected.size > 0 && !siblings.has(box.value));
  }
}

function resetSelection() {
  workspaceUi.setState({ selecting: false, selected: new Set() });
  model.movable.clear();
  renderSelection();
}

function adminRow(item) {
  const row = node('tr');
  cell(row, item.title || `资料 ${item.id}`);
  if (viewState().view === 'manage') cell(row, findSpace(item.spaceId)?.name || item.spaceId);
  cell(row, statusBadge(stateNames[item.state] || item.state, item.state));
  cell(row, readableDate(item.updatedAt));
  const controls = node('div');
  controls.className = 'actions';
  if (item.pendingRelease && allows('publishing')) controls.append(button('发布新版本', () => editPublication(item, item.pendingRelease, true)));
  if (viewState().view === 'manage' && allows('publishing') && item.kind !== 'FOLDER'
    && findSpace(item.spaceId)?.role === 'SPACE_ADMIN' && findSpace(item.spaceId)?.kind !== 'PERSONAL') {
    controls.append(button('管理授权', () => policyEditor.openItemPolicy(item, () => loadCollection({ type: viewState().type }))));
  }
  const lifecycle = viewState().view === 'manage' ? allows('lifecycle') && findSpace(item.spaceId)?.role === 'SPACE_ADMIN' : canManageLifecycle();
  if (lifecycle && allows(item.state === 'TRASHED' ? 'restore' : 'trash') && ['ACTIVE', 'PENDING', 'TRASHED'].includes(item.state)) {
    controls.append(button(item.state === 'TRASHED' ? '恢复' : '删除', () => editItemLifecycle(item)));
  }
  cell(row, controls);
  return row;
}

function deleteCommand(item) {
  return { label: '删除', action: () => editItemLifecycle(item) };
}

function tagEditEntries(item) {
  if (viewState().view !== 'directory' || !personalTags.canEditItem(item)) return [];
  return [{
    label: '编辑标签',
    action: () => personalTags.openEditor(item, item.defaultVersionId, {
      expectDefault: true, opener: $('file-actions-' + item.id) ?? document.activeElement,
    }),
  }];
}

function editItemLifecycle(item) {
  const restore = item.state === 'TRASHED';
  const label = restore ? '恢复' : '删除';
  const title = item.title || item.id;
  const personal = findSpace(item.spaceId)?.kind === 'PERSONAL';
  const retention = personal ? $('personal-trash-hint').textContent : '删除后可在该空间的「已删除」中查看，保留期内可恢复。';
  const description = restore ? `恢复「${title}」？` : `删除「${title}」？${retention}`;
  const attempt = createWriteAttempt();
  edit(label, description, [input('操作原因', 'reason', { maxLength: 255 })], async (values) => {
    const path = `${itemUrl(item.id)}/${restore ? 'restore' : 'trash'}`;
    const body = { reason: values.get('reason') };
    const result = await request(path, {
      method: 'POST', key: attempt('POST', path, body, item.revision), revision: item.revision, body,
    });
    await loadCollection({ type: viewState().type });
    notice(`${label}已提交，当前状态为${stateNames[result.data.state]}。追踪号 ${result.traceId}`);
  }, label, true, attempt);
}

function statusBadge(label, state) {
  const result = node('span', label);
  result.className = 'badge rounded-pill';
  result.dataset.state = state;
  return result;
}

function auditRow(event) {
  const row = node('tr');
  const actor = event.actorDisplayName || event.actorUserId;
  const operator = event.actorKind === 'SYSTEM' ? (actor ? '系统任务（' + actor + '）' : '系统任务') : actor || event.actorKind;
  const values = [readableDate(event.createdAt), findSpace(event.spaceId)?.name || event.spaceId, operator, event.action, event.reasonCode || event.result, event.resourceId || '—', event.traceId];
  for (const value of values) cell(row, value);
  return row;
}

function searchRow(hit) {
  const row = node('tr');
  const details = node('div');
  const target = new URL(hit.citation.path, location.origin);
  if (target.origin !== location.origin || !resourcePattern.test(internalPath(target.pathname))) {
    throw new RequestFailure('搜索结果的资料地址无效。');
  }
  const action = allows('preview') ? 'preview' : allows('download') ? 'download' : null;
  if (!allows('browse') && action) target.searchParams.set('action', action);
  const title = allows('browse') || action ? link(hit.title, target.pathname + target.search) : node('span', hit.title);
  title.className = 'link-button';
  title.prepend(icon(fileTypes[hit.kind] ?? 'file'));
  details.append(title);
  if (hit.snippet) {
    const snippet = node('p', hit.snippet);
    snippet.className = 'muted snippet';
    details.append(snippet);
  }
  cell(row, details);
  cell(row, findSpace(hit.spaceId)?.name || '—');
  cell(row, kindNames[hit.kind] || hit.kind);
  return row;
}

function jobRow(job) {
  const row = node('tr');
  cell(row, button(jobNames[job.kind] || job.kind, () => openJob(job.id), 'link-button'));
  cell(row, settingsSpaces(viewState().view).find((s) => s.id === job.spaceId)?.name || job.spaceId);
  cell(row, sourceNames[job.provider] || job.provider);
  cell(row, statusBadge(jobStates[job.state] || job.state, job.state));
  cell(row, job.windowStart ? `${readableDate(job.windowStart)} 至 ${readableDate(job.windowEnd)}` : '—');
  cell(row, job.errorCode || '—');
  return row;
}

function setCollectionBusy(busy) {
  const content = $('workspace-content');
  if (!content) return;
  content.inert = busy;
  content.setAttribute('aria-busy', String(busy));
  if (!busy) $('collection-progress').hidden = true;
}

function commitCollectionView({ space, folders, view, searchQuery, type, url, searchFrom = '', searchTo = '' }) {
  if (view !== viewState().view || space?.id !== model.space?.id ||
      folders.at(-1)?.id !== currentFolder()?.id || personalTags.filterQuery(space)) {
    model.expandedFolders.clear();
  }
  model.space = space;
  model.folders = folders;
  workspaceUi.setState({ view, query: searchQuery, type, searchFrom, searchTo });
  $('search-from').value = view === 'search' ? searchFrom : '';
  $('search-to').value = view === 'search' ? searchTo : '';
  if (url && getActiveView() === 'workspace') history.replaceState(null, '', publicPath(url));
  closeDetails();
  $('list').replaceChildren();
  resetSelection();
  $('catalog-status').hidden = true;
  $('more').hidden = true;
  model.cursor = null;
  $('list-container').classList.toggle('browsing', ['all', 'directory', 'starred', 'search'].includes(view));
  $('list-container').classList.toggle('directory', ['all', 'directory', 'starred'].includes(view));
  $('list-container').classList.toggle('all-catalog', view === 'all');
  $('list-container').classList.toggle('space-admin', view === 'spaces');
  $('list-container').querySelector('table').setAttribute('aria-label', settingsViews.includes(view)
    ? $('admin-tabs').querySelector(`[data-view="${view}"]`).textContent : '知识库资料');
  $('list-container').classList.toggle('space-directory', view === 'directory' || view === 'all');
  $('list-container').classList.toggle('personal-directory', Boolean(space && space.kind === 'PERSONAL' && view === 'directory'));
  renderNavigation();
}

async function loadCollection({ next = false, type = 'all', target } = {}) {
  if ((!target && model.navigating) || (next && !model.cursor)) return;
  const ticket = ++model.collection;
  const previous = viewState();
  const { view = previous.view, searchQuery = previous.query, url, searchFrom, searchTo } = target ?? {};
  let { space = model.space } = target ?? {};
  const folders = target?.folders ?? model.folders;
  let appliedFrom = target ? (searchFrom ?? '') : (previous.searchFrom ?? '');
  let appliedTo = target ? (searchTo ?? '') : (previous.searchTo ?? '');
  if (next) {
    type = previous.type;
    appliedFrom = previous.searchFrom ?? '';
    appliedTo = previous.searchTo ?? '';
  }
  const query = new URLSearchParams();
  const fileHeadings = ['名称', '来源', '更新时间', ''];
  const choices = {
    spaces: { headings: ['空间名称', '编码', '类型', '状态', '操作'], render: spaceAdmin.row,
      empty: '还没有企业空间。点击「新建空间」创建集团或景区空间，再为员工分配角色。' },
    all: { headings: ['名称', '所属空间', '来源', '更新时间', ''], render: directoryRow, empty: '暂无可查用的资料。' },
    directory: { path: '/items', headings: fileHeadings, render: directoryRow, empty: '此目录暂无可查用的资料。' },
    starred: { headings: fileHeadings, render: directoryRow, empty: '暂无可访问的收藏。' },
    trash: { path: '/items', headings: ['资料', '状态', '更新时间', '操作'], render: adminRow, empty: '暂无已删除资料。' },
    manage: { path: '/items', headings: ['资料', '所属空间', '状态', '更新时间', '操作'], render: adminRow, empty: '所选范围暂无资料。可切换空间，或进入企业空间上传文件、创建文件夹。' },
    audit: { path: '/audit', headings: ['时间', '所属空间', '操作人', '操作', '结果', '资料 ID', '追踪号'], render: auditRow, empty: '所选范围暂无审计记录。可切换空间，或在创建文件夹、发布资料后回来查看。' },
    search: { headings: ['资料', '空间', '类型'], render: searchRow, empty: '没有匹配且可查用的资料。' },
    jobs: { headings: ['任务', '所属空间', '平台', '状态', '采集窗口', '错误码'], render: jobRow, empty: '所选范围暂无采集任务。请联系管理员在「采集运维 → 来源与范围」配置来源并发起采集。' },
  };
  const layout = view === 'ops' ? { ...choices.jobs, empty: '暂无需要处理的采集任务。请到「采集任务」查看全部进度和结果。' } : choices[view];
  model.navigating = Boolean(target);
  itemMenu.close();
  setCollectionBusy(true);
  const progressTimer = setTimeout(() => {
    if (ticket === model.collection) $('collection-progress').hidden = false;
  }, 180);
  let targetResolved = false;
  const commitView = () => commitCollectionView({
    space, folders, view, searchQuery, type, url, searchFrom: appliedFrom, searchTo: appliedTo,
  });

  try {
    if (target && Object.hasOwn(target, 'settingsSpaceId')) {
      if (ingestView(view) && model.systemAdmin) {
        const { data } = await request('/api/v1/admin/ingest-spaces');
        if (ticket !== model.collection) return;
        model.ingestSpaces = data.items.map((s) => findSpace(s.id) ?? s);
      }
      if (target.settingsSpaceId) {
        space = settingsSpaces(view).find((s) => s.id === target.settingsSpaceId);
        if (!space) throw new RequestFailure('该空间不在当前栏目的可管理范围内。');
      }
    }
    if (target?.personal) space = await resolvePersonalSpace();
    if (ticket !== model.collection) return;
    targetResolved = true;

    if (next) query.set('cursor', model.cursor);
    const kinds = kindsForType(type);
    const tagQuery = ['directory', 'search'].includes(view) ? personalTags.filterQuery(space) : null;
    if (['all', 'directory'].includes(view)) {
      if (view === 'all' && isTreeType(type)) query.set('rootOnly', 'true');
      const folder = folders.at(-1);
      if (view === 'directory' && tagQuery) {
        for (const tagId of tagQuery.tagIds) query.append('tagIds', tagId);
        query.set('tagMatch', tagQuery.tagMatch);
      } else if (view === 'directory' && folder) query.set('parentId', folder.id);
      for (const kind of catalogKinds(type)) {
        if (tagQuery && kind === 'FOLDER') continue;
        query.append('kinds', kind);
      }
    }
    if (ingestView(view) && space) query.set('spaceId', space.id);
    if (view === 'ops') query.set('attention', 'true');
    if (view === 'trash') query.set('state', 'TRASHED');

    let result;
    let empty = type === 'all' ? layout.empty : '暂无匹配资料。';
    if (tagQuery) empty = '暂无符合当前标签条件的资料。';
    if (['all', 'directory'].includes(view) && !allows('browse')) empty = '当前账号未开通资料浏览。';
    else if (view === 'spaces') result = await request(`/api/v1/admin/spaces?${query}`);
    else if (ingestView(view) && !(allows('source_tasks') || allows('source_acl'))) empty = '当前账号仅可配置来源。请点击「来源与范围」，查看任务需开通采集任务或来源审核权限。';
    else if (view === 'search') {
      const period = toSearchPeriod(appliedFrom, appliedTo);
      const body = {
        q: searchQuery, kinds, cursor: query.get('cursor'), spaceIds: space ? [space.id] : [],
        includePersonal: localWorkspace && !space,
      };
      if (period.from) body.from = period.from;
      if (period.to) body.to = period.to;
      if (tagQuery) {
        body.tagIds = tagQuery.tagIds;
        body.tagMatch = tagQuery.tagMatch;
      }
      result = await request('/api/v1/search', { method: 'POST', query: true, body });
    }
    else if (view === 'all') result = await request(`/api/v1/items?${query}`);
    else if (ingestView(view)) result = await request(`/api/v1/admin/runs?${query}`);
    else if (!space && ['manage', 'audit'].includes(view)) result = await request(`/api/v1/admin${layout.path}?${query}`);
    else if (view === 'starred') result = await loadFavoriteItems(next ? Number(model.cursor) : 0, type);
    else if (space) result = await request(`${spaceUrl(view === 'directory' ? '' : view, space)}${layout.path}?${query}`);
    else empty = '你的账号暂无可访问的知识空间。';

    if (ticket !== model.collection) return;
    if (!next) commitView();
    $('directory-actions').hidden = false;
    if (!result) {
      $('list-container').hidden = true;
      $('empty').textContent = empty;
      return [];
    }
    const personalDirectory = view === 'directory' && space?.kind === 'PERSONAL';
    const renderLayout = personalDirectory ? { ...layout, headings: ['名称', '标签', '来源', '更新时间', ''] } : layout;
    return renderCollection(result, renderLayout, view, empty);
  } catch (error) {
    if (ticket !== model.collection) return;
    if (targetResolved && error.status !== 401) {
      commitView();
      $('list-container').hidden = true;
      $('empty').textContent = '';
      $('directory-actions').hidden = true;
    }
    throw error;
  } finally {
    clearTimeout(progressTimer);
    if (ticket === model.collection) {
      model.navigating = false;
      setCollectionBusy(false);
    }
  }
}

function alignListRows(rows) {
  for (const column of $('list-head').querySelectorAll('th.text-center')) {
    for (const row of rows) row.cells[column.cellIndex].classList.add('text-center');
  }
}

function renderCollection(result, layout, view, empty) {
  const rows = result.data.items.map(item => layout.render(item));
  const headings = node('tr');
  for (const heading of layout.headings) {
    const column = node('th', heading);
    column.scope = 'col';
    if (!heading) column.setAttribute('aria-label', '行操作');
    if (centeredListHeaders.has(heading)) column.classList.add('text-center');
    headings.append(column);
  }
  $('list-head').replaceChildren(headings);
  alignListRows(rows);
  $('list').append(...rows);
  restoreFolders(rows, result.data.items);
  if (view === 'all' && result.data.partial) {
    $('catalog-status').textContent = `部分来源暂不可查用。追踪号 ${result.traceId}`;
    $('catalog-status').hidden = false;
  }
  renderSelection();
  $('more').hidden = !result.data.nextCursor;
  model.cursor = result.data.nextCursor;
  const hasItems = $('list').rows.length > 0;
  $('list-container').hidden = !hasItems;
  $('empty').textContent = hasItems ? '' : empty;
  return result.data.items;
}

function captureViewState() {
  const state = viewState();
  const space = model.space;
  return {
    view: state.view,
    folders: [...model.folders],
    query: state.query,
    searchFrom: state.searchFrom,
    searchTo: state.searchTo,
    type: state.type,
    url: space && state.view === 'directory' ? directoryUrl(space, model.folders.at(-1)) : null,
  };
}

async function reloadForTagFilter() {
  const space = model.space;
  if (!space) return;
  const state = viewState();
  if (state.view === 'search') {
    await loadCollection({
      type: state.type,
      target: {
        space, folders: state.folders, view: 'search', searchQuery: state.query,
        searchFrom: state.searchFrom, searchTo: state.searchTo,
      },
    });
    return;
  }
  await loadCollection({
    type: state.type,
    target: { space, folders: [], view: 'directory', searchQuery: '' },
  });
}

async function restoreAfterTagFilter(saved) {
  const space = model.space;
  if (!space) return;
  const state = viewState();
  if (state.view === 'search') {
    await loadCollection({
      type: state.type,
      target: {
        space, folders: saved?.folders ?? state.folders, view: 'search', searchQuery: state.query,
        searchFrom: state.searchFrom, searchTo: state.searchTo,
      },
    });
    return;
  }
  if (saved?.view === 'search' && saved.query) {
    await loadCollection({
      type: saved.type ?? state.type,
      target: {
        space, folders: saved.folders, view: 'search', searchQuery: saved.query,
        searchFrom: saved.searchFrom, searchTo: saved.searchTo,
      },
    });
    return;
  }
  const folders = saved?.view === 'directory' && Array.isArray(saved.folders) ? saved.folders : [];
  await loadCollection({
    type: saved?.type ?? state.type ?? 'all',
    target: {
      space, folders, view: 'directory', searchQuery: '',
      url: saved?.url ?? directoryUrl(space, folders.at(-1)),
    },
  });
}

async function afterFilteredRowRemoved() {
  if ($('list').rows.length > 0) {
    $('list-container').hidden = false;
    $('empty').textContent = '';
    return;
  }
  if (model.cursor) {
    $('empty').textContent = '';
    await loadCollection({ next: true });
    return;
  }
  $('list-container').hidden = true;
  $('empty').textContent = '暂无符合当前标签条件的资料。';
}

function onVersionTagsSaved(item, response) {
  const detail = model.detail;
  if (!detail || detail.item.id !== item.id || detail.selected.id !== response.versionId) return;
  const classification = detail.selected.classification;
  if (classification) {
    classification.tagDetails = response.tags;
    classification.tags = response.tags.map((tag) => tag.name);
  }
  if (response.isDefault) {
    detail.item.defaultVersionId = response.defaultVersionId;
    detail.item.tags = response.tags;
    item.defaultVersionId = response.defaultVersionId;
    item.tags = response.tags;
  }
  showVersion(detail.item, detail.selected, detail.versions, detail.locator);
}

function applyVersionClassification(item, selected, updated, versions, locator) {
  selected.classification = updated;
  if (selected.id === item.defaultVersionId) {
    item.tags = updated.tagDetails ?? [];
    personalTags.refreshRow(item);
    if (model.detail?.item.id === item.id) model.detail.item.tags = item.tags;
  }
  showVersion(item, selected, versions, locator);
}

function closeDetails() {
  itemMenu.close();
  ++model.details;
  ++model.preview;
  model.detail = null;
  if ($('preview-dialog').open) $('preview-dialog').close();
  $('details').hidden = true;
  $('job-details').hidden = true;
  $('source-details').hidden = true;
  itemMenu.setEntries([]);
  $('collection-layout').classList.remove('has-detail');
  $('list').querySelector('.selected')?.classList.remove('selected');
  for (const id of ['detail-title', 'version-meta', 'version-actions', 'preview']) $(id).replaceChildren();
  for (const id of ['job-summary', 'job-items', 'job-actions', 'source-connections', 'source-actions']) $(id).replaceChildren();
}

async function openSourceReviews(cursor = null) {
  if (!model.space) throw new RequestFailure('请先在“景区 / 空间”选择要审核的空间。');
  if (!cursor) closeDetails();
  const ticket = model.details;
  const query = new URLSearchParams({ spaceId: model.space.id, limit: '50' });
  if (cursor) query.set('cursor', cursor);
  const { data } = await request(`/api/v1/admin/source-reviews?${query}`);
  if (ticket !== model.details) return;
  const stateLabels = {
    PENDING: '待审核', EXPIRED: '授权到期', GRANTED: '已授权', REVOKED: '已收回', RECHECK: '需重新核验',
  };
  const list = $('source-connections');
  for (const entry of data.items) {
    const row = node('div');
    row.className = 'actions source-scope';
    const label = node('p');
    const state = node('span', stateLabels[entry.reviewState] || entry.reviewState);
    state.className = 'badge rounded-pill';
    state.dataset.state = entry.reviewState;
    label.append(node('strong', `资料 ${entry.itemId}`), node('span', `版本 ${entry.versionId}`), state);
    row.append(label);
    if (entry.canReview) {
      row.append(button('审核来源授权', () => ingest.review(null, entry, () => openSourceReviews())));
    }
    list.append(row);
  }
  if (!data.items.length) list.append(node('p', '暂无待审核或需核验的资料。'));
  const actions = $('source-actions');
  actions.replaceChildren();
  if (data.nextCursor) actions.append(button('加载更多资料', () => openSourceReviews(data.nextCursor)));
  $('source-title').textContent = '待审核资料';
  $('source-details').hidden = false;
  if (!cursor) $('source-title').focus();
  $('source-title').tabIndex = -1;
}

async function openJob(id, cursor = null) {
  if (!cursor) closeDetails();
  const ticket = model.details;
  const path = `/api/v1/admin/runs/${id}`;
  const url = `${path}/items${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`;
  const [head, page] = await Promise.all([cursor ? null : request(path), request(url)]);
  if (ticket !== model.details) return;
  const operations = viewState().view === 'ops';
  if (head) {
    const data = head.data;
    const summary = [`${jobStates[data.state] || data.state} · 已归档 ${data.archived}/${data.seen}`, `追踪号 ${data.traceId}`];
    if (data.errorCode) summary.push(data.errorCode);
    if (data.worker?.errorCode) summary.push([data.worker.phase, data.worker.errorCode].filter(Boolean).join(' · '));
    if (Object.hasOwn(data, 'cursorAfter')) summary.push(`游标 ${JSON.stringify(data.cursorBefore)} → ${JSON.stringify(data.cursorAfter)}`);
    $('job-summary').textContent = summary.join(' · ');
    if (operations && localWorkspace && allows('source_tasks') && data.replay) $('job-summary').append(' ', button('补跑增量窗口', () => ingest.replay(data.scopeId, data.replay)));
  }
  for (const entry of page.data.items) {
    const row = node('tr');
    cell(row, kindNames[entry.kind] || entry.kind);
    cell(row, jobStates[entry.state] || entry.state);
    cell(row, entry.acquisitionMode === 'API' ? '接口采集' : '授权导出');
    cell(row, [entry.phase, entry.errorCode, entry.nextRetryAt && `计划重试 ${readableDate(entry.nextRetryAt)}`].filter(Boolean).join(' · ') || '—');
    cell(row, entry.traceId);
    const controls = node('div');
    if (operations && localWorkspace && allows('source_acl') && entry.itemId && entry.versionId && entry.state === 'STORED') {
      controls.append(button('审核来源授权', () => ingest.review(id, entry)));
    }
    if (operations && localWorkspace && allows('source_tasks') && allows('upload') && entry.uploadTarget) {
      controls.append(button('补传原件', () => edit('补传原件', '请选择登记时校验过的同一份文件。', [
        input('选择文件', 'file', { type: 'file' }),
      ], async (form) => {
        await upload(entry.uploadTarget, form.get('file'));
        if (ticket === model.details) await openJob(id);
      }, '上传原件')));
    }
    if (operations && allows('source_tasks') && entry.canRetry) controls.append(button('重试', async () => {
      const result = await request(`${path}/retry`, { method: 'POST', key: crypto.randomUUID(), body: { itemIds: [entry.id] } });
      await openJob(id);
      notice(`已排入重试。追踪号 ${result.traceId}`);
    }));
    cell(row, controls);
    $('job-items').append(row);
  }
  const actions = $('job-actions');
  actions.replaceChildren(button('刷新状态', () => openJob(id)));
  if (!operations && hasSettingsView('ops')) actions.append(button('进入采集运维处理此任务', async () => {
    await openSettings('ops', model.space?.id);
    if (viewState().view === 'ops') await openJob(id);
  }));
  if (page.data.nextCursor) actions.append(button('加载更多产物', () => openJob(id, page.data.nextCursor)));
  $('job-details').hidden = false;
  if (!cursor) $('job-title').focus();
}

async function openItem(item, versionId = null, locator = null, focus = true) {
  closeDetails();
  const ticket = model.details;
  const row = Array.from($('list').rows).find(({ dataset }) => dataset.itemId === item.id);
  const { data } = await request(`${itemUrl(item.id)}/versions`);
  if (ticket !== model.details || (row && !row.isConnected)) return;
  const versions = data.items;
  const version = versions.find(({ id }) => id === (versionId || item.defaultVersionId));
  $('detail-title').textContent = item.title;
  $('details').hidden = false;
  $('collection-layout').classList.add('has-detail');
  row?.classList.add('selected');
  if (focus) $('detail-title').focus();
  if (!version) {
    $('preview').textContent = versionId ? '该版本不可用或未获授权。' : '暂无可查用的版本。';
    if (versionId && versions.length) $('version-actions').append(button('查看可用版本', () => openItem(item)));
    return;
  }
  showVersion(item, version, versions, locator);
  if (locator && allows('preview') && version.actions.includes('PREVIEW')) {
    const path = `${itemUrl(item.id)}/versions/${version.id}`;
    if (locator.ordinal !== undefined) {
      const previewTicket = model.preview;
      const { data } = await request(`${path}/excerpts/${locator.ordinal}`);
      if (ticket !== model.details || previewTicket !== model.preview) return;
      const time = data.startMs !== null ? ` · ${Math.floor(data.startMs / 1000)} 秒` : '';
      const page = data.page !== null ? ` · 第 ${data.page} 页` : '';
      $('preview').replaceChildren(node('strong', `引用摘录${page}${time}`), node('pre', data.text));
    } else {
      await showPreview(path, locator);
    }
  }
}

function showVersion(item, selected, versions, locator = null) {
  ++model.preview;
  model.detail = { item, selected, versions, locator };
  $('preview').replaceChildren();
  const workspace = item.space ?? findSpace(item.spaceId);
  const personal = workspace?.kind === 'PERSONAL';
  const editable = personal && personalTags.canEditItem(item);
  const sourceLabel = !item.sourcePlatform && selected.declaredSourcePlatform ? '来源平台（上传人填写）' : '来源';
  const metadata = [
    ['空间', workspace?.name],
    [sourceLabel, sourceName(item, selected)],
    ['更新时间', shortDate.format(new Date(item.updatedAt))],
    ['版本', `V${selected.versionNo}${selected.id === item.defaultVersionId ? '（默认）' : ''}`],
  ];
  $('version-meta').replaceChildren(...metadata.filter(([, value]) => value).flatMap(([label, value]) => [node('dt', label), node('dd', value)]));
  if (selected.contentIndex) {
    const contentLabels = {
      PENDING: '正文正在处理',
      UNSUPPORTED: '此版本暂不支持正文检索',
      FAILED: '正文处理失败，可凭追踪号排查',
      READY: '正文可检索',
      NO_TEXT: '未提取到可检索文字',
      UNKNOWN: '暂无处理记录',
    };
    const index = selected.contentIndex;
    const detail = node('span', contentLabels[index.state] || index.state);
    detail.dataset.state = index.state;
    if ((index.state === 'FAILED' || index.state === 'UNSUPPORTED') && index.reason) {
      detail.append(`（${index.reason}）`);
    }
    if (index.traceId && (index.state === 'FAILED' || index.state === 'UNSUPPORTED')) {
      detail.append(` 追踪号 ${index.traceId}`);
    }
    $('version-meta').append(node('dt', '正文检索'), node('dd', detail));
  }
  const classification = selected.classification;
  if (personal) {
    const tagDetails = classification?.tagDetails ?? [];
    if (tagDetails.length || editable) {
      const tags = node('dd');
      tags.className = 'detail-tags';
      if (tagDetails.length) {
        const chips = node('div');
        chips.className = 'tag-chips';
        for (const tag of tagDetails) {
          chips.append(personalTags.createTagChip(tag, {
            onSelect: (selectedTag) => run(() => personalTags.filterByTag(selectedTag.id)),
          }));
        }
        tags.append(chips);
      } else {
        const empty = node('span', '暂未添加标签');
        empty.className = 'muted';
        tags.append(empty);
      }
      if (editable) {
        const editButton = button('编辑标签', () => personalTags.openEditor(item, selected.id, {
          expectDefault: selected.id === item.defaultVersionId, opener: editButton,
        }), 'tag-edit-button');
        tags.append(editButton);
      }
      $('version-meta').append(node('dt', '标签'), tags);
    }
  } else if (classification?.tagDetails?.length) {
    const tags = node('dd');
    for (const tag of classification.tagDetails) {
      const chip = node('span', tag.name);
      chip.className = 'version-tag';
      chip.style.borderInlineStartColor = tag.color;
      tags.append(chip);
    }
    $('version-meta').append(node('dt', '标签'), tags);
  }
  const suggestions = $('version-tag-suggestions');
  suggestions.replaceChildren();
  if (classification) showSuggestions(suggestions, classification, request, (updated) => {
    applyVersionClassification(item, selected, updated, versions, locator);
    run(() => personalTags.refreshAfterMutation({ reloadList: false }));
  });
  const path = `${itemUrl(item.id)}/versions/${selected.id}`;
  const controls = $('version-actions');
  controls.replaceChildren();
  if (allows('preview') && selected.actions.includes('PREVIEW')) controls.append(button('预览', () => openPreview(item, selected, path, locator), '', 'eye'));
  const versionEntries = versions.map((version) => ({
    label: `V${version.versionNo}${version.id === item.defaultVersionId ? '（默认）' : ''}`,
    icon: 'history', selected: version.id === selected.id, action: () => showVersion(item, version, versions),
  }));
  const fileEntries = [];
  if (allows('download') && selected.actions.includes('DOWNLOAD')) {
    controls.append(button('下载原件', () => download(path), 'quiet intent', 'download'));
    fileEntries.push({ label: '下载原件', icon: 'download', action: () => download(path) });
  }
  if (allows('upload') && item.actions.includes('APPEND_VERSION') && selected.id === item.defaultVersionId) {
    versionEntries.push({ label: '上传新版本', icon: 'upload', action: () => editUpload(item) });
  }
  if (allows('publishing') && workspace?.role === 'SPACE_ADMIN' && workspace.kind !== 'PERSONAL' && selected.actions.includes('PREVIEW') && model.spaces.some((space) => space.role === 'SPACE_ADMIN' && space.id !== item.spaceId)) {
    fileEntries.push({ label: '跨空间发布', icon: 'file', action: () => editPublication(item, selected) });
  }
  fileEntries.push(...personalPublicationEntries(item, selected.id));
  if (editable) {
    fileEntries.push({ label: '编辑标签', icon: 'layers', action: () => personalTags.openEditor(item, selected.id, {
      expectDefault: selected.id === item.defaultVersionId, opener: $('item-menu-trigger'),
    }) });
  }
  const menu = [{ label: '版本', icon: 'history', children: versionEntries }];
  fileEntries.push(...organizeEntries(item));
  if (item.actions.includes('TRASH')) fileEntries.push(deleteCommand(item));
  if (fileEntries.length) menu.push({ label: '文件操作', icon: 'file', children: fileEntries });
  itemMenu.setEntries(menu);
}

async function download(path) {
  const url = publicPath(`${path}/download`);
  await requestApi(url, { method: 'HEAD' });
  const anchor = link('下载原件', url);
  anchor.download = '';
  anchor.click();
}

async function openPreview(item, version, path, locator) {
  const dialog = $('preview-dialog');
  $('preview-title').textContent = `${item.title} · V${version.versionNo}`;
  dialog.showModal();
  try {
    await showPreview(path, locator, $('preview-body'));
  } catch (error) {
    dialog.close();
    throw error;
  }
}

async function showPreview(path, locator = null, panel = $('preview')) {
  const ticket = ++model.preview;
  if (panel === $('preview-body')) model.modalPreview = ticket;
  panel.textContent = '正在读取预览状态…';
  for (let round = 0; round < 15; ++round) {
    let response;
    try { response = await request(`${path}/preview`); } catch (error) {
      if (ticket !== model.preview) return;
      panel.textContent = '';
      throw error;
    }
    if (ticket !== model.preview) return;
    const { data, traceId } = response;
    if (data.state === 'READY') {
      await renderPreview(path, data, ticket, traceId, locator, panel);
      return;
    }
    if (data.state !== 'PENDING') {
      panel.textContent = `预览不可用（${data.errorCode || data.state}）。追踪号 ${traceId}`;
      return;
    }
    panel.textContent = `正在生成预览。追踪号 ${traceId}`;
    await delay(2000);
    if (ticket !== model.preview) return;
  }
  panel.append(button('刷新预览状态', () => showPreview(path, locator, panel)));
}

async function renderPreview(path, asset, ticket, traceId, locator, panel) {
  const prefix = publicPath(`${path}/preview-assets/`);
  if (!asset.path.startsWith(prefix) || !resourcePattern.test(`/kb/items/${asset.path.slice(prefix.length)}`)) {
    throw new RequestFailure('预览地址无效。');
  }
  const mime = asset.contentType;
  let preview;
  if (mime.startsWith('text/') || mime === 'application/json') {
    let response;
    try { response = await requestApi(asset.path, { headers: { Range: 'bytes=0-262143' }, file: true }); }
    catch (error) {
      if (ticket !== model.preview) return;
      panel.textContent = '';
      error.traceId ??= traceId;
      throw error;
    }
    const text = mime === 'application/json' ? decodeJsonPreview(await response.blob.arrayBuffer()) : await response.blob.text();
    preview = node('pre', mime === 'application/json' && locator?.startMs !== undefined ? showTranscript(text, locator.startMs) : text);
    const range = /bytes \d+-(\d+)\/(\d+)/.exec(response.headers.get('Content-Range') || '');
    if (range && Number(range[1]) + 1 < Number(range[2])) preview.append(node('p', '已显示前 256 KiB。'));
  } else if (mime === 'application/pdf') {
    preview = node('iframe');
    preview.title = 'PDF 资料预览';
    preview.src = asset.path + (locator?.page ? `#page=${locator.page}` : '');
  } else if (mime.startsWith('image/')) {
    preview = node('img');
    preview.alt = '资料图片预览';
    preview.src = asset.path;
  } else if (mime.startsWith('audio/') || mime.startsWith('video/')) {
    preview = node(mime.startsWith('audio/') ? 'audio' : 'video');
    preview.controls = true;
    preview.src = asset.path;
    if (locator?.startMs !== undefined) preview.addEventListener('loadedmetadata', () => { preview.currentTime = locator.startMs / 1000; }, { once: true });
  } else {
    throw new RequestFailure('浏览器无法显示此预览格式。');
  }
  preview.addEventListener('error', () => {
    if (ticket === model.preview) panel.textContent = `浏览器无法读取预览文件。追踪号 ${traceId}`;
  }, { once: true });
  if (ticket === model.preview) panel.replaceChildren(preview);
}

function decodeJsonPreview(buffer) {
  // JSON uploads also accept UTF-16 and UTF-32. Decode the preview bytes using the same signatures.
  const bytes = new Uint8Array(buffer);
  const [a, b, c, d] = bytes;
  const utf32LE = (a === 0xff && b === 0xfe && c === 0 && d === 0) || (a !== 0 && b === 0 && c === 0 && d === 0);
  const utf32BE = a === 0 && b === 0 && (c === 0 || (c === 0xfe && d === 0xff));
  if (utf32LE || utf32BE) {
    const source = new DataView(buffer);
    const chars = [];
    let offset = source.getUint32(0, utf32LE) === 0xfeff ? 4 : 0;
    for (; offset + 4 <= bytes.length; offset += 4) {
      const code = source.getUint32(offset, utf32LE);
      chars.push(String.fromCodePoint(code));
    }
    return chars.join('');
  }
  if ((a === 0xff && b === 0xfe) || b === 0) return new TextDecoder('utf-16le').decode(bytes);
  if ((a === 0xfe && b === 0xff) || a === 0) return new TextDecoder('utf-16be').decode(bytes);
  return new TextDecoder().decode(bytes);
}

function showTranscript(text, startMs) {
  try {
    const segments = JSON.parse(text);
    if (Array.isArray(segments)) {
      const index = segments.findIndex((segment) => segment.startMs === startMs && typeof segment.text === 'string');
      if (index !== -1) return JSON.stringify(segments.slice(Math.max(0, index - 2), index + 3), null, 2);
    }
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
    // A bounded Range may end within a JSON value. Still show the received bytes.
  }
  return text;
}

function input(label, name, properties = {}) {
  return field(label, Object.assign(node('input'), { name, required: true, ...properties }));
}

function field(label, control) {
  const wrapper = node('label');
  if (control.type === 'checkbox') {
    wrapper.className = 'd-flex align-items-center gap-2 mb-2';
    control.classList.add('form-check-input', 'mt-0');
    wrapper.append(control, node('span', label));
    return wrapper;
  }
  wrapper.className = 'field';
  control.classList.add(control.tagName === 'SELECT' ? 'form-select' : 'form-control');
  wrapper.append(node('span', label), control);
  return wrapper;
}

function edit(title, description, fields, submit, confirmLabel = '确定', retainOnError = false, attempt = null) {
  releaseEditorAttempt();
  editorAttempt = attempt;
  $('editor-title').textContent = title;
  $('editor-description').textContent = description;
  $('editor-description').hidden = !description;
  $('editor-error').hidden = true;
  $('editor-error').textContent = '';
  $('editor-fields').replaceChildren(...fields);
  $('confirm').disabled = false;
  $('confirm').textContent = confirmLabel;
  let submitting = false;
  const onSubmit = async (event) => {
    event.preventDefault();
    if (submitting) return;
    const values = new FormData(event.currentTarget);
    if (!retainOnError) {
      $('editor').close();
      await run(() => submit(values));
      return;
    }
    submitting = true;
    $('confirm').disabled = true;
    $('editor-error').hidden = true;
    const current = () => $('editor').open && $('editor-form').onsubmit === onSubmit;
    try {
      await submit(values);
      if (current()) {
        $('editor').close();
        if (editorAttempt === attempt) releaseEditorAttempt();
      }
    } catch (error) {
      failure(error);
      if (current() && [401, 409].includes(error.status)) {
        if (editorAttempt === attempt) releaseEditorAttempt();
        $('editor').close();
      } else if (current()) {
        $('editor-error').textContent = $('notice').textContent;
        $('editor-error').hidden = false;
      }
    } finally {
      submitting = false;
      if (current()) $('confirm').disabled = false;
    }
  };
  $('editor-form').onsubmit = onSubmit;
  $('editor').showModal();
}

function organizeEntries(item) {
  const actions = [];
  if (allows('rename') && item.actions.includes('RENAME')) actions.push({
    label: '重命名', action: () => {
      const attempt = createWriteAttempt();
      edit('重命名', '', [input('名称', 'title', { value: item.title, maxLength: 255 })],
        (form) => updateItem(item, { title: form.get('title') }, '已重命名。', attempt), '确定', true, attempt);
    },
  });
  if (allows('move') && item.actions.includes('MOVE')) actions.push({
    label: '移动', action: () => {
      const attempt = createWriteAttempt();
      editMove([item], (parentId) => updateItem(item, { parentId }, '已移动。', attempt), false, attempt);
    },
  });
  return actions;
}

function personalPublicationEntries(item, versionId = item.defaultVersionId) {
  if ((item.space ?? findSpace(item.spaceId))?.kind !== 'PERSONAL' || item.kind !== 'DOCUMENT' || !versionId
    || !item.actions.includes('MOVE') || !PERSONAL_PUBLICATION_MODULES.every(allows)) return [];
  return [{ label: '发布到企业知识库', icon: 'upload', action: () => editPersonalPublication(item, versionId) }];
}

async function editPersonalPublication(item, versionId) {
  const collection = model.collection;
  const { data } = await request('/api/v1/me');
  if (collection !== model.collection) return;
  if (!PERSONAL_PUBLICATION_MODULES.every((module) => data.modules.includes(module))) {
    throw new RequestFailure('当前账号未开通发布个人文件所需的功能。');
  }
  const spaces = data.spaces.filter(({ kind, role }) => ['GROUP', 'PARK'].includes(kind) && role === 'SPACE_ADMIN');
  if (!spaces.length) throw new RequestFailure('你没有可发布的集团或景区空间。');
  const select = Object.assign(node('select'), { name: 'space', required: true });
  select.add(new Option('选择目标空间', ''));
  for (const space of spaces) select.add(new Option(space.name, space.id));

  const keys = new Map();
  let destination = [];
  const picker = createFolderPicker((folder) => folder.actions.includes('CREATE_FOLDER'), (space, trail) => {
    destination = trail;
    $('confirm').disabled = !space || select.disabled;
    $('confirm').textContent = trail.length ? '发布到此文件夹' : space ? '直接发布到此空间' : '确认发布';
  });
  const location = node('fieldset');
  location.className = 'publication-location';
  location.hidden = true;
  location.append(node('legend', '发布位置'), picker.element);
  select.addEventListener('change', () => run(() => {
    const space = spaces.find(({ id }) => id === select.value);
    location.hidden = !space;
    return picker.browse(space);
  }));

  const fields = [field('目标空间', select), location];
  edit('发布到企业知识库', `将「${item.title}」发布为副本，副本按目标位置的权限开放。`, fields, async (form) => {
    const space = spaces.find(({ id }) => id === form.get('space'));
    if (!space) throw new RequestFailure('请选择可发布的目标空间。');
    const targetParentId = destination.at(-1)?.id ?? null;
    const keyScope = JSON.stringify([space.id, targetParentId]);
    if (!keys.has(keyScope)) keys.set(keyScope, crypto.randomUUID());
    const path = [space.name, ...destination.map((folder) => folder.title)].join(' / ');
    select.disabled = true;
    location.disabled = true;
    try {
      const result = await request(`${itemUrl(item.id)}/personal-publication`, {
        method: 'POST', key: keys.get(keyScope), revision: item.revision, body: { versionId, targetSpaceId: space.id, targetParentId },
      });
      notice(`已发布到「${path}」。追踪号 ${result.traceId}`);
    } finally {
      select.disabled = false;
      location.disabled = false;
    }
  }, '确认发布', true);
  $('confirm').disabled = true;
}

async function updateItem(item, body, message, attempt = null) {
  notice('');
  const path = itemUrl(item.id);
  const key = attempt ? attempt('PATCH', path, body, item.revision) : crypto.randomUUID();
  const result = await request(path, {
    method: 'PATCH', key, revision: item.revision, body,
  });
  if (['all', 'directory', 'search'].includes(viewState().view)) await loadCollection({ type: viewState().type });
  notice(message + '追踪号 ' + result.traceId);
}

async function moveSelected(items, parentId) {
  const spaceId = items[0].spaceId;
  const sourceParentId = items[0].parentId;
  const session = model.session;
  const path = '/api/v1/spaces/' + spaceId + '/items/batch-move';
  const body = {
    parentId,
    items: items.map(({ id, revision }) => ({ itemId: id, revision })).sort((a, b) => a.itemId.localeCompare(b.itemId)),
  };
  const signature = JSON.stringify([path, body]);
  if (model.batchAttempt?.signature !== signature) model.batchAttempt = { signature, key: crypto.randomUUID() };
  model.batchBusy = true;
  renderSelection();
  notice('');
  try {
    const result = await request(path, { method: 'POST', key: model.batchAttempt.key, body });
    if (model.session !== session) return;
    model.batchAttempt = null;
    if (viewState().view === 'directory' && model.space?.id === spaceId &&
        ((currentFolder()?.id ?? null) === sourceParentId || model.expandedFolders.has(sourceParentId))) {
      await loadCollection({ type: viewState().type });
    }
    notice('已移动 ' + result.data.movedCount + ' 项。追踪号 ' + result.traceId);
  } catch (error) {
    if (model.session === session && [401, 409].includes(error.status)) model.batchAttempt = null;
    throw error;
  } finally {
    if (model.session === session) {
      model.batchBusy = false;
      renderSelection();
    }
  }
}

function createFolderPicker(accepts, onLocationChange) {
  const directory = node('div');
  directory.className = 'move-picker';
  const path = node('div');
  path.className = 'actions';
  const folders = node('div');
  folders.className = 'move-folders';
  const status = node('p');
  status.setAttribute('role', 'status');
  const more = button('加载更多文件夹', () => browse(currentSpace, trail, cursor), 'quiet');
  more.hidden = true;
  const moreSlot = node('div');
  moreSlot.className = 'move-more';
  moreSlot.append(more);
  directory.append(path, folders, status, moreSlot);
  let trail = [];
  let cursor = null;
  let ticket = 0;
  let currentSpace;

  async function browse(space, destination = [], next = null) {
    const latest = ++ticket;
    currentSpace = space;
    trail = destination;
    onLocationChange(space, trail, false);
    if (!space) return;
    const parentId = trail.at(-1)?.id ?? null;
    if (!next) {
      path.replaceChildren(button(space.name, () => browse(space), 'quiet'));
      trail.forEach((folder, index) => {
        const segment = node('div');
        segment.className = 'move-segment';
        segment.append(icon('right'), button(folder.title, () => browse(space, destination.slice(0, index + 1)), 'quiet'));
        path.append(segment);
      });
    }
    folders.inert = true;
    folders.setAttribute('aria-busy', 'true');
    more.hidden = true;
    status.textContent = '正在加载文件夹…';
    const params = new URLSearchParams({ kinds: 'FOLDER' });
    if (parentId) params.set('parentId', parentId);
    if (next) params.set('cursor', next);
    let result;
    try {
      result = await request('/api/v1/spaces/' + space.id + '/items?' + params);
    } catch (error) {
      if (latest !== ticket || !directory.isConnected || !$('editor').open) return;
      folders.inert = false;
      folders.removeAttribute('aria-busy');
      if (!next) folders.replaceChildren();
      if (error.status === 401) throw error;
      status.textContent = error.traceId ? error.message + '（追踪号 ' + error.traceId + '）' : error.message;
      return;
    }
    if (latest !== ticket || !directory.isConnected || !$('editor').open) return;
    folders.inert = false;
    folders.removeAttribute('aria-busy');
    const choices = result.data.items.filter(accepts);
    const buttons = choices.map((folder) => button(folder.title, () => browse(space, [...destination, folder]), 'link-button', 'folder'));
    if (next) folders.append(...buttons);
    else {
      folders.replaceChildren(...buttons);
      folders.scrollTop = 0;
    }
    cursor = result.data.nextCursor;
    more.hidden = !cursor;
    status.textContent = folders.childElementCount || cursor ? '' : '暂无可进入的子文件夹。';
    onLocationChange(space, trail, true);
  }
  return { element: directory, browse };
}

async function editMove(items, submit, batch = false, attempt = null) {
  const [item] = items;
  const space = item.space ?? findSpace(item.spaceId);
  if (!space) throw new RequestFailure('该空间已不可访问。');
  const blocked = new Set(items.map(({ id }) => id));
  notice('');
  let parentId = null;
  const picker = createFolderPicker((folder) => !blocked.has(folder.id) && folder.actions.includes('MOVE'), (_, trail, loaded) => {
    parentId = trail.at(-1)?.id ?? null;
    $('confirm').disabled = !loaded || parentId === item.parentId;
  });
  edit(batch ? '批量移动' : '移动', batch ? '已选 ' + items.length + ' 项' : item.title, [picker.element],
    () => submit(parentId), '移动到这里', true, attempt);
  await picker.browse(space);
}

function editFolder(folder = null) {
  const path = `${spaceUrl('', folder?.space ?? model.space)}/folders`;
  const writeFolder = folder ?? personalTags.activeWriteFolder();
  const parentId = writeFolder !== undefined ? (writeFolder?.id ?? null) : (currentFolder()?.id || null);
  const attempt = createWriteAttempt();
  edit('新建文件夹', folder?.title ?? '', [input('文件夹名称', 'title', { maxLength: 255 })], async (form) => {
    const body = { parentId, title: form.get('title') };
    const result = await request(path, {
      method: 'POST', key: attempt('POST', path, body, parentId), body,
    });
    if (folder) model.expandedFolders.add(folder.id);
    await loadCollection();
    notice(`文件夹已创建。追踪号 ${result.traceId}`);
  }, '确定', true, attempt);
}

function editPublication(item, version, release = false) {
  const destination = Object.assign(node('select'), { name: 'space', required: true });
  const targetSpaces = model.spaces.filter((space) => space.role === 'SPACE_ADMIN' && space.id !== item.spaceId);
  if (!release) {
    destination.add(new Option('选择目标空间', ''));
    for (const space of targetSpaces) {
      destination.append(Object.assign(node('option', space.name), { value: space.id }));
    }
  }
  const audience = Object.assign(node('select'), { name: 'audience' });
  const audiences = localWorkspace ? [['USER', '员工']] : [['USER', '员工'], ['DEPARTMENT', '部门'], ['ROLE', '钉钉角色']];
  for (const [value, label] of audiences) {
    audience.append(Object.assign(node('option', label), { value }));
  }
  const subjectPicker = policyEditor.createSubjectPicker({});
  const fields = [];
  let destinationTrail = [];
  let locationFieldset = null;
  let locationPicker = null;
  if (!release) {
    locationFieldset = node('fieldset');
    locationFieldset.className = 'publication-location';
    locationFieldset.hidden = true;
    locationPicker = createFolderPicker((folder) => folder.actions.includes('CREATE_FOLDER'), (space, trail, loaded) => {
      destinationTrail = trail;
      $('confirm').disabled = !space || !loaded || !destination.value;
      $('confirm').textContent = !space ? '确认发布' : trail.length ? '发布到此文件夹' : '直接发布到此空间';
    });
    locationFieldset.append(node('legend', '发布位置'), locationPicker.element);
    destination.addEventListener('change', () => run(async () => {
      const space = targetSpaces.find(({ id }) => id === destination.value) || null;
      destinationTrail = [];
      locationFieldset.hidden = !space;
      $('confirm').disabled = true;
      if (space) await locationPicker.browse(space);
    }));
    fields.push(field('目标空间', destination), locationFieldset);
  }
  fields.push(field('受众类型', audience), subjectPicker,
    input('发布授权单号或引用', 'proof', { maxLength: 512 }));
  for (const [action, label] of [['DOWNLOAD', '允许下载原件'], ['AGENT_READ', '允许 Agent 读取']]) {
    if (version.actions.includes(action)) fields.push(input(label, action, { type: 'checkbox', required: false }));
  }
  const title = release ? '发布新版本' : '跨空间发布';
  const attempt = createWriteAttempt();
  edit(title, `${item.title || item.id} · 版本 ${version.versionNo}`, fields, async (form) => {
    const actions = ['VIEW', 'PREVIEW', ...['DOWNLOAD', 'AGENT_READ'].filter((action) => form.has(action))];
    const subjectType = localWorkspace ? 'USER' : form.get('audience');
    const subject = form.get('subject').trim();
    if (!subject) throw new RequestFailure('请选择或填写受众员工 UUID。');
    const body = { authorizationRef: form.get('proof'), grants: actions.map((action) => ({
      subjectType, subjectId: subject, action,
    })) };
    if (!release) {
      const targetSpaceId = form.get('space');
      if (!targetSpaceId) throw new RequestFailure('请选择可发布的目标空间。');
      Object.assign(body, {
        versionId: version.id, targetSpaceId, targetParentId: destinationTrail.at(-1)?.id ?? null,
      });
    }
    const path = release ? `${itemUrl(item.id)}/versions/${version.id}/release` : `${itemUrl(item.id)}/publications`;
    const revision = release ? item.revision : undefined;
    const result = await request(path, {
      method: 'POST', body, key: attempt('POST', path, body, revision), revision,
    });
    if (release) await loadCollection();
    notice(`发布已完成。追踪号 ${result.traceId}`);
  }, '确定', true, attempt);
  if (!release) $('confirm').disabled = true;
}

function transfer(message, refresh = false) {
  $('transfer').hidden = false;
  $('transfer-title').textContent = model.upload.name;
  $('transfer-status').textContent = message;
  $('check-upload').hidden = !refresh;
}

function uploadNamingFields(rule, fileControl) {
  const toggle = input('按命名规则生成文件名', 'normalizeName', {type: 'checkbox', required: false, checked: true});
  const enabled = toggle.querySelector('input');
  const entries = Object.entries(rule.fieldRules).filter(([, config]) => config.mode !== 'system');
  const controls = new Map();
  const fields = [toggle];
  const smart = entries.filter(([, config]) => config.mode === 'agent');
  for (const [name, config] of entries) {
    const label = input(name + (config.required ? '' : '（选填）'), 'naming:' + name, {
      value: Object.hasOwn(rule.defaults, name) ? rule.defaults[name] : '', required: config.required, maxLength: 255,
    });
    if (config.description) label.append(node('small', config.description));
    fields.push(label);
    controls.set(name, label.querySelector('input'));
  }
  const status = node('p');
  status.setAttribute('role', 'status');
  const retry = node('button', '重新解析');
  retry.type = 'button';
  retry.className = 'btn btn-outline-secondary';
  retry.hidden = true;
  const manual = node('button', '改为手动填写字段');
  manual.type = 'button';
  manual.className = 'btn btn-outline-secondary';
  manual.hidden = true;
  if (smart.length) {
    const hint = node('small', '自动字段提取使用管理员配置的命名服务；可改为手动填写，或取消勾选按命名规则生成文件名以保留原名。');
    hint.className = 'muted';
    fields.push(hint, status, retry, manual);
  }
  let generation = 0;
  let pending = false;
  let failed = false;

  async function refresh() {
    const ticket = ++generation;
    const file = fileControl.files[0];
    pending = false;
    failed = false;
    retry.hidden = true;
    manual.hidden = true;
    status.textContent = '';
    for (const [name, config] of entries) {
      const control = controls.get(name);
      control.closest('label').hidden = !enabled.checked;
      control.disabled = !enabled.checked;
      if (config.mode === 'agent') {
        control.value = Object.hasOwn(rule.defaults, name) ? rule.defaults[name] : '';
        control.readOnly = false;
      }
    }
    if (!smart.length || !file || !enabled.checked) return;
    pending = true;
    for (const [name] of smart) controls.get(name).readOnly = true;
    status.textContent = '正在按字段说明解析文件…';
    try {
      const {namingValues} = await extractNamingValues(rule.spaceId, file, undefined, model.session.csrfToken, rule.revision);
      if (generation !== ticket) return;
      for (const [name] of smart) {
        if (Object.hasOwn(namingValues, name)) controls.get(name).value = namingValues[name];
      }
      const missing = smart.filter(([name, config]) => config.required && !controls.get(name).value).map(([name]) => name);
      status.textContent = missing.length ? '请补充必填信息：' + missing.join('、') : '解析完成，可核对并修改提取结果。';
    } catch (error) {
      if (generation !== ticket) return;
      failed = true;
      status.textContent = [error.message, error.traceId && '追踪号 ' + error.traceId].filter(Boolean).join(' · ');
      retry.hidden = false;
      manual.hidden = false;
    } finally {
      if (generation === ticket) {
        pending = false;
        for (const [name] of smart) controls.get(name).readOnly = false;
        updateValidity();
      }
    }
  }
  function updateValidity() {
    fileControl.setCustomValidity(pending ? '正在解析文件，请稍候。' : failed ? '请重新解析、手动填写字段，或取消规范化命名。' : '');
  }
  function handleChange() {
    void refresh();
    updateValidity();
  }
  enabled.addEventListener('change', handleChange);
  fileControl.addEventListener('change', handleChange);
  manual.onclick = () => {
    failed = false;
    manual.hidden = true;
    status.append(' 已选择手动填写。');
    updateValidity();
    controls.get(smart[0][0]).focus();
  };
  retry.onclick = handleChange;
  return fields;
}

async function editUpload(item, folder = null) {
  if (model.uploadBusy) return;
  const activeWriteFolder = personalTags.activeWriteFolder();
  const writeFolder = folder ?? activeWriteFolder;
  const collection = model.collection;
  const destination = {
    spaceId: item?.spaceId ?? folder?.spaceId ?? model.space.id,
    parentId: item ? item.parentId : (writeFolder !== undefined ? (writeFolder?.id ?? null) : (currentFolder()?.id || null)),
  };
  if (item) Object.assign(destination, { targetItemId: item.id, expectedVersionId: item.defaultVersionId });
  const targetSpace = item ? null : (folder?.space ?? model.space);
  let folderPicker = null;
  let folderTrail = [];
  if (canChooseUploadFolder(item, targetSpace)) {
    const chosenFolder = defaultUploadFolder(folder, activeWriteFolder, currentFolder());
    if (chosenFolder) {
      folderTrail = !folder && activeWriteFolder === undefined
        ? [...model.folders]
        : await loadFolderTrail(chosenFolder);
    }
    if (collection !== model.collection) return;
    destination.parentId = folderTrail.at(-1)?.id ?? null;
    folderPicker = createFolderPicker(acceptsUploadFolder, (_, trail) => {
      destination.parentId = trail.at(-1)?.id ?? null;
      $('confirm').textContent = trail.length ? '上传到此文件夹' : '上传到此空间';
    });
  }
  const file = input('选择文件', 'file', { type: 'file', accept: Object.keys(mimeTypes).map((ext) => `.${ext}`).join(',') });
  const fields = [file];
  if (folderPicker) {
    const location = node('fieldset');
    location.className = 'upload-location';
    location.append(node('legend', '上传目录'), folderPicker.element);
    fields.push(location);
  }
  let namingRule;
  if (localWorkspace) {
    const source = Object.assign(node('select'), { name: 'declaredSourcePlatform' });
    source.add(new Option('不填写', ''));
    for (const [platform, name] of Object.entries(declaredSourceNames)) source.add(new Option(name, platform));
    fields.push(field('来源平台（选填）', source));
    if (!item) {
      namingRule = (await request('/api/v1/spaces/' + destination.spaceId + '/naming-rule')).data;
      if (collection !== model.collection) return;
      fields.push(...uploadNamingFields(namingRule, file.querySelector('input')));
    }
    const autoTag = input('自动解析并添加标签', 'autoTag', {type: 'checkbox', required: false, checked: true});
    const toggle = autoTag.querySelector('input');
    const hint = node('small');
    hint.setAttribute('role', 'status');
    let preference = true;
    toggle.onchange = () => { preference = toggle.checked; };
    file.querySelector('input').addEventListener('change', (event) => {
      const selected = event.target.files[0];
      const limits = model.autoTagLimits;
      const mime = selected && mimeTypes[selected.name.split('.').at(-1).toLowerCase()];
      const unsupported = selected && !limits.contentTypes.includes(mime);
      const oversized = selected && selected.size > limits.maxBytes;
      toggle.disabled = Boolean(unsupported || oversized);
      toggle.checked = preference && !toggle.disabled;
      hint.textContent = unsupported ? '此格式暂不支持自动提取标签。'
        : oversized ? '文件超过自动提取标签的大小上限。' : '';
    });
    fields.push(autoTag, hint);
  }
  edit(item ? '上传新版本' : '上传文件', item?.title || folder?.title || '', fields, (form) => {
    const declaredSourcePlatform = form.get('declaredSourcePlatform');
    if (declaredSourcePlatform) destination.declaredSourcePlatform = declaredSourcePlatform;
    if (localWorkspace) {
      destination.autoTag = form.has('autoTag');
      if (!item) {
        destination.normalizeName = form.has('normalizeName');
        if (destination.normalizeName) {
          destination.namingRevision = namingRule.revision;
          destination.namingValues = Object.fromEntries(Object.keys(namingRule.fieldRules)
            .filter((name) => form.get('naming:' + name)?.trim())
            .map((name) => [name, form.get('naming:' + name)]));
        }
      }
    }
    return upload(destination, form.get('file'));
  });
  if (folderPicker) await folderPicker.browse(targetSpace, folderTrail);
}

async function signedPut(signature, body, traceId, part) {
  // 本机和 OSS 都只使用服务端签发的上传凭据，保留原始文件字节，不发送登录 Cookie。
  const local = signature.url.startsWith('/');
  let response;
  try {
    response = await fetch(signature.url, {
      method: 'PUT', credentials: 'omit', referrerPolicy: 'no-referrer', redirect: 'error', headers: signature.headers, body,
    });
  } catch {
    throw new RequestFailure(local ? '连接本地文件服务失败，请检查开发服务是否正在运行。' :
      '无法上传到对象存储，请检查网络或联系管理员检查跨域配置。', {
      code: local ? 'LOCAL_UPLOAD_NETWORK' : 'UPLOAD_OSS_NETWORK', traceId,
    });
  }
  if (local && !response.ok) {
    const message = response.status === 403 ? '本地上传凭据已失效，请重新选择文件上传。' :
      response.status === 503 ? '本地文件写入失败，请检查存储目录权限和磁盘空间。' :
      `本地文件上传失败（HTTP ${response.status}），请重新选择文件上传。`;
    throw new RequestFailure(message, { code: 'LOCAL_UPLOAD_FAILED', status: response.status, traceId });
  }
  if (!response.ok) throw new RequestFailure(`对象存储拒绝上传（HTTP ${response.status}）`, {
    code: 'UPLOAD_OSS_REJECTED', ossStatus: response.status, traceId,
  });
  const eTag = response.headers.get('ETag');
  if (part && !eTag) throw new RequestFailure('无法读取分片校验标记。', { code: 'UPLOAD_OSS_ETAG_MISSING', traceId });
  if (part && !/^(?:[0-9a-f]{32}|"[0-9a-f]{32}")$/i.test(eTag)) {
    throw new RequestFailure('对象存储返回了无效的分片校验标记。', { code: 'UPLOAD_OSS_ETAG_INVALID', traceId });
  }
  return eTag;
}

async function uploadPart(path, partNumber, body, active, session = model.session) {
  for (let attempt = 1; attempt <= 3; ++attempt) {
    if (model.upload !== active || model.session !== session) return;
    const signature = await request(`${path}/parts`, { method: 'POST', body: { partNumbers: [partNumber] } });
    if (model.upload !== active || model.session !== session) return;
    try {
      const eTag = await signedPut(signature.data.parts[0], body, signature.traceId, true);
      if (model.upload !== active || model.session !== session) return;
      return eTag;
    } catch (error) {
      const retryable = ['UPLOAD_OSS_NETWORK', 'LOCAL_UPLOAD_NETWORK'].includes(error.code) || (
        error.code === 'UPLOAD_OSS_REJECTED' && ([408, 429].includes(error.ossStatus) || error.ossStatus >= 500)
      );
      if (model.upload !== active || model.session !== session || !retryable || attempt === 3) throw error;
      transfer(`分片 ${partNumber} 将重试（${error.ossStatus || error.code}）。追踪号 ${signature.traceId}`);
      await delay(300 * attempt);
    }
  }
}

async function fingerprintFile(file, active) {
  const worker = new Worker(new URL('./sha256-worker.mjs', import.meta.url), { type: 'module' });
  try {
    return await new Promise((resolve, reject) => {
      const fail = () => reject(new RequestFailure('无法计算文件校验值。请重新选择文件后重试。', {
        code: 'UPLOAD_HASH_WORKER_FAILED',
      }));
      worker.onmessage = ({ data }) => {
        if (data.failed) {
          fail();
        } else if (data.digest) {
          resolve(data.digest);
        } else if (model.upload === active) {
          const progress = Math.floor(data.bytesHashed * 100 / file.size);
          transfer(`正在计算文件校验值… ${progress}%`);
        }
      };
      worker.onerror = worker.onmessageerror = fail;
      worker.postMessage(file);
    });
  } finally {
    worker.terminate();
  }
}

function clearUploadResumeRecords(active) {
  if (!active) return;
  if (active.checkpointId) clearCheckpoint(active.checkpointId);
  if (active.registrationCheckpointId) clearCheckpoint(active.registrationCheckpointId);
  active.checkpointId = null;
  active.registrationCheckpointId = null;
}

async function resolveImportDestination(active, registerImport, fileSpec, session) {
  const recordId = await checkpointId(session.userId, {
    destination: { importRegistration: true }, ...fileSpec,
  });
  if (model.upload !== active || model.session !== session) return null;
  active.registrationCheckpointId = recordId;
  const existing = readCheckpoint(recordId);
  if (existing?.importItemId && existing.spaceId) {
    return {
      spaceId: existing.spaceId, parentId: existing.parentId ?? null,
      importItemId: existing.importItemId, runId: existing.runId ?? null,
    };
  }
  const key = existing?.registrationKey ?? crypto.randomUUID();
  if (!writeCheckpoint(recordId, { userId: session.userId, registrationKey: key })) {
    notice('当前浏览器无法保存授权导入断点，刷新页面后可能需要重新登记。');
  }
  const resolved = await registerImport({
    sha256: fileSpec.sha256, sizeBytes: fileSpec.sizeBytes, contentType: fileSpec.contentType, key,
  });
  if (model.upload !== active || model.session !== session) return null;
  if (!resolved?.importItemId || !resolved.spaceId) {
    throw new RequestFailure('授权导入登记未返回有效记录。');
  }
  writeCheckpoint(recordId, {
    userId: session.userId, registrationKey: key,
    importItemId: resolved.importItemId, spaceId: resolved.spaceId, parentId: resolved.parentId ?? null,
    runId: resolved.runId ?? null,
  });
  return resolved;
}

async function submitCompletion(active, path, parts, checkpoint, id, session) {
  const digest = await manifestDigest(parts);
  if (!checkpoint.completeKey || checkpoint.manifestDigest !== digest) {
    checkpoint.completeKey = crypto.randomUUID();
    checkpoint.manifestDigest = digest;
    writeCheckpoint(id, checkpoint);
  }
  let retried = false;
  for (;;) {
    if (model.upload !== active || model.session !== session) return null;
    try {
      const completed = await request(`${path}/complete`, {
        method: 'POST', key: checkpoint.completeKey, body: { parts },
      });
      if (model.upload !== active || model.session !== session) return null;
      active.traceId = completed.traceId;
      active.submitted = true;
      return { status: null };
    } catch (error) {
      if (model.upload !== active || model.session !== session) return null;
      const uncertain = !error.status || error.status >= 500;
      if (!uncertain) {
        if ([401, 403, 404, 409].includes(error.status)) clearUploadResumeRecords(active);
        throw error;
      }
      let status;
      try {
        status = await request(path);
      } catch (statusError) {
        if ([401, 403, 404].includes(statusError.status)) clearUploadResumeRecords(active);
        throw statusError;
      }
      if (model.upload !== active || model.session !== session) return null;
      active.traceId = status.traceId;
      const plan = planUnknownCompletion({ status: status.data });
      if (plan.action === 'RETRY_COMPLETE' && !retried) {
        retried = true;
        continue;
      }
      if (plan.action === 'POLL' || plan.action === 'SHOW_RESULT') {
        active.submitted = true;
        return { status };
      }
      if (plan.action === 'CLEAR') {
        clearUploadResumeRecords(active);
        active.submitted = false;
        throw new RequestFailure(`上传未完成（${plan.reason}）。追踪号 ${status.traceId}`, {
          code: plan.reason, traceId: status.traceId,
        });
      }
      throw error;
    }
  }
}

async function transferAndComplete(active, file, checkpoint, id, path, createBody, session, { created = null, resume = null } = {}) {
  const multipart = (created ? created.mode : checkpoint.mode) === 'MULTIPART';
  if (!multipart) {
    let signature = null;
    if (created?.upload) {
      signature = created.upload;
    } else {
      // 会话仍开放时用原创建键获取新签名，不新建第二个会话。
      const replayed = await request('/api/v1/uploads', {
        method: 'POST', key: checkpoint.createKey, body: createBody,
      });
      if (model.upload !== active || model.session !== session) return;
      if (replayed.data.uploadId !== checkpoint.uploadId) {
        throw new RequestFailure('上传会话与本地断点不一致，请重新选择文件上传。', { traceId: replayed.traceId });
      }
      active.traceId = replayed.traceId;
      signature = replayed.data.upload;
    }
    if (!signature) throw new RequestFailure('无法获取上传地址。');
    await signedPut(signature, file, active.traceId, false);
    if (model.upload !== active || model.session !== session) return;
    const result = await submitCompletion(active, path, [], checkpoint, id, session);
    if (!result) return;
    await checkUpload(active, result.status);
    return;
  }
  let partSize, partCount, parts, missing;
  if (created) {
    partSize = created.partSize;
    partCount = created.partCount;
    parts = [];
    missing = Array.from({ length: partCount }, (_, index) => index + 1);
    checkpoint.partSize = partSize;
    checkpoint.partCount = partCount;
    checkpoint.mode = 'MULTIPART';
    checkpoint.parts = [];
  } else {
    partSize = checkpoint.partSize;
    partCount = resume.partCount;
    parts = resume.parts;
    missing = resume.missingParts;
    checkpoint.parts = parts;
  }
  if (!Number.isInteger(partSize) || partSize < 1 || !Number.isInteger(partCount) || partCount < 1) {
    clearUploadResumeRecords(active);
    throw new RequestFailure('上传断点缺少有效的分片信息，请重新选择文件上传。');
  }
  writeCheckpoint(id, checkpoint);
  for (const partNumber of missing) {
    if (model.upload !== active || model.session !== session) return;
    transfer(`正在上传分片 ${partNumber}/${partCount}。追踪号 ${active.traceId}`);
    const start = (partNumber - 1) * partSize;
    const eTag = await uploadPart(path, partNumber, file.slice(start, start + partSize), active, session);
    if (!eTag || model.upload !== active || model.session !== session) return;
    // 只有收到有效 ETag 的分片才推进断点。
    parts = [...parts.filter((part) => part.partNumber !== partNumber), { partNumber, eTag }]
      .sort((left, right) => left.partNumber - right.partNumber);
    checkpoint.parts = parts;
    writeCheckpoint(id, checkpoint);
  }
  const manifest = parts.slice().sort((left, right) => left.partNumber - right.partNumber);
  const result = await submitCompletion(active, path, manifest, checkpoint, id, session);
  if (!result) return;
  await checkUpload(active, result.status);
}

async function upload(destination, file, registerImport = null) {
  if (model.uploadBusy) throw new RequestFailure('请等待当前文件上传完成。');
  notice('');
  const contentType = mimeTypes[file.name.split('.').at(-1).toLowerCase()];
  if (!contentType || !file.size || file.size > 2 ** 30 || (contentType === 'application/json' && file.size > 2 ** 24)) {
    throw new RequestFailure('文件为空、格式不受支持或超出大小限制。');
  }
  if (!window.isSecureContext) throw new RequestFailure('上传需要 HTTPS 或本机开发地址。');
  const session = model.session;
  const userId = session.userId;
  model.upload = { name: file.name };
  $('transfer-tags').replaceChildren();
  model.uploadBusy = true;
  renderNavigation();
  const active = model.upload;
  transfer('正在计算文件校验值…');
  try {
    const sha256 = await fingerprintFile(file, active);
    if (model.upload !== active || model.session !== session) return;
    const fileSpec = { fileName: file.name, sizeBytes: file.size, contentType, sha256 };
    if (registerImport) {
      const resolved = await resolveImportDestination(active, registerImport, fileSpec, session);
      if (!resolved || model.upload !== active || model.session !== session) return;
      destination = {
        spaceId: resolved.spaceId, parentId: resolved.parentId ?? null, importItemId: resolved.importItemId,
      };
      active.runId = resolved.runId ?? null;
    }
    if (!destination.targetItemId) active.folderId = destination.parentId;
    active.spaceId = destination.spaceId;
    const id = await checkpointId(userId, { destination, ...fileSpec });
    if (model.upload !== active || model.session !== session) return;
    active.checkpointId = id;
    let checkpoint = readCheckpoint(id);
    const createBody = { ...destination, fileName: file.name, sizeBytes: file.size, contentType, sha256 };
    let plan = planResume({ checkpoint, status: null });
    if (plan.action === 'CLEAR') {
      clearUploadResumeRecords(active);
      throw new RequestFailure(`上传断点已失效（${plan.reason}），请重新选择文件上传。`);
    }
    if (plan.action === 'NEW_CREATE' || plan.action === 'REPLAY_CREATE') {
      if (plan.action === 'NEW_CREATE') {
        checkpoint = { userId, createKey: crypto.randomUUID(), createdAt: Date.now(), uploadId: null };
      }
      if (!writeCheckpoint(id, checkpoint)) {
        notice('当前浏览器无法保存上传断点，刷新页面后需重新选择文件。');
      }
      // 创建键在发出请求前落盘；响应丢失后原样重提只会得到同一个会话。
      const response = await request('/api/v1/uploads', {
        method: 'POST', key: checkpoint.createKey, body: createBody,
      });
      if (model.upload !== active || model.session !== session) return;
      const created = response.data;
      active.id = created.uploadId;
      active.traceId = response.traceId;
      checkpoint = {
        ...checkpoint,
        uploadId: created.uploadId,
        mode: created.mode,
        expiresAt: created.expiresAt ?? null,
        partSize: created.partSize ?? null,
        partCount: created.partCount ?? null,
        parts: [],
      };
      writeCheckpoint(id, checkpoint);
      await transferAndComplete(active, file, checkpoint, id, `/api/v1/uploads/${created.uploadId}`, createBody, session, { created });
      return active;
    }
    // 已有会话号：先查询服务端实际状态，不根据本地页面推断是否入库。
    active.id = checkpoint.uploadId;
    let status;
    try {
      status = await request(`/api/v1/uploads/${checkpoint.uploadId}`);
    } catch (error) {
      if ([401, 403, 404].includes(error.status)) clearUploadResumeRecords(active);
      throw error;
    }
    if (model.upload !== active || model.session !== session) return;
    active.traceId = status.traceId;
    plan = planResume({ checkpoint, status: status.data });
    if (plan.action === 'CLEAR') {
      clearUploadResumeRecords(active);
      active.submitted = false;
      transfer(`上传未完成（${plan.reason}）。追踪号 ${status.traceId}`);
      return;
    }
    if (plan.action === 'POLL' || plan.action === 'SHOW_RESULT') {
      active.submitted = true;
      await checkUpload(active, status);
      return active;
    }
    await transferAndComplete(active, file, checkpoint, id, `/api/v1/uploads/${checkpoint.uploadId}`, createBody, session, { resume: plan });
    return active;
  } catch (error) {
    if (model.upload === active) {
      transfer(active.checkpointId && !active.submitted ? '上传已中断。重新选择同一文件可继续。' : '上传处理遇到错误。',
        Boolean(active.submitted));
    }
    throw error;
  } finally {
    model.uploadBusy = false;
    renderNavigation();
  }
}

async function checkUpload(active = model.upload, status = null) {
  if (!active?.submitted) return;
  clearTimeout(active.tagTimer);
  for (let round = 0; round < 18; ++round) {
    if (model.upload !== active) return;
    if (!active.tagPolls) transfer(`正在校验并入库。追踪号 ${active.traceId}`);
    let response = status;
    if (!response) {
      try {
        response = await request(`/api/v1/uploads/${active.id}`);
      } catch (error) {
        if (model.upload !== active) return;
        if ([401, 403, 404].includes(error.status)) {
          clearUploadResumeRecords(active);
          active.submitted = false;
          transfer(`无法查询上传状态（${error.code || error.status}）。追踪号 ${error.traceId || ''}`);
        }
        throw error;
      }
    }
    status = null;
    if (model.upload !== active) return;
    const { data } = response;
    if (data.state !== 'VERIFYING') clearUploadResumeRecords(active);
    if (data.state === 'COMPLETED') {
      const classification = data.classification;
      const pending = classification && ['QUEUED','RUNNING'].includes(classification.state);
      const pendingRelease = data.releaseState === 'PENDING_RELEASE';
      if (!active.listRefreshed && ['all', 'directory'].includes(viewState().view)) {
        if ((viewState().view === 'all' || model.space?.id === active.spaceId) && active.folderId) {
          model.expandedFolders.add(active.folderId);
        }
        await loadCollection({ type: viewState().type });
        active.listRefreshed = true;
      }
      if (model.upload !== active) return;
      if (pending) {
        transfer('版本已入库，正在解析标签…', true);
        active.tagPolls = (active.tagPolls ?? 0) + 1;
        if (active.tagPolls < 60) active.tagTimer = setTimeout(() => {
          if (model.upload === active && active.submitted) run(() => checkUpload(active));
        }, 2000);
        return;
      }
      active.submitted = false;
      const releaseNotice = pendingRelease ? '新版本已入库，当前仍展示已发布版本。请到资料管理发布或联系空间管理员。' : '';
      transfer(`${releaseNotice || '版本已入库。'}${classification?.tags.length ? '已添加标签：' + classification.tags.join('、') + '。' : ''}追踪号 ${active.traceId || response.traceId}`);
      if (pendingRelease && hasSettingsView('manage') && !isPersonal()) {
        $('transfer-status').append(' ', button('进入资料管理', () => openSettings('manage', active.spaceId)));
      }
      if (classification) {
        const draw = (value) => showSuggestions($('transfer-tags'), value, request, (updated) => {
          draw(updated);
          run(() => personalTags.refreshAfterMutation({ reloadList: true }));
        });
        draw(classification);
        if (pending || classification.tags?.length || active.tagPolls) {
          run(() => personalTags.refreshAfterMutation({ reloadList: true }));
        }
      }
      return;
    }
    if (data.state !== 'VERIFYING') {
      active.submitted = false;
      transfer(`上传未完成（${data.errorCode || data.state}）。追踪号 ${response.traceId || active.traceId}`);
      return;
    }
    await delay(2000);
  }
  if (model.upload === active) transfer(`后台仍在处理。追踪号 ${active.traceId}`, true);
}

async function initialize() {
  try {
    model.session = await loadSession();
    const session = model.session;
    // 换号后清理上一员工留在本页签的上传断点和授权导入登记。
    try {
      const owner = localStorage.getItem('kb-upload-owner');
      if (owner && owner !== session.userId) clearCheckpoints(owner);
      localStorage.setItem('kb-upload-owner', session.userId);
    } catch {
      // localStorage 不可用时仅依赖每个用户独立的断点摘要。
    }
  } catch (error) {
    if (error.status !== 401) throw error;
    loggedOut();
    return;
  } finally {
    $('loading').hidden = true;
  }
  $('entry').hidden = true;
  $('workspace').hidden = false;
  const saved = JSON.parse(localStorage.getItem(favoritesKey()) ?? '[]');
  if (!Array.isArray(saved) || saved.some((id) => typeof id !== 'string' || !idPattern.test(id))) {
    throw new RequestFailure('此浏览器的收藏记录格式无效。');
  }
  workspaceUi.setState({ favorites: new Set(saved) });
  const profile = await loadMe();
  model.spaces = profile.spaces;
  model.personalSpace = profile.personalSpace ?? null;
  model.autoTagLimits = profile.autoTagLimits;
  if (localWorkspace) model.modules = new Set(profile.modules);
  model.systemAdmin = profile.systemAdmin;
  $('personal-files').hidden = !localWorkspace || !allows('personal');
  renderSpaces();
  await applyLocationInner();
}

async function searchAction() {
  const query = $('query').value.trim();
  if (!query) throw new RequestFailure('请输入搜索词。');
  const searchFrom = $('search-from').value;
  const searchTo = $('search-to').value;
  toSearchPeriod(searchFrom, searchTo);
  notice('');
  const target = { searchQuery: query, view: 'search', searchFrom, searchTo };
  if (settingsViews.includes(viewState().view)) Object.assign(target, { space: null, folders: [], url: localWorkspace ? '/kb/workspace' : '/kb' });
  await loadCollection({ target });
}

async function applyLocationInner() {
  if (!model.session) {
    loggedOut();
    return;
  }
  const stored = sessionStorage.getItem(returnKey);
  sessionStorage.removeItem(returnKey);
  const current = new URL(location.href);
  const target = stored && internalPath(current.pathname) === '/kb' ? new URL(publicPath(stored), location.origin) : current;
  const targetPath = target.origin === location.origin ? internalPath(target.pathname) : '';
  const targetUrl = targetPath + target.search;
  // 钉钉页沿用登录流程已允许的工作台回跳地址。
  if (localWorkspace && target.searchParams.get('view') === 'dingtalk') {
    return shellNavigate('/kb/dingtalk', { replace: true });
  }
  if (localWorkspace && target.searchParams.get('view') === 'personal') {
    return openPersonalSpace(target.searchParams.get('tab') === 'trash' ? 'trash' : 'directory');
  }
  if (target.searchParams.get('view') === 'settings') {
    return openSettings(target.searchParams.get('section') ?? undefined, target.searchParams.get('spaceId'));
  }
  if (localWorkspace && target.searchParams.get('view') === 'jobs') {
    return openSettings('ops');
  }
  const headerQuery = target.searchParams.get('q');
  if (headerQuery) {
    $('query').value = headerQuery;
    $('search-from').value = target.searchParams.get('from') ?? '';
    $('search-to').value = target.searchParams.get('to') ?? '';
    return searchAction();
  }
  const itemId = targetPath && (localWorkspace ? target.searchParams.get('itemId') : resourcePattern.exec(targetPath)?.[1]);
  if (!itemId) {
    const fromSpace = targetPath && (targetPath === '/kb' || localWorkspace) ? target.searchParams.get('spaceId') : null;
    if (localWorkspace && !fromSpace && target.searchParams.has('action')) throw new RequestFailure('该链接缺少知识空间。');
    if (!fromSpace) return showOverview();
    const targetSpace = findSpace(fromSpace);
    if (!targetSpace) throw new RequestFailure('该空间已不可访问。');
    if (target.searchParams.get('tab') === 'trash') return openSpaceTrash(targetSpace);
    if (!await switchSpace(targetSpace, [], targetUrl)) return;
    await handleEntryAction(target.searchParams.get('action'));
    return;
  }
  history.replaceState(null, '', target.pathname + target.search);
  if (!idPattern.test(itemId)) throw new RequestFailure('资料地址无效。');
  const item = (await request(itemUrl(itemId))).data;
  const space = findSpace(item.spaceId);
  const requestedSpace = localWorkspace && target.searchParams.get('spaceId');
  if (requestedSpace && requestedSpace !== item.spaceId) throw new RequestFailure('该资料与指定空间不一致。');
  if (!space) throw new RequestFailure('该资料所在的空间已不可访问。');
  const collection = model.collection;
  const folders = await loadFolderTrail(item);
  if (collection !== model.collection || !await switchSpace(space, folders, targetUrl)) return;
  if (item.kind !== 'FOLDER') {
    const page = target.searchParams.get('page');
    const time = target.searchParams.get('startMs');
    const ordinal = target.searchParams.get('ordinal');
    const locator = {};
    if (/^[1-9][0-9]{0,8}$/.test(page)) locator.page = Number(page);
    if (/^[0-9]{1,12}$/.test(time)) locator.startMs = Number(time);
    if (/^[0-9]{1,10}$/.test(ordinal) && Number(ordinal) <= 2147483647) locator.ordinal = Number(ordinal);
    await openItem(item, target.searchParams.get('versionId'), Object.keys(locator).length ? locator : null);
  }
  await handleEntryAction(target.searchParams.get('action'), item.kind === 'FOLDER' ? null : item, target.searchParams.get('versionId'));
}

export function applyLocation() {
  return run(applyLocationInner);
}

export function searchFromHeader() {
  return run(searchAction);
}

async function handleEntryAction(action, item = null, versionId = null) {
  if (action === 'manage' && isAdmin() && (allows('lifecycle') || allows('publishing'))) {
    await openSettings('manage', model.space.id);
  } else if (action === 'upload') {
    if (!allows('upload') || (item ? !item.actions.includes('APPEND_VERSION') : $('upload').hidden)) {
      throw new RequestFailure('当前账号没有该位置的上传权限。');
    }
    if (item && versionId && versionId !== item.defaultVersionId) {
      throw new RequestFailure('上传链接对应的基准版本已更新，请打开当前版本重试。', { code: 'VERSION_CONFLICT' });
    }
    await editUpload(item);
  } else if (action === 'manage') {
    throw new RequestFailure('当前账号没有该空间的管理权限。');
  }
}

if (localWorkspace) {
  $('login').href = publicPath('/kb/login');
  $('login').textContent = '使用知识库账号登录';
  window.addEventListener('pagehide', () => { $('workspace').hidden = true; });
  window.addEventListener('pageshow', (event) => { if (event.persisted) location.reload(); });
}

$('login').addEventListener('click', () => {
  const path = internalPath(location.pathname);
  if (localWorkspace) {
    if (location.search) sessionStorage.setItem('kb-workspace-return', path + location.search);
    return;
  }
  if (resourcePattern.test(path) || (path === '/kb' && location.search)) {
    sessionStorage.setItem(returnKey, path + location.search);
  }
});
$('create-folder').addEventListener('click', () => run(editFolder));
$('personal-files').addEventListener('click', (event) => {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  run(openPersonalSpace);
});
$('clear-search').addEventListener('click', () => run(async () => {
  $('query').value = '';
  $('search-from').value = '';
  $('search-to').value = '';
  notice('');
  await loadCollection({
    target: { searchQuery: '', view: model.space ? 'directory' : 'all', searchFrom: '', searchTo: '' },
  });
}));
$('folder-up').addEventListener('click', () => run(() => navigateFolder(model.folders.slice(0, -1))));
$('query').addEventListener('search', () => {
  if (getActiveView() === 'workspace' && !$('query').value && viewState().view === 'search') $('clear-search').click();
});
for (const tab of $('filters').querySelectorAll('[data-type]')) {
  tab.addEventListener('click', () => run(async () => {
    notice('');
    const target = viewState().view === 'trash' ? { view: 'directory', url: directoryUrl(model.space) } : {};
    await loadCollection({ type: tab.dataset.type, target });
  }));
}
$('upload').addEventListener('click', () => run(() => editUpload()));
$('check-upload').addEventListener('click', () => run(() => checkUpload()));
$('more').addEventListener('click', () => run(() => loadCollection({ next: true })));
$('selection-toggle').addEventListener('click', () => {
  workspaceUi.setState(({ selecting }) => ({ selecting: !selecting, selected: new Set() }));
  if (viewState().selecting) closeDetails();
  renderSelection();
});
$('select-loaded').addEventListener('click', () => {
  workspaceUi.setState({ selected: selectionSiblings() });
  renderSelection();
});
$('move-selected').addEventListener('click', () => run(() => {
  const items = Array.from(viewState().selected, (id) => model.movable.get(id));
  if (items.length) return editMove(items, (parentId) => moveSelected(items, parentId), true);
}));
$('close-details').addEventListener('click', closeDetails);
$('close-job').addEventListener('click', closeDetails);
$('space-admin-link').addEventListener('click', () => run(() => openSettings('spaces')));
$('new-space').addEventListener('click', () => run(() => spaceAdmin.create()));
$('source-settings').addEventListener('click', () => run(() => ingest.open()));
$('source-reviews').addEventListener('click', () => run(() => openSourceReviews()));
$('close-sources').addEventListener('click', closeDetails);
for (const tab of $('admin-tabs').children) {
  tab.addEventListener('click', () => run(() => {
    const view = tab.dataset.view;
    const space = model.space;
    const keepScope = space && ((ingestView(view) && model.systemAdmin) || settingsSpaces(view).some((s) => s.id === space.id));
    return openSettings(view, keepScope ? space.id : null);
  }));
}
$('settings-space').addEventListener('change', () => run(() => openSettings(viewState().view, $('settings-space').value || null)));
$('cancel').addEventListener('click', () => {
  releaseEditorAttempt();
  $('editor').close();
});
$('editor').addEventListener('close', () => {
  if (!$('editor').open) releaseEditorAttempt();
});
$('preview-dialog').addEventListener('close', () => {
  if ($('preview-dialog').open) return;
  if (model.modalPreview === model.preview) ++model.preview;
  $('preview-body').replaceChildren();
});
for (const tab of document.querySelectorAll('.sidebar [data-view]')) {
  tab.addEventListener('click', () => run(async () => {
    if (['all', 'starred'].includes(tab.dataset.view)) return showOverview(tab.dataset.view);
    notice('');
    personalTags.resetFilter();
    await loadCollection({ target: { view: tab.dataset.view } });
  }));
}
for (const placeholder of document.querySelectorAll('[data-icon]')) placeholder.replaceWith(icon(placeholder.dataset.icon));
export const ready = run(initialize);
