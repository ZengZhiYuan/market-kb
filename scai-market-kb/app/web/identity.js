import { icon } from './kb-ui.js';
import { createStore, internalPath, publicPath, requestApi, Tab } from './vendor/secondary-runtime.js';
import { permissionTree } from './permission-tree.js';
import { setupRoles } from './permission-roles.js';

const $ = (id) => document.getElementById(id);
const sessionPath = '/api/v1/session';
const usersPath = '/api/v1/admin/users';
const sourcesPath = '/api/v1/admin/sources';
const adminSpacesPath = '/api/v1/admin/spaces';
const moduleChoicesPath = '/api/v1/admin/module-permissions';
const moduleTemplatesPath = '/api/v1/admin/module-templates';
const pagePath = internalPath(location.pathname);
const adminPage = pagePath === '/kb/admin/users';
const query = new URLSearchParams(location.search);
const citationItem = /^\/kb\/items\/([a-f0-9-]{36})$/i.exec(pagePath)?.[1];
const workbuddyResume = query.get('workbuddyResume');
const codexResume = query.get('codexResume');
const agentResume = codexResume ?? workbuddyResume;
const agentContinue = pagePath === '/kb/login' && /^[A-Za-z0-9_-]{43}$/.test(agentResume)
  ? `${codexResume === null ? '/oauth' : '/codex/oauth'}/continue?resume=${agentResume}`
  : null;
const states = { ACTIVE: '有效', PENDING: '待激活', DISABLED: '已停用' };
const providers = { DINGTALK: '钉钉', DINGTALK_MEETING: '钉钉会议', FEISHU: '飞书', FEISHU_MEETING: '飞书会议', WECOM: '企业微信', TENCENT_MEETING: '腾讯会议' };
const linkStates = { VERIFIED: '已核验', PENDING: '待核验', REVOKED: '已撤销' };
const roles = { VIEWER: '查看者', SPACE_ADMIN: '空间管理员' };
const accountUi = createStore(() => ({ employeeId: null, selectionRequest: 0 }));
let sources = [];
let adminSpaces = [];
let session;
let selected;
let nextCursor;
let directory;
let directoryRequest = 0;
let disposed = false;
let citationVersionPath;
let activeModules = new Set();
let moduleChoices;
let selectedPermission;
let personalDraft;
let loginOptions = { dingtalkScan: false, password: true };
const enterpriseRoot = { id: '1', name: '企业通讯录' };
const directoryApi = '/api/v1/admin/dingtalk-directory';
const employeeAccountStates = { SCAN_ENABLED: '已开通扫码', DWS_BOUND: '已有工作台绑定', ACCOUNT_EXISTS: '已有本地账号' };
let departmentTrail = [];
let departmentVersion = 0;
let childDepartments = [];
const departmentEmployees = new Map();
let employeeNextCursor = null;
let loadingEmployees = false;
const searchEmployees = new Map();
let searchVersion = 0;
let searchTimer;
let searchNextOffset = null;
let searchIndexRevision = null;

function notice(message = '', failed = false) {
  const target = $('notice');
  if (!target) return;
  target.textContent = message;
  target.hidden = !message;
  target.classList.toggle('alert-danger', failed);
  target.classList.toggle('alert-light', !failed);
}

async function api(path, { method = 'GET', body, revision, idempotencyKey } = {}) {
  if (disposed) return new Promise(() => {});
  const headers = new Headers();
  if (body) headers.set('Content-Type', 'application/json');
  if (method !== 'GET' && session) headers.set('X-CSRF-Token', session.csrfToken);
  if (method !== 'GET' && (path.startsWith(usersPath) || path.startsWith(sourcesPath) || path.startsWith(moduleTemplatesPath))) {
    headers.set('Idempotency-Key', idempotencyKey ?? crypto.randomUUID());
  }
  if (revision !== undefined) headers.set('If-Match', String(revision));
  return requestApi(publicPath(path), { method, headers, body });
}

function showFailure(error) {
  if (disposed || !$('notice')) return;
  if (citationItem && [401, 403, 404, 503].includes(error.status)) $('citation').hidden = true;
  if (error.status === 401 && session) {
    session = null;
    selected = null;
    accountUi.setState(({ selectionRequest }) => ({ employeeId: null, selectionRequest: selectionRequest + 1 }));
    window.dispatchEvent(new CustomEvent('kb:auth-lost'));
    $('profile').hidden = true;
    $('admin-users').hidden = true;
    updateAccountOnboarding();
    clearCredential();
    clearDirectoryCredential();
    directory = null;
    directoryRequest += 1;
    $('guest').hidden = false;
  }
  notice(`${error.message}${error.traceId ? ` · 追踪号 ${error.traceId}` : ''}`, true);
}

async function perform(button, operation) {
  button.disabled = true;
  notice();
  try {
    await operation();
  } catch (error) {
    showFailure(error);
  } finally {
    button.disabled = false;
  }
}

function showEnrollment(visible) {
  const showPassword = !visible && loginOptions.password;
  const showScan = !visible && loginOptions.dingtalkScan;
  $('sign-in').hidden = !showPassword;
  $('scan-login').hidden = !showScan;
  $('login-divider').hidden = !(showPassword && showScan);
  $('enrollment').hidden = !visible;
  $('guest-heading').textContent = visible ? '设置密码' : '登录';
  $('guest-subtitle').textContent = visible
    ? '输入管理员签发的一次性凭据，完成账号激活或密码重置。'
    : (showScan && !showPassword
      ? '当前已启用仅钉钉扫码登录，请使用企业钉钉完成身份验证。'
      : '登录宋城企业知识库，浏览空间资料或进入钉钉工作台。');
}

function savedWorkspace() {
  const target = sessionStorage.getItem('kb-workspace-return');
  // 旧版工作台把同一目的地保存为知识库的 view 参数。
  if (target === '/kb/workspace?view=dingtalk') return '/kb/dingtalk';
  return target === '/kb/dingtalk' || target?.startsWith('/kb/workspace?') ? target : null;
}

function scanReturnPath() {
  if (agentContinue) return agentContinue;
  if (pagePath !== '/kb/login') return pagePath + location.search;
  // 从资料、钉钉工作台或第三方应用发起的登录沿用原目的地；直接扫码登录默认进入知识库首页。
  return savedWorkspace() || '/kb';
}

