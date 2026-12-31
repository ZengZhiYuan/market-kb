// 侧栏宿主适配原型：模拟真实 WorkBuddy 宿主的会话切换、选中事件与迟到响应保护。
// 真实宿主尚未提供可验证的当前会话身份/选中事件时，不启用跨消息自动复用选择。

import { clear, contextIdentity, current, select } from './selection.js';

function sameContext(left, right) {
  const a = contextIdentity(left);
  const b = contextIdentity(right);
  return Boolean(a && b && a.employee === b.employee && a.client === b.client && a.conversation === b.conversation);
}

export function createSidebarHost({ loadExcerpt, onChange = () => {} } = {}) {
  if (typeof loadExcerpt !== 'function') throw new TypeError('loadExcerpt is required');
  let active = null;
  let revision = 0;
  let answer = null;

  function notify() {
    onChange({ answer });
  }

  return {
    open(context) {
      const identity = contextIdentity(context);
      if (!identity) {
        // 无法可靠取得员工、客户端和对话标识时禁用跨消息选择复用。
        active = null;
        ++revision;
        answer = null;
        notify();
        return null;
      }
      active = { employeeId: identity.employee, clientId: identity.client, conversationId: identity.conversation };
      ++revision;
      answer = null;
      notify();
      return current(active);
    },
    select(context, reference) {
      if (!sameContext(active, context)) return null;
      const stored = select(context, reference);
      notify();
      return stored;
    },
    current(context) {
      return sameContext(active, context) ? current(context) : null;
    },
    async ask(context, question) {
      if (!sameContext(active, context)) return null;
      const reference = current(context);
      if (!reference) return null;
      const ticket = ++revision;
      const selected = { ...reference, locator: reference.locator ? { ...reference.locator } : null };
      // 每次问答重新获取授权摘录；这里不读写选择中的正文或令牌。
      const excerpt = await loadExcerpt({
        context: { ...active },
        reference: selected,
        question,
      });
      if (ticket !== revision || !sameContext(active, context)) return null;
      answer = { context: { ...active }, reference: selected, excerpt };
      notify();
      return answer;
    },
    disconnect(context) {
      if (context) clear(context);
      else clear({ employeeId: active?.employeeId, clientId: active?.clientId });
      if (!context || sameContext(active, context)) {
        active = null;
        answer = null;
      }
      ++revision;
      notify();
      return true;
    },
    switchAccount(nextContext) {
      if (active) clear({ employeeId: active.employeeId });
      answer = null;
      ++revision;
      return this.open(nextContext);
    },
    revoke(context) {
      clear(context ?? active ?? undefined);
      if (!context || sameContext(active, context)) {
        answer = null;
      }
      ++revision;
      notify();
      return true;
    },
    currentAnswer() {
      return answer;
    },
  };
}
