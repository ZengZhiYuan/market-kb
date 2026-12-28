/**
 * /kb/dingtalk 可从知识库侧栏或员工扫码登录回调进入。会话、听记、归档选择都属于当前授权员工；
 * 切换员工时同步清理界面并取消旧请求，异步结果不可覆盖新的代办上下文。
 */
import { icon } from '../kb-ui.js';
import { renderDocumentShare } from './document-share.js';
import { setupMessageRange } from './range-filter.js';
import { createStore, publicPath, requestApi } from '../vendor/secondary-runtime.js';

const $ = (id) => document.getElementById(id);
const authUrl = '/api/v1/dws/me/authorization';
const states = {
  UNBOUND: '未绑定钉钉', UNAUTHORIZED: '未授权', PENDING: '等待本人确认', AUTHORIZED: '已授权',
  REAUTH_REQUIRED: '需重新授权', REVOKED: '已解除',
};
const accounts = { ACTIVE: '已启用', DISABLED: '已停用', PENDING: '待激活' };
const kinds = { GROUP: '群聊', DIRECT: '单聊', MEETING: '会议听记' };
const parts = { summary: 'AI 纪要', transcript: '完整逐字稿' };
const archiveKinds = { message: '消息', resource: '附件', ...parts };
const receipts = {
  QUEUED: '待执行', RUNNING: '正在保存', STORED: '已保存', COMPLETED: '已完成', FAILED: '保存失败',
  EXISTING: '已存在', BLOCKED: '受限', SKIPPED: '已跳过',
};
const stateTones = {
  AUTHORIZED: 'ok', PENDING: 'info', REAUTH_REQUIRED: 'warn', UNBOUND: 'muted', UNAUTHORIZED: 'muted', REVOKED: 'danger',
};
const accountTones = { ACTIVE: 'ok', PENDING: 'warn', DISABLED: 'danger' };
const receiptTones = {
  QUEUED: 'info', RUNNING: 'info', STORED: 'ok', COMPLETED: 'ok', EXISTING: 'ok', FAILED: 'danger', BLOCKED: 'warn', SKIPPED: 'muted',
};
const channels = new Map();
const openImagePreviews = new Set();
const workspaceUi = createStore(() => ({ panel: null, category: null, selection: new Map() }));
let session, me, owner, source;
let staffCursor, listCursor, messageCursor, pollTimer, countdownTimer, copyFeedbackTimer, pendingSave;
let saving = false;
let bindingTarget;
let pendingGrantVersion = null;
let staffFilter = {};
let staffLoaded = [];
let receiptVersion = 0;

function element(tag, text, className) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (className) el.className = className;
  return el;
}

function badge(text, tone = 'muted') {
  const el = element('span', text, 'badge rounded-pill dws-badge');
  el.dataset.tone = tone;
  return el;
}

function message(text = '', { reauth = false } = {}) {
  const error = $('error');
  if (!error) return;
  error.textContent = text;
  error.hidden = !text;
  $('error-reauth').hidden = !(text && reauth);
  $('error-bar').hidden = !text;
}

function run(action) {
  return async (...args) => {
    try { await action(...args); }
    catch (error) {
      if (error.name !== 'AbortError') {
        const ownReauth = error.code === 'DWS_NOT_AUTHENTICATED' && (!owner || owner.userId === session?.userId);
        message(error.message, { reauth: ownReauth });
      }
    }
  };
}

function button(label, action, className) {
  const el = element('button', label, className);
  el.type = 'button';
  el.addEventListener('click', run(action));
  return el;
}

function begin(channel) {
  channels.get(channel)?.abort();
  const controller = new AbortController();
  channels.set(channel, controller);
  return controller.signal;
}

function cancel(channel) {
  channels.get(channel)?.abort();
  channels.delete(channel);
}

function resetRequests() {
  closeImagePreviews();
  for (const name of channels.keys()) cancel(name);
  clearTimeout(pollTimer);
  clearInterval(countdownTimer);
  clearTimeout(copyFeedbackTimer);
}

function dateText(value) {
  if (!value) return '';
  const parsed = new Date(value);
  return Number.isNaN(parsed.valueOf()) ? String(value) : parsed.toLocaleString('zh-CN', { hour12: false });
}

function login() {
  resetRequests();
  $('workspace').hidden = true;
  sessionStorage.setItem('kb-workspace-return', '/kb/dingtalk');
  location.replace(publicPath('/kb/login'));
}

async function request(url, signal, { method = 'GET', body, key, file = false } = {}) {
  const headers = new Headers();
  if (method !== 'GET') headers.set('X-CSRF-Token', session.csrfToken);
  if (body !== undefined) headers.set('Content-Type', 'application/json');
  if (key) headers.set('Idempotency-Key', key);
  try {
    const result = await requestApi(publicPath(url), { method, headers, body, signal, file });
    if (!file) return result;
    if (file === 'download') return { blob: result.blob, filename: responseFilename(result.headers.get('Content-Disposition')) };
    return result.blob;
  } catch (error) {
    signal.throwIfAborted();
    // 授权员工的 DWS 登录失效也可能返回 401，仅知识库自身会话过期才跳转登录。
    if (error.status === 401 && ['LOGIN_REQUIRED', 'SESSION_EXPIRED'].includes(error.code)) {
      login();
      throw new DOMException('已退出登录', 'AbortError');
    }
    if (error.code === 'DWS_NOT_AUTHENTICATED') error.message = '该员工的钉钉授权已失效，请由员工本人重新授权。';
    if (error.traceId) error.message += `（追踪号 ${error.traceId}）`;
    throw error;
  }
}

function employeeUrl(path, query = {}) {
  const params = new URLSearchParams({ grantVersion: owner.version });
  for (const [key, value] of Object.entries(query)) {
    if (value !== null && value !== undefined && value !== '') params.set(key, value);
  }
  return '/api/v1/dws/employees/' + encodeURIComponent(owner.userId) + '/' + path + '?' + params;
}

function clearSelection() {
  workspaceUi.setState({ selection: new Map() });
  pendingSave = null;
  for (const input of $('detail-body').querySelectorAll('input[type=checkbox]')) input.checked = false;
  renderSelection();
}