function configureScanLogin() {
  const target = scanReturnPath();
  const start = new URL(publicPath('/auth/dingtalk/start'), location.origin);
  start.searchParams.set('returnTo', target);
  const link = $('scan-login-link');
  const current = $('scan-login-current');
  link.href = start.href;
  current.href = start.href;
  if (target === '/kb/dingtalk') link.textContent = '钉钉扫码登录并进入工作台';

  // Agent 续接使用原浏览器的流程 Cookie，必须在当前窗口继续。
  if (agentContinue) return;
  const ua = navigator.userAgent;
  if (/DingTalk/i.test(ua)) {
    if (!/Windows|Macintosh/i.test(ua) || /Android|iPhone|iPad|Mobile/i.test(ua)) return;
    // 先在默认浏览器访问本站 start，确保 state 和回调 Cookie 由同一个浏览器建立。
    const external = new URL('dingtalk://dingtalkclient/page/link');
    external.searchParams.set('url', start.href);
    external.searchParams.set('pc_slide', 'false');
    link.href = external.href;
    current.hidden = false;
    $('scan-login-hint').textContent = '将在系统浏览器中打开钉钉授权。请在该浏览器完成扫码并继续访问知识库。';
    return;
  }
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  $('scan-login-hint').textContent = '将在新标签页中打开钉钉授权。授权完成后，新标签页会进入知识库。';
}

function continueLogin() {
  if (agentContinue) {
    location.replace(publicPath(agentContinue));
    return true;
  }
  if (pagePath !== '/kb/login') return false;
  const workspace = savedWorkspace();
  sessionStorage.removeItem('kb-workspace-return');
  location.replace(publicPath(workspace || '/kb'));
  return true;
}

function clearDirectoryCredential() {
  $('dingtalk-created-login').value = '';
  $('dingtalk-created-password').value = '';
  $('dingtalk-copy-credential').textContent = '复制账号密码';
  $('dingtalk-created-credential').hidden = true;
}

function clearCredential() {
  $('issued-token').value = '';
  $('issued-credential').hidden = true;
}

function drawModuleOptions(modules) {
  const mode = $('permission-mode').value;
  personalDraft = modules;
  $('module-options').dataset.mode = mode;
  const ids = new Set(selectedPermission.roles.map((role) => role.id));
  const inherited = mode === 'PERSONAL' ? [] : moduleChoices.templates.filter((t) => ids.has(t.id)).flatMap((t) => t.modules);
  $('module-template').parentElement.hidden = mode === 'ROLE';
  permissionTree($('module-options'), moduleChoices.modules, modules, { inherited, roleOnly: mode === 'ROLE' });
}

function drawModuleTemplates(templateId = '') {
  $('module-template').replaceChildren(new Option('手动选择', ''), ...moduleChoices.templates.map(({ name, id }) => new Option(name, id)));
  $('module-template').value = templateId;
}

function selectedModules() {
  return new FormData($('module-form')).getAll('module');
}

function accessFeedback(form, message, state = '') {
  const status = form.querySelector('.access-save-status');
  status.dataset.state = state;
  status.textContent = message;
}

for (const form of [$('module-form'), $('configure-spaces')]) {
  form.addEventListener('change', () => accessFeedback(form, '有未保存的更改。'));
  form.addEventListener('reset', () => accessFeedback(form, ''));
}

async function saveAccess(form, userId, request, confirmation) {
  const fields = form.querySelector('fieldset');
  fields.disabled = true;
  accessFeedback(form, '正在保存…');
  try {
    const saved = await request();
    if (selected?.userId === userId) accessFeedback(form, confirmation, 'success');
    return saved;
  } catch (error) {
    if (selected?.userId === userId) {
      const trace = error.traceId ? ` · 追踪号 ${error.traceId}` : '';
      accessFeedback(form, `保存未获确认：${error.message}${trace}`, 'error');
    }
    throw error;
  } finally {
    fields.disabled = false;
  }
}

$('open-module-config').addEventListener('click', (event) => void perform(event.currentTarget, async () => {
  const { userId } = selected;
  const [options, permissions] = await Promise.all([api(moduleChoicesPath), api(`${usersPath}/${userId}/module-permissions`)]);
  if (selected?.userId !== userId) return;
  moduleChoices = options;
  selectedPermission = permissions;
  $('module-form').reset();
  const template = options.templates.find(({ id, revision }) => id === permissions.templateId && revision === permissions.templateRevision);
  drawModuleTemplates(template?.id);
  $('permission-mode').value = permissions.mode;
  $('employee-roles').textContent = '所属角色 · ' + (permissions.roles.map((role) => role.name).join('、') || '尚未加入角色');
  drawModuleOptions(permissions.personalModules);
  $('module-form').hidden = false;
}));

$('module-template').addEventListener('change', (event) => {
  const template = moduleChoices.templates.find(({ id }) => id === event.currentTarget.value);
  drawModuleTemplates(template?.id);
  drawModuleOptions(template?.modules ?? selectedPermission.personalModules);
});

$('permission-mode').addEventListener('change', () => {
  const modules = $('module-options').dataset.mode === 'ROLE' ? personalDraft : selectedModules();
  drawModuleTemplates();
  drawModuleOptions(modules);
});

$('module-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const { userId, revision } = selectedPermission;
  const mode = $('permission-mode').value;
  const modules = mode === 'ROLE' ? personalDraft : selectedModules();
  const template = moduleChoices.templates.find(({ id }) => id === $('module-template').value);
  const matches = template && [...modules].sort().join(',') === [...template.modules].sort().join(',');
  const assignment = matches ? { templateId: template.id, templateRevision: template.revision } : { modules };
  void perform(event.submitter, async () => {
    const saved = await saveAccess(form, userId, () => api(`${usersPath}/${userId}/module-permissions`,
      { method: 'PUT', body: { ...assignment, mode }, revision }), '员工模块权限已保存。');
    if (selected?.userId === userId) {
      selectedPermission = saved;
      drawModuleTemplates(saved.templateId ?? '');
      drawModuleOptions(saved.personalModules);
    }
    if (userId === session?.userId) {
      const profile = await api('/api/v1/me');
      activeModules = new Set(profile.modules);
      updateAccountOnboarding();
      await loadAdminConfigurationOptions();
      const shownUser = selected?.userId;
      if (!shownUser) return;
      const detail = await api(`${usersPath}/${shownUser}`);
      if (selected?.userId !== shownUser) return;
      selected = { ...selected, sourceLinks: detail.sourceLinks, spaceRoles: detail.spaceRoles };
      $('edit-user').hidden = !activeModules.has('accounts');
      $('source-links').hidden = !activeModules.has('source_identities');
      $('space-role-config').hidden = !activeModules.has('space_roles');
      if (activeModules.has('source_identities')) renderSourceLinks();
      if (activeModules.has('space_roles')) renderSpaceRoles();
    }
  });
});

setupRoles({ api, perform, notice, onChange: () => { $('module-form').hidden = true; } });

function showEmployeeList() {
  clearCredential();
  $('employee-list').hidden = false;
  $('employee-detail').hidden = true;
  $('employee-filter').elements.q.focus();
}

