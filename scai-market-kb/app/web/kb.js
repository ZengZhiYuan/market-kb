import { extractNamingValues } from './naming-extract.js';
import { createCommandMenu, icon } from './kb-ui.js';
import { createIngestWorkspace } from './kb-ingest.js';
import { showSuggestions } from './upload-tags.js';
import { createStore, internalPath, publicPath, requestApi, requestApiEnvelope } from './vendor/secondary-runtime.js';

const $ = (id) => document.getElementById(id);
const sessionPath = '/api/v1/session';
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
const fileTypes = {
  FOLDER: 'folder', DOCUMENT: 'document', CHAT_MESSAGE: 'chat', CHAT_ATTACHMENT: 'chat',
  MEETING_RECORDING: 'meeting', MEETING_TRANSCRIPT: 'meeting', MEETING_MINUTES: 'meeting', MEETING_ATTACHMENT: 'meeting',
};
const workspaceUi = createStore(() => ({ view: 'all', query: '', type: 'all', favorites: new Set(), selecting: false, selected: new Set() }));
const viewState = workspaceUi.getState;
const model = {
  session: null, spaces: [], space: null, folders: [], cursor: null, collection: 0,
  personalSpace: null, personalSpaceRequest: null, modules: null, navigating: false,
  details: 0, preview: 0, upload: null, uploadBusy: false, systemAdmin: false,
  modalPreview: null, ingestSpaces: [],
  movable: new Map(), batchBusy: false, batchAttempt: null,
};
const itemMenu = createCommandMenu($('item-menu-trigger'), $('item-menu'), $('item-submenu'), run);

class RequestFailure extends Error {
  constructor(message, { code, traceId, status, ossStatus } = {}) {
    super(message);
    Object.assign(this, { code, traceId, status, ossStatus });
  }
}

const ingest = createIngestWorkspace({ $, model, viewState, button, node, input, field, edit, request, notice, allows: (module) => allows(module),
  closeDetails, loadCollection, openJob, upload, RequestFailure });

function node(tag, text) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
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
  $('notice').textContent = message;
  $('notice').hidden = !message;
  $('notice').dataset.kind = kind;
  $('notice').classList.toggle('alert-danger', kind === 'error');
  $('notice').classList.toggle('alert-light', kind !== 'error');
}

