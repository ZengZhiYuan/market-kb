import test from 'node:test'
import assert from 'node:assert/strict'
import {
  computeTagChanges, normalizeTagText, tagLibrarySignature, tagsMatchFilter,
} from '../app/web/tag-logic.mjs'

test('incremental tag edits only send changed associations', () => {
  // 打开弹窗后自动打标签新增的标签不在初始集合中，保存时不会被误移除。
  assert.deepEqual(computeTagChanges(new Set(['a', 'c']), new Set(['a', 'b'])), {
    added: ['c'], removed: ['b'],
  })
  // 取消勾选和移除全部标签。
  assert.deepEqual(computeTagChanges(new Set(), new Set(['a', 'b'])), {
    added: [], removed: ['a', 'b'],
  })
  // 无变化时提交空增量，重复添加同一标签不会重复。
  assert.deepEqual(computeTagChanges(new Set(['b', 'a']), new Set(['a', 'b'])), {
    added: [], removed: [],
  })
  assert.deepEqual(computeTagChanges(new Set(['a', 'a']), new Set()), { added: ['a'], removed: [] })
})

test('tag filter matches any or all selected tags and treats empty selection as all', () => {
  const tags = [{ id: 't1' }, { id: 't2' }]
  assert.equal(tagsMatchFilter(tags, new Set(), 'ALL'), true)
  assert.equal(tagsMatchFilter(tags, new Set(['t1']), 'ANY'), true)
  assert.equal(tagsMatchFilter(tags, new Set(['t1', 't3']), 'ANY'), true)
  assert.equal(tagsMatchFilter(tags, new Set(['t1', 't3']), 'ALL'), false)
  assert.equal(tagsMatchFilter(tags, new Set(['t1', 't2']), 'ALL'), true)
  assert.equal(tagsMatchFilter([], new Set(['t1']), 'ANY'), false)
})

test('tag search text normalizes width, case and surrounding whitespace', () => {
  assert.equal(normalizeTagText('  ＡＢＣ 标签  '), 'abc 标签')
  assert.equal(normalizeTagText(undefined), '')
})

test('library signature detects category, tag, color, status and count changes', () => {
  const base = {
    categories: [{ id: 'c2', name: '二' }, { id: 'c1', name: '一' }],
    tags: [
      { id: 't2', name: '标签二', color: '#0F766E', categoryId: 'c2', active: true, itemCount: 0 },
      { id: 't1', name: '标签一', color: '#2563EB', categoryId: 'c1', active: true, itemCount: 2 },
    ],
  }
  const reordered = { ...base, categories: [...base.categories].reverse(), tags: [...base.tags].reverse() }
  assert.equal(tagLibrarySignature(base), tagLibrarySignature(reordered))
  const changes = [
    { ...base, categories: [{ id: 'c1', name: '一改' }, base.categories[0]] },
    { ...base, tags: [{ ...base.tags[0] }, { ...base.tags[1], name: '改名' }] },
    { ...base, tags: [{ ...base.tags[0] }, { ...base.tags[1], color: '#C2410C' }] },
    { ...base, tags: [{ ...base.tags[0] }, { ...base.tags[1], categoryId: 'c2' }] },
    { ...base, tags: [{ ...base.tags[0] }, { ...base.tags[1], active: false }] },
    { ...base, tags: [{ ...base.tags[0] }, { ...base.tags[1], itemCount: 3 }] },
  ]
  const baseline = tagLibrarySignature(base)
  for (const changed of changes) {
    assert.notEqual(tagLibrarySignature(changed), baseline)
  }
})
