import test from 'node:test'
import assert from 'node:assert/strict'
import { catalogKinds, fileTypes, isTreeType, kindsForType } from '../app/web/catalog-tree.mjs'

const nonDocumentKinds = Object.keys(fileTypes).filter((kind) => !['DOCUMENT', 'FOLDER'].includes(kind))

test('文档标签目录请求同时保留文件夹并仅返回文档', () => {
  const kinds = catalogKinds('document')
  assert.deepEqual([...kinds].sort(), ['DOCUMENT', 'FOLDER'])
  for (const kind of nonDocumentKinds) assert.equal(kinds.includes(kind), false)
  // 搜索仍只检索文档，不请求文件夹。
  assert.deepEqual(kindsForType('document'), ['DOCUMENT'])
})

test('全部资料与个人空间的文档、全部标签启用目录树', () => {
  assert.equal(isTreeType('all'), true)
  assert.equal(isTreeType('document'), true)
  assert.equal(isTreeType('chat'), false)
  assert.equal(isTreeType('meeting'), false)
})

test('其他目录类型过滤请求保持不变', () => {
  assert.deepEqual(catalogKinds('all'), [])
  assert.deepEqual([...catalogKinds('chat')].sort(), ['CHAT_ATTACHMENT', 'CHAT_MESSAGE'])
  assert.deepEqual(
    [...catalogKinds('meeting')].sort(),
    ['MEETING_ATTACHMENT', 'MEETING_MINUTES', 'MEETING_RECORDING', 'MEETING_TRANSCRIPT'],
  )
})
