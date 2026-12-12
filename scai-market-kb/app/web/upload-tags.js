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
  if (data.state === 'SKIPPED') status.textContent = '文件已入库，格式或大小超出自动提取标签的范围。';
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