function showPanel(name) {
  resetRequests();
  if ($('bind-dialog').open) $('bind-dialog').close();
  workspaceUi.setState({ panel: name });
  pendingGrantVersion = null;
  owner = source = null;
  saving = false;
  clearSelection();
  message();
  ++receiptVersion;
  for (const id of ['source-list', 'detail-body', 'detail-meta', 'archive-list', 'archive-status', 'destination', 'staff-rows', 'staff-summary']) $(id).replaceChildren();
  staffLoaded = [];
  $('staff-summary').hidden = true;
  $('detail-meta').hidden = true;
  $('list-count').hidden = true;
  for (const id of ['initial', 'auth', 'staff', 'content']) $(id).hidden = id !== name;
  for (const [id, view] of Object.entries({ 'my-content': 'content', 'my-auth': 'auth', 'staff-nav': 'staff' })) {
    $(id).setAttribute('aria-current', String(name === view));
  }
}

function clearDevice() {
  clearInterval(countdownTimer);
  clearTimeout(copyFeedbackTimer);
  $('device-code').textContent = '';
  $('device-countdown').textContent = '';
  $('device-countdown').dataset.expired = 'false';
  $('device-copy').textContent = '复制设备码';
  $('device-link').removeAttribute('href');
  $('device').hidden = true;
}

function updateDeviceCountdown(expiresAt) {
  const label = $('device-countdown');
  if (!expiresAt) {
    label.textContent = '';
    label.dataset.expired = 'false';
    return;
  }
  const deadline = new Date(expiresAt).valueOf();
  if (Number.isNaN(deadline)) {
    label.textContent = '';
    return;
  }
  const tick = () => {
    const remaining = Math.ceil((deadline - Date.now()) / 1000);
    if (remaining <= 0) {
      label.textContent = '设备码已过期，请刷新后重新发起';
      label.dataset.expired = 'true';
      clearInterval(countdownTimer);
      return;
    }
    const mins = Math.floor(remaining / 60);
    const secs = String(remaining % 60).padStart(2, '0');
    label.textContent = `剩余有效期 ${mins}:${secs}`;
    label.dataset.expired = 'false';
  };
  tick();
  clearInterval(countdownTimer);
  countdownTimer = setInterval(tick, 1000);
}

function renderAuthStatus(id, label, tone) {
  const status = $(id);
  if (status.textContent === label && status.dataset.tone === tone) return;
  status.dataset.tone = tone;
  status.replaceChildren(document.createTextNode(label));
  if (tone === 'ok') {
    const check = element('span', null, 'dws-status-check');
    check.setAttribute('aria-hidden', 'true');
    status.prepend(check);
  }
}

function renderAuth(grant) {
  me = grant;
  const bound = Boolean(grant.bindingId);
  const passwordLogin = grant.loginMethod === 'PASSWORD';
  const firstBinding = grant.state === 'UNBOUND' && passwordLogin;
  const needsLoginBinding = grant.state === 'UNBOUND' && !passwordLogin;
  const authorized = grant.state === 'AUTHORIZED';
  renderAuthStatus('binding-state', bound ? '已绑定' : '未绑定', bound ? 'ok' : 'muted');
  renderAuthStatus('auth-state', grant.state === 'UNBOUND' ? '未授权' : (states[grant.state] || grant.state), stateTones[grant.state] || 'muted');
  $('binding-info').textContent = bound ? '授权时请使用已绑定的企业钉钉账号。'
    : passwordLogin ? '首次在钉钉确认授权时，会绑定本人的企业钉钉账号。'
    : '请联系管理员核验你的企业钉钉账号。';
  const authNotes = {
    PENDING: grant.verificationUrl && grant.userCode ? '' : '正在申请设备授权链接，请稍候…',
    REAUTH_REQUIRED: '已有授权不可用，请重新在钉钉确认授权。',
    REVOKED: '如需继续查看或归档钉钉资料，可重新授权。',
  };

  $('auth-details').hidden = false;
  const loginText = grant.loginMethod === 'DINGTALK'
    ? '钉钉扫码登录'
    : (grant.scanLoginEnabled ? '本地密码（已开通钉钉扫码）' : '本地密码登录');
  $('meta-login-method').textContent = loginText;
  if (grant.bindingId && grant.corpId && grant.externalUserId) {
    $('meta-dingtalk-identity').textContent = `${grant.corpId} / ${grant.externalUserId}`;
  } else {
    $('meta-dingtalk-identity').textContent = grant.expectedCorpId
      ? `尚未绑定（目标企业：${grant.expectedCorpId}）`
      : '尚未绑定钉钉身份';
  }
  $('meta-grant-version').textContent = grant.version > 0 ? `第 ${grant.version} 版` : '尚未生成授权';
  const timeParts = [];
  if (grant.verifiedAt) timeParts.push('核验 ' + dateText(grant.verifiedAt));
  if (grant.confirmedAt && grant.confirmedAt !== grant.verifiedAt) timeParts.push('确认 ' + dateText(grant.confirmedAt));
  $('meta-verified-at').textContent = timeParts.length ? timeParts.join(' · ') : '—';

  const infoEl = $('auth-info');
  const failure = grant.message && grant.failureTraceId
    ? `${grant.message}（授权追踪号 ${grant.failureTraceId}）` : grant.message;
  const info = [grant.serviceWarning, failure || authNotes[grant.state]].filter(Boolean).join(' ');
  if (infoEl.textContent !== info) infoEl.textContent = info;
  infoEl.dataset.tone = grant.serviceWarning || grant.message ? 'danger' : (stateTones[grant.state] || 'muted');

  const authorize = $('authorize');
  authorize.textContent = firstBinding ? '同意绑定并授权' : (authorized || grant.state === 'REAUTH_REQUIRED' || grant.state === 'REVOKED') ? '重新授权' : '同意并前往授权';
  authorize.hidden = needsLoginBinding || grant.state === 'PENDING';
  for (const className of ['primary', 'btn-primary']) authorize.classList.toggle(className, !authorized);
  authorize.classList.toggle('btn-outline-secondary', authorized);
  $('revoke').hidden = !['AUTHORIZED', 'PENDING', 'REAUTH_REQUIRED'].includes(grant.state);
  $('open-mine').hidden = !authorized;
  clearDevice();
  if (grant.state === 'PENDING' && grant.verificationUrl && grant.userCode) {
    const url = new URL(grant.verificationUrl);
    if (url.protocol === 'https:') {
      $('device-link').href = url.href;
      $('device-code').textContent = grant.userCode;
      updateDeviceCountdown(grant.expiresAt);
      $('device').hidden = false;
    }
  }
  clearTimeout(pollTimer);
  // 设备确认发生在另一个页面；仅在当前授权页有待确认申请时更新状态。
  if (grant.state === 'PENDING' && workspaceUi.getState().panel === 'auth') {
    pollTimer = setTimeout(run(() => readAuth()), 3000);
  }
}

