import { createCommandMenu, icon } from './kb-ui.js';

const $ = (id) => document.getElementById(id);
const sessionPath = '/api/v1/session';
const resourcePattern = /^\/kb\/items\/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/i;
const returnKey = 'kb-after-login';
const mimeTypes = {
  pdf: 'application/pdf', png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp',
  mp3: 'audio/mpeg', wav: 'audio/wav', mp4: 'video/mp4', m4a: 'audio/mp4', webm: 'video/webm', zip: 'application/zip',
  txt: 'text/plain', md: 'text/markdown', csv: 'text/csv', json: 'application/json',
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
};
const kindNames = { FOLDER: '文件夹', DOCUMENT: '文档', CHAT_MESSAGE: '聊天', CHAT_ATTACHMENT: '聊天附件',
  MEETING_RECORDING: '会议录像', MEETING_TRANSCRIPT: '会议转写', MEETING_MINUTES: '会议纪要', MEETING_ATTACHMENT: '会议附件' };
const stateNames = { ACTIVE: '已上架', PENDING: '待审核', TRASHED: '已下架', PURGING: '清理中', PURGED: '已清理' };
const viewTitles = { directory: '资料目录', manage: '资料管理', audit: '审计记录', search: '搜索结果', jobs: '采集任务' };
const jobNames = { BACKFILL: '历史回补', INCREMENTAL: '增量采集', IMPORT: '授权导入' };
const jobStates = { QUEUED: '待执行', RUNNING: '执行中', COMPLETED: '已完成', FAILED: '失败', NEEDS_ATTENTION: '待处理',
  WAITING_SOURCE: '等待来源产物', PENDING: '待归档', STORED: '已归档', BLOCKED: '授权受限', NOT_GENERATED: '源端未生成' };
const fileTypes = {
  FOLDER: 'folder', DOCUMENT: 'document', CHAT_MESSAGE: 'chat', CHAT_ATTACHMENT: 'chat',
  MEETING_RECORDING: 'meeting', MEETING_TRANSCRIPT: 'meeting', MEETING_MINUTES: 'meeting', MEETING_ATTACHMENT: 'meeting',
};
const model = {
  session: null, spaces: [], space: null, folders: [], view: 'directory', cursor: null, collection: 0,
  details: 0, preview: 0, upload: null, uploadBusy: false, query: '', systemAdmin: false, type: 'all', listReady: false,
  emptyText: '', modalPreview: null,
};
const itemMenu = createCommandMenu($('item-menu-trigger'), $('item-menu'), $('item-submenu'), run);

class RequestFailure extends Error {
  constructor(message, { code, traceId, status, ossStatus } = {}) {
    super(message);
    Object.assign(this, { code, traceId, status, ossStatus });
  }
}

function node(tag, text) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  return element;
}

function button(label, action, style = '', glyph = null) {
  const element = node('button', label);
  element.type = 'button';
  element.className = style;
  if (glyph) element.prepend(icon(glyph));
  element.addEventListener('click', () => run(action));
  return element;
}

function link(label, path) {
  const element = node('a', label);
  element.href = path;
  element.className = 'action';
  return element;
}

function notice(message, kind = 'info') {
  $('notice').textContent = message;
  $('notice').hidden = !message;
  $('notice').dataset.kind = kind;
}

