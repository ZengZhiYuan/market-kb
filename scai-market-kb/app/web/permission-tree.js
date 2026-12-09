const directories = {
  '知识库': {
    '资料查阅': ['browse', 'search', 'preview', 'download'],
    '资料管理': ['upload', 'create_folder', 'rename', 'move', 'lifecycle', 'trash', 'restore', 'publishing', 'create_tag'],
    '我的资料': ['personal', 'favorites'],
  },
  '采集与审计': {
    '采集工作台': ['source_tasks', 'source_acl', 'source_config'],
    '操作记录': ['audit'],
  },
  '管理与接入': {
    '员工账号': ['accounts', 'space_roles', 'source_identities'],
    '客户端授权': ['workbuddy', 'codex'],
  },
};

export function permissionTree(host, catalog, selected, { inherited = [], roleOnly = false } = {}) {
  const labels = new Map(catalog.map(({ code, label }) => [code, label]));
  const checked = new Set(selected);
  const role = new Set(inherited);
  const branches = [];
  const leaves = [];

  function checkbox() {
    return Object.assign(document.createElement('input'), { type: 'checkbox', className: 'form-check-input' });
  }

  function branch(title, parent) {
    const details = document.createElement('details');
    details.open = true;
    const summary = document.createElement('summary');
    const control = checkbox();
    control.setAttribute('aria-label', '选择' + title);
    summary.append(control, title);
    details.append(summary);
    parent.append(details);
    branches.push({ details, control });
    control.addEventListener('change', () => {
      for (const child of details.querySelectorAll('input[type="checkbox"][name="module"]:enabled')) child.checked = control.checked;
      update();
    });
    return details;
  }

  const fragment = document.createDocumentFragment();
  for (const [menu, groups] of Object.entries(directories)) {
    const root = branch(menu, fragment);
    for (const [directory, codes] of Object.entries(groups)) {
      const folder = branch(directory, root);
      for (const code of codes) {
        if (!labels.has(code)) throw new Error('权限目录缺少配置项 ' + code);
        const label = document.createElement('label');
        const input = checkbox();
        Object.assign(input, { name: 'module', value: code, disabled: roleOnly || role.has(code),
          checked: role.has(code) || (!roleOnly && checked.has(code)) });
        if (!roleOnly && role.has(code) && checked.has(code)) {
          const direct = Object.assign(document.createElement('input'), { type: 'hidden', name: 'module', value: code });
          label.append(direct);
        }
        label.append(input, labels.get(code));
        if (role.has(code)) {
          const source = document.createElement('small');
          source.textContent = '角色已授予';
          label.append(source);
        }
        input.addEventListener('change', update);
        folder.append(label);
        leaves.push(input);
        labels.delete(code);
      }
    }
  }
  if (labels.size) throw new Error('权限项缺少所属目录 ' + [...labels.keys()].join('、'));
  const count = document.createElement('output');
  function update() {
    for (const { details, control } of branches) {
      const children = [...details.querySelectorAll('input[type="checkbox"][name="module"]')];
      control.disabled = children.every((input) => input.disabled);
      control.checked = children.every((input) => input.checked);
      control.indeterminate = !control.checked && children.some((input) => input.checked);
    }
    const effective = new Set([...role, ...leaves.filter((input) => input.checked).map((input) => input.value)]);
    count.textContent = '生效权限 ' + effective.size + ' 项';
  }
  host.replaceChildren(count, fragment);
  update();
}