$('employee-back').addEventListener('click', showEmployeeList);
function selectUser(user) {
  clearCredential();
  accessFeedback($('module-form'), '');
  accessFeedback($('configure-spaces'), '');
  const previous = selected?.userId === user.userId ? selected : null;
  selected = { ...user, sourceLinks: user.sourceLinks ?? previous?.sourceLinks ?? [],
    spaceRoles: user.spaceRoles ?? previous?.spaceRoles ?? [],
    dingTalkLogin: Object.hasOwn(user, 'dingTalkLogin') ? user.dingTalkLogin : previous?.dingTalkLogin };
  accountUi.setState({ employeeId: user.userId });
  $('employee-list').hidden = true;
  $('employee-detail').hidden = false;
  $('employee-detail-name').textContent = user.displayName + '的账号设置';
  $('edit-user').reset();
  $('edit-user').hidden = !activeModules.has('accounts');
  $('edit-heading').textContent = '基本信息 · ' + states[user.status];
  $('edit-user').elements.displayName.value = user.displayName;
  const issue = $('issue-token');
  issue.hidden = user.status === 'DISABLED' || user.loginMethod === 'DINGTALK' || !loginOptions.password;
  issue.value = user.status === 'ACTIVE' ? 'RESET' : 'ACTIVATE';
  issue.textContent = issue.value === 'RESET' ? '重置密码' : '签发激活凭据';
  const change = $('change-state');
  change.hidden = !user.loginName;
  change.value = user.status === 'DISABLED' ? 'ACTIVE' : 'DISABLED';
  change.textContent = change.value === 'ACTIVE' ? '重新启用' : '停用';
  const loginBinding = $('bind-dingtalk-login');
  loginBinding.reset();
  loginBinding.hidden = !loginOptions.dingtalkScan || !activeModules.has('accounts');
  loginBinding.elements.externalUserId.value = selected.dingTalkLogin?.externalUserId ?? '';
  const loginBadge = $('dingtalk-login-status');
  loginBadge.textContent = selected.dingTalkLogin ? '已开通扫码登录' : '尚未绑定';
  loginBadge.dataset.tone = selected.dingTalkLogin ? 'ok' : 'muted';
  const verifiedNote = $('dingtalk-login-verified');
  if (selected.dingTalkLogin?.verifiedAt) {
    const parsed = new Date(selected.dingTalkLogin.verifiedAt);
    verifiedNote.textContent = '最近核验时间：' + (Number.isNaN(parsed.valueOf()) ? selected.dingTalkLogin.verifiedAt : parsed.toLocaleString('zh-CN', { hour12: false }));
    verifiedNote.hidden = false;
  } else {
    verifiedNote.textContent = '';
    verifiedNote.hidden = true;
  }
  $('revoke-dingtalk-login').hidden = !selected.dingTalkLogin;
  if (activeModules.has('source_identities')) renderSourceLinks();
  if (activeModules.has('space_roles')) renderSpaceRoles();
  $('module-heading').textContent = `${selected.displayName}的模块权限`;
  $('module-config').hidden = false;
  $('module-form').hidden = true;
  selectedPermission = null;
}

async function loadAdminOptions(path) {
  const entries = [];
  let cursor;
  do {
    const params = new URLSearchParams({ limit: '100' });
    if (cursor) params.set('cursor', cursor);
    const data = await api(`${path}?${params}`);
    entries.push(...data.items);
    cursor = data.nextCursor;
  } while (cursor);
  return entries;
}

async function loadAdminConfigurationOptions() {
  [sources, adminSpaces] = await Promise.all([
    activeModules.has('source_identities') ? loadAdminOptions(sourcesPath) : [],
    activeModules.has('space_roles') ? loadAdminOptions(adminSpacesPath) : [],
  ]);
}

function renderSpaceRoles() {
  const form = $('configure-spaces');
  const active = adminSpaces.filter((space) => space.active).sort((a, b) => a.code.localeCompare(b.code));
  const existing = new Map(selected.spaceRoles.map(({ spaceId, role }) => [spaceId, role]));
  $('space-role-config').hidden = false;
  $('space-role-heading').textContent = `${selected.displayName}的空间角色`;
  const fields = $('space-role-rows');
  fields.replaceChildren();
  for (const space of active) {
    const field = document.createElement('label');
    const select = document.createElement('select');
    select.className = 'form-select';
    select.dataset.spaceId = space.id;
    select.add(new Option('无权限', ''));
    for (const [role, label] of Object.entries(roles)) select.add(new Option(label, role));
    const role = existing.get(space.id);
    select.value = role === 'EDITOR' ? 'VIEWER' : role || '';
    field.append(space.name, select);
    fields.append(field);
  }
  form.hidden = selected.status === 'DISABLED' || !active.length;
  const empty = $('space-config-empty');
  empty.hidden = !form.hidden;
  empty.textContent = selected.status === 'DISABLED' ? '请先启用账号。' : '暂无可配置的空间。';
}

function renderSourceLinks() {
  const user = selected;
  const rows = $('source-link-rows');
  rows.replaceChildren();
  $('source-links').hidden = false;
  const form = $('bind-source');
  form.reset();
  const activeSources = sources.filter(({ state }) => state === 'ACTIVE');
  form.elements.connectionId.replaceChildren(new Option('选择平台和租户', ''));
  for (const source of activeSources) {
    form.elements.connectionId.add(new Option(`${providers[source.provider]} · ${source.providerTenantKey}`, source.id));
  }
  form.hidden = user.status !== 'ACTIVE' || activeSources.length === 0;
  const reason = $('source-link-unavailable');
  reason.hidden = !form.hidden;
  reason.textContent = user.status !== 'ACTIVE' ? '账号激活后可绑定来源。' : '暂无可绑定的来源连接。';
  $('source-link-empty').hidden = user.sourceLinks.length > 0;
  for (const link of user.sourceLinks) {
    const row = document.createElement('li');
    const detail = document.createElement('span');
    detail.textContent = `${providers[link.provider]} · ${link.providerTenantKey} · ${link.externalUserKey} · ${linkStates[link.state]}`;
    row.append(detail);
    if (link.state !== 'REVOKED') {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'quiet';
      button.textContent = '撤销绑定';
      button.addEventListener('click', () => void perform(button, () => saveSourceLink(user.userId, link, 'REVOKED')));
      row.append(button);
    }
    rows.append(row);
  }
}

async function saveSourceLink(userId, link, state) {
  const { connectionId, provider, providerTenantKey, externalUserKey, verificationRef } = link;
  const body = { provider, providerTenantKey, externalUserKey, verificationRef, state, userId };
  await api(`${sourcesPath}/${connectionId}/user-links`, { method: 'PUT', body });
  const user = await api(`${usersPath}/${userId}`);
  if (selected?.userId === userId) selectUser(user);
}

let listRequest = 0;
let employeeQuery = new URLSearchParams();

