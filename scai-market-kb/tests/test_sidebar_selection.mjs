import test from 'node:test'
import assert from 'node:assert/strict'
import {
  canUseContext, clear, clearAll, contextIdentity, current, select,
} from '../integrations/workbuddy/sidebar/selection.js'
import { createSidebarHost } from '../integrations/workbuddy/sidebar/host.js'

const ctxA1 = { employeeId: 'employee-a', clientId: 'workbuddy-personal', conversationId: 'conversation-1' }
const ctxA2 = { employeeId: 'employee-a', clientId: 'workbuddy-personal', conversationId: 'conversation-2' }
const ctxA1OtherClient = { employeeId: 'employee-a', clientId: 'workbuddy-enterprise', conversationId: 'conversation-1' }
const ctxB1 = { employeeId: 'employee-b', clientId: 'workbuddy-personal', conversationId: 'conversation-1' }

const refOne = { itemId: 'item-one', versionId: 'version-one-1', locator: { page: 3, ordinal: 1 } }
const refTwo = { itemId: 'item-two', versionId: 'version-two-1', locator: { startMs: 1250 } }

test.beforeEach(() => clearAll())

test('same-name selections stay isolated per employee, client and conversation', () => {
  assert.deepEqual(select(ctxA1, refOne), refOne)
  assert.deepEqual(select(ctxA2, refTwo), refTwo)
  assert.deepEqual(current(ctxA1), refOne)
  assert.deepEqual(current(ctxA2), refTwo)
  assert.equal(current(ctxA1OtherClient), null)
  assert.equal(current(ctxB1), null)

  // 同名文件分别保存在不同对话，互不覆盖；发布 V2 不改变已存 V1 引用。
  const mutated = select(ctxA1OtherClient, { itemId: 'item-one', versionId: 'version-one-1', locator: null })
  assert.ok(mutated)
  assert.deepEqual(current(ctxA1), refOne)
  assert.deepEqual(current(ctxA2), refTwo)
  assert.equal(current(ctxB1), null)

  // 账号切换后同一客户端/对话编号不会读到其他人的选择。
  assert.deepEqual(select(ctxB1, { itemId: 'item-b', versionId: 'version-b-1', locator: null }), {
    itemId: 'item-b', versionId: 'version-b-1', locator: null,
  })
  assert.deepEqual(current(ctxA1), refOne)
  clear({ employeeId: 'employee-a' })
  assert.equal(current(ctxA1), null)
  assert.equal(current(ctxA2), null)
  assert.equal(current(ctxA1OtherClient), null)
  assert.deepEqual(current(ctxB1), { itemId: 'item-b', versionId: 'version-b-1', locator: null })
})

test('selection stores only identifiers and returns isolated clones', () => {
  const locator = { page: 2, nested: { ordinal: 0 } }
  const stored = select(ctxA1, {
    itemId: 'item-one', versionId: 'version-one-1', locator,
    title: '同名文件标题不应保存', body: '正文不应保存', accessToken: 'secret-token', ossKey: 'private/key',
  })
  assert.deepEqual(stored, { itemId: 'item-one', versionId: 'version-one-1', locator: { page: 2, nested: { ordinal: 0 } } })
  locator.page = 99
  locator.nested.ordinal = 99
  const first = current(ctxA1)
  assert.deepEqual(first, { itemId: 'item-one', versionId: 'version-one-1', locator: { page: 2, nested: { ordinal: 0 } } })
  first.locator.page = 100
  first.itemId = 'changed'
  assert.deepEqual(current(ctxA1), { itemId: 'item-one', versionId: 'version-one-1', locator: { page: 2, nested: { ordinal: 0 } } })
  assert.equal(select(ctxA1, { itemId: 'item-one' }), null)
  assert.equal(select(ctxA1, { itemId: 'item-one', versionId: 'v1', locator: 'not-object' }), null)
  // 无效引用不覆盖原选择。
  assert.equal(current(ctxA1).versionId, 'version-one-1')
})

