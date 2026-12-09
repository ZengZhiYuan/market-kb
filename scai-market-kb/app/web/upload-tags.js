const byId = (id) => document.getElementById(id);
const denied = '您暂无此权限，请向管理员申请开通后添加';
function action(label, handler, status) {
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = label;
  button.className = 'btn btn-outline-secondary btn-sm ms-2';
  button.onclick = async () => {
    button.disabled = true;
    try { await handler(); }
    catch (error) { status.textContent = error.message; }
    finally { button.disabled = false; }
  };
  return button;
}

export function showSuggestions(host, data, request, redraw) {
  host.replaceChildren();
  const status = document.createElement('p');
  status.setAttribute('role', 'status');
  if (data.state === 'FAILED') status.textContent = '文件已入库，自动打标签失败（' + data.errorCode + '）。';
  if (['RUNNING','QUEUED'].includes(data.state)) status.textContent = '正在解析标签…';
  for (const suggestion of data.suggestions) {
    const row = document.createElement('div');
    row.className = 'border rounded p-2 mb-2';
    const title = document.createElement('strong');
    title.textContent = '添加新标签「' + suggestion.name + '」？';
    const reason = document.createElement('p');
    reason.textContent = suggestion.reason;
    const decide = async (accept) => {
      const {data: updated} = await request('/api/v1/uploads/' + data.uploadId + '/suggestions/' + suggestion.id,
        {method: 'POST', body: {accept}});
      if (row.isConnected) redraw(updated);
    };
    row.append(title, reason, action('添加标签', () => decide(true), status), action('跳过', () => decide(false), status));
    host.append(row);
  }
  host.append(status);
}

export function bindTagSettings(request, isAdmin, canCreate) {
  const dialog = byId('tag-settings-dialog');
  const rule = byId('naming-form');
  const add = byId('new-tag-form');
  const status = byId('tag-settings-status');
  let revision;
  async function refresh() {
    const {data} = await request('/api/v1/upload-settings');
    revision = data.revision;
    rule.elements.pattern.value = data.pattern;
    rule.elements.pattern.readOnly = !isAdmin();
    rule.querySelector('button').hidden = !isAdmin();
    const list = byId('library-tags');
    list.replaceChildren();
    for (const tag of data.tags) {
      const row = document.createElement('li');
      row.className = 'list-group-item d-flex align-items-center justify-content-between';
      row.textContent = tag.name + (tag.active ? '' : '（已停用）');
      if (isAdmin()) row.append(action(tag.active ? '停用' : '启用', async () => {
        await request('/api/v1/upload-settings/tags/' + tag.id, {method:'PUT', body:{active:!tag.active}});
        await refresh();
      }, status));
      list.append(row);
    }
    if (!data.tags.length) list.textContent = '暂无标签';
  }
  byId('upload-settings').onclick = async () => {
    byId('account').open = false;
    status.textContent = '';
    dialog.showModal();
    try { await refresh(); } catch (error) { status.textContent = error.message; }
  };
  for (const form of [rule, add]) form.onsubmit = async (event) => {
    event.preventDefault();
    try {
      if (form === rule) {
        await request('/api/v1/upload-settings/naming', {method:'PUT', body:{pattern:rule.elements.pattern.value, revision}});
      } else {
        if (!canCreate()) { status.textContent = denied; return; }
        await request('/api/v1/upload-settings/tags', {method:'POST', body:{name:add.elements.name.value}});
        add.reset();
      }
      await refresh();
      status.textContent = '已保存';
    } catch (error) { status.textContent = error.message; }
  };
}
