import test from 'node:test'
import assert from 'node:assert/strict'
import {
  checkpointId, clearCheckpoints, manifestDigest, planResume, planUnknownCompletion, readCheckpoint, validParts,
  writeCheckpoint,
} from '../app/web/upload-checkpoint.mjs'

function memoryStorage({ fail = false } = {}) {
  const data = new Map()
  return {
    fail,
    get length() { return data.size },
    key(index) { return [...data.keys()][index] ?? null },
    getItem(key) { if (this.fail) throw new Error('denied'); return data.has(key) ? data.get(key) : null },
    setItem(key, value) {
      if (this.fail) throw new Error('quota')
      data.set(String(key), String(value))
    },
    removeItem(key) { if (this.fail) throw new Error('denied'); data.delete(String(key)) },
    dump() { return [...data.entries()] },
  }
}

function install(storage) {
  globalThis.sessionStorage = storage
  return storage
}

const baseSpec = {
  destination: { spaceId: 'space-1', parentId: null, normalizeName: true, autoTag: true },
  fileName: '方案.txt',
  sizeBytes: 12,
  contentType: 'text/plain',
  sha256: 'a'.repeat(64),
}

test('checkpointId isolates user, destination, parameters and file digest', async () => {
  install(memoryStorage())
  const id = await checkpointId('user-a', baseSpec)
  assert.equal(typeof id, 'string')
  assert.equal(await checkpointId('user-a', baseSpec), id)
  // destination 字段顺序变化不改变摘要。
  assert.equal(await checkpointId('user-a', {
    ...baseSpec, destination: { autoTag: true, normalizeName: true, parentId: null, spaceId: 'space-1' },
  }), id)
  assert.notEqual(await checkpointId('user-b', baseSpec), id)
  const variants = [
    { ...baseSpec, destination: { ...baseSpec.destination, spaceId: 'space-2' } },
    { ...baseSpec, destination: { ...baseSpec.destination, parentId: 'folder-1' } },
    { ...baseSpec, destination: { ...baseSpec.destination, targetItemId: 'item-1', expectedVersionId: 'v-1' } },
    { ...baseSpec, destination: { ...baseSpec.destination, namingRevision: 3, namingValues: { 活动: '巡游' } } },
    { ...baseSpec, destination: { ...baseSpec.destination, declaredSourcePlatform: 'DINGTALK' } },
    { ...baseSpec, destination: { ...baseSpec.destination, autoTag: false } },
    { ...baseSpec, fileName: '另一份.txt' },
    { ...baseSpec, sizeBytes: 13 },
    { ...baseSpec, contentType: 'text/markdown' },
    { ...baseSpec, sha256: 'b'.repeat(64) },
  ]
  const seen = new Set([id])
  for (const spec of variants) {
    const variant = await checkpointId('user-a', spec)
    assert.ok(!seen.has(variant), 'variant must map to a distinct checkpoint')
    seen.add(variant)
  }
})

test('checkpoint roundtrip stores only minimal identifiers and rejects malformed values', async () => {
  install(memoryStorage())
  const id = await checkpointId('user-a', baseSpec)
  assert.equal(readCheckpoint(id), null)
  const value = {
    userId: 'user-a',
    createKey: 'create-key',
    uploadId: 'upload-1',
    mode: 'MULTIPART',
    partSize: 8 * 1024 * 1024,
    partCount: 2,
    parts: [{ partNumber: 1, eTag: '"' + 'a'.repeat(32) + '"' }],
    completeKey: 'complete-key',
    manifestDigest: 'md',
    expiresAt: '2026-12-16T12:00:00+08:00',
  }
  assert.equal(writeCheckpoint(id, value), true)
  assert.deepEqual(readCheckpoint(id), value)
  const persisted = globalThis.sessionStorage.dump().map(([, raw]) => raw).join('\n')
  assert.ok(!persisted.includes('memory://'))
  assert.ok(!persisted.includes('Bearer'))
  assert.ok(!persisted.includes('方案.txt'))
  globalThis.sessionStorage.setItem('kb-upload:broken', '{not json')
  assert.equal(readCheckpoint('kb-upload:broken'), null)
  globalThis.sessionStorage.setItem('kb-upload:array', '[]')
  assert.equal(readCheckpoint('kb-upload:array'), null)
})

