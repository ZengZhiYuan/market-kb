'use strict';

const $ = (id) => document.getElementById(id);
const sessionPath = '/api/v1/session';
const usersPath = '/api/v1/admin/users';
const sourcesPath = '/api/v1/admin/sources';
const adminSpacesPath = '/api/v1/admin/spaces';
const moduleChoicesPath = '/api/v1/admin/module-permissions';
const moduleTemplatesPath = '/api/v1/admin/module-templates';
const adminPage = location.pathname === '/kb/admin/users';
const query = new URLSearchParams(location.search);
const citationItem = /^\/kb\/items\/([a-f0-9-]{36})$/i.exec(location.pathname)?.[1];
const workbuddyResume = query.get('workbuddyResume');
const codexResume = query.get('codexResume');
const agentResume = codexResume ?? workbuddyResume;
const agentContinue = location.pathname === '/kb/login' && /^[A-Za-z0-9_-]{43}$/.test(agentResume)
  ? `${codexResume === null ? '/oauth' : '/codex/oauth'}/continue?resume=${agentResume}`
  : null;
const states = { ACTIVE: '有效', PENDING: '待激活', DISABLED: '已停用' };
const providers = { DINGTALK: '钉钉', DINGTALK_MEETING: '钉钉会议', FEISHU: '飞书', FEISHU_MEETING: '飞书会议', WECOM: '企业微信', TENCENT_MEETING: '腾讯会议' };
const linkStates = { VERIFIED: '已核验', PENDING: '待核验', REVOKED: '已撤销' };
const roles = { VIEWER: '查看者', EDITOR: '编辑者', SPACE_ADMIN: '空间管理员' };
let sources = [];
let adminSpaces = [];
let session;
let selected;
let nextCursor;
let directory;
let directoryRequest = 0;
let citationVersionPath;
let activeModules = new Set();
let moduleChoices;
let selectedPermission;
let loginOptions = { dingtalkScan: false, password: true };

function notice(message = '') {
  $('notice').textContent = message;
  $('notice').hidden = !message;
}

async function api(path, { method = 'GET', body, revision } = {}) {
  const headers = new Headers();
  if (body) headers.set('Content-Type', 'application/json');
  if (method !== 'GET' && session) headers.set('X-CSRF-Token', session.csrfToken);
  if (method !== 'GET' && (path.startsWith(usersPath) || path.startsWith(sourcesPath) || path.startsWith(moduleTemplatesPath))) {
    headers.set('Idempotency-Key', crypto.randomUUID());
  }
  if (revision !== undefined) headers.set('If-Match', String(revision));
  const response = await fetch(path, { method, headers, body: body ? JSON.stringify(body) : undefined });
  if (response.status === 204) return;
  const payload = await response.json();
  if (!response.ok) {
    const error = new Error(payload.error?.message || '请求失败。');
    error.status = response.status;
    error.traceId = payload.traceId;
    throw error;
  }
  return payload.data;
}

function showFailure(error) {
  if (citationItem && [401, 403, 404, 503].includes(error.status)) $('citation').hidden = true;
  if (error.status === 401 && session) {
    session = null;
    selected = null;
    $('sign-out').hidden = true;
    $('profile').hidden = true;
    $('admin-users').hidden = true;
    clearCredential();
    directory = null;
    directoryRequest += 1;
    $('guest').hidden = false;
  }
  notice(`${error.message}${error.traceId ? ` · 追踪号 ${error.traceId}` : ''}`);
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
  $('sign-in').hidden = visible || !loginOptions.password;
  $('scan-login').hidden = visible || !loginOptions.dingtalkScan;
  $('enrollment').hidden = !visible;
  $('guest-heading').textContent = visible ? '设置密码' : '登录';
}

function scanReturnPath() {
  if (agentContinue) return agentContinue;
  if (location.pathname !== '/kb/login') return location.pathname + location.search;
  const workspace = sessionStorage.getItem('kb-workspace-return');
  return workspace?.startsWith('/kb/workspace?') ? workspace : '/kb/workspace';
}

