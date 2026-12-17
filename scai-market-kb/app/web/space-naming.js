import { bindForm, bindSync, button, byId, el, notice, report, spaceApi, start } from './space-settings.js';

const modeNames = { system: '系统取值', manual: '手动填写', agent: 'Agent 从文件提取' };
const pattern = byId('rule-pattern');
const form = byId('naming-form');
const sampleDialog = byId('sample-dialog');
let selectedSample = null;
let sampleFolders = [];
let sampleCursor = null;
let directoryRequest = 0;
const fieldDialog = byId('field-dialog');
const samplesPanel = byId('sample-values');
const fieldName = /^[\p{L}\p{N} _-]{1,48}$/u;
let editingName = null;
let descriptionDefaults;
let descriptions;
let originalSource;
let editingMode;
const sampleValues = new Map();
let saved;
let draftVersion = 0;
let previewRequest = 0;
let extracting = false;
let wbConnected = false;
let wbBusy = false;
let awaitingAuthorization = false;
let wbGeneration = 0;
let wbJobState = null;

function wbButtons() {
  byId('wb-connect').hidden = wbConnected;
  for (const id of ['wb-test', 'wb-extract', 'wb-disconnect']) byId(id).hidden = !wbConnected;
  byId('wb-extract').disabled = extracting || wbBusy || !canExtract();
  byId('wb-test').disabled = extracting || wbBusy;
}

async function wbStatus() {
  const state = await spaceApi('naming-rule/workbuddy/status', 'POST');
  byId('wb-controls').hidden = !state.configured;
  if (wbConnected !== state.connected) {
    wbGeneration += 1;
    wbJobState = null;
  }
  wbConnected = state.connected;
  wbButtons();
}

async function wbConnect() {
  const tab = window.open('about:blank', '_blank');
  const status = byId('wb-status');
  if (!tab) { status.textContent = '请允许打开 WorkBuddy 授权标签页。'; return; }
  tab.opener = null;
  try {
    const { url } = await spaceApi('naming-rule/workbuddy/connect', 'POST');
    awaitingAuthorization = true;
    tab.location.replace(url);
    status.textContent = '请在新标签页完成授权，然后返回此页。';
  } catch (error) { tab.close(); report(error, status); }
}

function wbContextKey(sample) {
  const spaceId = new URLSearchParams(location.search).get('spaceId') || '';
  return JSON.stringify([spaceId, wbGeneration, sample]);
}

async function wbJob(sample, active) {
  const path = 'naming-rule/workbuddy/jobs';
  const contextKey = wbContextKey(sample);
  if (!wbJobState || wbJobState.contextKey !== contextKey || wbJobState.finished) {
    wbJobState = { contextKey, requestId: crypto.randomUUID(), jobId: null, startedAt: Date.now(), finished: false };
  }
  const state = wbJobState;
  const isActive = () => active() && !state.finished && state.contextKey === wbContextKey(sample);
  const uncertain = () => new Error('发送结果未确认，请先在 WorkBuddy 核对原消息。');
  const settle = () => {
    state.finished = true;
    if (wbJobState === state) wbJobState = null;
  };
  const until = state.startedAt + 300000;
  if (!state.jobId) {
    try {
      const response = await spaceApi(path, 'POST', { requestId: state.requestId, confirmed: true, sample });
      state.jobId = response.jobId;
    } catch (error) {
      if (error.code === 'WORKBUDDY_DUPLICATE_JOB') {
        settle();
        throw uncertain();
      }
      const ambiguous = !error.status || error.status >= 500 || [
        'WORKBUDDY_CONNECTION_FAILED', 'WORKBUDDY_RESPONSE_INVALID', 'WORKBUDDY_REJECTED', 'WORKBUDDY_RECEIPT_MISSING',
      ].includes(error.code);
      if (!ambiguous) {
        settle();
        throw error;
      }
      // 首次回包丢失：用原 requestId 查询原任务，不换编号重新发送正文。
      try {
        const reply = await spaceApi(path + '/' + state.requestId, 'POST');
        if (!reply.pending) {
          settle();
          return reply;
        }
        state.jobId = state.requestId;
      } catch (pollError) {
        if ([404, 409].includes(pollError.status)
          || ['WORKBUDDY_JOB_EXPIRED', 'WORKBUDDY_DUPLICATE_JOB'].includes(pollError.code)) {
          settle();
          throw uncertain();
        }
        throw pollError;
      }
    }
  }
  while (isActive() && Date.now() < until) {
    await new Promise(resolve => setTimeout(resolve, 2500));
    if (!isActive()) return null;
    let reply;
    try {
      reply = await spaceApi(path + '/' + state.jobId, 'POST');
    } catch (error) {
      if ([404, 409].includes(error.status) || ['WORKBUDDY_JOB_EXPIRED', 'WORKBUDDY_DUPLICATE_JOB'].includes(error.code)) {
        settle();
        throw uncertain();
      }
      throw error;
    }
    if (!isActive()) return null;
    if (!reply.pending) {
      settle();
      return reply;
    }
  }
  if (isActive()) {
    settle();
    throw new Error('等待 WorkBuddy 回复超时，请在客户端查看任务。');
  }
  return null;
}

