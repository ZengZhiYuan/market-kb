import { bindForm, bindSync, button, byId, el, notice, report, spaceApi, start } from './space-settings.js';

const builtins = ['日期', '空间', '原名', '上传人'];
const pattern = byId('rule-pattern');
const form = byId('naming-form');
const fieldName = /^[\p{L}\p{N} _-]{1,48}$/u;
let saved;
let draftVersion = 0;

function customFields() {
  // Double braces in the server's template syntax produce literal braces.
  const fields = new Set();
  for (const match of pattern.value.matchAll(/\{\{|\}\}|\{([^{}]*)\}/g)) {
    const name = match[1];
    if (name && fieldName.test(name) && !builtins.includes(name)) fields.add(name);
  }
  return [...fields];
}

function values(container) {
  return Object.fromEntries([...container.querySelectorAll('input')].filter((input) => input.value.trim())
    .map((input) => [input.dataset.field, input.value]));
}

function makeField(name, value, placeholder) {
  const label = el('label', name);
  const input = el('input', undefined, 'form-control');
  input.dataset.field = name;
  input.value = value;
  input.maxLength = 255;
  input.placeholder = placeholder;
  label.append(input);
  return label;
}

function renderFields(defaults = values(byId('field-defaults'))) {
  const samples = values(byId('sample-values'));
  const names = customFields();
  byId('defaults-hint').textContent = names.length ? '留空的字段由上传人填写。' : '模板尚未使用自定义字段。';
  for (const [id, data, placeholder] of [['field-defaults', defaults, '上传时填写'], ['sample-values', samples, '试填示例值']]) {
    byId(id).replaceChildren(...names.map((name) => makeField(name, Object.hasOwn(data, name) ? data[name] : '', placeholder)));
  }
}

function dirty() {
  const defaults = values(byId('field-defaults'));
  return pattern.value !== saved.pattern || Object.keys(defaults).length !== Object.keys(saved.defaults).length
    || Object.entries(defaults).some(([key, value]) => !Object.hasOwn(saved.defaults, key) || saved.defaults[key] !== value);
}

function changed() {
  ++draftVersion;
  byId('preview-result').textContent = '';
  const modified = dirty();
  byId('rule-state').textContent = modified ? '有未保存的更改，请先保存再同步。' : '';
  byId('sync-open').disabled = modified;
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

start(async (targets) => {
  saved = await spaceApi('naming-rule');
  pattern.value = saved.pattern;
  renderFields(saved.defaults);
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
  pattern.oninput = () => renderFields();
  form.oninput = changed;
  byId('preview').onclick = async () => {
    const version = draftVersion;
    const preview = byId('preview');
    preview.disabled = true;
    byId('preview-result').textContent = '正在预览…';
    try {
      const result = await spaceApi('naming-rule/preview', 'POST', { pattern: pattern.value, defaults: values(byId('field-defaults')),
        fileName: byId('sample-name').value, namingValues: values(byId('sample-values')) });
      if (version === draftVersion) byId('preview-result').textContent = result.fileName;
    } catch (error) {
      if (version === draftVersion) report(error, byId('preview-result'));
    } finally { preview.disabled = false; }
  };
  bindForm(form, async () => {
    saved = await spaceApi('naming-rule', 'PUT', { pattern: pattern.value, defaults: values(byId('field-defaults')), revision: saved.revision });
    changed();
    notice('已保存本空间的文件命名规则。');
  });
  bindSync({
    targets, description: '同步将替换所选空间的命名格式及字段默认值。请选择目标空间，核对当前规则后确认。',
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