function continueLogin() {
  if (agentContinue) {
    location.replace(agentContinue);
    return true;
  }
  if (location.pathname !== '/kb/login') return false;
  const workspace = sessionStorage.getItem('kb-workspace-return');
  sessionStorage.removeItem('kb-workspace-return');
  location.replace(workspace?.startsWith('/kb/workspace?') ? workspace : '/kb');
  return true;
}

function clearCredential() {
  $('issued-token').value = '';
  $('issued-credential').hidden = true;
}

function drawModuleOptions(modules) {
  const granted = new Set(modules);
  $('module-options').replaceChildren(...moduleChoices.modules.map(({ code, label }) => {
    const row = document.createElement('label');
    const checkbox = Object.assign(document.createElement('input'), { type: 'checkbox', name: 'module', value: code, checked: granted.has(code) });
    row.append(checkbox, label);
    return row;
  }));
}

function drawModuleTemplates(templateId = '') {
  $('module-template').replaceChildren(new Option('手动选择', ''), ...moduleChoices.templates.map(({ name, id }) => new Option(name, id)));
  $('module-template').value = templateId;
  const template = moduleChoices.templates.find(({ id }) => id === templateId);
  $('module-form').elements.templateName.value = template?.name ?? '';
  $('update-module-template').hidden = !template || template.builtIn;
}

function selectedModules() {
  return new FormData($('module-form')).getAll('module');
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
  drawModuleOptions(permissions.modules);
  $('module-form').hidden = false;
}));

$('module-template').addEventListener('change', (event) => {
  const template = moduleChoices.templates.find(({ id }) => id === event.currentTarget.value);
  drawModuleTemplates(template?.id);
  drawModuleOptions(template?.modules ?? selectedPermission.modules);
});