function loggedOut() {
  ++model.collection;
  model.session = null;
  model.spaces = [];
  model.space = null;
  model.systemAdmin = false;
  model.folders = [];
  model.query = '';
  $('query').value = '';
  model.upload = null;
  closeDetails();
  for (const id of ['list', 'list-head', 'spaces', 'breadcrumb']) $(id).replaceChildren();
  for (const id of ['username', 'transfer-title', 'transfer-status']) $(id).textContent = '';
  if ($('editor').open) $('editor').close();
  $('transfer').hidden = true;
  $('account').hidden = true;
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

async function request(path, { method = 'GET', body, key, revision } = {}) {
  const headers = new Headers();
  if (method !== 'GET') headers.set('X-CSRF-Token', model.session.csrfToken);
  if (body !== undefined) headers.set('Content-Type', 'application/json');
  if (key) headers.set('Idempotency-Key', key);
  if (revision !== undefined) headers.set('If-Match', `"${revision}"`);
  let response;
  try {
    response = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch {
    throw new RequestFailure('无法连接知识库，请检查网络。', { code: 'KB_NETWORK_ERROR' });
  }
  if (response.status === 204) return {};
  const payload = response.headers.get('Content-Type')?.includes('application/json') ? await response.json() : null;
  if (!response.ok) {
    throw new RequestFailure(payload?.error?.message || `请求失败（HTTP ${response.status}）`, {
      code: payload?.error?.code, traceId: payload?.traceId, status: response.status,
    });
  }
  if (!payload || !Object.hasOwn(payload, 'data')) throw new RequestFailure('知识库返回了无效响应。');
  return payload;
}

const itemUrl = (id) => `/api/v1/items/${id}`;
const spaceUrl = (view = '') => `/api/v1/${view ? 'admin/' : ''}spaces/${model.space.id}`;
const currentFolder = () => model.folders.at(-1);
const readableDate = (iso) => new Date(iso).toLocaleString('zh-CN', { dateStyle: 'medium', timeStyle: 'short' });
const shortDate = new Intl.DateTimeFormat('sv-SE', { dateStyle: 'short' });
const isAdmin = () => model.space?.role === 'SPACE_ADMIN';
const delay = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));

function renderSpaces() {
  $('spaces').replaceChildren(...model.spaces.map((space) => {
    const entry = button(space.name, () => switchSpace(space), 'space', space.kind === 'GROUP' ? 'layers' : 'building');
    if (space.id === model.space?.id) entry.setAttribute('aria-current', 'true');
    return entry;
  }));
}

function renderNavigation() {
  const folder = currentFolder();
  const directory = model.view === 'directory';
  $('heading').textContent = directory ? (folder?.title || model.space?.name || '知识空间') : viewTitles[model.view];
  $('breadcrumb').replaceChildren();
  $('breadcrumb').hidden = !directory || !folder;
  if (model.space && directory && folder) {
    $('breadcrumb').append(button(model.space.name, () => navigateFolder([]), 'quiet'));
    model.folders.slice(0, -1).forEach((entry, index) => {
      $('breadcrumb').append(icon('right'), button(entry.title, () => navigateFolder(model.folders.slice(0, index + 1)), 'quiet'));
    });
  }
  const write = model.space && directory && ['EDITOR', 'SPACE_ADMIN'].includes(model.space.role)
    && (!folder || folder.actions.includes('CREATE_FOLDER'));
  $('create-folder').hidden = !write;
  $('upload').hidden = !write;
  $('upload').disabled = model.uploadBusy;
  $('tabs').hidden = !isAdmin() || model.view === 'search';
  $('filters').hidden = !(model.space && directory) && model.view !== 'search';
  $('clear-search').hidden = model.view !== 'search';
  for (const tab of $('tabs').querySelectorAll('button')) tab.setAttribute('aria-pressed', String(tab.dataset.view === model.view));
}

async function switchSpace(space, folders = []) {
  notice('');
  model.space = space;
  model.view = 'directory';
  model.folders = folders;
  model.query = '';
  $('query').value = '';
  renderSpaces();
  await loadCollection();
}

async function navigateFolder(folders) {
  notice('');
  model.folders = folders;
  await loadCollection();
  $('heading').focus();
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
  row.dataset.type = fileTypes[item.kind] ?? 'file';
  const open = item.kind === 'FOLDER' ? () => navigateFolder([...model.folders, item]) : () => openItem(item);
  cell(row, button(item.title, open, 'link-button', row.dataset.type));
  cell(row, kindNames[item.kind] || item.kind);
  const changedAt = node('time', shortDate.format(new Date(item.updatedAt)));
  changedAt.dateTime = item.updatedAt;
  changedAt.title = readableDate(item.updatedAt);
  cell(row, changedAt);
  return row;
}

