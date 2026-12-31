import test from 'node:test'
import assert from 'node:assert/strict'
import {
  ACTION_OPTIONS, buildSourceAclPayload, diffGrants, snapshotGrants, sortActions,
} from '../app/web/source-review.mjs'

const checkedAt = '2026-12-16T10:00:00.000Z'
const validUntil = '2026-12-16T10:05:00.000Z'

test('snapshotGrants flattens versions and sorts actions in canonical order', () => {
  const rows = snapshotGrants({
    versions: [
      { versionId: 'v1', grants: [{ externalUserKey: 'A', actions: ['PREVIEW', 'VIEW'] }] },
      { versionId: 'v2', grants: [{ externalUserKey: 'B', actions: ['AGENT_READ', 'VIEW', 'PREVIEW'] }] },
    ],
  })
  assert.deepEqual(rows, [
    { versionId: 'v1', externalUserKey: 'A', actions: ['VIEW', 'PREVIEW'] },
    { versionId: 'v2', externalUserKey: 'B', actions: ['VIEW', 'PREVIEW', 'AGENT_READ'] },
  ])
  assert.deepEqual(sortActions(['DOWNLOAD', 'VIEW', 'UNKNOWN']), ['VIEW', 'DOWNLOAD'])
})

test('diffGrants lists added and removed actions per version and employee', () => {
  const baseline = [
    { versionId: 'v1', externalUserKey: 'A', actions: ['VIEW', 'PREVIEW'] },
    { versionId: 'v2', externalUserKey: 'B', actions: ['VIEW', 'PREVIEW', 'DOWNLOAD'] },
  ]
  const current = [
    { versionId: 'v1', externalUserKey: 'A', actions: ['VIEW', 'PREVIEW'] },
    { versionId: 'v2', externalUserKey: 'B', actions: ['VIEW', 'PREVIEW'] },
    { versionId: 'v2', externalUserKey: 'C', actions: ['VIEW'] },
  ]
  const diff = diffGrants(baseline, current)
  assert.deepEqual(diff.added, [{ versionId: 'v2', externalUserKey: 'C', action: 'VIEW' }])
  assert.deepEqual(diff.removed, [{ versionId: 'v2', externalUserKey: 'B', action: 'DOWNLOAD' }])
  // 空员工行不参与差异；同一员工的不同版本互不影响。
  const blank = diffGrants(baseline, [...current, { versionId: 'v2', externalUserKey: '', actions: ['VIEW'] }])
  assert.deepEqual(blank, diff)
  assert.deepEqual(diffGrants(baseline, baseline), { added: [], removed: [] })
})

test('buildSourceAclPayload groups grants by version and derives agentAllowed', () => {
  const payload = buildSourceAclPayload({
    authorizationRef: '  proof-1  ',
    checkedAt,
    validUntil,
    rows: [
      { versionId: 'v2', externalUserKey: 'B', actions: ['DOWNLOAD', 'VIEW', 'PREVIEW'] },
      { versionId: 'v1', externalUserKey: 'A', actions: ['AGENT_READ', 'VIEW', 'PREVIEW'] },
      { versionId: 'v1', externalUserKey: 'Z', actions: ['VIEW'] },
    ],
  })
  assert.deepEqual(payload, {
    authorizationRef: 'proof-1',
    checkedAt,
    validUntil,
    agentAllowed: true,
    versions: [
      { versionId: 'v1', grants: [
        { externalUserKey: 'A', actions: ['VIEW', 'PREVIEW', 'AGENT_READ'] },
        { externalUserKey: 'Z', actions: ['VIEW'] },
      ] },
      { versionId: 'v2', grants: [
        { externalUserKey: 'B', actions: ['VIEW', 'PREVIEW', 'DOWNLOAD'] },
      ] },
    ],
  })
  // 只保留允许的五个字段，不把 GET 的只读字段回传。
  assert.deepEqual(Object.keys(payload).sort(), ['agentAllowed', 'authorizationRef', 'checkedAt', 'validUntil', 'versions'])
  const withoutAgent = buildSourceAclPayload({
    authorizationRef: 'proof', checkedAt, validUntil,
    rows: [{ versionId: 'v1', externalUserKey: 'A', actions: ['VIEW'] }],
  })
  assert.equal(withoutAgent.agentAllowed, false)
  assert.deepEqual(withoutAgent.versions, [{ versionId: 'v1', grants: [{ externalUserKey: 'A', actions: ['VIEW'] }] }])
})

test('buildSourceAclPayload validates evidence, times, limits and action dependencies', () => {
  const rows = [{ versionId: 'v1', externalUserKey: 'A', actions: ['VIEW'] }]
  const base = { authorizationRef: 'proof', checkedAt, validUntil, rows }
  assert.throws(() => buildSourceAclPayload({ ...base, authorizationRef: '   ' }), /授权依据/)
  assert.throws(() => buildSourceAclPayload({ ...base, checkedAt: validUntil, validUntil: checkedAt }), /晚于核验时间/)
  assert.throws(() => buildSourceAclPayload({ ...base, validUntilLimit: '2026-12-16T10:02:00.000Z' }), /上限/)
  assert.throws(() => buildSourceAclPayload({ ...base, rows: [{ versionId: 'v1', externalUserKey: 'A', actions: ['PREVIEW'] }] }), /查看/)
  assert.throws(() => buildSourceAclPayload({ ...base, rows: [{ versionId: 'v1', externalUserKey: 'A', actions: ['VIEW', 'AGENT_READ'] }] }), /预览/)
  assert.throws(() => buildSourceAclPayload({ ...base, rows: [
    { versionId: 'v1', externalUserKey: 'A', actions: ['VIEW'] },
    { versionId: 'v1', externalUserKey: 'A', actions: ['VIEW', 'PREVIEW'] },
  ] }), /重复/)
  const manyVersions = Array.from({ length: 51 }, (_, index) => ({
    versionId: `v${index}`, externalUserKey: 'A', actions: ['VIEW'],
  }))
  assert.throws(() => buildSourceAclPayload({ ...base, rows: manyVersions }), /50/)
  const manyUsers = Array.from({ length: 501 }, (_, index) => ({
    versionId: 'v1', externalUserKey: `U${index}`, actions: ['VIEW'],
  }))
  assert.throws(() => buildSourceAclPayload({ ...base, rows: manyUsers }), /500/)
  assert.equal(Object.keys(ACTION_OPTIONS).length, 6)
})
