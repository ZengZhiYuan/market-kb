import { extractNamingValues } from './naming-extract.js';
import { bindForm, bindSync, button, byId, el, notice, report, spaceApi, spaceId, start } from './space-settings.js';

const builtins = ['日期', '空间', '原名', '上传人'];
const modeNames = { system: '系统取值', manual: '手动填写', agent: 'Agent 从文件提取' };
const pattern = byId('rule-pattern');
const form = byId('naming-form');
const sampleFile = byId('sample-file');
const rulesPanel = byId('field-defaults');
const samplesPanel = byId('sample-values');
const fieldName = /^[\p{L}\p{N} _-]{1,48}$/u;
const draft = new Map();
const sampleValues = new Map();
let saved;
let savedConfiguration;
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

function defaultRule(name) {
  return { mode: builtins.includes(name) ? 'system' : 'manual', required: true, description: '', defaultValue: '' };
}

function fieldDraft(name) {
  if (!draft.has(name)) draft.set(name, defaultRule(name));
  return draft.get(name);
}

function configuration() {
  const rules = [];
  const defaults = [];
  for (const name of templateFields()) {
    const { mode, required, description, defaultValue } = fieldDraft(name);
    rules.push([name, { mode, required, description: description.trim() }]);
    if (mode !== 'system' && defaultValue.trim()) defaults.push([name, defaultValue]);
  }
  return { pattern: pattern.value, defaults: Object.fromEntries(defaults), fieldRules: Object.fromEntries(rules) };
}

function inputLabel(text, control, className) {
  const label = el('label', text, className);
  label.append(control);
  return label;
}

function fieldEditor(name) {
  const rule = fieldDraft(name);
  const group = el('fieldset');
  const controls = el('div', undefined, 'naming-rule-controls');
  const mode = el('select', undefined, 'form-select');
  for (const [value, label] of Object.entries(modeNames)) {
    if (value === 'system' && !builtins.includes(name)) continue;
    mode.add(new Option(label, value));
  }
  mode.value = rule.mode;
  const defaultInput = el('input', undefined, 'form-control');
  defaultInput.maxLength = 255;
  defaultInput.value = rule.defaultValue;
  const defaultLabel = inputLabel('默认值', defaultInput);
  const description = el('textarea', undefined, 'form-control');
  description.maxLength = 1000;
  description.rows = 2;
  description.value = rule.description;
  const descriptionLabel = inputLabel('字段说明', description, 'description');
  const required = el('input');
  required.type = 'checkbox';
  required.checked = rule.required;
  const requiredLabel = el('label', undefined, 'check-line');
  requiredLabel.append(required, '必填');
  function updateControls() {
    defaultLabel.hidden = rule.mode === 'system';
    description.required = rule.mode === 'agent';
    if (rule.mode === 'agent') {
      description.placeholder = name === '日期' ? '例如：取正文中的活动开始日期，格式为 YYYY-MM-DD。' : '例如：提取正文中首次出现的完整项目名称。';
    } else {
      description.placeholder = '说明这个字段应填写什么';
    }
  }
  mode.oninput = () => {
    rule.mode = mode.value;
    sampleValues.delete(name);
    renderSamples();
    updateControls();
  };
  defaultInput.oninput = () => {
    rule.defaultValue = defaultInput.value;
    renderSamples();
  };
  description.oninput = () => { rule.description = description.value; };
  required.oninput = () => { rule.required = required.checked; };
  updateControls();
  controls.append(inputLabel('取值方式', mode), defaultLabel, requiredLabel, descriptionLabel);
  group.append(el('legend', '{' + name + '}'), controls);
  return group;
}

function renderRules() {
  const names = templateFields();
  byId('defaults-hint').textContent = names.length ? '' : '当前模板仅含固定文字。';
  rulesPanel.replaceChildren(...names.map(fieldEditor));
  renderSamples();
}

function rememberSamples() {
  for (const input of samplesPanel.querySelectorAll('input')) sampleValues.set(input.dataset.field, input.value);
}

function renderSamples() {
  const labels = [];
  for (const name of templateFields()) {
    const rule = fieldDraft(name);
    if (rule.mode === 'system') continue;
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
  return sampleFile.files.length && templateFields().some((name) => fieldDraft(name).mode === 'agent');
}

function changed() {
  ++draftVersion;
  byId('preview-result').textContent = '';
  byId('extract-status').textContent = '';
  byId('extract').disabled = extracting || !canExtract();
  const modified = JSON.stringify(configuration()) !== savedConfiguration;
  byId('rule-state').textContent = modified ? '有未保存的更改，请先保存再同步。' : '';
  byId('sync-open').disabled = modified;
}

async function preview() {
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
    const result = await spaceApi('naming-rule/preview', 'POST', { ...configuration(), fileName: byId('sample-name').value, namingValues });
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
    const { namingValues, missing } = await extractNamingValues(spaceId, file, configuration(), csrfToken);
    if (version !== draftVersion) return;
    rememberSamples();
    for (const name of templateFields()) {
      if (fieldDraft(name).mode === 'agent') sampleValues.set(name, Object.hasOwn(namingValues, name) ? namingValues[name] : '');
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
  saved = await spaceApi('naming-rule');
  pattern.value = saved.pattern;
  for (const name of templateFields()) {
    const rule = saved.fieldRules && Object.hasOwn(saved.fieldRules, name) ? saved.fieldRules[name] : defaultRule(name);
    draft.set(name, { ...rule, defaultValue: Object.hasOwn(saved.defaults, name) ? saved.defaults[name] : '' });
  }
  renderRules();
  savedConfiguration = JSON.stringify(configuration());
  for (const name of builtins) {
    const control = button('{' + name + '}', () => insertField(name));
    control.setAttribute('aria-label', '插入内置字段 ' + name);
    byId('builtins').append(control);
  }
  const newField = byId('new-field');
  byId('add-field').onclick = () => {
    const name = newField.value.trim();
    if (!fieldName.test(name) || builtins.includes(name)) {
      newField.setCustomValidity('请输入自定义字段名，使用字母、汉字、数字、空格、短横线或下划线。');
      newField.reportValidity();
      return;
    }
    insertField(name);
    newField.value = '';
  };
  newField.oninput = () => newField.setCustomValidity('');
  newField.onkeydown = (event) => {
    if (event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      byId('add-field').click();
    }
  };
  pattern.oninput = renderRules;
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
    const config = configuration();
    saved = await spaceApi('naming-rule', 'PUT', { ...config, revision: saved.revision });
    savedConfiguration = JSON.stringify(config);
    changed();
    notice('已保存本空间的文件命名规则。');
  });
  bindSync({
    targets, description: '同步将替换所选空间的命名格式、字段取值方式、说明、必填设置及默认值。请选择目标空间，核对当前规则后确认。',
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
});