async function loadUsers(append = false) {
  const version = ++listRequest;
  const params = new URLSearchParams(employeeQuery);
  params.set('limit', '24');
  if (append && nextCursor) params.set('cursor', nextCursor);
  if (!append) {
    nextCursor = null;
    $('more-users').hidden = true;
    $('employee-empty').hidden = true;
  }
  const data = await api(usersPath + '?' + params);
  if (version !== listRequest) return;
  nextCursor = data.nextCursor;
  if (!append) $('user-rows').replaceChildren();
  for (const user of data.items) {
    const row = $('user-rows').insertRow();
    row.insertCell().textContent = user.displayName;
    row.insertCell().textContent = user.loginName || '—';
    row.insertCell().textContent = user.loginName ? (user.loginMethod === 'DINGTALK' ? '钉钉扫码' : '账号密码') : '—';
    row.insertCell().textContent = user.roleNames.join('、') || '—';
    const status = document.createElement('span');
    status.className = 'identity-badge';
    status.dataset.tone = user.status === 'ACTIVE' ? 'ok' : 'muted';
    status.textContent = states[user.status];
    row.insertCell().append(status);
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'admin-row-action';
    button.textContent = '账号设置';
    button.setAttribute('aria-label', '设置账号 ' + user.displayName);
    button.dataset.userId = user.userId;
    button.addEventListener('click', () => perform(button, async () => {
      const path = `${usersPath}/${user.userId}`;
      const request = accountUi.getState().selectionRequest + 1;
      accountUi.setState({ selectionRequest: request });
      const [account, identity] = await Promise.all([
        api(path), loginOptions.dingtalkScan && activeModules.has('accounts') ? api(`${path}/dingtalk-login`) : null,
      ]);
      if (accountUi.getState().selectionRequest !== request) return;
      selectUser({ ...account, ...identity });
      $('employee-back').focus();
    }));
    row.insertCell().append(button);
  }
  $('employee-empty').hidden = $('user-rows').rows.length > 0;
  $('more-users').hidden = !nextCursor;
}

function filterEmployees() {
  const form = $('employee-filter');
  employeeQuery = new URLSearchParams();
  if (form.elements.q.value.trim()) employeeQuery.set('q', form.elements.q.value.trim());
  if (form.elements.status.value) employeeQuery.set('status', form.elements.status.value);
  return loadUsers();
}

$('employee-filter').addEventListener('submit', (event) => {
  event.preventDefault();
  void perform(event.submitter, filterEmployees);
});
$('employee-filter').addEventListener('reset', () => queueMicrotask(() =>
  void perform($('employee-filter').querySelector('[type="reset"]'), filterEmployees)));
$('account-detail-tab').addEventListener('shown.bs.tab', () => {
  if (!$('employee-list').hidden) void perform($('account-detail-tab'), () => loadUsers());
});
$('account-detail-tab').addEventListener('hidden.bs.tab', () => {
  accountUi.setState(({ selectionRequest }) => ({ selectionRequest: selectionRequest + 1 }));
});

async function showSession() {
  $('guest').hidden = true;
  const profile = await api('/api/v1/me');
  activeModules = new Set(profile.modules);
  if (citationItem) {
    await showCitation();
    return;
  }
  if (adminPage && session.systemAdmin) {
    $('admin-users').hidden = false;
    updateAccountOnboarding();
    await loadAdminConfigurationOptions();
    await loadUsers();
    return;
  }
  $('profile-name').textContent = session.displayName;
  $('profile-avatar').textContent = Array.from(session.displayName)[0] || '';
  $('profile-role').textContent = session.systemAdmin ? '系统管理员' : '员工';
  $('profile').hidden = false;
  $('profile-personal').hidden = !activeModules.has('personal');
  $('manage-users').hidden = !session.systemAdmin;
  const { spaces } = profile;
  $('profile-operations').hidden = !(session.systemAdmin || spaces.some((space) => space.role === 'SPACE_ADMIN'))
    || !(activeModules.has('source_tasks') || activeModules.has('source_acl')
      || (session.systemAdmin && activeModules.has('source_config')));
  renderProfileSpaces(spaces);
  if (adminPage) notice('当前账号没有系统管理权限。');
}

async function showCitation() {
  const itemPath = `/api/v1/items/${citationItem}`;
  const requested = query.get('versionId');
  if (requested !== null && !/^[a-f0-9-]{36}$/i.test(requested)) throw new Error('版本链接无效。');
  const action = query.get('action');
  if (!activeModules.has('browse') && requested && ['preview', 'download'].includes(action)) {
    citationVersionPath = `${itemPath}/versions/${requested}`;
    const preview = action === 'preview';
    $('citation-title').textContent = preview ? '资料预览' : '资料下载';
    $('citation-version').hidden = true;
    $('citation-excerpt').hidden = true;
    $('citation-preview').hidden = !preview;
    const download = $('citation-download');
    download.hidden = preview;
    if (preview) await refreshCitationPreview();
    else {
      const path = `${citationVersionPath}/download`;
      await requestApi(publicPath(path), { method: 'HEAD' });
      download.href = publicPath(path);
    }
    $('citation').hidden = false;
    return;
  }
  const item = await api(itemPath);
  const versionId = requested ?? item.defaultVersionId;
  citationVersionPath = versionId ? `${itemPath}/versions/${versionId}` : null;
  const version = citationVersionPath ? await api(citationVersionPath) : null;
  const ordinal = query.get('ordinal');
  const canPreview = activeModules.has('preview') && version?.actions.includes('PREVIEW');
  const excerpt = canPreview && /^\d{1,10}$/.test(ordinal)
    ? await api(`${citationVersionPath}/excerpts/${ordinal}`) : null;
  $('citation-title').textContent = item.title;
  $('citation-version').textContent = version ? `版本 ${version.versionNo}` : '';
  $('citation-version').hidden = !version;
  $('citation-excerpt').textContent = excerpt?.text ?? '';
  $('citation-excerpt').hidden = !excerpt;
  $('citation-preview').hidden = !canPreview;
  const download = $('citation-download');
  download.hidden = !activeModules.has('download') || !version?.actions.includes('DOWNLOAD');
  if (!download.hidden) download.href = publicPath(`${citationVersionPath}/download`);
  $('citation').hidden = false;
}

async function refreshCitationPreview() {
  const result = await api(`${citationVersionPath}/preview`);
  const link = $('citation-asset');
  link.hidden = result.state !== 'READY';
  if (!link.hidden) link.href = result.path;
  else notice(result.state === 'PENDING' ? '预览正在生成，请稍后重试。' : `无法预览 · ${result.errorCode}`);
}

$('citation-preview').addEventListener('click', (event) => void perform(event.currentTarget, refreshCitationPreview));

