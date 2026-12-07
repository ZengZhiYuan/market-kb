import { permissionTree } from '/kb/assets/permission-tree.js';

const $ = (id) => document.getElementById(id);
const rolesPath = '/api/v1/admin/module-templates';

export function setupRoles({ api, perform, notice, onChange }) {
  const form = $('role-form');
  let catalog, roles = [], current;
  let requestId = 0;
  let nextCursor, filter;

  async function loadMembers(append = false) {
    const role = current;
    const id = ++requestId;
    if (!append) {
      filter = { q: $('member-search').value.trim(), members_only: $('member-scope').value };
      $('role-member-rows').replaceChildren();
      $('member-empty').hidden = true;
      nextCursor = null;
    }
    $('member-more').hidden = true;
    const params = new URLSearchParams(filter);
    if (append) params.set('cursor', nextCursor);
    let result;
    try {
      result = await api(`${rolesPath}/${role.id}/members?${params}`);
    } catch (error) {
      if (id !== requestId) return;
      $('member-more').hidden = !nextCursor;
      throw error;
    }
    if (id !== requestId) return;
    for (const person of result.items) {
      const row = document.createElement('li');
      row.className = 'list-group-item member-row';
      const label = document.createElement('span');
      label.textContent = person.name + ' · ' + person.login;
      if (person.member && person.mode === 'PERSONAL') label.append('（仅按个人设置）');
      const action = document.createElement('button');
      action.type = 'button';
      action.className = 'btn btn-outline-secondary';
      action.textContent = person.member ? '移出角色' : '加入角色';
      action.addEventListener('click', () => void perform(action, async () => {
        await api(`/api/v1/admin/users/${person.userId}/role-membership`, {
          method: 'PUT', revision: person.revision,
          body: { roleId: role.id, roleRevision: role.revision, member: !person.member },
        });
        onChange();
        notice(person.name + (person.member ? '已移出' : '已加入') + '「' + role.name + '」。');
        if (current?.id === role.id) await loadMembers();
      }));
      row.append(label, action);
      $('role-member-rows').append(row);
    }
    nextCursor = result.nextCursor;
    $('member-more').hidden = !nextCursor;
    $('member-empty').hidden = !!$('role-member-rows').childElementCount;
  }

  async function openRole(role, members = false) {
    ++requestId;
    current = role;
    $('role-list').hidden = true;
    $('role-detail').hidden = false;
    $('role-detail-title').textContent = role ? role.name + (members ? ' · 成员管理' : ' · 角色权限') : '新增角色';
    form.hidden = members;
    $('role-members').hidden = !members;
    $('role-back').focus();
    if (members) {
      $('member-search').value = '';
      $('member-scope').value = 'true';
      await loadMembers();
      return;
    }
    form.elements.namedItem('name').value = current?.name ?? '';
    $('role-save').hidden = Boolean(current?.builtIn);
    $('role-copy').hidden = !current;
    permissionTree($('role-tree'), catalog, current?.modules ?? []);
  }

  function drawList() {
    const rows = $('role-rows');
    const search = $('role-search').value.trim().toLocaleLowerCase();
    rows.replaceChildren();
    for (const role of roles.filter((r) => r.name.toLocaleLowerCase().includes(search))) {
      const row = rows.insertRow();
      row.insertCell().textContent = role.name;
      row.insertCell().textContent = role.builtIn ? '内置角色' : '自定义角色';
      row.insertCell().textContent = role.modules.length + ' 项';
      const actions = row.insertCell();
      for (const [label, members] of [['配置权限', false], ['管理成员', true]]) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'admin-row-action';
        button.textContent = label;
        button.setAttribute('aria-label', label + ' ' + role.name);
        button.addEventListener('click', () => void perform(button, () => openRole(role, members)));
        actions.append(button);
      }
    }
    $('role-empty').hidden = rows.rows.length > 0;
  }
  function showList() {
    ++requestId;
    current = null;
    $('role-list').hidden = false;
    $('role-detail').hidden = form.hidden = $('role-members').hidden = true;
    drawList();
  }
  $('roles-tab').addEventListener('shown.bs.tab', () => void perform($('roles-tab'), async () => {
    roles = [];
    showList();
    $('role-empty').hidden = true;
    $('role-new').disabled = true;
    const data = await api('/api/v1/admin/module-permissions');
    catalog = data.modules;
    roles = data.templates;
    drawList();
    $('role-new').disabled = false;
  }));
  $('role-search').addEventListener('input', drawList);
  $('role-back').addEventListener('click', () => { showList(); $('role-search').focus(); });
  $('role-new').addEventListener('click', () => void perform($('role-new'), () => openRole(null)));
  async function save(copy) {
    const role = current;
    const edit = role && !copy;
    if (edit && role.builtIn) throw new Error('内置角色可另存为新角色。');
    if (!form.reportValidity()) return;
    const name = form.elements.namedItem('name').value.trim();
    if (copy && name === role.name) throw new Error('请为新角色填写不同的名称。');
    const body = { name, modules: new FormData(form).getAll('module') };
    const saved = await api(edit ? rolesPath + '/' + role.id : rolesPath, {
      body, method: edit ? 'PUT' : 'POST', revision: edit ? role.revision : undefined,
    });
    roles = [...roles.filter((r) => r.id !== saved.id), saved];
    onChange();
    notice('角色「' + saved.name + '」已保存。');
    if (current !== role || $('role-detail').hidden) return;
    $('role-search').value = '';
    showList();
    $('role-search').focus();
  }
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    void perform($('role-save'), () => save(false));
  });
  $('role-copy').addEventListener('click', (event) => void perform(event.currentTarget, () => save(true)));
  $('member-filter').addEventListener('submit', (event) => {
    event.preventDefault();
    void perform(event.submitter, () => loadMembers());
  });
  $('member-scope').addEventListener('change', (event) => void perform(event.currentTarget, () => loadMembers()));
  $('member-more').addEventListener('click', (event) => void perform(event.currentTarget, () => loadMembers(true)));
}