$('module-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const { userId, revision } = selectedPermission;
  const modules = selectedModules();
  const template = moduleChoices.templates.find(({ id }) => id === $('module-template').value);
  const matches = template && [...modules].sort().join(',') === [...template.modules].sort().join(',');
  const reason = event.currentTarget.elements.reason.value.trim();
  const assignment = matches ? { templateId: template.id, templateRevision: template.revision } : { modules };
  void perform(event.submitter, async () => {
    const saved = await api(`${usersPath}/${userId}/module-permissions`, { method: 'PUT', body: { ...assignment, reason }, revision });
    if (selected?.userId === userId) {
      selectedPermission = saved;
      drawModuleTemplates(saved.templateId ?? '');
      drawModuleOptions(saved.modules);
    }
    notice('员工模块权限已保存。');
    if (userId === session?.userId) {
      const profile = await api('/api/v1/me');
      activeModules = new Set(profile.modules);
      $('create-user').hidden = !activeModules.has('accounts');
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

for (const action of ['create', 'update']) {
  $(`${action}-module-template`).addEventListener('click', (event) => void perform(event.currentTarget, async () => {
    const { userId } = selected;
    const form = $('module-form');
    const name = form.elements.templateName.value.trim();
    const reason = form.elements.reason.value.trim();
    if (!name || !reason) throw new Error('填写模板名称和变更原因后保存。');
    const current = moduleChoices.templates.find(({ id }) => id === $('module-template').value);
    const options = { body: { name, reason, modules: selectedModules() } };
    const edit = action === 'update';
    const path = edit ? `${moduleTemplatesPath}/${current.id}` : moduleTemplatesPath;
    const saved = await api(path, { ...options, method: edit ? 'PUT' : 'POST', revision: edit ? current.revision : undefined });
    if (selected?.userId !== userId) return;
    moduleChoices.templates = [...moduleChoices.templates.filter(({ id }) => id !== saved.id), saved];
    drawModuleTemplates(saved.id);
    notice('权限模板已保存。');
  }));
}

function selectUser(user) {
  clearCredential();
  const previous = selected?.userId === user.userId ? selected : null;
  selected = { ...user, sourceLinks: user.sourceLinks ?? previous?.sourceLinks ?? [],
    spaceRoles: user.spaceRoles ?? previous?.spaceRoles ?? [],
    dingTalkLogin: Object.hasOwn(user, 'dingTalkLogin') ? user.dingTalkLogin : previous?.dingTalkLogin };
  $('edit-user').reset();
  $('edit-user').hidden = !activeModules.has('accounts');
  $('edit-heading').textContent = `${user.displayName} · ${states[user.status]}`;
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
  $('dingtalk-login-status').textContent = selected.dingTalkLogin ? '已核验绑定' : '尚未绑定';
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
  form.reset();
  const fields = $('space-role-rows');
  fields.replaceChildren();
  for (const space of active) {
    const field = document.createElement('label');
    const select = document.createElement('select');
    select.dataset.spaceId = space.id;
    select.add(new Option('无权限', ''));
    for (const [role, label] of Object.entries(roles)) select.add(new Option(label, role));
    select.value = existing.get(space.id) || '';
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

async function loadUsers(append = false) {
  const params = new URLSearchParams({ limit: '24' });
  if (append && nextCursor) params.set('cursor', nextCursor);
  const data = await api(`${usersPath}?${params}`);
  nextCursor = data.nextCursor;
  if (!append) $('user-rows').replaceChildren();
  for (const user of data.items) {
    const row = document.createElement('li');
    const button = document.createElement('button');
    const name = document.createElement('span');
    const status = document.createElement('small');
    button.type = 'button';
    button.className = 'quiet';
    name.textContent = user.loginName ? `${user.displayName} · ${user.loginName}` : user.displayName;
    status.textContent = states[user.status];
    button.append(name, status);
    button.addEventListener('click', () => perform(button, async () => {
      const path = `${usersPath}/${user.userId}`;
      const [account, identity] = await Promise.all([
        api(path), loginOptions.dingtalkScan && activeModules.has('accounts') ? api(`${path}/dingtalk-login`) : null,
      ]);
      selectUser({ ...account, ...identity });
    }));
    row.append(button);
    $('user-rows').append(row);
  }
  $('more-users').hidden = !nextCursor;
}

async function showSession() {
  $('guest').hidden = true;
  $('sign-out').hidden = false;
  const profile = await api('/api/v1/me');
  activeModules = new Set(profile.modules);
  if (citationItem) {
    await showCitation();
    return;
  }
  if (adminPage && session.systemAdmin) {
    $('admin-users').hidden = false;
    $('create-user').hidden = !activeModules.has('accounts');
    await loadAdminConfigurationOptions();
    await loadUsers();
    return;
  }
  $('profile-name').textContent = session.displayName;
  $('profile').hidden = false;
  $('manage-users').hidden = !session.systemAdmin;
  if (adminPage) notice('当前账号没有系统管理权限。');
  else {
    const { spaces } = profile;
    $('profile-operations').hidden = !(session.systemAdmin || spaces.some((space) => space.role === 'SPACE_ADMIN'))
      || !['source_tasks', 'source_acl', 'source_config'].some((code) => activeModules.has(code));
    renderProfileSpaces(spaces);
  }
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
      const check = await fetch(path, { method: 'HEAD' });
      if (!check.ok) {
        const error = new Error(`无法下载资料（HTTP ${check.status}）。`);
        Object.assign(error, { status: check.status, traceId: check.headers.get('X-Trace-Id') });
        throw error;
      }
      download.href = path;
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
  if (!download.hidden) download.href = `${citationVersionPath}/download`;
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

function renderProfileSpaces(spaces) {
  directory = null;
  directoryRequest += 1;
  $('space-directory').hidden = true;
  $('my-spaces').hidden = false;
  $('no-profile-spaces').hidden = !!spaces.length;
  const rows = $('profile-space-rows');
  rows.replaceChildren();
  for (const space of spaces) {
    const row = document.createElement('li');
    const button = document.createElement('button');
    const name = document.createElement('span');
    const role = document.createElement('small');
    button.type = 'button';
    button.className = 'quiet';
    name.textContent = space.name;
    role.textContent = roles[space.role];
    button.append(name, role);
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
  $('directory-heading').textContent = parent?.title || space.name;
  $('space-directory').hidden = false;
  $('directory-back').hidden = !trail.length;
  $('directory-more').hidden = !data.nextCursor;
  $('directory-empty').hidden = !!rows.childElementCount;
}

$('show-enrollment').addEventListener('click', () => { notice(); showEnrollment(true); });
$('show-login').addEventListener('click', () => { notice(); $('enrollment').reset(); showEnrollment(false); });
$('scan-login-link').addEventListener('click', () => {
  sessionStorage.removeItem('kb-workspace-return');
});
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
$('sign-out').addEventListener('click', (event) => {
  void perform(event.currentTarget, async () => {
    await api(`${sessionPath}/logout`, { method: 'POST' });
    clearCredential();
    location.replace('/kb/login');
  });
});
$('more-users').addEventListener('click', (event) => void perform(event.currentTarget, () => loadUsers(true)));
$('directory-back').addEventListener('click', (event) =>
  void perform(event.currentTarget, () => loadDirectory(directory.space, directory.trail.slice(0, -1))));
$('directory-more').addEventListener('click', (event) =>
  void perform(event.currentTarget, () => loadDirectory(directory.space, directory.trail, directory.cursor)));
$('create-user').addEventListener('submit', (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  void perform(event.submitter, async () => {
    const body = Object.fromEntries(new FormData(form));
    if (!body.existingUserId.trim()) delete body.existingUserId;
    const user = await api(usersPath, { method: 'POST', body });
    form.reset();
    selectUser(user);
    await loadUsers();
  });
});
$('edit-user').addEventListener('submit', (event) => {
  event.preventDefault();
  const { value } = event.submitter;
  const form = new FormData(event.currentTarget);
  const reason = form.get('reason');
  void perform(event.submitter, async () => {
    clearCredential();
    const path = `${usersPath}/${selected.userId}`;
    const revision = selected.revision;
    if (value === 'ACTIVATE' || value === 'RESET') {
      const data = await api(`${path}/enrollment`, { method: 'POST', body: { kind: value, reason }, revision });
      selectUser(data);
      if (data.token) {
        $('issued-token').value = data.token;
        $('issued-expiry').textContent = `有效期至 ${new Date(data.expiresAt).toLocaleString()}`;
        $('issued-credential').hidden = false;
      }
    } else {
      const body = value === 'SAVE' ? { displayName: form.get('displayName'), reason } : { status: value, reason };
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
  const { externalUserId, reason } = Object.fromEntries(new FormData(event.currentTarget));
  const action = event.submitter.value;
  if (action === 'BIND' && !externalUserId.trim()) return notice('请填写钉钉企业员工 ID。');
  const body = action === 'BIND' ? { action, externalUserId, reason } : { action, reason };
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
  const reason = form.elements.reason.value;
  void perform(event.submitter, async () => {
    const data = await api(`${usersPath}/${userId}/space-roles`, { method: 'PUT', body: { roles: chosen, reason }, revision });
    if (selected?.userId === userId) selectUser({ ...selected, revision: data.revision, spaceRoles: data.roles });
    notice('空间角色已保存。');
  });
});
window.addEventListener('pagehide', () => {
  clearCredential();
  if (citationItem) $('citation').hidden = true;
});
window.addEventListener('pageshow', (event) => {
  if (citationItem && event.persisted) location.reload();
});

async function boot() {
  try {
    loginOptions = await api(`${sessionPath}/login-options`);
    $('scan-login-link').href = `/auth/dingtalk/start?${new URLSearchParams({ returnTo: scanReturnPath() })}`;
    showEnrollment(false);
    session = await api(sessionPath);
    if (agentContinue || sessionStorage.getItem('kb-workspace-return')) {
      if (continueLogin()) return;
    }
    await showSession();
  } catch (error) {
    if (error.status === 401) $('guest').hidden = false;
    else showFailure(error);
  }
}

void boot();
