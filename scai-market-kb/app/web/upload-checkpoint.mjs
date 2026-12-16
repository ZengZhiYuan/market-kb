// 同页签上传断点：仅保存恢复所需的最少标识，不保存签名地址、文件字节、令牌或明文表单。
import { canonicalJson } from './write-attempt.mjs'

const PREFIX = 'kb-upload:'
const LEGACY_PREFIX = 'kb-multipart:'
const REPLAY_WINDOW_MS = 24 * 60 * 60 * 1000
const memory = new Map()

function storage() {
  try {
    const value = globalThis.sessionStorage
    if (value && typeof value.getItem === 'function' && typeof value.setItem === 'function'
      && typeof value.removeItem === 'function' && typeof value.key === 'function') return value
  } catch {
    // 浏览器禁用或隐私模式时退回内存，刷新后不再保留。
  }
  return null
}

function readRaw(key) {
  const target = storage()
  if (target) {
    try {
      const value = target.getItem(key)
      if (typeof value === 'string') return value
    } catch {
      // 继续尝试内存副本。
    }
  }
  return memory.has(key) ? memory.get(key) : null
}

function writeRaw(key, value) {
  const text = JSON.stringify(value)
  const target = storage()
  if (target) {
    try {
      target.setItem(key, text)
      memory.delete(key)
      return true
    } catch {
      // 存储配额或权限失败时保留内存副本。
    }
  }
  memory.set(key, text)
  return false
}

function removeRaw(key) {
  memory.delete(key)
  const target = storage()
  if (target) {
    try { target.removeItem(key) } catch { /* 存储不可用 */ }
  }
}

function allKeys() {
  const keys = new Set(memory.keys())
  const target = storage()
  if (target) {
    try {
      for (let index = 0; index < target.length; index += 1) {
        const key = target.key(index)
        if (typeof key === 'string') keys.add(key)
      }
    } catch {
      // 仅使用内存键。
    }
  }
  return [...keys]
}

async function sha256Hex(text) {
  const bytes = new TextEncoder().encode(text)
  const digest = await crypto.subtle.digest('SHA-256', bytes)
  return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, '0')).join('')
}

function normalizeSpec(spec) {
  const source = spec && typeof spec === 'object' ? spec : {}
  return canonicalJson({
    destination: source.destination ?? null,
    fileName: source.fileName ?? null,
    sizeBytes: source.sizeBytes ?? null,
    contentType: source.contentType ?? null,
    sha256: source.sha256 ?? null,
  })
}

function legacyKey(userId, spec) {
  if (!spec || typeof spec !== 'object' || !spec.destination) return null
  return LEGACY_PREFIX + JSON.stringify([
    userId, spec.destination, spec.fileName, spec.sizeBytes, spec.contentType, spec.sha256,
  ])
}

export async function checkpointId(userId, spec) {
  const id = PREFIX + await sha256Hex(canonicalJson({ userId, spec: normalizeSpec(spec) }))
  if (readRaw(id) === null) {
    // 旧版分片断点：员工、目的地、文件摘要匹配时迁移 uploadId 和分片回执，不直接丢弃。
    const oldKey = legacyKey(userId, spec)
    const old = oldKey ? readRaw(oldKey) : null
    if (old) {
      try {
        const parsed = JSON.parse(old)
        const session = parsed?.spec
        if (session && typeof session.uploadId === 'string' && session.uploadId) {
          writeRaw(id, {
            userId,
            uploadId: session.uploadId,
            mode: Number.isInteger(session.partCount) && session.partCount > 0 ? 'MULTIPART' : 'SINGLE',
            partSize: session.partSize ?? null,
            partCount: session.partCount ?? null,
            parts: Array.isArray(parsed.parts) ? parsed.parts : [],
            createdAt: Date.now(),
            expiresAt: null,
            migratedLegacy: true,
          })
          removeRaw(oldKey)
        }
      } catch {
        // 旧记录损坏时忽略，不影响新上传。
      }
    }
  }
  return id
}

export function readCheckpoint(id) {
  const raw = readRaw(id)
  if (typeof raw !== 'string') return null
  try {
    const value = JSON.parse(raw)
    return value && typeof value === 'object' && !Array.isArray(value) ? value : null
  } catch {
    return null
  }
}

export function writeCheckpoint(id, value) {
  return writeRaw(id, value)
}

