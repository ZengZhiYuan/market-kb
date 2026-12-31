// 侧栏当前选中项的纯内存存储：仅按员工 + 客户端 + 对话隔离保存引用标识。
// 不保存正文、标题、访问令牌或跨员工缓存；每次问答由宿主重新获取授权摘录。

const store = new Map();

function text(value) {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function contextParts(context) {
  if (!context || typeof context !== 'object') return null;
  const employee = text(context.employeeId) ?? text(context.employee);
  const client = text(context.clientId) ?? text(context.client);
  const conversation = text(context.conversationId) ?? text(context.conversation);
  if (!employee || !client || !conversation) return null;
  return { employee, client, conversation };
}

function contextKey(context) {
  const parts = contextParts(context);
  return parts ? JSON.stringify([parts.employee, parts.client, parts.conversation]) : null;
}

function cloneLocator(locator) {
  if (locator === undefined || locator === null) return null;
  if (typeof locator !== 'object' || Array.isArray(locator)) return null;
  try {
    const copy = JSON.parse(JSON.stringify(locator));
    return copy && typeof copy === 'object' && !Array.isArray(copy) ? copy : null;
  } catch {
    return null;
  }
}

function normalizeReference(reference) {
  if (!reference || typeof reference !== 'object' || Array.isArray(reference)) return null;
  const itemId = text(reference.itemId);
  const versionId = text(reference.versionId);
  if (!itemId || !versionId) return null;
  const rawLocator = reference.locator;
  if (rawLocator !== undefined && rawLocator !== null
      && (typeof rawLocator !== 'object' || Array.isArray(rawLocator))) return null;
  let locator = null;
  if (rawLocator !== undefined && rawLocator !== null) {
    try {
      locator = JSON.parse(JSON.stringify(rawLocator));
    } catch {
      return null;
    }
    if (!locator || typeof locator !== 'object' || Array.isArray(locator)) return null;
  }
  // 只保留这三项；正文、标题、令牌、对象键等额外字段一律丢弃。
  return { itemId, versionId, locator };
}

function copy(reference) {
  return reference === null ? null : {
    itemId: reference.itemId,
    versionId: reference.versionId,
    locator: reference.locator === null ? null : cloneLocator(reference.locator),
  };
}

export function select(context, reference) {
  const key = contextKey(context);
  const normalized = normalizeReference(reference);
  if (!key || !normalized) return null;
  store.set(key, normalized);
  return copy(normalized);
}

export function current(context) {
  const key = contextKey(context);
  if (!key) return null;
  return copy(store.get(key) ?? null);
}

export function clear(context) {
  if (context === null || context === undefined) {
    const count = store.size;
    store.clear();
    return count;
  }
  const parts = contextParts(context);
  if (parts) {
    return store.delete(JSON.stringify([parts.employee, parts.client, parts.conversation])) ? 1 : 0;
  }
  // 断开、换号时可能只知道员工/客户端：按已知维度清理，避免旧会话残留。
  if (!context || typeof context !== 'object') return 0;
  const employee = text(context.employeeId) ?? text(context.employee);
  const client = text(context.clientId) ?? text(context.client);
  if (!employee && !client) return 0;
  let removed = 0;
  for (const key of [...store.keys()]) {
    const [entryEmployee, entryClient] = JSON.parse(key);
    if ((!employee || entryEmployee === employee) && (!client || entryClient === client)) {
      store.delete(key);
      removed += 1;
    }
  }
  return removed;
}

export function clearAll() {
  store.clear();
}

export function canUseContext(context) {
  return contextKey(context) !== null;
}

export function contextIdentity(context) {
  return contextParts(context);
}