async function readAuth(method = 'GET', enterMine = false) {
  clearTimeout(pollTimer);
  const signal = begin('auth');
  const options = method === 'POST' ? { method, body: { consentVersion: '1' } } : { method };
  let grant;
  try {
    grant = await request(authUrl, signal, options);
  } catch (error) {
    // 轮询失败时保留待确认申请；员工可以刷新查询同一申请，避免重复启动设备授权。
    if (!signal.aborted && method === 'GET' && workspaceUi.getState().panel === 'auth' && me?.state === 'PENDING') {
      $('auth-info').textContent = '暂时无法读取授权结果。请点「刷新状态」查看本次申请。';
    }
    throw error;
  }
  // 其他标签页重新登录后，当前 cookie 可能已对应另一员工；重新加载会话和导航上下文。
  if (grant.userId !== session.userId) {
    resetRequests();
    location.reload();
    return;
  }
  if (workspaceUi.getState().panel === 'auth') {
    // 重新授权失败时，服务端可能仍返回上一版有效授权。只有本次确认确实生成新版本才自动跳转。
    const confirmed = pendingGrantVersion !== null && grant.version > pendingGrantVersion && !grant.message;
    pendingGrantVersion = grant.state === 'PENDING' ? grant.version : null;
    message();
    renderAuth(grant);
    if (grant.state === 'AUTHORIZED' && (enterMine || confirmed)) await openOwner(grant, 'GROUP');
  }
  return grant;
}

async function openAuth() {
  showPanel('auth');
  if (me) renderAuth(me);
  await readAuth();
}

async function openMine() {
  // 每次从代办或授权页返回，重新核对本人的授权版本。
  showPanel('auth');
  await readAuth('GET', true);
}

function setBusy(control, action) {
  return run(async () => {
    control.disabled = true;
    try { await action(); } finally { control.disabled = false; }
  });
}

async function openStaff() {
  showPanel('staff');
  clearDevice();
  await staffPage(false);
}

function renderStaffSummary() {
  const bar = $('staff-summary');
  if (!staffLoaded.length) {
    bar.replaceChildren();
    bar.hidden = true;
    return;
  }
  const counts = { AUTHORIZED: 0, PENDING: 0, REAUTH_REQUIRED: 0, OTHER: 0 };
  for (const person of staffLoaded) {
    if (person.state in counts) counts[person.state]++;
    else counts.OTHER++;
  }
  const chips = [
    ['已加载员工', staffLoaded.length],
    ['已授权', counts.AUTHORIZED],
    ['等待确认', counts.PENDING],
    ['需重新授权', counts.REAUTH_REQUIRED],
    ['未授权 / 未绑定', counts.OTHER],
  ];
  bar.replaceChildren(...chips.map(([label, count]) => {
    const chip = element('span', null, 'dws-summary-chip');
    chip.append(label, element('strong', String(count)));
    return chip;
  }));
  bar.hidden = false;
}

async function staffPage(next) {
  if (!next) {
    staffFilter = { q: $('staff-q').value.trim(), state: $('staff-state').value };
    staffCursor = null;
    staffLoaded = [];
    $('staff-rows').replaceChildren();
    renderStaffSummary();
  }
  $('staff-more').hidden = true;
  $('staff-info').textContent = '正在读取员工授权状态…';
  const params = new URLSearchParams();
  if (staffFilter.q) params.set('q', staffFilter.q);
  if (staffFilter.state) params.set('state', staffFilter.state);
  if (staffCursor) params.set('cursor', staffCursor);
  const signal = begin('staff');
  try {
    const page = await request('/api/v1/dws/admin/employees?' + params, signal);
    for (const person of page.items) {
      staffLoaded.push(person);
      const row = element('tr');
      const nameCell = element('td');
      nameCell.append(element('strong', person.displayName));
      if (person.loginName) nameCell.append(element('div', person.loginName, 'dws-source-meta'));
      row.append(nameCell);

      const accountCell = element('td');
      accountCell.append(badge(accounts[person.accountStatus] || person.accountStatus, accountTones[person.accountStatus] || 'muted'));
      row.append(accountCell);

      const identityCell = element('td');
      if (person.externalUserId) {
        identityCell.append(element('span', person.externalUserId, 'dws-mono'));
        if (person.scanLoginEnabled) identityCell.append(element('div', '已开通扫码', 'dws-source-meta'));
      } else {
        identityCell.append(element('span', '未绑定', 'muted'));
      }
      row.append(identityCell);

      const stateCell = element('td');
      stateCell.append(badge(states[person.state] || person.state, stateTones[person.state] || 'muted'));
      row.append(stateCell);

      row.append(element('td', dateText(person.verifiedAt) || '—'));
      const cell = element('td');
      if (person.state === 'AUTHORIZED' && person.accountStatus === 'ACTIVE') {
        cell.append(button('查看聊天', () => openOwner(person, 'GROUP'), 'quiet'), button('查看听记', () => openOwner(person, 'MEETING'), 'quiet'));
      }
      // 绑定管理资格由服务端给出。扫码登录使用同一绑定鉴别登录身份，只能走账号管理流程。
      if (person.canManageBinding) {
        if (person.bindingId) {
          cell.append(button('更换绑定', () => showBinding(person, 'replace'), 'quiet'),
            button('解除绑定', () => showBinding(person, 'remove'), 'quiet'));
        } else {
          cell.append(button('核实并绑定', () => showBinding(person, 'create'), 'quiet'));
        }
      } else if (person.loginMethod === 'DINGTALK') {
        const link = element('a', '到账号管理维护扫码登录身份', 'action quiet');
        link.href = publicPath('/kb/admin/users');
        cell.append(link);
      }
      row.append(cell);
      $('staff-rows').append(row);
    }
    staffCursor = page.nextCursor;
    renderStaffSummary();
    $('staff-info').textContent = $('staff-rows').children.length ? '' : '未找到匹配的员工。';
  } finally {
    if (!signal.aborted) {
      $('staff-more').hidden = !staffCursor;
      if ($('staff-info').textContent === '正在读取员工授权状态…') $('staff-info').textContent = '读取失败，请重新查询。';
    }
  }
}

async function openOwner(person, kind) {
  showPanel('content');
  clearDevice();
  owner = person;
  const delegated = person.userId !== session.userId;
  const ctxBadge = $('context-badge');
  ctxBadge.textContent = delegated ? '管理员代办' : '本人视角';
  ctxBadge.dataset.tone = delegated ? 'warn' : 'info';
  ctxBadge.hidden = false;
  $('current-owner').textContent = person.displayName;
  const grantParts = [];
  if (person.version) grantParts.push(`第 ${person.version} 版授权`);
  if (person.verifiedAt) grantParts.push('核验于 ' + dateText(person.verifiedAt));
  $('current-grant-meta').textContent = grantParts.join(' · ');
  $('current-actor').textContent = '实际操作人：' + session.displayName;
  $('current-actor').hidden = !delegated;
  $('end-delegation').hidden = !delegated;
  $('archive-info').textContent = '';
  // 一个列表失败不阻塞另一个区域，用户仍能阅读已成功取得的会话或听记。
  await Promise.all([run(() => changeCategory(kind))(), run(loadDestinations)()]);
}