function adminRow(item) {
  const row = node('tr');
  cell(row, item.title || `资料 ${item.id}`);
  cell(row, stateNames[item.state] || item.state);
  cell(row, readableDate(item.updatedAt));
  const controls = node('div');
  controls.className = 'actions';
  if (item.pendingRelease) controls.append(button('发布新版本', () => editPublication(item, item.pendingRelease, true)));
  if (['ACTIVE', 'PENDING', 'TRASHED'].includes(item.state)) {
    const restore = item.state === 'TRASHED';
    const label = restore ? '恢复' : '下架';
    controls.append(button(label, () => edit(label, item.title || item.id, [input('操作原因', 'reason', { maxLength: 255 })],
      async (values) => {
        const result = await request(`${itemUrl(item.id)}/${restore ? 'restore' : 'trash'}`, {
          method: 'POST', key: crypto.randomUUID(), revision: item.revision, body: { reason: values.get('reason') },
        });
        await loadCollection();
        notice(`${label}已提交，当前状态为${stateNames[result.data.state]}。追踪号 ${result.traceId}`);
      })));
  }
  cell(row, controls);
  return row;
}

function auditRow(event) {
  const row = node('tr');
  const values = [readableDate(event.createdAt), event.action, event.reasonCode || event.result, event.resourceId || '—', event.traceId];
  for (const value of values) cell(row, value);
  return row;
}

function searchRow(hit) {
  const row = node('tr');
  row.dataset.type = fileTypes[hit.kind] ?? 'file';
  const details = node('div');
  const target = new URL(hit.citation.path, location.origin);
  if (target.origin !== location.origin || !resourcePattern.test(target.pathname)) throw new RequestFailure('搜索结果的资料地址无效。');
  const title = link(hit.title, target.pathname + target.search);
  title.className = 'link-button';
  title.prepend(icon(row.dataset.type));
  details.append(title);
  if (hit.snippet) {
    const snippet = node('p', hit.snippet);
    snippet.className = 'muted snippet';
    details.append(snippet);
  }
  cell(row, details);
  cell(row, model.spaces.find(({ id }) => id === hit.spaceId)?.name || '—');
  cell(row, kindNames[hit.kind] || hit.kind);
  return row;
}

function applyTypeFilter() {
  let visible = 0;
  for (const row of $('list').rows) {
    row.hidden = model.type !== 'all' && row.dataset.type !== model.type;
    if (!row.hidden) ++visible;
  }
  for (const tab of $('filters').querySelectorAll('button')) tab.setAttribute('aria-pressed', String(tab.dataset.type === model.type));
  if (!model.listReady) return;
  if ($('list').querySelector('.selected[hidden]')) closeDetails();
  $('list-container').hidden = !visible;
  $('empty').textContent = visible ? '' : model.type === 'all' ? model.emptyText
    : model.cursor ? '已加载资料中暂无匹配项' : '暂无匹配资料';
}

function jobRow(job) {
  const row = node('tr');
  cell(row, button(jobNames[job.kind] || job.kind, () => openJob(job.id), 'link-button'));
  cell(row, job.provider);
  cell(row, jobStates[job.state] || job.state);
  cell(row, job.windowStart ? `${readableDate(job.windowStart)} 至 ${readableDate(job.windowEnd)}` : '—');
  cell(row, job.errorCode || '—');
  return row;
}

