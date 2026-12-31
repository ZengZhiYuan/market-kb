import { createWriteAttempt } from './write-attempt.mjs';

const base = '/api/v1/admin/spaces';
const roles = { VIEWER: '查看者', SPACE_ADMIN: '空间管理员', EDITOR: '查看者' };

export function createSpaceAdmin({ node, cell, button, field, input, edit, notice, request, refresh }) {
  function manage(space, toggle = false) {
    const attempt = createWriteAttempt();
    const title = !space ? '新建空间' : !toggle ? '编辑空间' : space.active ? '停用空间' : '启用空间';
    const fields = [];
    if (!toggle) fields.push(input('空间名称', 'name', { value: space?.name ?? '', maxLength: 160, pattern: '.*\\S.*' }));
    let hint = '编码和类型创建后固定。你将成为新空间的空间管理员。';
    if (!space) {
      const kind = node('select');
      kind.name = 'kind';
      kind.add(new Option('集团空间', 'GROUP'));
      kind.add(new Option('景区空间', 'PARK'));
      fields.push(input('空间编码', 'code', { maxLength: 64, pattern: '[a-z0-9][a-z0-9_\\-]{0,63}',
        placeholder: '例如 hangzhou-park', title: '小写字母或数字开头，可使用小写字母、数字、下划线和短横线' }),
      field('空间类型', kind));
    } else if (!toggle) {
      hint = '只修改显示名称，空间编码、类型、资料和成员权限保持不变。';
    } else {
      hint = space.active ? `停用「${space.name}」后，成员将无法访问。已有资料和角色会保留。`
        : `重新启用「${space.name}」后，成员将按原来的角色恢复访问。`;
    }
    edit(title, hint, fields, async (values) => {
      const method = space ? 'PATCH' : 'POST';
      const path = space ? base + '/' + space.id : base;
      const body = space ? { name: toggle ? space.name : values.get('name').trim(), active: toggle ? !space.active : space.active }
        : { name: values.get('name').trim(), code: values.get('code'), kind: values.get('kind') };
      const revision = space?.revision;
      const { data } = await request(path, { method, body, revision, key: attempt(method, path, body, revision) });
      await refresh();
      notice(`「${data.name}」${space ? (toggle ? (data.active ? '已启用' : '已停用') : '已更新') : '已创建，请点击「成员」分配空间角色'}。`);
    }, toggle ? title : '保存', true, attempt);
  }

  function members(space) {
    const attempt = createWriteAttempt();
    const search = node('input');
    search.type = 'search';
    search.maxLength = 128;
    search.placeholder = '输入姓名或登录名查找员工';
    const employees = node('select');
    employees.required = true;
    const role = node('select');
    role.name = 'role';
    role.required = true;
    const summary = node('p', '', 'muted small');
    summary.setAttribute('role', 'status');
    const entries = new Map();
    let generation = 0;
    let cursor;
    let query;
    function choose() {
      const entry = entries.get(employees.value);
      role.replaceChildren();
      if (!entry) return;
      if (entry.status !== 'DISABLED') {
        role.add(new Option('查看者', 'VIEWER'));
        role.add(new Option('空间管理员', 'SPACE_ADMIN'));
      } else {
        role.add(new Option('该账号已停用，请选择操作', ''));
      }
      if (entry.bindingId) role.add(new Option('移出空间', 'REMOVE'));
      role.value = entry.status === 'DISABLED' ? '' : entry.role === 'SPACE_ADMIN' ? 'SPACE_ADMIN' : 'VIEWER';
    }
    employees.addEventListener('change', choose);
    const more = button('加载更多员工', () => load(true));
    async function load(next = false) {
      const ticket = ++generation;
      more.hidden = true;
      if (!next) {
        entries.clear();
        employees.replaceChildren();
        role.replaceChildren();
        query = search.value.trim();
      }
      summary.textContent = '正在查找员工…';
      const params = new URLSearchParams({ q: query });
      if (next) params.set('cursor', cursor);
      try {
        const { data } = await request(`${base}/${space.id}/members?${params}`);
        if (generation !== ticket) return;
        for (const entry of data.items) {
          entries.set(entry.userId, entry);
          const label = entry.status === 'DISABLED' ? '账号已停用' : roles[entry.role] ?? '尚未加入';
          employees.add(new Option(`${entry.displayName}（${entry.loginName}） · ${label}`, entry.userId));
        }
        cursor = data.nextCursor;
        more.hidden = !cursor;
        summary.textContent = entries.size ? (query ? '搜索结果包含尚未加入的员工。' : '以下为当前成员，搜索可添加新成员。')
          : query ? '没有找到员工，请核对姓名或登录名。' : '暂无成员，请搜索员工后分配角色。';
        if (!next) choose();
      } catch (error) {
        if (generation === ticket) summary.textContent = error.message;
      }
    }
    const find = button('搜索员工', () => load());
    search.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') { event.preventDefault(); find.click(); }
    });
    edit(`${space.name} · 成员`, '每次保存一名员工的角色，其他空间的权限保持不变。', [
      field('查找员工', search), find, summary, field('员工', employees), more, field('空间角色', role),
    ], async (values) => {
      const entry = entries.get(employees.value);
      if (!entry || query !== search.value.trim()) throw new Error('请先搜索并选择员工。');
      const remove = values.get('role') === 'REMOVE';
      const path = `${base}/${space.id}/roles` + (remove ? '/' + entry.bindingId : '');
      const method = remove ? 'DELETE' : 'PUT';
      const body = remove ? undefined : { subjectType: 'USER', subjectId: entry.userId, role: values.get('role') };
      const revision = entry.revision;
      await request(path, { method, body, revision, key: attempt(method, path, body, revision) });
      await refresh();
      notice(`${entry.displayName} 的空间角色已更新。`);
    }, '保存角色', true, attempt);
    void load();
  }

  function row(space) {
    const tr = node('tr');
    cell(tr, space.name);
    cell(tr, space.code);
    cell(tr, space.kind === 'GROUP' ? '集团' : '景区');
    cell(tr, node('span', space.active ? '已启用' : '已停用', space.active ? 'text-success' : 'muted'));
    const actions = node('div', '', 'actions');
    if (space.active) actions.append(button('成员', () => members(space)));
    actions.append(button('编辑', () => manage(space)), button(space.active ? '停用' : '启用', () => manage(space, true)));
    cell(tr, actions);
    return tr;
  }
  return { create: () => manage(null), row };
}