async function wbTest() {
  const status = byId('wb-status');
  wbBusy = true;
  wbButtons();
  status.textContent = '正在向本地助理发送连接测试消息…';
  try {
    await wbJob(null, () => wbConnected);
    if (wbConnected) status.textContent = '已收到本地助理的测试回复。';
  } catch (error) { report(error, status); }
  finally { wbBusy = false; wbButtons(); }
}

function templateFields() {
  const fields = new Set();
  // Double braces in the server's template syntax produce literal braces.
  for (const match of pattern.value.matchAll(/\{\{|\}\}|\{([^{}]*)\}/g)) {
    const name = match[1];
    if (name && name === name.trim() && fieldName.test(name)) fields.add(name);
  }
  return [...fields];
}

function fieldDraft(name) {
  return Object.hasOwn(saved.fieldLibrary, name) ? saved.fieldLibrary[name] : null;
}

function validatePattern() {
  const missing = templateFields().filter((name) => !fieldDraft(name));
  pattern.setCustomValidity(missing.length ? '请先在命名字段库中新建：' + missing.join('、') : '');
}

function inputLabel(text, control) {
  const label = el('label', text);
  label.append(control);
  return label;
}

function defaultDescription(mode) {
  return mode === 'system' ? descriptionDefaults.system[originalSource] : descriptionDefaults[mode];
}

function showMode() {
  const mode = byId('field-mode').value;
  const input = byId('field-description');
  if (editingMode) descriptions[editingMode] = input.value;
  editingMode = mode;
  input.value = descriptions[mode] ?? defaultDescription(mode);
  byId('description-hint').hidden = mode !== 'system';
  byId('default-label').hidden = mode === 'system';
}

function openField(name = null) {
  editingName = name;
  const spec = name === null ? null : fieldDraft(name);
  descriptions = { ...spec?.descriptionProfile?.descriptions };
  if (spec?.description) descriptions[spec.mode] = spec.description;
  originalSource = spec?.descriptionProfile?.originalSource ?? spec?.systemSource
    ?? (Object.hasOwn(descriptionDefaults.system, name) ? name : '原名');
  editingMode = null;
  byId('field-title').textContent = spec ? '编辑字段' : '新建字段';
  byId('field-name').value = name ?? '';
  byId('field-mode').value = spec?.mode ?? 'manual';
  byId('field-required').checked = spec?.required ?? true;
  byId('field-default').value = spec?.defaultValue ?? '';
  byId('field-form').querySelector('[data-message]').textContent = '';
  showMode();
  fieldDialog.showModal();
}

function renderLibrary() {
  const buttons = [];
  const rows = [];
  for (const [name, spec] of Object.entries(saved.fieldLibrary)) {
    const insert = button('{' + name + '}', () => insertField(name));
    insert.title = spec.description || modeNames[spec.mode];
    buttons.push(insert);
    const row = el('div', undefined, 'library-row');
    const info = el('div');
    info.append(el('strong', name), el('span', modeNames[spec.mode], 'library-mode'));
    if (spec.description) info.append(el('p', spec.description, 'settings-note'));
    const edit = button('编辑', () => openField(name));
    edit.dataset.fieldName = name;
    edit.setAttribute('aria-label', '编辑字段 ' + name);
    row.append(info, edit);
    rows.push(row);
  }
  byId('available-fields').replaceChildren(...buttons);
  byId('field-list').replaceChildren(...rows);
}