test('legacy multipart checkpoint migrates parts instead of discarding them', async () => {
  const storage = install(memoryStorage())
  const legacyKey = 'kb-multipart:' + JSON.stringify([
    'user-a', baseSpec.destination, baseSpec.fileName, baseSpec.sizeBytes, baseSpec.contentType, baseSpec.sha256,
  ])
  storage.setItem(legacyKey, JSON.stringify({
    spec: { uploadId: 'legacy-upload', partSize: 8 * 1024 * 1024, partCount: 2 },
    parts: [{ partNumber: 1, eTag: '"' + 'b'.repeat(32) + '"' }],
  }))
  const id = await checkpointId('user-a', baseSpec)
  const migrated = readCheckpoint(id)
  assert.equal(migrated.uploadId, 'legacy-upload')
  assert.equal(migrated.mode, 'MULTIPART')
  assert.equal(migrated.parts.length, 1)
  assert.equal(migrated.parts[0].partNumber, 1)
  assert.equal(storage.getItem(legacyKey), null)
  // 员工或目的地不匹配的旧记录不能迁移。
  const another = await checkpointId('user-b', baseSpec)
  assert.equal(readCheckpoint(another), null)
})

test('storage failure falls back to memory with warning flag, and clearCheckpoints isolates users', async () => {
  const broken = install(memoryStorage({ fail: true }))
  const id = await checkpointId('user-fallback', baseSpec)
  assert.equal(writeCheckpoint(id, { userId: 'user-fallback', createKey: 'k' }), false)
  assert.equal(readCheckpoint(id).createKey, 'k')
  assert.deepEqual(broken.dump(), [])

  const storage = install(memoryStorage())
  const aKey = 'kb-upload:a'
  const bKey = 'kb-upload:b'
  storage.setItem(aKey, JSON.stringify({ userId: 'user-a', createKey: 'a' }))
  storage.setItem(bKey, JSON.stringify({ userId: 'user-b', createKey: 'b' }))
  const legacyA = 'kb-multipart:' + JSON.stringify(['user-a', null, 'f', 1, 'text/plain', 'x'])
  const legacyB = 'kb-multipart:' + JSON.stringify(['user-b', null, 'f', 1, 'text/plain', 'x'])
  storage.setItem(legacyA, JSON.stringify({ spec: { uploadId: 'u' }, parts: [] }))
  storage.setItem(legacyB, JSON.stringify({ spec: { uploadId: 'u2' }, parts: [] }))
  assert.equal(clearCheckpoints('user-a'), 2)
  assert.equal(storage.getItem(aKey), null)
  assert.equal(storage.getItem(legacyA), null)
  assert.ok(storage.getItem(bKey))
  assert.ok(storage.getItem(legacyB))
})

test('validParts drops missing or malformed ETags and computes missing slices in order', () => {
  const tag = (hex) => '"' + hex.repeat(32) + '"'
  const parts = validParts([
    { partNumber: 1, eTag: tag('a') },
    { partNumber: 1, eTag: tag('b') },
    { partNumber: 2, eTag: '' },
    { partNumber: 3, eTag: 'missing' },
    { partNumber: 4, eTag: tag('c').toUpperCase() },
    { partNumber: 5, eTag: tag('d') },
    { partNumber: 0, eTag: tag('e') },
    null,
  ], 4)
  assert.deepEqual(parts, [
    { partNumber: 1, eTag: tag('a') },
    { partNumber: 4, eTag: tag('c').toUpperCase() },
  ])
})