async function loadDestinations() {
  const spaces = await request(employeeUrl('destinations'), begin('spaces'));
  const options = [new Option(owner.displayName + '的个人空间', '')];
  for (const space of spaces.spaces) options.push(new Option(space.name, space.id));
  $('destination').replaceChildren(...options);
  renderSelection();
}

function renderDetailMeta(chips) {
  const container = $('detail-meta');
  if (!chips.length) {
    container.replaceChildren();
    container.hidden = true;
    return;
  }
  container.replaceChildren(...chips);
  container.hidden = false;
}

function resetDetail() {
  closeImagePreviews();
  cancel('detail');
  cancel('download');
  source = null;
  $('content').dataset.hasSource = 'false';
  messageCursor = null;
  $('detail-title').textContent = workspaceUi.getState().category === 'MEETING' ? '请选择一场会议' : '请选择一条会话';
  renderDetailMeta([]);
  $('detail-body').replaceChildren();
  $('detail-info').textContent = '';
  $('message-more').hidden = $('meeting-parts').hidden = $('range').hidden = true;
  messageRange.reset();
}

async function changeCategory(kind) {
  workspaceUi.setState({ category: kind });
  $('content').dataset.kind = kind;
  listCursor = null;
  message();
  resetDetail();
  for (const node of $('categories').querySelectorAll('button')) node.setAttribute('aria-pressed', String(node.dataset.kind === kind));
  $('list-title').textContent = kinds[kind];
  $('list-count').textContent = '';
  $('list-count').hidden = true;
  $('source-list').replaceChildren();
  $('source-filter').value = '';
  filterSourceList();
  await sourcePage();
}

function filterSourceList() {
  // 仅筛选当前身份、当前分类已加载的资料，翻页后沿用同一条件。
  const query = $('source-filter').value.trim().toLocaleLowerCase();
  let matches = 0;
  for (const entry of $('source-list').children) {
    entry.hidden = !!query && !entry.title.toLocaleLowerCase().includes(query);
    if (!entry.hidden) matches++;
  }
  const status = $('source-match');
  status.hidden = !query;
  status.textContent = query ? `已加载的资料中有 ${matches} 项匹配` : '';
}

async function sourcePage() {
  const signal = begin('list');
  const { category } = workspaceUi.getState();
  const meetings = category === 'MEETING';
  $('list-more').hidden = true;
  $('list-info').textContent = '正在读取…';
  try {
    const page = await request(employeeUrl(meetings ? 'meetings' : 'conversations', { cursor: listCursor }), signal);
    for (const row of page.items) {
      if (!meetings && row.kind !== category) continue;
      $('source-list').append(sourceButton(row));
    }
    listCursor = page.nextCursor;
    filterSourceList();
    const count = $('source-list').children.length;
    $('list-count').textContent = `${count} 项`;
    $('list-count').hidden = !count;
    $('list-info').textContent = !page.complete && !listCursor ? '仅取得部分结果，完整清单暂不可用。' :
      !count && listCursor ? '本页没有匹配项，可继续加载。' : !count ? '没有可访问的' + kinds[category] + '。' : '';
  } finally {
    if (!signal.aborted) {
      $('list-more').hidden = !listCursor;
      if ($('list-info').textContent === '正在读取…') $('list-info').textContent = '读取失败，请重新选择分类重试。';
    }
  }
}

function sourceButton(row) {
  const { category } = workspaceUi.getState();
  const title = row.title || row.id;
  const select = button(null, () => chooseSource(row, select), 'dws-source');
  const visual = element('span', null, 'dws-source-icon');
  visual.append(icon({ GROUP: 'layers', DIRECT: 'chat', MEETING: 'meeting' }[category]));
  const copy = element('span', null, 'dws-source-copy');
  copy.append(element('span', title, 'dws-source-title'));
  if (category === 'MEETING') {
    const origin = { mine: '本人创建', shared: '共享给我' }[row.origin];
    const meta = [origin, dateText(row.startedAt)].filter(Boolean).join(' · ');
    if (meta) copy.append(element('small', meta, 'dws-source-meta'));
  }
  select.title = title;
  select.append(visual, copy);
  return select;
}

async function chooseSource(row, active) {
  resetDetail();
  message();
  source = row;
  $('content').dataset.hasSource = 'true';
  for (const select of $('source-list').children) select.setAttribute('aria-current', String(select === active));
  $('detail-title').textContent = row.title || row.id;
  // 窄屏的阅读区位于清单下方；点击时定位标题，后续分页和网络回执不抢占阅读位置。
  if (window.matchMedia('(max-width: 700px)').matches) $('detail-title').scrollIntoView({ block: 'start' });
  if (workspaceUi.getState().category === 'MEETING') {
    $('meeting-parts').hidden = false;
    await readPart('summary');
  } else {
    $('range').hidden = false;
    await messagePage(false);
  }
}

function choice(selection, label, caption = label) {
  const wrapper = element('label', null, 'dws-choice');
  const box = element('input');
  box.type = 'checkbox';
  const key = JSON.stringify(selection);
  box.dataset.selection = key;
  box.setAttribute('aria-label', '选择' + archiveKinds[selection.kind] + '：' + label);
  box.checked = workspaceUi.getState().selection.has(key);
  box.addEventListener('change', () => {
    const selected = new Map(workspaceUi.getState().selection);
    if (box.checked) selected.set(key, { selection, label });
    else selected.delete(key);
    workspaceUi.setState({ selection: selected });
    pendingSave = null;
    renderSelection();
  });
  wrapper.append(box, caption);
  return wrapper;
}

function renderSelection() {
  const selected = workspaceUi.getState().selection;
  $('content').dataset.hasSelection = String(selected.size > 0);
  if (!selected.size) $('picked').open = false;
  $('selected-count').textContent = '已选 ' + selected.size + ' 项';
  $('picked-list').replaceChildren(...Array.from(selected.values(), (entry) => element('li', entry.label)));
  $('save-selection').disabled = !selected.size || saving || !$('destination').options.length;
  $('clear-selection').disabled = !selected.size;
}