async function loadCollection({ next = false } = {}) {
  const ticket = ++model.collection;
  const query = new URLSearchParams();
  const view = model.view;
  const choices = {
    directory: { path: '/items', headings: ['名称', '类型', '更新时间'], render: directoryRow, empty: '此目录暂无可查用的资料。' },
    manage: { path: '/items', headings: ['资料', '状态', '更新时间', '操作'], render: adminRow, empty: '暂无资料。' },
    audit: { path: '/audit', headings: ['时间', '操作', '结果', '资料 ID', '追踪号'], render: auditRow, empty: '暂无审计记录。' },
    search: { headings: ['资料', '空间', '类型'], render: searchRow, empty: '没有匹配且可查用的资料。' },
    jobs: { headings: ['任务', '平台', '状态', '采集窗口', '错误码'], render: jobRow, empty: '暂无采集任务。' },
  };
  const layout = choices[view];
  if (!next) {
    model.type = 'all';
    model.listReady = false;
    closeDetails();
    $('list').replaceChildren();
    $('list-container').hidden = true;
    $('empty').textContent = model.space || ['search', 'jobs'].includes(view) ? '正在加载…' : '你的账号暂无可访问的知识空间。';
    model.cursor = null;
    $('list-container').classList.toggle('browsing', ['directory', 'search'].includes(view));
    $('list-container').classList.toggle('directory', view === 'directory');
    renderNavigation();
    applyTypeFilter();
  } else {
    query.set('cursor', model.cursor);
  }
  $('more').hidden = true;
  if (!model.space && !['search', 'jobs'].includes(view)) return;
  if (view === 'directory' && currentFolder()) query.set('parentId', currentFolder().id);
  if (view === 'jobs' && model.space) query.set('spaceId', model.space.id);
  let result;
  try {
    if (view === 'search') result = await request('/api/v1/search', { method: 'POST', body: { q: model.query, cursor: query.get('cursor') } });
    else if (view === 'jobs') result = await request(`/api/v1/admin/runs?${query}`);
    else result = await request(`${spaceUrl(view === 'directory' ? '' : view)}${layout.path}?${query}`);
  } catch (error) {
    if (ticket !== model.collection) return;
    $('empty').textContent = '';
    model.listReady = false;
    $('list').replaceChildren();
    $('list-container').hidden = true;
    if (error.status === 403 || error.status === 404) {
      renderNavigation();
      $('directory-actions').hidden = true;
    }
    throw error;
  }
  if (ticket !== model.collection) return;
  $('directory-actions').hidden = false;
  const headings = node('tr');
  for (const heading of layout.headings) {
    const column = node('th', heading);
    column.scope = 'col';
    headings.append(column);
  }
  $('list-head').replaceChildren(headings);
  $('list').append(...result.data.items.map(layout.render));
  $('more').hidden = !result.data.nextCursor;
  model.cursor = result.data.nextCursor;
  model.emptyText = layout.empty;
  model.listReady = true;
  applyTypeFilter();
}

function closeDetails() {
  ++model.details;
  ++model.preview;
  if ($('preview-dialog').open) $('preview-dialog').close();
  $('details').hidden = true;
  $('job-details').hidden = true;
  itemMenu.setEntries([]);
  $('collection-layout').classList.remove('has-detail');
  $('list').querySelector('.selected')?.classList.remove('selected');
  for (const id of ['detail-title', 'version-meta', 'version-actions', 'preview']) $(id).replaceChildren();
  for (const id of ['job-summary', 'job-items', 'job-actions']) $(id).replaceChildren();
}

async function openJob(id, cursor = null) {
  if (!cursor) closeDetails();
  const ticket = model.details;
  const path = `/api/v1/admin/runs/${id}`;
  const url = `${path}/items${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`;
  const [head, page] = await Promise.all([cursor ? null : request(path), request(url)]);
  if (ticket !== model.details) return;
  if (head) {
    const data = head.data;
    const summary = [`${jobStates[data.state] || data.state} · 已归档 ${data.archived}/${data.seen}`, `追踪号 ${data.traceId}`];
    if (data.errorCode) summary.push(data.errorCode);
    if (data.worker?.errorCode) summary.push(data.worker.errorCode);
    if (Object.hasOwn(data, 'cursorAfter')) summary.push(`游标 ${JSON.stringify(data.cursorBefore)} → ${JSON.stringify(data.cursorAfter)}`);
    $('job-summary').textContent = summary.join(' · ');
  }
  for (const entry of page.data.items) {
    const row = node('tr');
    cell(row, kindNames[entry.kind] || entry.kind);
    cell(row, jobStates[entry.state] || entry.state);
    cell(row, entry.acquisitionMode === 'API' ? '接口采集' : '授权导出');
    cell(row, [entry.phase, entry.errorCode, entry.nextRetryAt && `计划重试 ${readableDate(entry.nextRetryAt)}`].filter(Boolean).join(' · ') || '—');
    cell(row, entry.traceId);
    const controls = node('div');
    if (entry.canRetry) controls.append(button('重试', async () => {
      const result = await request(`${path}/retry`, { method: 'POST', key: crypto.randomUUID(), body: { itemIds: [entry.id] } });
      await openJob(id);
      notice(`已排入重试。追踪号 ${result.traceId}`);
    }));
    cell(row, controls);
    $('job-items').append(row);
  }
  const actions = $('job-actions');
  actions.replaceChildren(button('刷新状态', () => openJob(id)));
  if (page.data.nextCursor) actions.append(button('加载更多产物', () => openJob(id, page.data.nextCursor)));
  $('job-details').hidden = false;
  if (!cursor) $('job-title').focus();
}