export function clearCheckpoint(id) {
  if (typeof id === 'string') removeRaw(id)
}

export function clearCheckpoints(userId) {
  let removed = 0
  for (const key of allKeys()) {
    if (!key.startsWith(PREFIX) && !key.startsWith(LEGACY_PREFIX)) continue
    const raw = readRaw(key)
    if (typeof raw !== 'string') continue
    let owner = null
    if (key.startsWith(PREFIX)) {
      try { owner = JSON.parse(raw)?.userId } catch { owner = null }
    } else {
      try { owner = JSON.parse(key.slice(LEGACY_PREFIX.length))?.[0] } catch { owner = null }
    }
    if (owner === userId) {
      removeRaw(key)
      removed += 1
    }
  }
  return removed
}

const ETAG = /^(?:[0-9a-f]{32}|"[0-9a-f]{32}")$/i

export function validParts(parts, partCount) {
  const accepted = new Map()
  if (!Number.isInteger(partCount) || partCount < 1 || !Array.isArray(parts)) return []
  for (const entry of parts) {
    if (!entry || !Number.isInteger(entry.partNumber)) continue
    const number = entry.partNumber
    if (number < 1 || number > partCount || accepted.has(number)) continue
    const eTag = typeof entry.eTag === 'string' ? entry.eTag : ''
    if (!ETAG.test(eTag)) continue
    accepted.set(number, { partNumber: number, eTag })
  }
  return [...accepted.values()].sort((left, right) => left.partNumber - right.partNumber)
}

export async function manifestDigest(parts) {
  const ordered = [...(parts ?? [])].sort((left, right) => left.partNumber - right.partNumber)
  return sha256Hex(canonicalJson(ordered.map((part) => ({ partNumber: part.partNumber, eTag: part.eTag }))))
}

export function planResume({ checkpoint, status = null, now = Date.now(), replayWindowMs = REPLAY_WINDOW_MS }) {
  if (checkpoint && !checkpoint.uploadId) {
    if (!checkpoint.createKey) return { action: 'CLEAR', reason: 'CHECKPOINT_INVALID' }
    if (now - (checkpoint.createdAt ?? 0) > replayWindowMs) return { action: 'CLEAR', reason: 'CREATE_KEY_EXPIRED' }
    return { action: 'REPLAY_CREATE', createKey: checkpoint.createKey }
  }
  if (!checkpoint || !checkpoint.uploadId) return { action: 'NEW_CREATE' }
  if (!status) return { action: 'QUERY' }
  if (status.state === 'CREATED') {
    if (checkpoint.mode === 'MULTIPART') {
      const partCount = Number.isInteger(checkpoint.partCount) ? checkpoint.partCount : 0
      const parts = validParts(checkpoint.parts, partCount)
      const uploaded = new Set(parts.map((part) => part.partNumber))
      const missing = []
      for (let number = 1; number <= partCount; number += 1) {
        if (!uploaded.has(number)) missing.push(number)
      }
      return { action: 'RESUME_MULTIPART', parts, missingParts: missing, partCount }
    }
    if (!checkpoint.createKey) return { action: 'CLEAR', reason: 'CHECKPOINT_INVALID' }
    return { action: 'RESUME_SINGLE', createKey: checkpoint.createKey }
  }
  if (status.state === 'VERIFYING') return { action: 'POLL' }
  if (status.state === 'COMPLETED') return { action: 'SHOW_RESULT' }
  if (status.state === 'FAILED' || status.state === 'EXPIRED') {
    return { action: 'CLEAR', reason: status.errorCode || status.state }
  }
  return { action: 'CLEAR', reason: status.errorCode || 'UPLOAD_STATE_UNKNOWN' }
}

export function planUnknownCompletion({ status = null }) {
  if (!status) return { action: 'QUERY' }
  if (status.state === 'CREATED') return { action: 'RETRY_COMPLETE' }
  if (status.state === 'VERIFYING') return { action: 'POLL' }
  if (status.state === 'COMPLETED') return { action: 'SHOW_RESULT' }
  if (status.state === 'FAILED' || status.state === 'EXPIRED') {
    return { action: 'CLEAR', reason: status.errorCode || status.state }
  }
  return { action: 'CLEAR', reason: status.errorCode || 'UPLOAD_STATE_UNKNOWN' }
}