function safeFilename(name) {
  // 仅保留文件名，去掉不可见控制字符，避免路径或双向控制符改变下载名称的含义。
  const base = (name || '').split(/[/\\]/).pop().replace(/[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/g, '').trim();
  return /^\.*$/.test(base) ? '' : base;
}

function responseFilename(header) {
  // 同源原件接口通过 filename* 返回中文文件名，兼容只提供普通 filename 的响应。
  let plain = '';
  for (const field of (header || '').matchAll(/;\s*([^=\s;]+)\s*=\s*(?:"((?:\\.|[^"\\])*)"|([^;]*))/g)) {
    const key = field[1].toLowerCase();
    const value = field[2] === undefined ? field[3].trim() : field[2].replace(/\\(["\\])/g, '$1');
    if (key === 'filename') plain = safeFilename(value);
    if (key === 'filename*') {
      const encoded = /^utf-8'[^']*'(.*)$/i.exec(value);
      if (encoded) {
        try {
          const decoded = safeFilename(decodeURIComponent(encoded[1]));
          if (decoded) return decoded;
        } catch (error) {
          if (!(error instanceof URIError)) throw error;
          // 编码损坏时仍可使用响应中的普通文件名。
        }
      }
    }
  }
  return plain;
}

async function downloadResource(params, title, kind) {
  // 同一会话允许并行下载多个原件，切换会话或员工时统一取消。
  const signal = channels.get('download')?.signal || begin('download');
  const { blob, filename } = await request(employeeUrl('resource', params), signal, { file: 'download' });
  let name = filename || safeFilename(title) || '钉钉附件';
  if (kind && !/\.[^./\\]+$/.test(name)) {
    if (kind === 'image') {
      const mime = await imageMimeType(blob);
      if (mime) name += '.' + mime.split('/')[1].replace('jpeg', 'jpg');
    } else if (kind === 'voice') {
      const ext = await voiceExtension(blob);
      if (ext) name += '.' + ext;
    }
    signal.throwIfAborted();
  }
  const localUrl = URL.createObjectURL(blob);
  const anchor = element('a');
  anchor.href = localUrl;
  anchor.download = name;
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(localUrl), 0);
}

async function voiceExtension(blob) {
  // 部分早期原件响应没有文件名，按容器签名恢复后缀，让本机播放器可识别。
  const head = String.fromCharCode(...new Uint8Array(await blob.slice(0, 12).arrayBuffer()));
  if (head.startsWith('OggS')) return 'ogg';
  if (head.startsWith('#!AMR-WB\n')) return 'awb';
  if (head.startsWith('#!AMR\n')) return 'amr';
  if (head.startsWith('#!SILK_V3') || head.startsWith('\x02#!SILK_V3')) return 'silk';
  if (head.startsWith('RIFF') && head.slice(8) === 'WAVE') return 'wav';
  return null;
}

async function imageMimeType(blob) {
  // 原件接口统一返回二进制流。与知识库支持的图片类型一致，按签名指定 MIME。
  const bytes = new Uint8Array(await blob.slice(0, 12).arrayBuffer());
  const head = String.fromCharCode(...bytes);
  if (head.startsWith('\x89PNG\r\n\x1a\n')) return 'image/png';
  if (head.startsWith('\xff\xd8\xff')) return 'image/jpeg';
  if (head.startsWith('GIF87a') || head.startsWith('GIF89a')) return 'image/gif';
  if (head.startsWith('RIFF') && head.slice(8) === 'WEBP') return 'image/webp';
  return null;
}

function closeImagePreviews() {
  for (const close of openImagePreviews) close();
}

function attachImagePreview(card, actions, params, title) {
  const image = element('img', null, 'dws-image-preview');
  image.alt = title;
  image.hidden = true;
  const status = element('p', null, 'dws-image-status');
  status.setAttribute('role', 'status');
  let controller, objectUrl;

  function close() {
    controller?.abort();
    controller = null;
    image.hidden = true;
    image.removeAttribute('src');
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    objectUrl = null;
    status.textContent = '';
    toggle.textContent = '查看图片';
    toggle.setAttribute('aria-expanded', 'false');
    openImagePreviews.delete(close);
  }

  const toggle = button('查看图片', async () => {
    if (controller) return close();
    controller = new AbortController();
    const signal = controller.signal;
    openImagePreviews.add(close);
    toggle.textContent = '收起图片';
    toggle.setAttribute('aria-expanded', 'true');
    status.textContent = '正在加载图片…';
    try {
      const blob = await request(employeeUrl('resource', params), signal, { file: true });
      const mime = await imageMimeType(blob);
      signal.throwIfAborted();
      if (!mime) throw new Error('此格式暂不支持预览，可下载原件。');
      objectUrl = URL.createObjectURL(blob.slice(0, blob.size, mime));
      image.src = objectUrl;
      await image.decode();
      signal.throwIfAborted();
      image.hidden = false;
      status.textContent = '';
    } catch (error) {
      // 关闭、切换账号或重新筛选后，旧的回执不能更改下一次预览。
      if (signal.aborted) return;
      close();
      status.textContent = error.name === 'EncodingError' ? '图片解码失败，可下载原件。' : error.message;
    }
  }, 'quiet dws-image-preview-button');
  toggle.setAttribute('aria-expanded', 'false');
  actions.append(toggle);
  card.append(image, status);
}

function renderMessage(item) {
  const article = element('article', null, 'dws-message');
  const identity = { conversationId: source.id, conversationKind: workspaceUi.getState().category, messageId: item.id };
  const sender = typeof item.senderName === 'string' && item.senderName || item.senderId || '未知发送人';
  const senderLabel = element('strong', sender, 'dws-sender');
  const head = element('header', null, 'dws-message-head');
  if (item.state === 'AVAILABLE') {
    const label = [sender, dateText(item.sentAt)].filter(Boolean).join(' · ');
    head.append(choice({ kind: 'message', ...identity }, label, senderLabel));
  } else head.append(senderLabel);
  if (item.sentAt) {
    const when = element('time', dateText(item.sentAt), 'dws-timestamp');
    when.dateTime = item.sentAt;
    head.append(when);
  }
  article.append(head);
  if (item.state !== 'AVAILABLE') {
    article.append(element('p', item.state === 'RECALLED' ? '这条消息已撤回。' : '当前无法读取这条消息。', 'muted'));
    return article;
  }
  const renderedMedia = new Map();
  if (item.text) {
    const renderPlainPart = text => messageText(text, item, identity, renderedMedia);
    const downloadDocument = (nodeId, title) => downloadResource({
      ...identity, resourceType: 'documentNode', resourceId: nodeId,
    }, title);
    article.append(renderDocumentShare(item.text, renderPlainPart, downloadDocument) || renderPlainPart(item.text));
  }
  for (const ref of item.attachments) {
    if (ref.type === 'mediaId' && renderedMedia.has(ref.id)) continue;
    article.append(attachmentCard(item, identity, ref));
  }
  return article;
}

function messageText(text, item, identity, renderedMedia) {
  const markers = [...text.matchAll(/\[(图片|语音)消息\]\(mediaId=([^()\s]+)\)/gi)];
  if (!markers.length) return element('p', text, 'dws-text');
  // 正文只决定排版位置。展示和下载必须匹配后端已核实属于这条消息的资源。
  const media = new Map(item.attachments.filter(ref => ref.type === 'mediaId').map(ref => [ref.id, ref]));
  const body = element('div', null, 'dws-rich-message');
  let offset = 0;
  for (const match of markers) {
    body.append(element('span', text.slice(offset, match.index), 'dws-text'));
    const kind = match[1] === '图片' ? 'image' : 'voice';
    const ref = media.get(match[2]);
    if (!ref) {
      const css = kind === 'voice' ? 'dws-image-unavailable dws-voice-unavailable' : 'dws-image-unavailable';
      body.append(element('span', match[1] + '暂不可用', css));
    } else if (renderedMedia.has(ref.id)) {
      const original = renderedMedia.get(ref.id);
      const preview = original.querySelector('.dws-image-preview-button');
      body.append(button(preview ? '查看同一张图片' : '查看同一条语音', () => {
        const target = preview || original.querySelector('button');
        target.focus();
        if (preview?.getAttribute('aria-expanded') === 'false') preview.click();
      }, 'quiet dws-image-reference'));
    } else {
      const card = attachmentCard(item, identity, ref, kind);
      renderedMedia.set(ref.id, card);
      body.append(card);
    }
    offset = match.index + match[0].length;
  }
  body.append(element('span', text.slice(offset), 'dws-text'));
  return body;
}

function attachmentCard(item, identity, ref, kind) {
  const params = { ...identity, resourceId: ref.id, resourceType: ref.type };
  const isImage = kind === 'image';
  const name = ref.name || '';
  // 同一消息可以同时包含语音和文档。无扩展名的媒体才需要借助消息类型判断。
  const isVoice = kind === 'voice' || /\.(amr|awb|silk|speex)$/i.test(name) || (
    /^(audio|voice)$/i.test(item.messageType) && ref.type === 'mediaId' &&
    (!/\.[^./\\]+$/.test(name) || /\.(aac|m4a|mp3|ogg|opus|wav)$/i.test(name))
  );
  const attachment = element('div', null, isImage ? 'dws-image-card' : 'dws-file dws-attachment' + (isVoice ? ' dws-voice-card' : ''));
  const actions = isImage ? element('div', null, 'dws-image-actions') : attachment;
  const generic = !name || name === '钉钉附件' || name === ref.id;
  const title = generic ? (isImage ? '消息图片' : isVoice ? '消息语音' : '消息附件') : name;
  const copy = element('span', null, 'dws-attachment-copy');
  const fileName = element('strong', title, 'dws-attachment-name');
  fileName.title = title;
  copy.append(fileName, element('small', isImage ? '图片' : isVoice ? '语音' : '文件', 'dws-source-meta'));
  const caption = element('span', null, 'dws-attachment-caption');
  caption.append(icon(isImage ? 'image' : isVoice ? 'audio' : 'file'), copy);
  const actionText = element('span', '下载原件');
  const link = button('下载原件', async () => {
    link.disabled = true;
    actionText.textContent = '正在下载…';
    try { await downloadResource(params, title, isImage ? 'image' : isVoice ? 'voice' : undefined); }
    finally { link.disabled = false; actionText.textContent = '下载原件'; }
  }, 'quiet');
  link.replaceChildren(icon('download'), actionText);
  link.setAttribute('aria-label', '下载原件：' + title);
  actions.append(choice({ kind: 'resource', ...params }, title, caption));
  if (isImage) {
    attachment.append(actions);
    attachImagePreview(attachment, actions, params, title);
  }
  actions.append(link);
  return attachment;
}

async function messagePage(next) {
  if (!next) {
    closeImagePreviews();
    messageCursor = null;
    $('detail-body').replaceChildren();
  }
  $('message-more').hidden = true;
  $('detail-info').textContent = '正在读取消息…';
  const signal = begin('detail');
  const { category } = workspaceUi.getState();
  const query = { conversationId: source.id, conversationKind: category, cursor: messageCursor, ...messageRange.value };
  try {
    const page = await request(employeeUrl('messages', query), signal);
    for (const item of page.items) $('detail-body').append(renderMessage(item));
    messageCursor = page.nextCursor;
    const loadedCount = $('detail-body').children.length;
    const chips = [
      badge(kinds[category], 'info'),
      element('span', `已加载 ${loadedCount} 条消息`),
      badge(
        !page.complete && !messageCursor ? '返回不完整' : messageCursor ? '还有更多消息' : '已读取完整范围',
        !page.complete && !messageCursor ? 'warn' : messageCursor ? 'muted' : 'ok',
      ),
    ];
    renderDetailMeta(chips);
    $('detail-info').textContent = !page.complete && !messageCursor ? '消息返回不完整，请调整时间范围后重试。' :
      loadedCount ? '' : messageCursor ? '本页为空，可继续加载。' : '这个时间范围内没有消息。';
  } finally {
    if (!signal.aborted) {
      $('message-more').hidden = !messageCursor;
      if ($('detail-info').textContent === '正在读取消息…') $('detail-info').textContent = '读取失败，可重新筛选消息。';
    }
  }
}

function timestamp(ms) {
  if (!Number.isFinite(ms) || ms < 0) return '';
  const seconds = Math.floor(ms / 1000);
  const minutes = Math.floor(seconds / 60);
  const clock = [String(minutes % 60).padStart(2, '0'), String(seconds % 60).padStart(2, '0')];
  if (minutes >= 60) clock.unshift(String(Math.floor(minutes / 60)));
  return clock.join(':');
}

function renderSummary(text) {
  const summary = element('div', null, 'dws-summary');
  // 仅将纪要中的标题和无序列表排版为对应 DOM，其余原文保留段落及换行，不解释来源中的 HTML。
  let lines = [];
  let list = null;
  function flushParagraph() {
    if (lines.length) summary.append(element('p', lines.join('\n'), 'dws-text'));
    lines = [];
  }
  for (const line of text.split(/\r?\n/)) {
    const heading = /^#{1,6}\s+(.+)$/.exec(line);
    const bullet = /^[-*+]\s+(.+)$/.exec(line);
    if (bullet) {
      flushParagraph();
      if (!list) { list = element('ul'); summary.append(list); }
      list.append(element('li', bullet[1]));
    } else {
      list = null;
      if (heading || !line.trim()) flushParagraph();
      if (heading) summary.append(element('h3', heading[1]));
      else if (line.trim()) lines.push(line);
    }
  }
  flushParagraph();
  return summary;
}

function renderTranscript(segments) {
  const transcript = element('div', null, 'dws-transcript');
  for (const seg of segments) {
    const item = element('div', null, 'dws-segment');
    const head = element('div', null, 'dws-segment-head');
    if (seg.speaker) head.append(element('strong', seg.speaker, 'dws-sender'));
    const start = timestamp(seg.startMs);
    if (start) head.append(element('span', start, 'dws-timestamp'));
    if (head.childElementCount) item.append(head);
    // 无时间或发言人时，仍按原始顺序保留这一段完整正文。
    item.append(element('p', seg.text, 'dws-text'));
    transcript.append(item);
  }
  return transcript;
}

async function readPart(part) {
  for (const tab of $('meeting-parts').querySelectorAll('button')) tab.setAttribute('aria-pressed', String(tab.dataset.part === part));
  $('detail-body').replaceChildren();
  $('detail-info').textContent = '正在读取' + parts[part] + '…';
  const signal = begin('detail');
  try {
    const doc = await request(employeeUrl('meeting', { meetingId: source.id, part }), signal);
    const originLabel = { mine: '本人创建', shared: '共享给我' }[doc.origin || source.origin];
    const meetingChips = [];
    if (originLabel) meetingChips.push(badge(originLabel, 'info'));
    if (doc.startedAt || source.startedAt) meetingChips.push(element('span', '开始时间：' + dateText(doc.startedAt || source.startedAt)));
    if (doc.state === 'AVAILABLE') {
      const stat = doc.segments?.length ? `共 ${doc.segments.length} 段逐字稿` : `共 ${(doc.text || '').length} 字`;
      meetingChips.push(badge(stat, 'ok'));
    } else if (doc.state === 'WAITING_SOURCE') {
      meetingChips.push(badge('等待钉钉生成', 'warn'));
    }
    renderDetailMeta(meetingChips);
    if (doc.state === 'AVAILABLE') {
      $('detail-body').append(choice({ kind: part, meetingId: source.id }, (source.title || source.id) + ' · ' + parts[part], '选择' + parts[part]));
    }
    if (doc.segments?.length) $('detail-body').append(renderTranscript(doc.segments));
    else if (doc.text) $('detail-body').append(part === 'summary' ? renderSummary(doc.text) : element('p', doc.text, 'dws-text'));
    $('detail-info').textContent = doc.state === 'AVAILABLE' ? '' : doc.state === 'WAITING_SOURCE'
      ? '钉钉尚未提供这份内容，可稍后重新打开。' : '本次读取不完整，暂不能将其保存为完整内容。';
  } finally {
    if (!signal.aborted && $('detail-info').textContent.startsWith('正在读取')) $('detail-info').textContent = '读取失败，可重新打开该页签。';
  }
}

function showBinding(person, mode) {
  bindingTarget = { person, mode };
  $('bind-form').reset();
  $('bind-title').textContent = { create: '绑定员工钉钉身份', replace: '更换员工钉钉身份', remove: '解除员工钉钉绑定' }[mode];
  $('bind-submit').textContent = { create: '确认已核实并绑定', replace: '确认更换并停止原授权', remove: '确认解除并停止原授权' }[mode];
  const original = person.bindingId ? ' · 当前钉钉身份：' + person.corpId + ' / ' + person.externalUserId : '';
  $('bind-person').textContent = '知识库员工：' + person.displayName + original;
  $('bind-consequence').textContent = mode === 'create' ? '可在此预先指定员工的钉钉身份。员工随后须使用该身份确认授权。'
    : mode === 'replace' ? '请填写核实后的新钉钉身份。更换后原 DWS 授权立即停止，员工需要用新身份重新授权。'
    : '解除后原 DWS 授权立即停止，员工和管理员都无法再用该身份读取或归档资料。';
  $('bind-fields').hidden = mode === 'remove';
  $('bind-corp').disabled = $('bind-user').disabled = mode === 'remove';
  if (mode === 'replace') {
    $('bind-corp').value = person.corpId;
    $('bind-user').value = person.externalUserId;
  }
  $('bind-error').textContent = '';
  $('bind-dialog').showModal();
}

async function bindEmployee(event) {
  event.preventDefault();
  if (!bindingTarget || $('bind-submit').disabled) return;
  const signal = begin('binding');
  const { person, mode } = bindingTarget;
  const path = '/api/v1/dws/admin/employees/' + encodeURIComponent(person.userId) + '/binding';
  $('bind-submit').disabled = true;
  try {
    // 携带打开确认框时的旧绑定 ID，防止并发更换后误操作新身份。
    if (mode === 'remove') {
      await request(path + '?' + new URLSearchParams({ bindingId: person.bindingId }), signal, { method: 'DELETE' });
    } else {
      const body = { corpId: $('bind-corp').value.trim(), externalUserId: $('bind-user').value.trim() };
      if (mode === 'replace') body.expectedBindingId = person.bindingId;
      await request(path, signal, { method: 'PUT', body });
    }
    $('bind-dialog').close();
    await staffPage(false);
  } catch (error) {
    if (error.name !== 'AbortError') {
      if ($('bind-dialog').open) $('bind-error').textContent = error.message;
      else throw error;
    }
  } finally {
    $('bind-submit').disabled = false;
  }
}

function archiveDestination(job) {
  if (job.spaceKind === 'PERSONAL') return job.ownerName + '的个人空间';
  return '共享空间「' + job.spaceName + '」';
}

async function archiveStatus(id) {
  const signal = begin('receipt');
  const receipt = await request(employeeUrl('archives/' + encodeURIComponent(id)), signal);
  const region = $('archive-status');
  const heading = element('h3', '归档详情');
  const info = element('p', '实际操作人：' + receipt.actorName + ' · 授权员工：' + receipt.ownerName + ' · 目标：' + archiveDestination(receipt));
  const access = element('p', receipt.spaceKind === 'PERSONAL' ? '归档资料属于该员工个人空间。'
    : '归档资料按目标共享空间及来源授权规则查阅。', 'muted');
  const list = element('ul');
  for (const item of receipt.items) {
    const row = element('li', null, 'dws-archive-item');
    row.append(
      element('span', archiveKinds[item.kind] || item.kind),
      badge(receipts[item.state] || item.state, receiptTones[item.state] || 'muted'),
    );
    if (item.errorCode) row.append(element('span', item.errorCode, 'dws-mono muted'));
    if (item.canRead && item.itemId && item.versionId) {
      const link = element('a', '查看资料', 'action quiet');
      link.href = publicPath('/kb/workspace?' + new URLSearchParams({
        itemId: item.itemId, versionId: item.versionId, spaceId: receipt.spaceId,
      }));
      row.append(link);
    } else if (['STORED', 'COMPLETED'].includes(item.state)) {
      row.append(element('span', '已归档，当前账号无查阅权限', 'muted'));
    }
    list.append(row);
  }
  region.replaceChildren(heading, info, access, list, button('刷新此任务', () => archiveStatus(id)));
}

async function archiveHistory() {
  const signal = begin('history');
  const page = await request(employeeUrl('archives'), signal);
  const region = $('archive-list');
  region.replaceChildren();
  if (!page.items.length) region.append(element('p', '当前员工还没有归档记录。'));
  for (const job of page.items) {
    const label = [dateText(job.createdAt), job.actorName + ' 为 ' + job.ownerName + ' 归档', archiveDestination(job)].join(' · ');
    region.append(button(label, () => archiveStatus(job.id), 'link-button'));
  }
}

async function saveSelection() {
  const selected = workspaceUi.getState().selection;
  if (!selected.size || saving) return;
  const spaceId = $('destination').value || null;
  const snapshot = [...selected.entries()];
  const body = { spaceId, selections: snapshot.map(([, entry]) => entry.selection) };
  // 网络中断后的同一批选择复用请求键；服务端可以返回先前已创建的任务。
  const fingerprint = JSON.stringify(body);
  if (!pendingSave || pendingSave.fingerprint !== fingerprint) pendingSave = { key: crypto.randomUUID(), fingerprint };
  const key = pendingSave.key;
  const version = receiptVersion;
  const signal = begin('save');
  if (spaceId && !window.confirm('确认将所选内容保存到共享空间「' + $('destination').selectedOptions[0].textContent + '」？')) return;
  saving = true;
  renderSelection();
  $('archive-info').textContent = '正在提交归档…';
  try {
    const job = await request(employeeUrl('archives'), signal, { method: 'POST', key, body });
    const remaining = new Map(workspaceUi.getState().selection);
    for (const [selector, submitted] of snapshot) {
      if (remaining.get(selector) === submitted) remaining.delete(selector);
    }
    workspaceUi.setState({ selection: remaining });
    for (const input of $('detail-body').querySelectorAll('input[type=checkbox]')) {
      input.checked = remaining.has(input.dataset.selection);
    }
    pendingSave = null;
    $('archive-info').textContent = '归档已提交，任务编号 ' + job.id;
    await archiveStatus(job.id);
  } finally {
    if (version === receiptVersion) {
      saving = false;
      renderSelection();
      if ($('archive-info').textContent === '正在提交归档…') $('archive-info').textContent = '尚未确认提交结果，可重试或查看归档记录。';
    }
  }
}

async function setup() {
  for (const slot of document.querySelectorAll('[data-icon]')) slot.replaceWith(icon(slot.dataset.icon));
  session = await request('/api/v1/session', begin('session'));
  // 登录回到工作台后消费本页目的地，其他资料页或应用的返回意图继续由各自入口处理。
  const target = sessionStorage.getItem('kb-workspace-return');
  if (target === '/kb/dingtalk' || target === '/kb/workspace?view=dingtalk') sessionStorage.removeItem('kb-workspace-return');
  $('staff-nav').hidden = !session.systemAdmin;
  $('my-content').disabled = $('my-auth').disabled = false;
  $('staff-state').add(new Option('全部状态', ''));
  for (const [state, label] of Object.entries(states)) $('staff-state').add(new Option(label, state));
  await openMine();
}

$('my-content').addEventListener('click', run(openMine));
$('my-auth').addEventListener('click', run(openAuth));
$('open-mine').addEventListener('click', run(openMine));
$('end-delegation').addEventListener('click', run(openStaff));
$('staff-nav').addEventListener('click', run(openStaff));
$('auth-refresh').addEventListener('click', run(() => readAuth()));
$('error-reauth').addEventListener('click', run(openAuth));
$('device-copy').addEventListener('click', run(async () => {
  const code = $('device-code').textContent.trim();
  if (!code) return;
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(code);
  } else {
    throw new Error('当前浏览器不支持一键复制，请手动选中设备码复制。');
  }
  $('device-copy').textContent = '已复制';
  clearTimeout(copyFeedbackTimer);
  copyFeedbackTimer = setTimeout(() => { $('device-copy').textContent = '复制设备码'; }, 2000);
}));
$('list-refresh').addEventListener('click', run(() => {
  const { category } = workspaceUi.getState();
  if (category) return changeCategory(category);
}));
$('authorize').addEventListener('click', setBusy($('authorize'), () => readAuth('POST')));
$('revoke').addEventListener('click', setBusy($('revoke'), async () => {
  if (window.confirm('解除后，你和代办管理员都不能再用此授权读取或归档钉钉资料。确认解除？')) await readAuth('DELETE');
}));
$('staff-search').addEventListener('submit', run((event) => { event.preventDefault(); return staffPage(false); }));
$('staff-more').addEventListener('click', run(() => staffPage(true)));
$('bind-cancel').addEventListener('click', () => $('bind-dialog').close());
$('bind-dialog').addEventListener('close', () => {
  cancel('binding');
  bindingTarget = null;
});
$('bind-form').addEventListener('submit', run(bindEmployee));
$('list-more').addEventListener('click', run(sourcePage));
$('source-filter').addEventListener('input', filterSourceList);
const messageRange = setupMessageRange($('range'), run(() => {
  message();
  return messagePage(false);
}));
$('message-more').addEventListener('click', run(() => messagePage(true)));
for (const tab of $('categories').querySelectorAll('button')) tab.addEventListener('click', run(() => changeCategory(tab.dataset.kind)));
for (const tab of $('meeting-parts').querySelectorAll('button')) tab.addEventListener('click', run(() => readPart(tab.dataset.part)));
$('clear-selection').addEventListener('click', clearSelection);
$('save-selection').addEventListener('click', run(saveSelection));
$('archives').addEventListener('click', run(archiveHistory));
window.addEventListener('pagehide', resetRequests);
window.addEventListener('kb:viewhide', resetRequests);
run(setup)();