async function saveField() {
  const name = byId('field-name').value.trim();
  if (!fieldName.test(name)) throw new Error('请输入有效的字段名称。');
  const mode = byId('field-mode').value;
  const rule = { mode, description: byId('field-description').value.trim(), required: byId('field-required').checked };
  descriptions[mode] = rule.description;
  for (const [key, text] of Object.entries(descriptions)) {
    if (!text.trim()) throw new Error('请填写「' + modeNames[key] + '」的字段说明，或切换到该方式后点击恢复默认。');
  }
  const settings = await spaceApi('naming-rule/fields', 'POST', {
    revision: saved.revision, previousName: editingName, name, rule, descriptions,
    defaultValue: mode === 'system' ? null : byId('field-default').value.trim() || null,
  });
  if (pattern.value === saved.pattern) {
    pattern.value = settings.pattern;
  } else if (editingName && editingName !== name) {
    pattern.value = pattern.value.replace(/\{\{|\}\}|\{([^{}]*)\}/g,
      (token, field) => field === editingName ? '{' + name + '}' : token);
  }
  saved = settings;
  sampleValues.delete(editingName);
  sampleValues.delete(name);
  renderLibrary();
  validatePattern();
  renderSamples();
  changed();
  fieldDialog.close();
  byId('field-list').querySelector('[data-field-name="' + CSS.escape(name) + '"]').focus();
  byId('field-library-status').textContent = '已保存字段「' + name + '」。';
}

function rememberSamples() {
  for (const input of samplesPanel.querySelectorAll('input')) sampleValues.set(input.dataset.field, input.value);
}

function renderSamples() {
  const labels = [];
  for (const name of templateFields()) {
    const rule = fieldDraft(name);
    if (!rule || rule.mode === 'system') continue;
    const input = el('input', undefined, 'form-control');
    input.dataset.field = name;
    input.value = sampleValues.get(name) || '';
    input.placeholder = rule.defaultValue || (rule.mode === 'agent' ? '提取后可修改，也可手动填写' : '输入试用值');
    input.maxLength = 255;
    input.oninput = () => sampleValues.set(name, input.value);
    labels.push(inputLabel(name, input));
  }
  samplesPanel.replaceChildren(...labels);
}

function canExtract() {
  return selectedSample?.actions.includes('AGENT_READ') && templateFields().some((name) => fieldDraft(name)?.mode === 'agent');
}

function selectSample(item) {
  selectedSample = item;
  const name = byId('sample-name');
  name.value = item ? item.originalFileName ?? '' : name.defaultValue;
  name.readOnly = Boolean(item?.originalFileName);
  name.placeholder = item && !name.readOnly ? '此版本未记录原文件名，请填写试用的原文件名' : '';
  byId('sample-file').textContent = item ? '试用文件 · ' + item.title : '从当前空间选择试用文件';
  byId('clear-sample').hidden = !item;
  sampleValues.clear();
  renderSamples();
  changed();
  if (item && !item.actions.includes('AGENT_READ')) {
    byId('extract-status').textContent = '可试用文件名。此资料未授权 Agent 读取正文。';
  }
  sampleDialog.close();
  byId('sample-file').focus();
}

async function listSamples(folders, cursor = null) {
  const request = ++directoryRequest;
  const list = byId('sample-items');
  const status = byId('sample-status');
  const more = byId('sample-more');
  if (!cursor) list.replaceChildren();
  sampleFolders = folders;
  const parent = folders.at(-1);
  byId('sample-up').hidden = !parent;
  byId('sample-path').textContent = [byId('space-name').textContent, ...folders.map(folder => folder.title)].join(' / ');
  more.hidden = true;
  status.textContent = '正在读取资料…';
  const query = new URLSearchParams([['kinds', 'FOLDER'], ['kinds', 'DOCUMENT']]);
  if (parent) query.set('parentId', parent.id);
  if (cursor) query.set('cursor', cursor);
  try {
    const page = await spaceApi('items?' + query);
    if (request !== directoryRequest || !sampleDialog.open) return;
    for (const item of page.items) {
      const isFolder = item.kind === 'FOLDER';
      const title = (isFolder ? '文件夹 · ' : '') + item.title;
      list.append(button(title, () => isFolder ? listSamples([...folders, item]) : selectSample(item)));
    }
    status.textContent = list.childElementCount ? '' : '此目录暂无可选资料。';
    sampleCursor = page.nextCursor;
    more.hidden = !sampleCursor;
  } catch (error) {
    if (request !== directoryRequest || !sampleDialog.open) return;
    report(error, status);
    sampleCursor = cursor;
    more.hidden = false;
    more.textContent = '重试';
    return;
  }
  more.textContent = '加载更多';
}

