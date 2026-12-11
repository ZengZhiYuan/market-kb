import { extractNamingValues } from './naming-extract.js';
import { bindForm, bindSync, button, byId, el, notice, report, spaceApi, spaceId, start } from './space-settings.js';

const modeNames = { system: '系统取值', manual: '手动填写', agent: 'Agent 从文件提取' };
const pattern = byId('rule-pattern');
const form = byId('naming-form');
const sampleFile = byId('sample-file');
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
  notice('已保存字段「' + name + '」。');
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
  return sampleFile.files.length && templateFields().some((name) => fieldDraft(name)?.mode === 'agent');
}

function changed() {
  ++draftVersion;
  byId('preview-result').textContent = '';
  byId('extract-status').textContent = '';
  byId('extract').disabled = extracting || !canExtract();
  const modified = pattern.value !== saved.pattern;
  byId('rule-state').textContent = modified ? '有未保存的更改，请先保存再同步。' : '';
  byId('sync-open').disabled = modified;
}

async function preview() {
  if (!form.reportValidity()) return;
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

async function extract(csrfToken) {
  const file = sampleFile.files[0];
  if (!file || !form.reportValidity()) return;
  const version = ++draftVersion;
  const status = byId('extract-status');
  extracting = true;
  byId('extract').disabled = true;
  byId('preview-result').textContent = '';
  status.textContent = '正在从文件提取字段…';
  try {
    const { namingValues, missing } = await extractNamingValues(spaceId, file, { pattern: pattern.value }, csrfToken, saved.revision);
    if (version !== draftVersion) return;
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

start(async (targets, csrfToken) => {
  saved = await spaceApi('naming-rule/fields');
  descriptionDefaults = saved.descriptionDefaults;
  pattern.value = saved.pattern;
  byId('create-field').onclick = () => openField();
  const libraryToggle = byId('field-library-toggle');
  const library = byId('field-library');
  libraryToggle.onclick = () => {
    library.hidden = !library.hidden;
    libraryToggle.setAttribute('aria-expanded', String(!library.hidden));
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
  sampleFile.onchange = () => {
    const file = sampleFile.files[0];
    byId('sample-name').value = file ? file.name : '春季活动方案.docx';
    byId('sample-name').readOnly = Boolean(file);
    sampleValues.clear();
    renderSamples();
    changed();
  };
  byId('extract').onclick = () => extract(csrfToken);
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