function showProfileSpaces() {
  directory = null;
  directoryRequest += 1;
  $('space-directory').hidden = true;
  $('my-spaces').hidden = false;
}

function renderProfileSpaces(spaces) {
  showProfileSpaces();
  $('no-profile-spaces').hidden = !!spaces.length;
  const rows = $('profile-space-rows');
  rows.replaceChildren();
  for (const space of spaces) {
    const row = document.createElement('li');
    const button = document.createElement('button');
    const name = document.createElement('span');
    const role = document.createElement('small');
    button.type = 'button';
    button.className = 'list-group-item list-group-item-action';
    button.dataset.spaceId = space.id;
    name.textContent = space.name;
    role.textContent = roles[space.role] ?? space.role;
    role.className = 'identity-badge';
    role.dataset.tone = space.role === 'SPACE_ADMIN' ? 'manage' : 'muted';
    button.append(icon('building'), name, role, icon('right'));
    button.addEventListener('click', () => void perform(button, () => loadDirectory(space, [])));
    row.append(button);
    rows.append(row);
  }
}

async function loadDirectory(space, trail, cursor = null) {
  const request = ++directoryRequest;
  const params = new URLSearchParams({ limit: '24' });
  const parent = trail.at(-1);
  if (parent) params.set('parentId', parent.id);
  if (cursor) params.set('cursor', cursor);
  let data;
  try {
    data = await api(`/api/v1/spaces/${space.id}/items?${params}`);
  } catch (error) {
    if (request === directoryRequest && error.status === 404) renderProfileSpaces((await api('/api/v1/me')).spaces);
    throw error;
  }
  if (request !== directoryRequest) return;
  const rows = $('directory-rows');
  if (!cursor) rows.replaceChildren();
  for (const item of data.items) {
    const row = document.createElement('li');
    const control = document.createElement(item.kind === 'FOLDER' ? 'button' : 'span');
    control.textContent = item.title;
    if (item.kind === 'FOLDER') {
      control.type = 'button';
      control.className = 'quiet';
      control.addEventListener('click', () => void perform(control, () => loadDirectory(space, [...trail, item])));
    }
    row.append(control);
    rows.append(row);
  }
  directory = { space, trail, cursor: data.nextCursor };
  const heading = $('directory-heading');
  heading.textContent = parent?.title || space.name;
  const workspaceQuery = new URLSearchParams({ spaceId: space.id });
  if (parent) workspaceQuery.set('itemId', parent.id);
  $('directory-workspace').href = publicPath(`/kb/workspace?${workspaceQuery}`);
  $('directory-back-label').textContent = trail.length ? '返回上级' : '空间权限';
  $('my-spaces').hidden = true;
  $('space-directory').hidden = false;
  $('directory-more').parentElement.hidden = !data.nextCursor;
  $('directory-empty').hidden = !!rows.childElementCount;
  if (!cursor || !data.nextCursor) heading.focus();
}

$('show-enrollment').addEventListener('click', () => { notice(); showEnrollment(true); });
$('show-login').addEventListener('click', () => { notice(); $('enrollment').reset(); showEnrollment(false); });

for (const id of ['scan-login-link', 'scan-login-current']) {
  $(id).addEventListener('click', event => {
    const link = event.currentTarget;
    const start = new URL(link.href);
    if (link.target === '_blank' || start.origin !== location.origin) return;
    const target = start.searchParams.get('returnTo');
    if (target !== '/kb/dingtalk' && target === savedWorkspace()) sessionStorage.removeItem('kb-workspace-return');
  });
}
$('sign-in').addEventListener('submit', (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  void perform(event.submitter, async () => {
    const body = Object.fromEntries(new FormData(form));
    form.reset();
    session = await api(`${sessionPath}/login`, { method: 'POST', body });
    if (!continueLogin()) await showSession();
  });
});
$('enrollment').addEventListener('submit', (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  void perform(event.submitter, async () => {
    const body = Object.fromEntries(new FormData(form));
    form.reset();
    await api(`${sessionPath}/enrollment/complete`, { method: 'POST', body });
    showEnrollment(false);
    notice('密码已设置，请登录。');
  });
});
$('more-users').addEventListener('click', (event) => void perform(event.currentTarget, () => loadUsers(true)));
$('directory-back').addEventListener('click', (event) => {
  const { space, trail } = directory;
  if (trail.length) {
    void perform(event.currentTarget, () => loadDirectory(space, trail.slice(0, -1)));
    return;
  }
  showProfileSpaces();
  $('profile-space-rows').querySelector(`button[data-space-id="${CSS.escape(space.id)}"]`)?.focus();
});
$('directory-more').addEventListener('click', (event) =>
  void perform(event.currentTarget, () => loadDirectory(directory.space, directory.trail, directory.cursor)));

function employeeStatus(message = '') {
  const status = $('dingtalk-employee-status');
  if (!status) return;
  status.textContent = message;
  status.hidden = !message;
}

function pickerMessage(list, message) {
  if (!list) return;
  const row = document.createElement('li');
  row.className = 'picker-empty';
  row.textContent = message;
  list.replaceChildren(row);
}

function showDepartmentPath(trail) {
  const path = $('dingtalk-department-path');
  path.replaceChildren();
  trail.forEach(({ name }, index) => {
    const current = index === trail.length - 1;
    const item = document.createElement(current ? 'span' : 'button');
    item.textContent = name;
    if (current) item.setAttribute('aria-current', 'page');
    else {
      item.type = 'button';
      item.addEventListener('click', () => openDepartment(trail.slice(0, index + 1)));
    }
    path.append(item);
  });
}

function resetDepartment(trail) {
  // 每次进入、返回或退出通讯录，都使上一个部门尚未返回的请求失效。
  departmentVersion += 1;
  departmentTrail = trail;
  childDepartments = [];
  departmentEmployees.clear();
  employeeNextCursor = null;
  loadingEmployees = false;
  $('dingtalk-directory-open').textContent = trail.length ? '刷新本部门' : '浏览钉钉通讯录';
  $('dingtalk-department-browser').hidden = !trail.length;
  showDepartmentPath(trail);
  $('dingtalk-department-back').hidden = trail.length < 2;
  $('dingtalk-department-query').value = '';
  $('dingtalk-department-query').disabled = true;
  $('dingtalk-employee-query').value = '';
  $('dingtalk-employee-query').disabled = true;
  $('dingtalk-employee-more').hidden = true;
  $('dingtalk-employee-count').textContent = '';
  $('dingtalk-employee-password').value = '';
  $('dingtalk-password-field').hidden = !loginOptions.password;
  clearDirectoryCredential();
  pickerMessage($('dingtalk-department-select'), '正在读取子部门…');
  pickerMessage($('dingtalk-employee-select'), '正在读取直属员工…');
  $('dingtalk-department-select').scrollTop = 0;
  $('dingtalk-employee-select').scrollTop = 0;
  updateEmployeeSelection();
  employeeStatus();
}

