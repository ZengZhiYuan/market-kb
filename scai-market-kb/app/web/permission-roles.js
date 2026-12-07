import { permissionTree } from '/kb/assets/permission-tree.js';

const $ = (id) => document.getElementById(id);
const rolesPath = '/api/v1/admin/module-templates';

export function setupRoles({ api, perform, notice, onChange }) {
  const form = $('role-form');
  const choice = $('role-choice');
  let catalog, roles, current;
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
        const reason = $('member-reason').value.trim();
        if (!reason) throw new Error('请填写成员变更原因。');
        await api(`/api/v1/admin/users/${person.userId}/role-membership`, {
          method: 'PUT', revision: person.revision,
          body: { roleId: role.id, roleRevision: role.revision, member: !person.member, reason },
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

  async function selectRole() {
    ++requestId;
    current = roles.find((role) => role.id === choice.value);
    form.elements.namedItem('name').value = current?.name ?? '';
    form.elements.reason.value = '';
    $('role-save').hidden = Boolean(current?.builtIn);
    $('role-copy').hidden = !current;
    permissionTree($('role-tree'), catalog, current?.modules ?? []);
    $('role-members').hidden = !current;
    $('member-search').value = $('member-reason').value = '';
    $('member-scope').value = 'true';
    if (current) await loadMembers();
  }

  function showChoices(id) {
    choice.replaceChildren(new Option('新建角色', ''), ...roles.map((r) => new Option(r.name + (r.builtIn ? '（内置）' : ''), r.id)));
    choice.value = id;
  }
  $('roles-tab').addEventListener('shown.bs.tab', () => void perform($('roles-tab'), async () => {
    form.hidden = $('role-members').hidden = true;
    ++requestId;
    const data = await api('/api/v1/admin/module-permissions');
    catalog = data.modules;
    roles = data.templates;
    showChoices(current?.id ?? roles[0]?.id ?? '');
    form.hidden = false;
    await selectRole();
  }));
  choice.addEventListener('change', () => void perform(choice, selectRole));
  async function save(copy) {
    const role = current;
    const edit = role && !copy;
    if (edit && role.builtIn) throw new Error('内置角色可另存为新角色。');
    if (!form.reportValidity()) return;
    const name = form.elements.namedItem('name').value.trim();
    if (copy && name === role.name) throw new Error('请为新角色填写不同的名称。');
    const body = { name, modules: new FormData(form).getAll('module'), reason: form.elements.reason.value.trim() };
    const saved = await api(edit ? rolesPath + '/' + role.id : rolesPath, {
      body, method: edit ? 'PUT' : 'POST', revision: edit ? role.revision : undefined,
    });
    roles = [...roles.filter((r) => r.id !== saved.id), saved];
    onChange();
    notice('角色「' + saved.name + '」已保存。');
    if (current !== role) return;
    showChoices(saved.id);
    await selectRole();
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
