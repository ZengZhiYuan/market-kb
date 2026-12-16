// 一次打开的写入表单复用同一个 Idempotency-Key；参数或修订号变化时视为新操作。

function canonical(value) {
  if (value === undefined) return 'u'
  if (value === null) return 'n'
  if (typeof value === 'string') return 's' + JSON.stringify(value)
  if (typeof value === 'number') return 'd' + String(value)
  if (typeof value === 'boolean') return 'b' + String(value)
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']'
  if (value instanceof Date) return 't' + value.toISOString()
  if (typeof value === 'object') {
    const entries = Object.keys(value).sort()
      .map((key) => JSON.stringify(key) + ':' + canonical(value[key]))
    return '{' + entries.join(',') + '}'
  }
  return 'x' + JSON.stringify(String(value))
}

export function canonicalJson(value) {
  return canonical(value)
}

export function createWriteAttempt() {
  const keys = new Map()
  const keyFor = (method, path, body, revision, connectionRevision) => {
    const signature = [
      String(method),
      String(path),
      canonical(body),
      canonical(revision),
      canonical(connectionRevision),
    ].join('\u0001')
    if (!keys.has(signature)) keys.set(signature, crypto.randomUUID())
    return keys.get(signature)
  }
  keyFor.clear = () => keys.clear()
  return keyFor
}
