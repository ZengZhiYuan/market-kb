import test from 'node:test'
import assert from 'node:assert/strict'
import { acceptsUploadFolder, canChooseUploadFolder, defaultUploadFolder } from '../app/web/upload-folder.mjs'

test('仅个人空间的新上传提供目录选择', () => {
  assert.equal(canChooseUploadFolder(null, { kind: 'PERSONAL' }), true)
  assert.equal(canChooseUploadFolder(null, { kind: 'GROUP' }), false)
  assert.equal(canChooseUploadFolder(null, null), false)
  // 上传新版本跟随原资料所在目录。
  assert.equal(canChooseUploadFolder({ id: 'item' }, { kind: 'PERSONAL' }), false)
})

test('上传目录只接受可手动写入的文件夹', () => {
  assert.equal(acceptsUploadFolder({ actions: ['VIEW', 'CREATE_FOLDER'] }), true)
  assert.equal(acceptsUploadFolder({ actions: ['VIEW'] }), false)
  assert.equal(acceptsUploadFolder(undefined), false)
})

test('默认上传目录优先使用指定文件夹和标签筛选目录', () => {
  const folder = { id: 'folder' }
  const active = { id: 'active' }
  const current = { id: 'current' }
  assert.equal(defaultUploadFolder(folder, active, current), folder)
  assert.equal(defaultUploadFolder(null, active, current), active)
  // 标签筛选位于根目录时返回 null，不退回当前浏览目录。
  assert.equal(defaultUploadFolder(null, null, current), null)
  // 未启用标签筛选时使用当前浏览目录。
  assert.equal(defaultUploadFolder(null, undefined, current), current)
  assert.equal(defaultUploadFolder(null, undefined, null), null)
})