async function openItem(item, versionId = null, locator = null) {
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
  $('detail-title').focus();
  if (!version) {
    $('preview').textContent = versionId ? '该版本不可用或未获授权。' : '暂无可查用的版本。';
    if (versionId && versions.length) $('version-actions').append(button('查看可用版本', () => openItem(item)));
    return;
  }
  showVersion(item, version, versions, locator);
  if (locator && version.actions.includes('PREVIEW')) {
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
  const workspace = model.spaces.find(({ id }) => id === item.spaceId);
  const metadata = [
    ['空间', workspace?.name],
    ['类型', kindNames[item.kind] || item.kind],
    ['创建时间', readableDate(selected.createdAt)],
    ['版本', `V${selected.versionNo}${selected.id === item.defaultVersionId ? '（默认）' : ''}`],
  ];
  $('version-meta').replaceChildren(...metadata.filter(([, value]) => value).flatMap(([label, value]) => [node('dt', label), node('dd', value)]));
  const path = `${itemUrl(item.id)}/versions/${selected.id}`;
  const controls = $('version-actions');
  controls.replaceChildren();
  if (selected.actions.includes('PREVIEW')) controls.append(button('预览', () => openPreview(item, selected, path, locator), '', 'eye'));
  const versionEntries = versions.map((version) => ({
    label: `V${version.versionNo}${version.id === item.defaultVersionId ? '（默认）' : ''}`,
    icon: 'history', selected: version.id === selected.id, action: () => showVersion(item, version, versions),
  }));
  const fileEntries = [];
  if (selected.actions.includes('DOWNLOAD')) {
    controls.append(button('下载原件', () => download(path), 'quiet intent', 'download'));
    fileEntries.push({ label: '下载原件', icon: 'download', action: () => download(path) });
  }
  if (item.actions.includes('APPEND_VERSION') && selected.id === item.defaultVersionId) {
    versionEntries.push({ label: '上传新版本', icon: 'upload', action: () => editUpload(item) });
  }
  if (selected.actions.includes('PREVIEW') && model.spaces.some((space) => space.role === 'SPACE_ADMIN' && space.id !== item.spaceId)) {
    fileEntries.push({ label: '跨空间发布', icon: 'file', action: () => editPublication(item, selected) });
  }
  const menu = [{ label: '版本', icon: 'history', children: versionEntries }];
  if (fileEntries.length) menu.push({ label: '文件操作', icon: 'file', children: fileEntries });
  itemMenu.setEntries(menu);
}

async function download(path) {
  const check = await fetch(`${path}/download`, { method: 'HEAD' });
  if (!check.ok) {
    throw new RequestFailure('当前版本无法下载，请检查登录或资料权限。', {
      status: check.status, code: check.headers.get('X-Error-Code'), traceId: check.headers.get('X-Trace-Id'),
    });
  }
  const anchor = link('下载原件', `${path}/download`);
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
  const prefix = `${path}/preview-assets/`;
  if (!asset.path.startsWith(prefix) || !resourcePattern.test(`/kb/items/${asset.path.slice(prefix.length)}`)) {
    throw new RequestFailure('预览地址无效。');
  }
  const mime = asset.contentType;
  let preview;
  if (mime.startsWith('text/') || mime === 'application/json') {
    const response = await fetch(asset.path, { headers: { Range: 'bytes=0-262143' } });
    if (![200, 206].includes(response.status)) {
      if (ticket !== model.preview) return;
      panel.textContent = '';
      throw new RequestFailure('预览读取失败，请重新打开资料。', {
        status: response.status, code: response.headers.get('X-Error-Code'), traceId: response.headers.get('X-Trace-Id') || traceId,
      });
    }
    const text = await response.text();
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
  wrapper.className = 'field';
  wrapper.append(node('span', label), control);
  return wrapper;
}

function edit(title, description, fields, submit) {
  $('editor-title').textContent = title;
  $('editor-description').textContent = description;
  $('editor-description').hidden = !description;
  $('editor-fields').replaceChildren(...fields);
  $('editor-form').onsubmit = (event) => {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    $('editor').close();
    run(() => submit(values));
  };
  $('editor').showModal();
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
  for (const [value, label] of [['USER', '员工'], ['DEPARTMENT', '部门'], ['ROLE', '钉钉角色']]) {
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

function editUpload(item) {
  if (model.uploadBusy) return;
  const destination = {
    spaceId: item?.spaceId || model.space.id,
    parentId: item ? item.parentId : currentFolder()?.id || null,
  };
  if (item) Object.assign(destination, { targetItemId: item.id, expectedVersionId: item.defaultVersionId });
  const file = input('选择文件', 'file', { type: 'file', accept: Object.keys(mimeTypes).map((ext) => `.${ext}`).join(',') });
  edit(item ? '上传新版本' : '上传文件', item?.title || '', [file],
    (form) => upload(destination, form.get('file')));
}

async function signedPut(signature, body, traceId, part) {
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

async function upload(destination, file) {
  notice('');
  const contentType = mimeTypes[file.name.split('.').at(-1).toLowerCase()];
  if (!contentType || !file.size || file.size > 2 ** 30 || (contentType === 'application/json' && file.size > 2 ** 24)) {
    throw new RequestFailure('文件为空、格式不受支持或超出大小限制。');
  }
  if (!window.isSecureContext) throw new RequestFailure('上传需要 HTTPS 或本机开发地址。');
  model.upload = { name: file.name };
  model.uploadBusy = true;
  renderNavigation();
  const active = model.upload;
  transfer('正在计算文件校验值…');
  try {
    const sha256 = await fingerprintFile(file, active);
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
  for (let round = 0; round < 18; ++round) {
    if (model.upload !== active) return;
    transfer(`正在校验并入库。追踪号 ${active.traceId}`);
    const { data } = status || await request(`/api/v1/uploads/${active.id}`);
    status = null;
    if (model.upload !== active) return;
    if (data.state !== 'VERIFYING' && active.checkpointKey) sessionStorage.removeItem(active.checkpointKey);
    if (data.state === 'COMPLETED') {
      active.submitted = false;
      transfer(`版本已入库。追踪号 ${active.traceId}`);
      if (model.view === 'directory') await loadCollection();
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
  const { data } = await request('/api/v1/me');
  model.spaces = data.spaces;
  model.systemAdmin = data.systemAdmin;
  $('avatar').textContent = Array.from(model.session.displayName)[0] || '';
  $('search-form').hidden = false;
  $('global-jobs').hidden = !model.systemAdmin;
  renderSpaces();
  const stored = sessionStorage.getItem(returnKey);
  sessionStorage.removeItem(returnKey);
  const current = new URL(location.href);
  const target = stored && current.pathname === '/kb' ? new URL(stored, location.origin) : current;
  const sameOrigin = target.origin === location.origin;
  const match = sameOrigin && resourcePattern.exec(target.pathname);
  if (!match) {
    const fromSpace = sameOrigin && target.pathname === '/kb' ? target.searchParams.get('spaceId') : null;
    const targetSpace = fromSpace ? model.spaces.find(({ id }) => id === fromSpace) : model.spaces[0];
    if (targetSpace) {
      await switchSpace(targetSpace);
      if (fromSpace) {
        history.replaceState(null, '', target.pathname + target.search);
        await handleEntryAction(target.searchParams.get('action'));
      }
    } else {
      await loadCollection();
      if (fromSpace) throw new RequestFailure('该空间已不可访问。');
    }
    return;
  }
  history.replaceState(null, '', target.pathname + target.search);
  const item = (await request(itemUrl(match[1]))).data;
  const space = model.spaces.find(({ id }) => id === item.spaceId);
  if (!space) throw new RequestFailure('该资料所在的空间已不可访问。');
  const folders = [];
  let parent = item.kind === 'FOLDER' ? item : null;
  let parentId = parent ? parent.parentId : item.parentId;
  if (parent) folders.unshift(parent);
  while (parentId) {
    parent = (await request(itemUrl(parentId))).data;
    folders.unshift(parent);
    parentId = parent.parentId;
    if (folders.length > 100) throw new RequestFailure('资料目录层级无效。');
  }
  await switchSpace(space, folders);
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
  if (action === 'manage' && isAdmin()) {
    model.view = 'manage';
    await loadCollection();
  } else if (action === 'upload') {
    if ((!item && !$('upload').hidden) || (item?.actions.includes('APPEND_VERSION') && (!versionId || versionId === item.defaultVersionId))) editUpload(item);
    else throw new RequestFailure('当前账号没有该位置的上传权限。');
  } else if (action === 'manage') {
    throw new RequestFailure('当前账号没有该空间的管理权限。');
  }
}

$('login').addEventListener('click', () => {
  if (resourcePattern.test(location.pathname) || (location.pathname === '/kb' && location.search)) {
    sessionStorage.setItem(returnKey, location.pathname + location.search);
  }
});
$('logout').addEventListener('click', () => run(async () => {
  await request(`${sessionPath}/logout`, { method: 'POST' });
  history.replaceState(null, '', '/kb');
  sessionStorage.removeItem(returnKey);
  notice('');
  loggedOut();
}));
$('create-folder').addEventListener('click', () => run(editFolder));
$('search-form').addEventListener('submit', (event) => {
  event.preventDefault();
  run(async () => {
    model.query = $('query').value.trim();
    if (!model.query) throw new RequestFailure('请输入搜索词。');
    model.view = 'search';
    notice('');
    await loadCollection();
  });
});
$('clear-search').addEventListener('click', () => run(async () => {
  $('query').value = '';
  model.query = '';
  model.view = 'directory';
  notice('');
  await loadCollection();
}));
$('query').addEventListener('search', () => {
  if (!$('query').value && model.view === 'search') $('clear-search').click();
});
document.addEventListener('keydown', (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k' && !$('search-form').hidden && !$('editor').open) {
    event.preventDefault();
    $('query').focus();
  }
});
for (const tab of $('filters').querySelectorAll('button')) {
  tab.addEventListener('click', () => {
    model.type = tab.dataset.type;
    applyTypeFilter();
  });
}
$('upload').addEventListener('click', () => run(() => editUpload()));
$('check-upload').addEventListener('click', () => run(() => checkUpload()));
$('more').addEventListener('click', () => run(() => loadCollection({ next: true })));
$('close-details').addEventListener('click', closeDetails);
$('close-job').addEventListener('click', closeDetails);
$('global-jobs').addEventListener('click', () => run(async () => {
  model.space = null;
  model.folders = [];
  model.view = 'jobs';
  renderSpaces();
  notice('');
  await loadCollection();
}));
$('cancel').addEventListener('click', () => $('editor').close());
$('preview-dialog').addEventListener('close', () => {
  if ($('preview-dialog').open) return;
  if (model.modalPreview === model.preview) ++model.preview;
  $('preview-body').replaceChildren();
});
for (const tab of $('tabs').querySelectorAll('button')) {
  tab.addEventListener('click', () => run(async () => {
    model.view = tab.dataset.view;
    notice('');
    await loadCollection();
  }));
}
for (const placeholder of document.querySelectorAll('[data-icon]')) placeholder.replaceWith(icon(placeholder.dataset.icon));
run(initialize);