function loggedOut() {
  ++model.collection;
  model.session = null;
  model.spaces = [];
  model.space = null;
  model.personalSpace = null;
  model.personalSpaceRequest = null;
  model.navigating = false;
  setCollectionBusy(false);
  model.systemAdmin = false;
  model.folders = [];
  workspaceUi.setState({ query: '', favorites: new Set() });
  $('query').value = '';
  model.upload = null;
  model.batchAttempt = null;
  model.batchBusy = false;
  resetSelection();
  closeDetails();
  for (const id of ['list', 'list-head', 'spaces', 'folder-path']) $(id).replaceChildren();
  for (const id of ['username', 'transfer-title', 'transfer-status']) $(id).textContent = '';
  if ($('editor').open) $('editor').close();
  $('transfer').hidden = true;
  $('account').hidden = true;
  $('account').open = false;
  $('search-form').hidden = true;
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

async function request(path, { method = 'GET', body, key, revision, connectionRevision, query } = {}) {
  const headers = new Headers();
  if (method !== 'GET') headers.set('X-CSRF-Token', model.session.csrfToken);
  if (body !== undefined) headers.set('Content-Type', 'application/json');
  if (key) headers.set('Idempotency-Key', key);
  if (revision !== undefined) headers.set('If-Match', `"${revision}"`);
  if (connectionRevision !== undefined) headers.set('X-Source-Connection-Revision', String(connectionRevision));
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

const settingsViews = ['manage', 'audit', 'jobs', 'ops'];
const ingestView = (view) => view === 'jobs' || view === 'ops';
function settingsSpaces(view) {
  if (ingestView(view) && model.systemAdmin) return model.ingestSpaces;
  return model.spaces.filter((space) => space.role === 'SPACE_ADMIN');
}

function hasSettingsView(view) {
  const managed = model.spaces.some((space) => space.role === 'SPACE_ADMIN');
  if (view === 'manage') return managed && (allows('lifecycle') || allows('publishing'));
  if (view === 'audit') return managed && allows('audit');
  return (managed || model.systemAdmin) && (allows('source_tasks') || allows('source_acl')
    || (view === 'ops' && model.systemAdmin && allows('source_config')));
}

function openSettings(view = settingsViews.find(hasSettingsView), spaceId = null) {
  if (!settingsViews.includes(view) || !hasSettingsView(view)) throw new RequestFailure('当前账号没有该设置栏目的权限。');
  const query = new URLSearchParams({ view: 'settings', section: view });
  if (spaceId) query.set('spaceId', spaceId);
  notice('');
  return loadCollection({ target: { view, settingsSpaceId: spaceId, space: null, folders: [], searchQuery: '',
    url: (localWorkspace ? '/kb/workspace?' : '/kb?') + query } });
}

function renderNavigation() {
  const folder = currentFolder();
  const { view, type } = viewState();
  const directory = view === 'directory';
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
  $('tabs').querySelector('[data-view="all"]').hidden = !allows('browse');
  $('tabs').querySelector('[data-view="starred"]').hidden = !allows('favorites') || !allows('browse');
  $('settings-panel').hidden = !settings;
  $('admin-tabs').hidden = !settings;
  if (settings) {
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
}

function switchSpace(space, folders = [], url = directoryUrl(space, folders.at(-1))) {
  notice('');
  $('query').value = '';
  return loadCollection({ target: { space, folders, view: 'directory', searchQuery: '', url } });
}

function showOverview(view = 'all') {
  $('query').value = '';
  notice('');
  const url = localWorkspace ? '/kb/workspace' : '/kb';
  return loadCollection({ target: { space: null, folders: [], view, searchQuery: '', url } });
}

async function navigateFolder(folders) {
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

async function openCatalogFolder(item) {
  notice('');
  const target = { space: item.space, trailItem: item, view: 'directory', searchQuery: '', url: directoryUrl(item.space, item) };
  if (await loadCollection({ target })) $('heading').focus();
}

function openSpaceTrash(space) {
  notice('');
  $('query').value = '';
  return loadCollection({target: {space, folders: [], view: 'trash', searchQuery: '', url: directoryUrl(space) + '&tab=trash'}});
}

function openPersonalSpace(view = 'directory') {
  notice('');
  $('query').value = '';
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

function directoryRow(item) {
  const row = node('tr');
  row.dataset.itemId = item.id;
  const view = viewState().view;
  const overview = view === 'all';
  const open = item.kind === 'FOLDER'
    ? (overview ? () => openCatalogFolder(item) : () => navigateFolder([...model.folders, item])) : () => openItem(item);
  const entry = node('div');
  entry.className = 'directory-entry';
  if (viewState().view === 'directory' && allows('move') && item.actions.includes('MOVE')) {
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
  const title = node('span', item.title);
  title.className = 'file-name';
  openButton.title = item.title;
  openButton.append(title);
  entry.append(openButton);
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
  const commands = ['all', 'directory'].includes(view) ? [...organizeEntries(item), ...personalPublicationEntries(item)] : [];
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

function renderSelection() {
  const { movable, batchBusy } = model;
  const { selected, selecting } = viewState();
  $('selection-toggle').hidden = viewState().view !== 'directory' || !movable.size;
  $('selection-actions').hidden = !selecting;
  $('selection-toggle').textContent = selecting ? '取消多选' : '多选';
  $('selection-toggle').setAttribute('aria-pressed', String(selecting));
  $('selection-toggle').disabled = batchBusy;
  $('selection-count').textContent = '已选 ' + selected.size + ' 项';
  $('select-loaded').disabled = batchBusy || movable.size > BATCH_MOVE_LIMIT || selected.size === movable.size;
  $('move-selected').disabled = batchBusy || !selected.size;
  $('list-container').classList.toggle('selecting', selecting);
  for (const box of $('list').querySelectorAll('.row-select')) {
    box.checked = selected.has(box.value);
    box.disabled = batchBusy;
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

function editItemLifecycle(item) {
  const restore = item.state === 'TRASHED';
  const label = restore ? '恢复' : '删除';
  const title = item.title || item.id;
  const personal = findSpace(item.spaceId)?.kind === 'PERSONAL';
  const retention = personal ? $('personal-trash-hint').textContent : '删除后可在该空间的「已删除」中查看，保留期内可恢复。';
  const description = restore ? `恢复「${title}」？` : `删除「${title}」？${retention}`;
  const key = crypto.randomUUID();
  edit(label, description, [input('操作原因', 'reason', { maxLength: 255 })], async (values) => {
    const result = await request(`${itemUrl(item.id)}/${restore ? 'restore' : 'trash'}`, {
      method: 'POST', key, revision: item.revision, body: { reason: values.get('reason') },
    });
    await loadCollection({ type: viewState().type });
    notice(`${label}已提交，当前状态为${stateNames[result.data.state]}。追踪号 ${result.traceId}`);
  }, label, true);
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
  content.inert = busy;
  content.setAttribute('aria-busy', String(busy));
  if (!busy) $('collection-progress').hidden = true;
}

function commitCollectionView({ space, folders, view, searchQuery, type, url }) {
  model.space = space;
  model.folders = folders;
  workspaceUi.setState({ view, query: searchQuery, type });
  if (url) history.replaceState(null, '', publicPath(url));
  closeDetails();
  $('list').replaceChildren();
  resetSelection();
  $('catalog-status').hidden = true;
  $('more').hidden = true;
  model.cursor = null;
  $('list-container').classList.toggle('browsing', ['all', 'directory', 'starred', 'search'].includes(view));
  $('list-container').classList.toggle('directory', ['all', 'directory', 'starred'].includes(view));
  $('list-container').classList.toggle('all-catalog', view === 'all');
  renderNavigation();
}

async function loadCollection({ next = false, type = 'all', target } = {}) {
  if ((!target && model.navigating) || (next && !model.cursor)) return;
  const ticket = ++model.collection;
  const previous = viewState();
  const { view = previous.view, searchQuery = previous.query, url } = target ?? {};
  let { space = model.space, folders = model.folders } = target ?? {};
  if (next) type = previous.type;
  const query = new URLSearchParams();
  const fileHeadings = ['名称', '来源', '更新时间', ''];
  const choices = {
    all: { headings: ['名称', '所属空间', '来源', '更新时间', ''], render: directoryRow, empty: '暂无可查用的资料。' },
    directory: { path: '/items', headings: fileHeadings, render: directoryRow, empty: '此目录暂无可查用的资料。' },
    starred: { headings: fileHeadings, render: directoryRow, empty: '暂无可访问的收藏。' },
    trash: { path: '/items', headings: ['资料', '状态', '更新时间', '操作'], render: adminRow, empty: '暂无已删除资料。' },
    manage: { path: '/items', headings: ['资料', '所属空间', '状态', '更新时间', '操作'], render: adminRow, empty: '暂无资料。' },
    audit: { path: '/audit', headings: ['时间', '所属空间', '操作人', '操作', '结果', '资料 ID', '追踪号'], render: auditRow, empty: '暂无审计记录。' },
    search: { headings: ['资料', '空间', '类型'], render: searchRow, empty: '没有匹配且可查用的资料。' },
    jobs: { headings: ['任务', '所属空间', '平台', '状态', '采集窗口', '错误码'], render: jobRow, empty: '暂无采集任务。' },
  };
  const layout = view === 'ops' ? { ...choices.jobs, empty: '暂无需要处理的采集任务。' } : choices[view];
  model.navigating = Boolean(target);
  itemMenu.close();
  setCollectionBusy(true);
  const progressTimer = setTimeout(() => {
    if (ticket === model.collection) $('collection-progress').hidden = false;
  }, 180);
  let targetResolved = false;
  const commitView = () => commitCollectionView({ space, folders, view, searchQuery, type, url });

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
    if (target?.trailItem) folders = await loadFolderTrail(target.trailItem);
    if (ticket !== model.collection) return;
    targetResolved = true;

    if (next) query.set('cursor', model.cursor);
    const kinds = Object.keys(fileTypes).filter((kind) => fileTypes[kind] === type);
    if (['all', 'directory'].includes(view)) {
      const folder = folders.at(-1);
      if (view === 'directory' && folder) query.set('parentId', folder.id);
      for (const kind of kinds) query.append('kinds', kind);
    }
    if (ingestView(view) && space) query.set('spaceId', space.id);
    if (view === 'ops') query.set('attention', 'true');
    if (view === 'trash') query.set('state', 'TRASHED');

    let result;
    let empty = type === 'all' ? layout.empty : '暂无匹配资料。';
    if (['all', 'directory'].includes(view) && !allows('browse')) empty = '当前账号未开通资料浏览。';
    else if (ingestView(view) && !(allows('source_tasks') || allows('source_acl'))) empty = '';
    else if (view === 'search') result = await request('/api/v1/search', {
      method: 'POST', query: true, body: {
        q: searchQuery, kinds, cursor: query.get('cursor'), spaceIds: space ? [space.id] : [],
        includePersonal: localWorkspace && !space,
      },
    });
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
    return renderCollection(result, layout, view, empty);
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

function renderCollection(result, layout, view, empty) {
  const rows = result.data.items.map(layout.render);
  const headings = node('tr');
  for (const [index, heading] of layout.headings.entries()) {
    const column = node('th', heading);
    column.scope = 'col';
    if (!heading) column.setAttribute('aria-label', '行操作');
    if (centeredListHeaders.has(heading)) {
      column.classList.add('text-center');
      for (const row of rows) row.cells[index].classList.add('text-center');
    }
    headings.append(column);
  }
  $('list-head').replaceChildren(headings);
  $('list').append(...rows);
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

function closeDetails() {
  itemMenu.close();
  ++model.details;
  ++model.preview;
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
  const { data } = await request(`${itemUrl(item.id)}/versions`);
  if (ticket !== model.details) return;
  const versions = data.items;
  const version = versions.find(({ id }) => id === (versionId || item.defaultVersionId));
  $('detail-title').textContent = item.title;
  $('details').hidden = false;
  $('collection-layout').classList.add('has-detail');
  const row = Array.from($('list').rows).find(({ dataset }) => dataset.itemId === item.id);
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
  $('preview').replaceChildren();
  const workspace = item.space ?? findSpace(item.spaceId);
  const sourceLabel = !item.sourcePlatform && selected.declaredSourcePlatform ? '来源平台（上传人填写）' : '来源';
  const metadata = [
    ['空间', workspace?.name],
    [sourceLabel, sourceName(item, selected)],
    ['更新时间', shortDate.format(new Date(item.updatedAt))],
    ['版本', `V${selected.versionNo}${selected.id === item.defaultVersionId ? '（默认）' : ''}`],
  ];
  $('version-meta').replaceChildren(...metadata.filter(([, value]) => value).flatMap(([label, value]) => [node('dt', label), node('dd', value)]));
  const classification = selected.classification;
  if (classification?.tagDetails?.length) {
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
    selected.classification = updated;
    showVersion(item, selected, versions, locator);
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

function edit(title, description, fields, submit, confirmLabel = '确定', retainOnError = false) {
  $('editor-title').textContent = title;
  $('editor-description').textContent = description;
  $('editor-description').hidden = !description;
  $('editor-error').hidden = true;
  $('editor-error').textContent = '';
  $('editor-fields').replaceChildren(...fields);
  $('confirm').disabled = false;
  $('confirm').textContent = confirmLabel;
  const onSubmit = async (event) => {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    if (!retainOnError) {
      $('editor').close();
      await run(() => submit(values));
      return;
    }
    $('confirm').disabled = true;
    $('editor-error').hidden = true;
    const current = () => $('editor').open && $('editor-form').onsubmit === onSubmit;
    try {
      await submit(values);
      if (current()) $('editor').close();
    } catch (error) {
      failure(error);
      if (current() && error.status === 401) $('editor').close();
      else if (current()) {
        $('editor-error').textContent = $('notice').textContent;
        $('editor-error').hidden = false;
      }
    } finally {
      if (current()) $('confirm').disabled = false;
    }
  };
  $('editor-form').onsubmit = onSubmit;
  $('editor').showModal();
}

function organizeEntries(item) {
  const actions = [];
  if (allows('rename') && item.actions.includes('RENAME')) actions.push({
    label: '重命名', action: () => edit('重命名', '', [input('名称', 'title', { value: item.title, maxLength: 255 })],
      (form) => updateItem(item, { title: form.get('title') }, '已重命名。')),
  });
  if (allows('move') && item.actions.includes('MOVE')) actions.push({
    label: '移动', action: () => editMove([item], (parentId) => updateItem(item, { parentId }, '已移动。')),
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

async function updateItem(item, body, message) {
  notice('');
  const result = await request(itemUrl(item.id), {
    method: 'PATCH', key: crypto.randomUUID(), revision: item.revision, body,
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
    if (viewState().view === 'directory' && model.space?.id === spaceId && (currentFolder()?.id ?? null) === sourceParentId) {
      await loadCollection({ type: viewState().type });
    }
    notice('已移动 ' + result.data.movedCount + ' 项。追踪号 ' + result.traceId);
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
  directory.append(path, folders, status, more);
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
      folders.replaceChildren();
      path.replaceChildren(button(space.name, () => browse(space), 'quiet'));
      trail.forEach((folder, index) => {
        const segment = node('div');
        segment.className = 'move-segment';
        segment.append(icon('right'), button(folder.title, () => browse(space, destination.slice(0, index + 1)), 'quiet'));
        path.append(segment);
      });
    }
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
      if (error.status === 401) throw error;
      status.textContent = error.traceId ? error.message + '（追踪号 ' + error.traceId + '）' : error.message;
      return;
    }
    if (latest !== ticket || !directory.isConnected || !$('editor').open) return;
    const choices = result.data.items.filter(accepts);
    folders.append(...choices.map((folder) => button(folder.title, () => browse(space, [...destination, folder]), 'link-button', 'folder')));
    cursor = result.data.nextCursor;
    more.hidden = !cursor;
    status.textContent = folders.childElementCount || cursor ? '' : '暂无可进入的子文件夹。';
    onLocationChange(space, trail, true);
  }
  return { element: directory, browse };
}

async function editMove(items, submit, batch = false) {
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
    () => submit(parentId), '移动到这里');
  await picker.browse(space);
}

function editFolder() {
  const path = `${spaceUrl()}/folders`;
  const parentId = currentFolder()?.id || null;
  edit('新建文件夹', '', [input('文件夹名称', 'title', { maxLength: 255 })], async (form) => {
    const result = await request(path, { method: 'POST', key: crypto.randomUUID(), body: { parentId, title: form.get('title') } });
    await loadCollection();
    notice(`文件夹已创建。追踪号 ${result.traceId}`);
  });
}

function editPublication(item, version, release = false) {
  const destination = Object.assign(node('select'), { name: 'space', required: true });
  for (const space of model.spaces.filter((space) => space.role === 'SPACE_ADMIN' && space.id !== item.spaceId)) {
    destination.append(Object.assign(node('option', space.name), { value: space.id }));
  }
  const audience = Object.assign(node('select'), { name: 'audience' });
  const audiences = localWorkspace ? [['USER', '员工']] : [['USER', '员工'], ['DEPARTMENT', '部门'], ['ROLE', '钉钉角色']];
  for (const [value, label] of audiences) {
    audience.append(Object.assign(node('option', label), { value }));
  }
  const fields = release ? [] : [field('目标空间', destination), input('目标文件夹 ID（选填）', 'parent', { required: false })];
  fields.push(field('受众类型', audience), input('受众在知识库中的 UUID', 'subject', { maxLength: 36 }),
    input('发布授权单号或引用', 'proof', { maxLength: 512 }));
  for (const [action, label] of [['DOWNLOAD', '允许下载原件'], ['AGENT_READ', '允许 Agent 读取']]) {
    if (version.actions.includes(action)) fields.push(input(label, action, { type: 'checkbox', required: false }));
  }
  const title = release ? '发布新版本' : '跨空间发布';
  edit(title, `${item.title || item.id} · 版本 ${version.versionNo}`, fields, async (form) => {
    const actions = ['VIEW', 'PREVIEW', ...['DOWNLOAD', 'AGENT_READ'].filter((action) => form.has(action))];
    const body = { authorizationRef: form.get('proof'), grants: actions.map((action) => ({
      subjectType: form.get('audience'), subjectId: form.get('subject').trim(), action,
    })) };
    if (!release) Object.assign(body, { versionId: version.id, targetSpaceId: form.get('space'), targetParentId: form.get('parent').trim() || null });
    const path = release ? `${itemUrl(item.id)}/versions/${version.id}/release` : `${itemUrl(item.id)}/publications`;
    const result = await request(path, { method: 'POST', body, key: crypto.randomUUID(), revision: release ? item.revision : undefined });
    if (release) await loadCollection();
    notice(`发布已完成。追踪号 ${result.traceId}`);
  });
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
  if (smart.length) fields.push(status, retry, manual);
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

async function editUpload(item) {
  if (model.uploadBusy) return;
  const destination = {
    spaceId: item?.spaceId || model.space.id,
    parentId: item ? item.parentId : currentFolder()?.id || null,
  };
  if (item) Object.assign(destination, { targetItemId: item.id, expectedVersionId: item.defaultVersionId });
  const file = input('选择文件', 'file', { type: 'file', accept: Object.keys(mimeTypes).map((ext) => `.${ext}`).join(',') });
  const fields = [file];
  let namingRule;
  if (localWorkspace) {
    const source = Object.assign(node('select'), { name: 'declaredSourcePlatform' });
    source.add(new Option('不填写', ''));
    for (const [platform, name] of Object.entries(declaredSourceNames)) source.add(new Option(name, platform));
    fields.push(field('来源平台（选填）', source));
    if (!item) {
      const collection = model.collection;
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
  edit(item ? '上传新版本' : '上传文件', item?.title || '', fields, (form) => {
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
}

async function signedPut(signature, body, traceId, part) {
  // 预签名 OSS 请求使用独立的跨域传输，严格保持签名头、原始文件字节和匿名请求语义。
  let response;
  try {
    response = await fetch(signature.url, {
      method: 'PUT', credentials: 'omit', referrerPolicy: 'no-referrer', redirect: 'error', headers: signature.headers, body,
    });
  } catch {
    throw new RequestFailure('无法上传到对象存储，请检查网络或联系管理员检查跨域配置。', { code: 'UPLOAD_OSS_NETWORK', traceId });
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

async function uploadPart(path, partNumber, body, active) {
  for (let attempt = 1; attempt <= 3; ++attempt) {
    if (model.upload !== active) return;
    const signature = await request(`${path}/parts`, { method: 'POST', body: { partNumbers: [partNumber] } });
    if (model.upload !== active) return;
    try {
      return await signedPut(signature.data.parts[0], body, signature.traceId, true);
    } catch (error) {
      const retryable = error.code === 'UPLOAD_OSS_NETWORK' || (
        error.code === 'UPLOAD_OSS_REJECTED' && ([408, 429].includes(error.ossStatus) || error.ossStatus >= 500)
      );
      if (model.upload !== active || !retryable || attempt === 3) throw error;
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

async function upload(destination, file, registerImport = null) {
  if (model.uploadBusy) throw new RequestFailure('请等待当前文件上传完成。');
  notice('');
  const contentType = mimeTypes[file.name.split('.').at(-1).toLowerCase()];
  if (!contentType || !file.size || file.size > 2 ** 30 || (contentType === 'application/json' && file.size > 2 ** 24)) {
    throw new RequestFailure('文件为空、格式不受支持或超出大小限制。');
  }
  if (!window.isSecureContext) throw new RequestFailure('上传需要 HTTPS 或本机开发地址。');
  model.upload = { name: file.name };
  $('transfer-tags').replaceChildren();
  model.uploadBusy = true;
  renderNavigation();
  const active = model.upload;
  transfer('正在计算文件校验值…');
  try {
    const sha256 = await fingerprintFile(file, active);
    if (model.upload !== active) return;
    if (registerImport) destination = await registerImport({ sha256, sizeBytes: file.size, contentType });
    if (model.upload !== active) return;
    const checkpointKey = 'kb-multipart:' + JSON.stringify([
      model.session.userId, destination, file.name, file.size, contentType, sha256,
    ]);
    let checkpoint = JSON.parse(sessionStorage.getItem(checkpointKey));
    let spec;
    if (checkpoint) {
      spec = checkpoint.spec;
      Object.assign(active, { id: spec.uploadId, checkpointKey });
      const status = await request(`/api/v1/uploads/${active.id}`);
      if (model.upload !== active) return;
      active.traceId = status.traceId;
      if (status.data.state !== 'CREATED') {
        active.submitted = true;
        await checkUpload(active, status);
        return;
      }
    } else {
      const created = await request('/api/v1/uploads', {
        method: 'POST', key: crypto.randomUUID(), body: { ...destination, fileName: file.name, sizeBytes: file.size, contentType, sha256 },
      });
      if (model.upload !== active) return;
      spec = created.data;
      Object.assign(active, { id: spec.uploadId, traceId: created.traceId });
      if (spec.mode === 'MULTIPART') {
        const { uploadId, partSize, partCount } = spec;
        checkpoint = { spec: { uploadId, partSize, partCount }, parts: [] };
        sessionStorage.setItem(checkpointKey, JSON.stringify(checkpoint));
        active.checkpointKey = checkpointKey;
      }
    }
    const path = `/api/v1/uploads/${spec.uploadId}`;
    const parts = checkpoint?.parts ?? [];
    if (!checkpoint) {
      await signedPut(spec.upload, file, active.traceId, false);
    } else {
      // Only a successful PUT with an ETag advances the checkpoint.
      for (let partNumber = parts.length + 1; partNumber <= spec.partCount; ++partNumber) {
        if (model.upload !== active) return;
        transfer(`正在上传分片 ${partNumber}/${spec.partCount}。追踪号 ${active.traceId}`);
        const start = (partNumber - 1) * spec.partSize;
        const eTag = await uploadPart(path, partNumber, file.slice(start, start + spec.partSize), active);
        if (model.upload !== active) return;
        parts.push({ partNumber, eTag });
        sessionStorage.setItem(checkpointKey, JSON.stringify(checkpoint));
      }
    }
    if (model.upload !== active) return;
    const completed = await request(`${path}/complete`, { method: 'POST', key: crypto.randomUUID(), body: { parts } });
    active.traceId = completed.traceId;
    active.submitted = true;
    await checkUpload(active);
  } catch (error) {
    if (model.upload === active) {
      transfer(active.checkpointKey && !active.submitted ? '上传已中断。重新选择同一文件可继续。' : '上传处理遇到错误。',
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
    const { data } = status || await request(`/api/v1/uploads/${active.id}`);
    status = null;
    if (model.upload !== active) return;
    if (data.state !== 'VERIFYING' && active.checkpointKey) sessionStorage.removeItem(active.checkpointKey);
    if (data.state === 'COMPLETED') {
      const classification = data.classification;
      const pending = classification && ['QUEUED','RUNNING'].includes(classification.state);
      if (!active.listRefreshed && viewState().view === 'directory') {
        await loadCollection();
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
      transfer(`版本已入库。${classification?.tags.length ? '已添加标签：' + classification.tags.join('、') + '。' : ''}追踪号 ${active.traceId}`);
      if (classification) {
        const draw = (value) => showSuggestions($('transfer-tags'), value, request, draw);
        draw(classification);
      }
      return;
    }
    if (data.state !== 'VERIFYING') {
      active.submitted = false;
      transfer(`上传未完成（${data.errorCode || data.state}）。追踪号 ${active.traceId}`);
      return;
    }
    await delay(2000);
  }
  if (model.upload === active) transfer(`后台仍在处理。追踪号 ${active.traceId}`, true);
}

async function initialize() {
  try {
    const { data } = await request(sessionPath);
    model.session = data;
  } catch (error) {
    if (error.status !== 401) throw error;
    loggedOut();
    return;
  } finally {
    $('loading').hidden = true;
  }
  $('entry').hidden = true;
  $('account').hidden = false;
  $('workspace').hidden = false;
  $('username').textContent = model.session.displayName;
  const saved = JSON.parse(localStorage.getItem(favoritesKey()) ?? '[]');
  if (!Array.isArray(saved) || saved.some((id) => typeof id !== 'string' || !idPattern.test(id))) {
    throw new RequestFailure('此浏览器的收藏记录格式无效。');
  }
  workspaceUi.setState({ favorites: new Set(saved) });
  const { data } = await request('/api/v1/me');
  model.spaces = data.spaces;
  model.personalSpace = data.personalSpace ?? null;
  model.autoTagLimits = data.autoTagLimits;
  if (localWorkspace) model.modules = new Set(data.modules);
  model.systemAdmin = data.systemAdmin;
  $('avatar').textContent = Array.from(model.session.displayName)[0] || '';
  $('search-form').hidden = !allows('search');
  $('workspace-settings').hidden = !settingsViews.some(hasSettingsView);
  $('account-link').hidden = !localWorkspace;
  $('personal-files').hidden = !localWorkspace || !allows('personal');
  $('dingtalk-workspace').hidden = !localWorkspace;
  $('user-admin-link').hidden = !localWorkspace || !model.systemAdmin;
  renderSpaces();
  const stored = sessionStorage.getItem(returnKey);
  sessionStorage.removeItem(returnKey);
  const current = new URL(location.href);
  const target = stored && internalPath(current.pathname) === '/kb' ? new URL(publicPath(stored), location.origin) : current;
  const targetPath = target.origin === location.origin ? internalPath(target.pathname) : '';
  const targetUrl = targetPath + target.search;
  // 钉钉页沿用登录流程已允许的工作台回跳地址。
  if (localWorkspace && target.searchParams.get('view') === 'dingtalk') {
    location.replace(publicPath('/kb/dingtalk'));
    return;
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
$('logout').addEventListener('click', () => run(async () => {
  await request(`${sessionPath}/logout`, { method: 'POST' });
  if (localWorkspace) {
    sessionStorage.removeItem('kb-workspace-return');
    location.replace(publicPath('/kb/login'));
    return;
  }
  history.replaceState(null, '', publicPath('/kb'));
  sessionStorage.removeItem(returnKey);
  notice('');
  loggedOut();
}));
$('create-folder').addEventListener('click', () => run(editFolder));
$('personal-files').addEventListener('click', (event) => {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  run(openPersonalSpace);
});
$('search-form').addEventListener('submit', (event) => {
  event.preventDefault();
  run(async () => {
    const query = $('query').value.trim();
    if (!query) throw new RequestFailure('请输入搜索词。');
    notice('');
    const target = { searchQuery: query, view: 'search' };
    if (settingsViews.includes(viewState().view)) Object.assign(target, { space: null, folders: [], url: localWorkspace ? '/kb/workspace' : '/kb' });
    await loadCollection({ target });
  });
});
$('clear-search').addEventListener('click', () => run(async () => {
  $('query').value = '';
  notice('');
  await loadCollection({ target: { searchQuery: '', view: model.space ? 'directory' : 'all' } });
}));
$('folder-up').addEventListener('click', () => run(() => navigateFolder(model.folders.slice(0, -1))));
$('query').addEventListener('search', () => {
  if (!$('query').value && viewState().view === 'search') $('clear-search').click();
});
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && $('account').open) {
    $('account').open = false;
    $('account').querySelector('summary').focus();
  }
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k' && !$('search-form').hidden && !$('editor').open) {
    event.preventDefault();
    $('query').focus();
  }
});
document.addEventListener('click', (event) => {
  if ($('account').open && !$('account').contains(event.target)) $('account').open = false;
});
$('personal-trash').addEventListener('click', () => run(() => openSpaceTrash(model.space)));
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
  workspaceUi.setState({ selected: new Set(model.movable.keys()) });
  renderSelection();
});
$('move-selected').addEventListener('click', () => run(() => {
  const items = Array.from(viewState().selected, (id) => model.movable.get(id));
  if (items.length) return editMove(items, (parentId) => moveSelected(items, parentId), true);
}));
$('close-details').addEventListener('click', closeDetails);
$('close-job').addEventListener('click', closeDetails);
$('source-settings').addEventListener('click', () => run(() => ingest.open()));
$('close-sources').addEventListener('click', closeDetails);
$('workspace-settings').addEventListener('click', () => run(async () => {
  $('account').open = false;
  await openSettings();
}));
for (const tab of $('admin-tabs').children) {
  tab.addEventListener('click', () => run(() => {
    const view = tab.dataset.view;
    const space = model.space;
    const keepScope = space && ((ingestView(view) && model.systemAdmin) || settingsSpaces(view).some((s) => s.id === space.id));
    return openSettings(view, keepScope ? space.id : null);
  }));
}
$('settings-space').addEventListener('change', () => run(() => openSettings(viewState().view, $('settings-space').value || null)));
$('cancel').addEventListener('click', () => $('editor').close());
$('preview-dialog').addEventListener('close', () => {
  if ($('preview-dialog').open) return;
  if (model.modalPreview === model.preview) ++model.preview;
  $('preview-body').replaceChildren();
});
for (const tab of document.querySelectorAll('.sidebar [data-view]')) {
  tab.addEventListener('click', () => run(async () => {
    if (['all', 'starred'].includes(tab.dataset.view)) return showOverview(tab.dataset.view);
    notice('');
    await loadCollection({ target: { view: tab.dataset.view } });
  }));
}
for (const placeholder of document.querySelectorAll('[data-icon]')) placeholder.replaceWith(icon(placeholder.dataset.icon));
run(initialize);
