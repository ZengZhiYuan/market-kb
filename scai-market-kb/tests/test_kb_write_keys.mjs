import test from 'node:test'
import assert from 'node:assert/strict'
import { createWriteAttempt } from '../app/web/write-attempt.mjs'

test('test_same_submit_reuses_key', () => {
  const keyFor = createWriteAttempt()
  const first = keyFor('PATCH', '/items/a', { title: '甲' }, 7)
  assert.equal(keyFor('PATCH', '/items/a', { title: '甲' }, 7), first)
  // 对象键顺序变化不构成新操作。
  assert.equal(keyFor('PATCH', '/items/a', { parentId: null, title: '甲' }, 7),
    keyFor('PATCH', '/items/a', { title: '甲', parentId: null }, 7))
  // 嵌套对象同样按稳定顺序比较。
  const nested = { body: { b: 2, a: 1 }, items: [{ id: 'x', rev: 1 }] }
  const ordered = { items: [{ rev: 1, id: 'x' }], body: { a: 1, b: 2 } }
  assert.equal(keyFor('POST', '/items/a', nested, 7), keyFor('POST', '/items/a', ordered, 7))
})

test('test_changed_input_rotates_key', () => {
  const keyFor = createWriteAttempt()
  const base = keyFor('PATCH', '/items/a', { title: '甲' }, 7)
  assert.notEqual(keyFor('PATCH', '/items/a', { title: '乙' }, 7), base)
  assert.notEqual(keyFor('PATCH', '/items/b', { title: '甲' }, 7), base)
  assert.notEqual(keyFor('POST', '/items/a', { title: '甲' }, 7), base)
  assert.notEqual(keyFor('PATCH', '/items/a', { title: '甲' }, 8), base)
  assert.notEqual(keyFor('PATCH', '/items/a', { title: '甲' }, 7, 2), base)
  assert.notEqual(keyFor('PATCH', '/items/a', { title: '甲' }, 7, 3), keyFor('PATCH', '/items/a', { title: '甲' }, 7, 2))
  // 目标目录、删除原因、数组顺序变化都视为新操作。
  assert.notEqual(keyFor('PATCH', '/items/a', { parentId: 'p1' }, 7), keyFor('PATCH', '/items/a', { parentId: 'p2' }, 7))
  assert.notEqual(keyFor('POST', '/trash', { reason: '整理' }, 7), keyFor('POST', '/trash', { reason: '误删除' }, 7))
  assert.notEqual(keyFor('POST', '/items', { items: ['a', 'b'] }, 7), keyFor('POST', '/items', { items: ['b', 'a'] }, 7))
  // 缺省、显式 null 和空值互相区分。
  const missing = keyFor('PATCH', '/items/a', {}, 7)
  assert.notEqual(keyFor('PATCH', '/items/a', { reason: null }, 7), missing)
  assert.notEqual(keyFor('PATCH', '/items/a', { reason: '' }, 7), keyFor('PATCH', '/items/a', { reason: null }, 7))
  assert.notEqual(keyFor('PATCH', '/items/a', {}, 7, undefined), keyFor('PATCH', '/items/a', {}, 7, null))
})

test('new attempt and release rotate key after completion or account change', () => {
  const keyFor = createWriteAttempt()
  const first = keyFor('PATCH', '/items/a', { title: '甲' }, 7)
  assert.notEqual(createWriteAttempt()('PATCH', '/items/a', { title: '甲' }, 7), first)
  keyFor.clear()
  assert.notEqual(keyFor('PATCH', '/items/a', { title: '甲' }, 7), first)
  // 释放后再次提交同一参数仍稳定，直到下一次释放。
  const rotated = keyFor('PATCH', '/items/a', { title: '甲' }, 7)
  assert.equal(keyFor('PATCH', '/items/a', { title: '甲' }, 7), rotated)
})