function chooseOnboarding(manual) {
  $('manual-onboarding').hidden = !manual;
  $('dingtalk-onboarding').hidden = manual;
  $('onboard-manual').setAttribute('aria-pressed', String(manual));
  $('onboard-directory').setAttribute('aria-pressed', String(!manual));
}
$('onboard-manual').addEventListener('click', () => chooseOnboarding(true));
$('onboard-directory').addEventListener('click', () => chooseOnboarding(false));

function updateAccountOnboarding() {
  const canCreate = adminPage && session?.systemAdmin && activeModules.has('accounts');
  const manual = !loginOptions.dingtalkScan || (!$('account-onboarding').hidden && !$('manual-onboarding').hidden);
  $('account-onboarding').hidden = !canCreate;
  $('account-onboarding-tab').hidden = !canCreate;
  $('onboarding-methods').hidden = !loginOptions.dingtalkScan;
  if (!canCreate && $('account-onboarding-tab').classList.contains('active')) {
    Tab.getOrCreateInstance($('account-detail-tab')).show();
  }
  chooseOnboarding(manual);
  if ($('dingtalk-onboarding').hidden) {
    resetEmployeeSearch();
    $('dingtalk-search-name').value = '';
    resetDepartment([]);
  }
  $('dingtalk-password-field').hidden = !loginOptions.password;
}

function drawChildDepartments() {
  const list = $('dingtalk-department-select');
  const query = $('dingtalk-department-query').value.trim().toLocaleLowerCase();
  list.replaceChildren();
  for (const child of childDepartments) {
    if (!child.name.toLocaleLowerCase().includes(query)) continue;
    const row = document.createElement('li');
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'picker-department';
    button.textContent = child.name;
    button.addEventListener('click', () => openDepartment([...departmentTrail, child]));
    row.append(button);
    list.append(row);
  }
  if (!list.childElementCount) pickerMessage(list, query ? '没有匹配的子部门' : '当前部门没有子部门');
}

function employeeInBrowser() {
  const browser = $('dingtalk-department-browser');
  if (!browser) return null;
  const searching = browser.hidden;
  const list = $(searching ? 'dingtalk-search-results' : 'dingtalk-employee-select');
  const radio = list?.querySelector('input:checked');
  return radio && (searching ? searchEmployees : departmentEmployees).get(radio.value);
}

function updateEmployeeSelection() {
  const selection = $('dingtalk-employee-selection');
  if (!selection) return;
  const person = employeeInBrowser();
  const department = person?.departmentPaths?.[0];
  selection.textContent = person
    ? `已选：${person.displayName}${department ? ` · ${department}` : ''}`
    : '尚未选择员工';
  $('dingtalk-employee-create').disabled = !person || person.bound || loadingEmployees;
}

function drawDirectoryEmployees(list, employees, name = '') {
  const selectedId = list.querySelector('input:checked')?.value;
  const focusedId = list.contains(document.activeElement) ? document.activeElement.value : null;
  const names = new Set();
  const duplicates = new Set();
  for (const { displayName } of employees.values()) {
    if (names.has(displayName)) duplicates.add(displayName);
    names.add(displayName);
  }
  const rows = [];
  let restoreFocus;
  for (const person of employees.values()) {
    if (!person.displayName.toLocaleLowerCase().includes(name)) continue;
    // 同名时补充钉钉标识，避免混淆同一部门内的员工。
    const identifier = duplicates.has(person.displayName) ? ` · ${person.id}` : '';
    const row = document.createElement('li');
    const label = document.createElement('label');
    label.className = 'picker-person';
    const radio = Object.assign(document.createElement('input'), {
      type: 'radio', name: 'directoryEmployee', value: person.id,
      disabled: person.bound, checked: !person.bound && selectedId === person.id,
    });
    const details = document.createElement('span');
    details.className = 'picker-person-details';
    const title = document.createElement('span');
    title.className = 'picker-person-name';
    title.textContent = person.displayName + identifier;
    details.append(title);
    if (person.departmentPaths?.length) {
      const department = document.createElement('span');
      department.className = 'picker-person-department';
      department.textContent = person.departmentPaths.join('；');
      details.append(department);
    }
    label.append(radio, details);
    if (person.id === focusedId && !person.bound) restoreFocus = radio;
    if (person.bound) {
      const status = document.createElement('small');
      status.textContent = employeeAccountStates[person.accountState] || '已关联账号';
      label.append(status);
    }
    row.append(label);
    rows.push(row);
  }
  list.replaceChildren(...rows);
  // 自动翻页期间已聚焦的员工仍可用方向键继续选择。
  if (restoreFocus) restoreFocus.focus({ preventScroll: true });
  return rows.length;
}

function drawDepartmentEmployees() {
  const list = $('dingtalk-employee-select');
  const name = $('dingtalk-employee-query').value.trim().toLocaleLowerCase();
  if (!drawDirectoryEmployees(list, departmentEmployees, name)) {
    let message = name ? '已加载的员工中没有匹配结果' : '当前部门没有可显示的直属员工';
    if (employeeNextCursor !== null) message = loadingEmployees ? '正在读取其余员工…' : '已读取的员工中暂无匹配结果';
    pickerMessage(list, message);
  }
  updateEmployeeSelection();
}

function searchStatus(message = '') {
  const count = $('dingtalk-search-count');
  if (!count) return;
  count.textContent = message;
  count.hidden = !message;
}

function cancelEmployeeSearch() {
  searchVersion += 1;
  clearTimeout(searchTimer);
}

function resetEmployeeSearch() {
  cancelEmployeeSearch();
  searchNextOffset = null;
  searchIndexRevision = null;
  searchEmployees.clear();
  $('dingtalk-search-results').replaceChildren();
  $('dingtalk-search-more').hidden = true;
  searchStatus();
  updateEmployeeSelection();
}

function drawSearchEmployees() {
  drawDirectoryEmployees($('dingtalk-search-results'), searchEmployees);
  updateEmployeeSelection();
}

