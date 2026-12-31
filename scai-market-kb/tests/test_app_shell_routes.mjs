import test from 'node:test'
import assert from 'node:assert/strict'
import {
  canSearch, resolveAppRoute, settingsViewsFor, viewBodyClass,
} from '../app/web/app-shell-routes.mjs'

const itemId = '01234567-89ab-cdef-0123-456789abcdef'

test('空间管理仅对有空间角色配置权限的本地系统管理员开放，无需已有空间', () => {
  const admin = { spaces: [], systemAdmin: true, modules: ['space_roles'] }
  assert.deepEqual(settingsViewsFor(admin), ['spaces'])
  assert.deepEqual(settingsViewsFor({ ...admin, systemAdmin: false }), [])
  assert.deepEqual(settingsViewsFor({ ...admin, modules: [] }), [])
  assert.ok(!settingsViewsFor(admin, { localIdentity: false }).includes('spaces'))
})

test('统一壳层解析工作台、账号、设置和钉钉页面', () => {
  assert.equal(resolveAppRoute('/kb/workspace').view, 'workspace')
  assert.equal(resolveAppRoute('/kb/account').view, 'identity')
  assert.equal(resolveAppRoute('/kb/admin/users').view, 'identity')
  assert.equal(resolveAppRoute(`/kb/items/${itemId}`).view, 'identity')
  assert.equal(resolveAppRoute('/kb/workspace/tags').view, 'tags')
  assert.equal(resolveAppRoute('/kb/workspace/naming').view, 'naming')
  assert.equal(resolveAppRoute('/kb/dingtalk').view, 'dingtalk')
  assert.equal(resolveAppRoute('/kb/login').view, 'identity')
  assert.equal(resolveAppRoute('/kb/assets/kb.js'), null)
})

test('旧版入口仍解析为知识库工作台', () => {
  assert.equal(resolveAppRoute('/kb', { localIdentity: false }).view, 'workspace')
  assert.equal(
    resolveAppRoute(`/kb/items/${itemId}`, { localIdentity: false }).view,
    'workspace',
  )
  assert.equal(resolveAppRoute('/kb/account', { localIdentity: false }), null)
  assert.equal(resolveAppRoute('/kb/workspace', { localIdentity: false }), null)
})

test('页面视图映射固定的页面样式类', () => {
  assert.equal(viewBodyClass('workspace'), 'kb-app')
  assert.equal(viewBodyClass('identity'), 'kb-identity')
  assert.equal(viewBodyClass('dingtalk'), 'kb-dingtalk')
  assert.equal(viewBodyClass('tags'), 'kb-settings')
  assert.equal(viewBodyClass('naming'), 'kb-settings')
  assert.equal(viewBodyClass('unknown'), '')
})

test('顶部搜索和设置入口按账号权限显示', () => {
  const me = {
    modules: ['browse', 'search', 'lifecycle', 'audit'],
    spaces: [{ role: 'SPACE_ADMIN' }],
    systemAdmin: false,
  }
  assert.equal(canSearch(me, { localIdentity: true }), true)
  assert.equal(canSearch({ modules: ['browse'] }, { localIdentity: true }), false)
  assert.equal(canSearch({ modules: [] }, { localIdentity: false }), true)
  assert.deepEqual(settingsViewsFor(me, { localIdentity: true }), ['manage', 'audit'])
  // 非本地身份不按模块裁剪，但设置入口仍取决于空间管理角色。
  assert.deepEqual(settingsViewsFor(me, { localIdentity: false }), ['manage', 'audit', 'jobs', 'ops'])
  assert.deepEqual(settingsViewsFor({ ...me, spaces: [] }, { localIdentity: false }), [])
  assert.deepEqual(
    settingsViewsFor({ ...me, spaces: [], systemAdmin: true }, { localIdentity: false }),
    ['jobs', 'ops'],
  )
  assert.deepEqual(settingsViewsFor({ ...me, spaces: [], modules: ['source_tasks'] }, { localIdentity: true }), [])
})