test('planResume covers create replay, single/multipart resume, polling, result and terminal states', () => {
  const now = 1_800_000_000_000
  const tag = '"' + 'a'.repeat(32) + '"'
  // 有创建键、无会话号：原键重放创建；超出 24 小时重放期清理。
  assert.deepEqual(
    planResume({ checkpoint: { createKey: 'k', createdAt: now - 1000 }, status: null, now }),
    { action: 'REPLAY_CREATE', createKey: 'k' },
  )
  assert.equal(planResume({ checkpoint: { createKey: 'k', createdAt: now - 25 * 3600 * 1000 }, now }).action, 'CLEAR')
  assert.equal(planResume({ checkpoint: null, now }).action, 'NEW_CREATE')
  // 有会话号：必须先查询状态。
  assert.equal(planResume({ checkpoint: { uploadId: 'u' }, status: null, now }).action, 'QUERY')
  // CREATED 单文件需要原创建键重新签名；分片仅补缺失片。
  assert.equal(
    planResume({ checkpoint: { uploadId: 'u', mode: 'SINGLE', createKey: 'k' }, status: { state: 'CREATED' }, now }).action,
    'RESUME_SINGLE',
  )
  assert.equal(
    planResume({ checkpoint: { uploadId: 'u', mode: 'SINGLE' }, status: { state: 'CREATED' }, now }).action,
    'CLEAR',
  )
  const plan = planResume({
    checkpoint: {
      uploadId: 'u', mode: 'MULTIPART', partCount: 3,
      parts: [{ partNumber: 1, eTag: tag }, { partNumber: 3, eTag: '' }],
    },
    status: { state: 'CREATED' }, now,
  })
  assert.equal(plan.action, 'RESUME_MULTIPART')
  assert.deepEqual(plan.parts, [{ partNumber: 1, eTag: tag }])
  assert.deepEqual(plan.missingParts, [2, 3])
  // VERIFYING 只查进度，COMPLETED 展示原结果，FAILED/EXPIRED 清理并保留错误码。
  assert.equal(planResume({ checkpoint: { uploadId: 'u' }, status: { state: 'VERIFYING' }, now }).action, 'POLL')
  assert.equal(planResume({ checkpoint: { uploadId: 'u' }, status: { state: 'COMPLETED' }, now }).action, 'SHOW_RESULT')
  assert.deepEqual(
    planResume({ checkpoint: { uploadId: 'u' }, status: { state: 'FAILED', errorCode: 'UPLOAD_SHA256_MISMATCH' }, now }),
    { action: 'CLEAR', reason: 'UPLOAD_SHA256_MISMATCH' },
  )
  assert.deepEqual(
    planResume({ checkpoint: { uploadId: 'u' }, status: { state: 'EXPIRED' }, now }),
    { action: 'CLEAR', reason: 'EXPIRED' },
  )
})

test('planUnknownCompletion decides whether to retry completion or only poll', () => {
  assert.equal(planUnknownCompletion({ status: { state: 'CREATED' } }).action, 'RETRY_COMPLETE')
  assert.equal(planUnknownCompletion({ status: { state: 'VERIFYING' } }).action, 'POLL')
  assert.equal(planUnknownCompletion({ status: { state: 'COMPLETED' } }).action, 'SHOW_RESULT')
  assert.deepEqual(planUnknownCompletion({ status: { state: 'FAILED', errorCode: 'X' } }), { action: 'CLEAR', reason: 'X' })
  assert.equal(planUnknownCompletion({ status: null }).action, 'QUERY')
})

test('manifestDigest is stable across ordering and changes with content', async () => {
  const first = { partNumber: 1, eTag: '"' + 'a'.repeat(32) + '"' }
  const second = { partNumber: 2, eTag: '"' + 'b'.repeat(32) + '"' }
  assert.equal(await manifestDigest([first, second]), await manifestDigest([second, first]))
  assert.notEqual(
    await manifestDigest([first, second]),
    await manifestDigest([first, { ...second, eTag: '"' + 'c'.repeat(32) + '"' }]),
  )
})