async function readEmployeeSearch(name, version, offset = 0, attempts = 0) {
  const more = $('dingtalk-search-more');
  more.hidden = true;
  try {
    const result = await api(`${directoryApi}/search`, {
      method: 'POST', body: { name, offset, indexRevision: searchIndexRevision },
    });
    if (version !== searchVersion) return;
    if (result.pending) {
      if (attempts >= 120) {
        searchStatus('通讯录仍在准备，稍后可再次点击搜索。');
        return;
      }
      searchStatus('正在准备钉钉通讯录，完成后自动显示结果…');
      searchTimer = setTimeout(() => void readEmployeeSearch(name, version, offset, attempts + 1), 2000);
      return;
    }
    if (offset && result.offset === 0) {
      // 查询期间通讯录已重建，用新索引的第一页替换旧结果和选择。
      searchEmployees.clear();
      $('dingtalk-search-results').replaceChildren();
      $('dingtalk-employee-password').value = '';
    }
    for (const person of result.items) searchEmployees.set(person.id, person);
    searchIndexRevision = result.indexRevision;
    searchNextOffset = result.nextOffset;
    more.hidden = searchNextOffset === null;
    drawSearchEmployees();
    searchStatus(result.total > searchEmployees.size
      ? `找到 ${result.total} 人，已显示 ${searchEmployees.size} 人。`
      : result.total ? `找到 ${result.total} 人` : '钉钉应用可见的通讯录中没有匹配的员工。');
  } catch (error) {
    if (version !== searchVersion) return;
    if (error.status === 401) return showFailure(error);
    more.hidden = searchNextOffset === null;
    searchStatus(`${error.message}${error.traceId ? ` · 追踪号 ${error.traceId}` : ''}`);
  }
}

function startEmployeeSearch() {
  const input = $('dingtalk-search-name');
  const name = input.value.trim();
  resetEmployeeSearch();
  resetDepartment([]);
  if (!name) {
    searchStatus('请输入员工姓名。');
    input.focus();
    return;
  }
  searchStatus('正在搜索员工…');
  void readEmployeeSearch(name, searchVersion);
}

function directoryError(error) {
  if (error.status === 401) showFailure(error);
  else employeeStatus(`${error.message}${error.traceId ? ` · 追踪号 ${error.traceId}` : ''}`);
}

async function readDepartmentEmployees(departmentId, cursor, version) {
  if (loadingEmployees) return;
  const count = $('dingtalk-employee-count');
  const retry = $('dingtalk-employee-more');
  loadingEmployees = true;
  retry.hidden = true;
  count.textContent = `已加载 ${departmentEmployees.size} 人，正在读取…`;
  updateEmployeeSelection();
  try {
    // 串行使用钉钉返回的游标；首批先展示。切换部门或刷新后，旧请求不再追加下一页。
    do {
      employeeNextCursor = cursor;
      const page = await api(`${directoryApi}/employees?${new URLSearchParams({ departmentId, cursor })}`);
      if (version !== departmentVersion) return;
      for (const person of page.items) {
        // 某人可能重复出现在连续两页，保留原有的开户幂等键。
        departmentEmployees.set(person.id, { ...departmentEmployees.get(person.id), ...person, departmentId });
      }
      cursor = page.nextCursor;
      employeeNextCursor = cursor;
      $('dingtalk-employee-query').disabled = !departmentEmployees.size;
      drawDepartmentEmployees();
      count.textContent = cursor === null ? `共 ${departmentEmployees.size} 人` : `已加载 ${departmentEmployees.size} 人，正在读取…`;
    } while (cursor !== null);
  } catch (error) {
    if (version !== departmentVersion) return;
    if (error.status === 401) return showFailure(error);
    // 保留之前成功的页和选择，只重试失败页的游标。错误详情显示在员工栏。
    count.textContent = `已加载 ${departmentEmployees.size} 人，读取失败：${error.message}${error.traceId ? ` · 追踪号 ${error.traceId}` : ''}`;
    retry.hidden = false;
    if (!departmentEmployees.size) pickerMessage($('dingtalk-employee-select'), '读取直属员工失败，可重试');
  } finally {
    if (version === departmentVersion) {
      loadingEmployees = false;
      updateEmployeeSelection();
    }
  }
}

async function openDepartment(trail) {
  resetDepartment(trail);
  const version = departmentVersion;
  const { id } = trail.at(-1);
  // 部门导航与员工分页独立显示，可在员工尚未读完时进入其他部门。
  void readDepartmentEmployees(id, 0, version);
  try {
    const children = await api(`${directoryApi}/departments?${new URLSearchParams({ parentId: id })}`);
    if (version !== departmentVersion) return;
    childDepartments = children.items;
    $('dingtalk-department-query').disabled = !childDepartments.length;
    drawChildDepartments();
  } catch (error) {
    if (version !== departmentVersion) return;
    pickerMessage($('dingtalk-department-select'), '读取子部门失败，可刷新重试');
    directoryError(error);
  }
}

$('dingtalk-directory-open').addEventListener('click', () => {
  resetEmployeeSearch();
  $('dingtalk-search-name').value = '';
  void openDepartment(departmentTrail.length ? departmentTrail : [enterpriseRoot]);
});
$('dingtalk-search').addEventListener('click', startEmployeeSearch);
$('dingtalk-search-more').addEventListener('click', () => {
  if (searchNextOffset !== null) {
    searchStatus('正在加载更多员工…');
    void readEmployeeSearch($('dingtalk-search-name').value.trim(), searchVersion, searchNextOffset);
  }
});
$('dingtalk-search-name').addEventListener('input', resetEmployeeSearch);
$('dingtalk-search-name').addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    startEmployeeSearch();
  }
});
$('dingtalk-department-back').addEventListener('click', () => {
  if (departmentTrail.length > 1) void openDepartment(departmentTrail.slice(0, -1));
});
$('dingtalk-department-query').addEventListener('input', drawChildDepartments);
$('dingtalk-employee-query').addEventListener('input', drawDepartmentEmployees);
$('dingtalk-employee-create-form').addEventListener('keydown', (event) => {
  // 从密码框按回车不会越过独立的开户确认按钮。
  if (event.key === 'Enter' && event.target instanceof HTMLInputElement) event.preventDefault();
});
$('dingtalk-employee-more').addEventListener('click', () => {
  if (!loadingEmployees && employeeNextCursor !== null) {
    void readDepartmentEmployees(departmentTrail.at(-1).id, employeeNextCursor, departmentVersion);
  }
});
$('dingtalk-employee-select').addEventListener('change', updateEmployeeSelection);
$('dingtalk-search-results').addEventListener('change', updateEmployeeSelection);
$('dingtalk-copy-credential').addEventListener('click', async () => {
  const loginName = $('dingtalk-created-login').value.trim();
  const initialPassword = $('dingtalk-created-password').value.trim();
  if (!loginName || !initialPassword) return;
  try {
    if (!navigator.clipboard?.writeText) throw new Error('当前浏览器不支持一键复制，请手动复制。');
    await navigator.clipboard.writeText(`登录名：${loginName}\n初始密码：${initialPassword}`);
    $('dingtalk-copy-credential').textContent = '已复制';
    setTimeout(() => { $('dingtalk-copy-credential').textContent = '复制账号密码'; }, 2000);
  } catch (error) {
    employeeStatus(error.message);
  }
});
$('dingtalk-employee-create-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const controls = $('dingtalk-employee-controls');
  const employee = employeeInBrowser();
  if (controls.disabled || $('dingtalk-employee-create').disabled || !employee || employee.bound) return;
  const customPassword = $('dingtalk-employee-password').value;
  if (customPassword && (customPassword.length < 8 || customPassword.length > 128)) {
    employeeStatus('手动填写的初始密码长度需在 8 到 128 个字符之间。');
    return;
  }
  const version = departmentVersion;
  // 同部门重试沿用该员工的幂等键；后端用两个钉钉标识复核员工仍属于所选部门。
  employee.requestKey ??= crypto.randomUUID();
  cancelEmployeeSearch();
  $('dingtalk-search-more').hidden = searchNextOffset === null;
  controls.disabled = true;
  clearDirectoryCredential();
  employeeStatus(`正在为 ${employee.displayName} 创建账号…`);
  try {
    const body = { departmentId: employee.departmentId, externalUserId: employee.id };
    if (customPassword) body.initialPassword = customPassword;
    const user = await api(`${usersPath}/from-dingtalk`, {
      method: 'POST', body,
      idempotencyKey: employee.requestKey,
    });
    if (version !== departmentVersion) return;
    $('dingtalk-employee-password').value = '';
    employee.bound = true;
    employee.accountState = 'SCAN_ENABLED';
    if (departmentTrail.length) drawDepartmentEmployees();
    else drawSearchEmployees();
    const accountName = user.loginName ? `登录名：${user.loginName}。` : '';
    if (user.initialPassword) {
      $('dingtalk-created-login').value = user.loginName || '';
      $('dingtalk-created-password').value = user.initialPassword;
      $('dingtalk-created-credential').hidden = false;
      employeeStatus(`已为 ${user.displayName} 开户并生成初始密码。${accountName}账号同时支持密码登录与钉钉扫码登录。`);
    } else {
      employeeStatus(`已为 ${user.displayName} 开户。${accountName}员工用钉钉扫码登录，无需密码。`);
    }
    selectUser(user);
    // 创建已成功；员工列表刷新失败时单独提示，以免误导管理员重复提交。
    try { await loadUsers(); } catch (error) { showFailure(error); }
  } catch (error) {
    if (version === departmentVersion) directoryError(error);
  } finally {
    controls.disabled = false;
  }
});