test('missing conversation identity disables cross-message reuse', () => {
  const noConversation = { employeeId: 'employee-a', clientId: 'workbuddy-personal' }
  assert.equal(canUseContext(noConversation), false)
  assert.equal(select(noConversation, refOne), null)
  assert.equal(current(noConversation), null)
  assert.equal(current({ ...ctxA1, conversationId: '   ' }), null)
  assert.deepEqual(contextIdentity({ employee: 'employee-a', client: 'workbuddy-personal', conversation: 'c-1' }), {
    employee: 'employee-a', client: 'workbuddy-personal', conversation: 'c-1',
  })
  // 清除已知员工/客户端维度时不影响其他员工。
  select(ctxA1, refOne)
  select(ctxA2, refTwo)
  select(ctxB1, refOne)
  assert.equal(clear(noConversation), 2)
  assert.equal(current(ctxA1), null)
  assert.equal(current(ctxA2), null)
  assert.deepEqual(current(ctxB1), refOne)
})

test('host drops late responses after switching conversation or account', async () => {
  const pending = new Map()
  const loadExcerpt = (request) => new Promise((resolve) => {
    pending.set(`${request.context.employeeId}:${request.context.conversationId}:${request.question}`, () => resolve({
      citation: `kb://items/${request.reference.itemId}/versions/${request.reference.versionId}`,
      content: request.context.conversationId === 'conversation-1' ? '对话一方案正文' : '对话二同名文件正文',
    }))
  })
  const host = createSidebarHost({ loadExcerpt })

  assert.equal(host.open(ctxA1), null)
  assert.deepEqual(host.select(ctxA1, refOne), refOne)
  const lateForConversationOne = host.ask(ctxA1, '对话一的问题')
  // 切到对话二前先选择对话二的同名另一文件，再发起对话二请求。
  host.open(ctxA2)
  assert.equal(host.currentAnswer(), null)
  host.select(ctxA2, refTwo)
  // 旧上下文仍在进行中的响应即使晚到也不能写回当前对话。
  const currentForConversationTwo = host.ask(ctxA2, '对话二的问题')

  pending.get('employee-a:conversation-2:对话二的问题')()
  const answerTwo = await currentForConversationTwo
  assert.equal(answerTwo.reference.itemId, 'item-two')
  assert.equal(answerTwo.reference.versionId, 'version-two-1')
  assert.equal(answerTwo.excerpt.content, '对话二同名文件正文')
  assert.deepEqual(host.currentAnswer(), answerTwo)

  pending.get('employee-a:conversation-1:对话一的问题')()
  assert.equal(await lateForConversationOne, null)
  assert.deepEqual(host.currentAnswer(), answerTwo)

  // 同对话旧请求迟到也不能覆盖较新回答。
  host.open(ctxA1)
  assert.deepEqual(host.current(ctxA1), refOne)
  const first = host.ask(ctxA1, '第一问')
  const second = host.ask(ctxA1, '第二问')
  pending.get('employee-a:conversation-1:第二问')()
  const latest = await second
  pending.get('employee-a:conversation-1:第一问')()
  assert.equal(await first, null)
  assert.deepEqual(host.currentAnswer(), latest)
  assert.equal(latest.question, undefined)

  // 换号清理旧员工选择，旧账号迟到响应丢弃。
  const lateBeforeSwitch = host.ask(ctxA1, '换号前问题')
  host.switchAccount(ctxB1)
  assert.equal(host.current(ctxA1), null)
  assert.equal(host.current(ctxB1), null)
  assert.deepEqual(host.select(ctxB1, refTwo), refTwo)
  pending.get('employee-a:conversation-1:换号前问题')()
  assert.equal(await lateBeforeSwitch, null)
  assert.equal(host.currentAnswer(), null)
  // 断开后清空选择，未选中的提问不触发摘录获取。
  host.disconnect(ctxB1)
  assert.equal(host.current(ctxB1), null)
  assert.equal(await host.ask(ctxB1, '断开后问题'), null)
})

test('host requires explicit session before selecting and clears on revoke', async () => {
  const host = createSidebarHost({ loadExcerpt: async () => ({ citation: 'kb://x', content: '正文' }) })
  assert.equal(host.open({ employeeId: 'employee-a', clientId: 'workbuddy-personal' }), null)
  assert.equal(host.select({ employeeId: 'employee-a', clientId: 'workbuddy-personal' }, refOne), null)
  assert.equal(host.open(ctxA1), null)
  assert.deepEqual(host.select(ctxA1, refOne), refOne)
  const answer = await host.ask(ctxA1, '问题')
  assert.equal(answer.reference.versionId, 'version-one-1')
  host.revoke(ctxA1)
  assert.equal(host.current(ctxA1), null)
  assert.equal(host.currentAnswer(), null)
  assert.equal(await host.ask(ctxA1, '撤权后问题'), null)
})
