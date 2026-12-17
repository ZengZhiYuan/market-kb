import { icon } from './kb-ui.js';
import { publicPath, requestApi } from './vendor/secondary-runtime.js';

export const byId = (id) => document.getElementById(id);
let spaceId;
const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;
let csrfToken;

export function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

export function button(text, handler) {
  const node = el('button', text, 'btn btn-outline-secondary');
  node.type = 'button';
  node.addEventListener('click', handler);
  return node;
}

export function notice(message, error = false) {
  const target = byId('notice');
  if (!target) return;
  target.textContent = message;
  target.hidden = !message;
  target.className = error ? 'alert alert-danger' : 'alert alert-light';
}

export function report(error, message) {
  const detail = [error.message, error.code, error.traceId && '追踪号 ' + error.traceId].filter(Boolean).join(' · ');
  if (message) message.textContent = detail;
  else notice(detail, true);
  if (error.status === 401) {
    window.dispatchEvent(new CustomEvent('kb:auth-lost'));
    const login = byId('login');
    if (login) login.hidden = false;
  }
}

export function spaceApi(suffix, method = 'GET', body, id = spaceId) {
  const path = publicPath('/api/v1/spaces/' + encodeURIComponent(id) + '/' + suffix);
  const headers = method === 'GET' ? undefined : { 'X-CSRF-Token': csrfToken, 'Content-Type': 'application/json' };
  return requestApi(path, { method, headers, body });
}

export async function start(load) {
  for (const placeholder of document.querySelectorAll('[data-icon]')) placeholder.replaceWith(icon(placeholder.dataset.icon));
  spaceId = new URLSearchParams(location.search).get('spaceId');
  try {
    if (!uuid.test(spaceId)) throw new Error('此链接缺少有效的空间编号。请从工作台打开空间设置。');
    const workspace = '/kb/workspace?spaceId=' + encodeURIComponent(spaceId);
    byId('back-space').href = publicPath(workspace);
    byId('login').addEventListener('click', () => sessionStorage.setItem('kb-workspace-return', workspace));
    const [session, me] = await Promise.all(['/api/v1/session', '/api/v1/me'].map((path) => requestApi(publicPath(path))));
    csrfToken = session.csrfToken;
    const spaces = [...me.spaces];
    if (me.personalSpace && me.modules.includes('personal')) spaces.push(me.personalSpace);
    const source = spaces.find((space) => space.id === spaceId);
    if (!source) throw new Error('当前账号没有此空间的访问权限。');
    byId('space-name').textContent = source.name;
    if (source.kind === 'PERSONAL') byId('back-space').href = publicPath('/kb/workspace?view=personal');
    const targets = spaces.filter((space) => space.id !== spaceId && (space.role === 'SPACE_ADMIN' || space.kind === 'PERSONAL'));
    await load(targets, source, me.modules);
    byId('settings-content').hidden = false;
    notice('');
  } catch (error) { report(error); }
}

export function bindForm(form, save) {
  const dialog = form.closest('dialog');
  let busy = false;
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (busy) return;
    busy = true;
    const controls = [...form.elements].filter((control) => !control.disabled);
    const message = form.querySelector('[data-message]');
    if (message) message.textContent = '';
    try {
      controls.forEach((control) => { control.disabled = true; });
      await save();
    } catch (error) { report(error, message); }
    finally {
      controls.forEach((control) => { control.disabled = false; });
      busy = false;
    }
  });
  if (dialog) {
    form.querySelector('[data-close]').onclick = () => dialog.close();
    dialog.addEventListener('cancel', (event) => { if (busy) event.preventDefault(); });
  }
}

// For naming rules, read the target revisions before the user confirms replacement.
export function bindSync({ targets, description, prepare, send }) {
  const opener = byId('sync-open');
  opener.hidden = false;
  const dialog = el('dialog');
  dialog.setAttribute('aria-labelledby', 'sync-title');
  const form = el('form', undefined, 'settings-form');
  const title = el('h2', '同步到其他空间');
  title.id = 'sync-title';
  const choices = el('fieldset', undefined, 'target-choices');
  choices.append(el('legend', '目标空间'));
  const controls = targets.map((space) => {
    const label = el('label', undefined, 'check-line');
    const input = el('input');
    input.type = 'checkbox';
    label.append(input, space.name);
    choices.append(label);
    return input;
  });
  if (!targets.length) choices.append(el('p', '没有其他可管理的空间。', 'settings-note'));
  const summary = el('div', undefined, 'sync-review');
  const status = el('p', undefined, 'form-message');
  status.setAttribute('role', 'status');
  status.dataset.message = '';
  const actions = el('div', undefined, 'actions');
  const cancel = button('取消', () => {});
  cancel.dataset.close = '';
  const submit = el('button', undefined, 'btn btn-primary');
  submit.type = 'submit';
  actions.append(cancel, submit);
  form.append(title, el('p', description, 'settings-note'), choices, summary, status, actions);
  dialog.append(form);
  document.body.append(dialog);
  window.addEventListener('kb:viewhide', () => dialog.remove(), { once: true });
  let prepared = null;
  function resetReview() {
    prepared = null;
    summary.replaceChildren();
    status.textContent = '';
    submit.textContent = prepare ? '核对目标规则' : '确认同步';
  }
  choices.onchange = resetReview;
  opener.onclick = () => {
    form.reset();
    resetReview();
    submit.disabled = !targets.length;
    dialog.showModal();
  };
  bindForm(form, async () => {
    const selected = targets.filter((_, index) => controls[index].checked);
    if (!selected.length) throw new Error('请选择至少一个目标空间。');
    if (prepare && !prepared) {
      prepared = await prepare(selected, summary);
      submit.textContent = '确认同步';
      return;
    }
    try { await send(selected, prepared); }
    catch (error) { resetReview(); throw error; }
    dialog.close();
    notice('已同步至 ' + selected.map((space) => space.name).join('、') + '。');
  });
}