$('create-user').addEventListener('submit', (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  void perform(event.submitter, async () => {
    const body = Object.fromEntries(new FormData(form));
    if (!body.existingUserId.trim()) delete body.existingUserId;
    const user = await api(usersPath, { method: 'POST', body });
    form.reset();
    selectUser(user);
    Tab.getOrCreateInstance($('account-detail-tab')).show();
    await loadUsers();
  });
});
$('edit-user').addEventListener('submit', (event) => {
  event.preventDefault();
  const { value } = event.submitter;
  const form = new FormData(event.currentTarget);
  void perform(event.submitter, async () => {
    clearCredential();
    const path = `${usersPath}/${selected.userId}`;
    const revision = selected.revision;
    if (value === 'ACTIVATE' || value === 'RESET') {
      const data = await api(`${path}/enrollment`, { method: 'POST', body: { kind: value }, revision });
      selectUser(data);
      if (data.token) {
        $('issued-token').value = data.token;
        $('issued-expiry').textContent = `有效期至 ${new Date(data.expiresAt).toLocaleString()}`;
        $('issued-credential').hidden = false;
      }
    } else {
      const body = value === 'SAVE' ? { displayName: form.get('displayName') } : { status: value };
      const user = await api(path, { method: 'PATCH', body, revision });
      selectUser(user);
    }
    await loadUsers();
  });
});
$('bind-source').addEventListener('submit', (event) => {
  event.preventDefault();
  const userId = selected.userId;
  const { connectionId, externalUserKey, verificationRef } = Object.fromEntries(new FormData(event.currentTarget));
  const source = sources.find(({ id }) => id === connectionId);
  if (!source) return notice('请先选择平台和租户。');
  void perform(event.submitter, () => saveSourceLink(userId, { connectionId, provider: source.provider,
    providerTenantKey: source.providerTenantKey, externalUserKey, verificationRef }, 'VERIFIED'));
});
$('bind-dingtalk-login').addEventListener('submit', (event) => {
  event.preventDefault();
  const { userId, revision } = selected;
  const { externalUserId } = Object.fromEntries(new FormData(event.currentTarget));
  const action = event.submitter.value;
  if (action === 'BIND' && !externalUserId.trim()) return notice('请填写钉钉企业员工 ID。');
  const body = action === 'BIND' ? { action, externalUserId } : { action };
  void perform(event.submitter, async () => {
    const account = await api(`${usersPath}/${userId}/dingtalk-login`, { method: 'POST', body, revision });
    if (selected?.userId === userId) selectUser(account);
    notice(action === 'BIND' ? '钉钉登录绑定已保存。' : '钉钉登录绑定已撤销。');
    await loadUsers();
  });
});
$('configure-spaces').addEventListener('submit', (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const { userId, revision } = selected;
  const chosen = Array.from(form.querySelectorAll('[data-space-id]')).filter(({ value }) => value)
    .map((field) => ({ spaceId: field.dataset.spaceId, role: field.value }));
  void perform(event.submitter, async () => {
    const data = await saveAccess(form, userId, () => api(`${usersPath}/${userId}/space-roles`,
      { method: 'PUT', body: { roles: chosen }, revision }), '空间角色已保存。');
    if (selected?.userId === userId) {
      selected = { ...selected, revision: data.revision, spaceRoles: data.roles };
      renderSpaceRoles();
    }
  });
});
const viewAbort = new AbortController();
function releaseView() {
  clearTimeout(searchTimer);
  clearCredential();
  clearDirectoryCredential();
  if (citationItem && $('citation')) $('citation').hidden = true;
}
window.addEventListener('pagehide', releaseView, { signal: viewAbort.signal });
window.addEventListener('pageshow', (event) => {
  if (citationItem && event.persisted) location.reload();
}, { signal: viewAbort.signal });
window.addEventListener('kb:viewhide', () => {
  disposed = true;
  releaseView();
  viewAbort.abort();
}, { signal: viewAbort.signal });

async function boot() {
  try {
    loginOptions = await api(`${sessionPath}/login-options`);
    if (disposed) return;
    configureScanLogin();
    showEnrollment(false);
    session = await api(sessionPath);
    if (disposed) return;
    if (agentContinue || sessionStorage.getItem('kb-workspace-return')) {
      if (continueLogin()) return;
    }
    await showSession();
  } catch (error) {
    if (disposed) return;
    if (error.status === 401) $('guest').hidden = false;
    else showFailure(error);
  }
}

for (const slot of document.querySelectorAll('[data-icon]')) slot.replaceWith(icon(slot.dataset.icon));
void boot();