function changed() {
  ++draftVersion;
  byId('preview-result').textContent = '';
  byId('extract-status').textContent = '';
  byId('extract').disabled = extracting || !canExtract();
  wbButtons();
  const modified = pattern.value !== saved.pattern;
  byId('rule-state').textContent = modified ? '有未保存的更改，请先保存再同步。' : '';
  byId('sync-open').disabled = modified;
}

async function preview() {
  if (!form.reportValidity()) return;
  if (!byId('sample-name').value.trim()) {
    byId('preview-result').textContent = '请填写试用的原文件名。';
    byId('sample-name').focus();
    return;
  }
  const version = draftVersion;
  const request = ++previewRequest;
  const target = byId('preview-result');
  const previewButton = byId('preview');
  rememberSamples();
  const namingValues = Object.fromEntries([...samplesPanel.querySelectorAll('input')].filter((input) => input.value.trim())
    .map((input) => [input.dataset.field, input.value]));
  previewButton.disabled = true;
  target.textContent = '正在预览…';
  try {
    const result = await spaceApi('naming-rule/preview', 'POST', {
      pattern: pattern.value, revision: saved.revision, fileName: byId('sample-name').value, namingValues,
    });
    if (version === draftVersion && request === previewRequest) target.textContent = result.fileName;
  } catch (error) {
    if (version === draftVersion && request === previewRequest) report(error, target);
  } finally {
    if (request === previewRequest) previewButton.disabled = false;
  }
}

async function extract(useWorkBuddy = false) {
  if (!canExtract() || !form.reportValidity()) return;
  if (useWorkBuddy && !window.confirm('将《' + selectedSample.title + '》所选版本的正文和字段说明发送给你已授权的 WorkBuddy，用于本次命名预览。确认发送？')) return;
  const version = ++draftVersion;
  const status = byId('extract-status');
  extracting = true;
  byId('extract').disabled = true;
  wbButtons();
  byId('preview-result').textContent = '';
  status.textContent = '正在从文件提取字段…';
  try {
    const sample = {
      itemId: selectedSample.id, versionId: selectedSample.defaultVersionId, pattern: pattern.value, revision: saved.revision,
    };
    const response = useWorkBuddy ? await wbJob(sample, () => version === draftVersion && wbConnected)
      : await spaceApi('naming-rule/extract-sample', 'POST', sample);
    if (!response || version !== draftVersion) return;
    const { values: namingValues, missing } = response;
    rememberSamples();
    for (const name of templateFields()) {
      if (fieldDraft(name)?.mode === 'agent') sampleValues.set(name, Object.hasOwn(namingValues, name) ? namingValues[name] : '');
    }
    renderSamples();
    status.textContent = missing.length ? '以下字段未提取到值，可手动填写：' + missing.join('、') : '提取完成，可核对并修改下方字段值。';
    await preview();
  } catch (error) {
    if (version === draftVersion) report(error, status);
  } finally {
    extracting = false;
    byId('extract').disabled = !canExtract();
    wbButtons();
  }
}

function insertField(name) {
  const token = '{' + name + '}';
  if (pattern.value.length - (pattern.selectionEnd - pattern.selectionStart) + token.length > pattern.maxLength) {
    notice('模板最多可输入 160 个字符。', true);
    return;
  }
  pattern.setRangeText(token, pattern.selectionStart, pattern.selectionEnd, 'end');
  pattern.focus();
  pattern.dispatchEvent(new Event('input', { bubbles: true }));
}

