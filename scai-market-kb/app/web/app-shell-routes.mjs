const itemPath = /^\/kb\/items\/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
export const settingsViews = ['spaces', 'manage', 'audit', 'jobs', 'ops'];
const viewClasses = {
  workspace: 'kb-app', identity: 'kb-identity', dingtalk: 'kb-dingtalk', tags: 'kb-settings', naming: 'kb-settings',
};

export const VIEW_MODULES = {
  identity: './identity.js',
  tags: './space-tags.js',
  naming: './space-naming.js',
  dingtalk: './dingtalk/workspace.js',
};

export const VIEW_FRAGMENTS = {
  identity: 'identity.html',
  tags: 'space-tags.html',
  naming: 'space-naming.html',
  dingtalk: 'dingtalk/workspace.html',
};

export function resolveAppRoute(path, { localIdentity = true } = {}) {
  if (typeof path !== 'string' || !path) return null;
  if (localIdentity) {
    if (path === '/kb/workspace/tags') return { view: 'tags', title: '标签库 · 宋城企业知识库' };
    if (path === '/kb/workspace/naming') return { view: 'naming', title: '文件命名规则 · 宋城企业知识库' };
    if (path === '/kb/dingtalk') return { view: 'dingtalk', title: '钉钉工作台 · 宋城企业知识库' };
    if (path === '/kb/account') return { view: 'identity', title: '我的账号 · 宋城企业知识库' };
    if (path === '/kb/admin/users') return { view: 'identity', title: '员工账号管理 · 宋城企业知识库' };
    if (path === '/kb/login') return { view: 'identity', title: '登录 · 宋城企业知识库' };
    if (itemPath.test(path)) return { view: 'identity', title: '资料详情 · 宋城企业知识库' };
    if (path === '/kb/workspace' || path === '/kb') return { view: 'workspace', title: '宋城企业知识库' };
    return null;
  }
  if (path === '/kb' || itemPath.test(path)) return { view: 'workspace', title: '宋城企业知识库' };
  return null;
}

export function viewBodyClass(view) {
  return viewClasses[view] ?? '';
}

export function canSearch(me, { localIdentity = true } = {}) {
  return !localIdentity || (me?.modules ?? []).includes('search');
}

export function settingsViewsFor(me, { localIdentity = true } = {}) {
  if (!me) return [];
  const allows = (module) => !localIdentity || (me.modules ?? []).includes(module);
  const managed = (me.spaces ?? []).some((space) => space.role === 'SPACE_ADMIN');
  const available = (view) => {
    if (view === 'spaces') return localIdentity && me.systemAdmin && allows('space_roles');
    if (view === 'manage') return managed && (allows('lifecycle') || allows('publishing'));
    if (view === 'audit') return managed && allows('audit');
    return (managed || Boolean(me.systemAdmin)) && (allows('source_tasks') || allows('source_acl')
      || (view === 'ops' && me.systemAdmin && allows('source_config')));
  };
  return settingsViews.filter(available);
}
