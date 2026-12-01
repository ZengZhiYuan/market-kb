/**
 * 钉钉会话的消息时间筛选。输入框保存本地时间草稿，只有应用后才更新分页请求使用的范围。
 * 工作台在切换会话或分类时调用 reset，清除上一个会话的日期和选中状态。
 */
export function setupMessageRange(form, reload) {
  const editor = form.querySelector('#range-editor');
  const summary = form.querySelector('#range-summary');
  const clear = form.querySelector('#range-clear');
  const custom = form.querySelector('[data-range=custom]');
  const from = form.elements.namedItem('from');
  const until = form.elements.namedItem('until');
  let active = 'all';
  let bounds = {};
  let customStart = '', customEnd = '';

  function showEditor(open) {
    editor.hidden = !open;
    custom.setAttribute('aria-expanded', String(open));
    until.setCustomValidity('');
    from.value = customStart;
    until.value = customEnd;
    if (open) from.focus();
  }

  function render() {
    for (const button of form.querySelectorAll('[data-range]')) {
      const applied = button.dataset.range === active;
      button.setAttribute('aria-pressed', String(applied));
    }
    clear.hidden = active === 'all' && editor.hidden;
    if (active !== 'custom') {
      summary.textContent = '';
      return;
    }
    const start = customStart.replace('T', ' '), end = customEnd.replace('T', ' ');
    const label = start && end ? start + ' 至 ' + end : start ? start + ' 起' : '截至 ' + end;
    summary.textContent = '当前范围 · ' + label;
  }

  function selectPreset(preset) {
    active = preset;
    bounds = {};
    customStart = customEnd = '';
    if (preset !== 'all') {
      // 快捷项按本地自然日计算，“近 7 天”包含今天及前六天。分页沿用这次确定的起止时间。
      const today = new Date();
      const start = new Date(today.getFullYear(), today.getMonth(), today.getDate() - (preset === 'week' ? 6 : 0));
      const end = new Date(today.getFullYear(), today.getMonth(), today.getDate() + 1);
      bounds = { start: start.toISOString(), end: end.toISOString() };
    }
    showEditor(false);
    render();
  }

  for (const button of form.querySelectorAll('[data-range]')) {
    button.addEventListener('click', () => {
      if (button === custom) {
        showEditor(editor.hidden);
        render();
      } else {
        selectPreset(button.dataset.range);
        reload();
      }
    });
  }
  clear.addEventListener('click', () => {
    selectPreset('all');
    form.querySelector('[data-range=all]').focus();
    reload();
  });
  editor.addEventListener('input', () => until.setCustomValidity(''));
  editor.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    showEditor(false);
    render();
    custom.focus();
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    const start = from.value, end = until.value;
    if (start && end && new Date(start) >= new Date(end)) {
      until.setCustomValidity('结束时间应晚于开始时间');
      until.reportValidity();
      return;
    }
    customStart = start;
    customEnd = end;
    active = start || end ? 'custom' : 'all';
    bounds = { start: start ? new Date(start).toISOString() : null, end: end ? new Date(end).toISOString() : null };
    showEditor(false);
    render();
    custom.focus();
    reload();
  });

  return { get value() { return bounds; }, reset: () => selectPreset('all') };
}