start(async (targets, space, modules) => {
  if (space.kind === 'PERSONAL') {
    byId('sample-help').textContent = '个人空间的已入库资料仅供本人查阅。试用命名规则时，请手动填写提取字段的示例值。';
    byId('extract').hidden = true;
  }
  saved = await spaceApi('naming-rule/fields');
  descriptionDefaults = saved.descriptionDefaults;
  pattern.value = saved.pattern;
  byId('create-field').onclick = () => openField();
  const libraryToggle = byId('field-library-toggle');
  const library = byId('field-library');
  libraryToggle.onclick = () => {
    byId('field-library-status').textContent = '';
    library.showModal();
  };
  byId('field-mode').oninput = showMode;
  byId('restore-description').onclick = () => {
    byId('field-description').value = defaultDescription(editingMode);
    byId('field-description').focus();
  };
  bindForm(byId('field-form'), saveField);
  renderLibrary();
  renderSamples();
  pattern.oninput = () => {
    validatePattern();
    renderSamples();
  };
  form.oninput = changed;
  byId('sample-file').onclick = () => {
    sampleDialog.showModal();
    listSamples([]);
  };
  byId('sample-up').onclick = () => listSamples(sampleFolders.slice(0, -1));
  byId('sample-more').onclick = () => listSamples(sampleFolders, sampleCursor);
  byId('close-sample').onclick = () => sampleDialog.close();
  byId('clear-sample').onclick = () => selectSample(null);
  byId('extract').onclick = () => extract();
  if (space.kind !== 'PERSONAL' && modules.includes('workbuddy')) {
    const status = byId('wb-status');
    const refresh = async () => {
      try {
        const previous = wbConnected;
        await wbStatus();
        if (wbConnected) awaitingAuthorization = false;
        if (previous !== wbConnected) status.textContent = wbConnected ? '当前会话已连接 WorkBuddy。' : '请重新连接 WorkBuddy。';
      } catch (error) { byId('wb-controls').hidden = false; report(error, status); }
    };
    byId('wb-connect').onclick = wbConnect;
    byId('wb-test').onclick = wbTest;
    byId('wb-extract').onclick = () => extract(true);
    byId('wb-disconnect').onclick = async () => {
      try {
        await spaceApi('naming-rule/workbuddy/disconnect', 'POST');
        ++draftVersion;
        await wbStatus();
        status.textContent = '当前会话已断开 WorkBuddy。';
      } catch (error) { report(error, status); }
    };
    await refresh();
    const viewAbort = new AbortController();
    window.addEventListener('kb:viewhide', () => viewAbort.abort(), { signal: viewAbort.signal });
    window.addEventListener('focus', () => { if (awaitingAuthorization || wbConnected) void refresh(); }, { signal: viewAbort.signal });
  }
  byId('preview').onclick = preview;
  bindForm(form, async () => {
    const rule = await spaceApi('naming-rule', 'PUT', { pattern: pattern.value, revision: saved.revision });
    saved.pattern = rule.pattern;
    saved.revision = rule.revision;
    changed();
    notice('已保存本空间的文件命名规则。');
  });
  bindSync({
    targets, description: '同步将替换目标空间的命名格式，并复制模板用到的字段。目标空间的同名字段会更新，其他字段继续保留。',
    prepare: async (selected, summary) => {
      const rules = await Promise.all(selected.map((space) => spaceApi('naming-rule', 'GET', undefined, space.id)));
      summary.replaceChildren(el('h3', '目标空间当前规则'));
      rules.forEach((rule, i) => {
        const item = el('p');
        item.append(el('strong', selected[i].name), ' · ', el('code', rule.pattern));
        const defaults = Object.entries(rule.defaults).map(([key, value]) => key + ' = ' + value);
        if (defaults.length) item.append(' · ' + defaults.join('，'));
        summary.append(item);
      });
      return Object.fromEntries(rules.map((rule) => [rule.spaceId, rule.revision]));
    },
    send: (selected, revisions) => spaceApi('naming-rule/sync', 'POST', {
      revision: saved.revision, targetSpaceIds: selected.map((space) => space.id), targetRevisions: revisions,
    }),
  });
  libraryToggle.hidden = false;
});
