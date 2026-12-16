// 来源授权审核的纯计算：差异清单与保存请求体。供 kb-ingest.js 和单元测试共用。

export const ACTION_ORDER = ['VIEW', 'PREVIEW', 'DOWNLOAD', 'AGENT_READ']
export const ACTION_LABELS = { VIEW: '查看', PREVIEW: '预览', DOWNLOAD: '下载', AGENT_READ: 'Agent 查用' }
export const ACTION_OPTIONS = {
  VIEW: '查看',
  'VIEW PREVIEW': '查看和预览',
  'VIEW DOWNLOAD': '查看和下载',
  'VIEW PREVIEW DOWNLOAD': '查看、预览和下载',
  'VIEW PREVIEW AGENT_READ': '查看、预览和 Agent 查用',
  'VIEW PREVIEW DOWNLOAD AGENT_READ': '查看、预览、下载和 Agent 查用',
}
export const MAX_VERSIONS = 50
export const MAX_GRANTS_PER_VERSION = 500

export function sortActions(actions) {
  const present = new Set(Array.isArray(actions) ? actions : [])
  return ACTION_ORDER.filter((action) => present.has(action))
}

export function snapshotGrants(snapshot) {
  const rows = []
  for (const version of snapshot?.versions ?? []) {
    for (const grant of version.grants ?? []) {
      rows.push({
        versionId: version.versionId,
        externalUserKey: grant.externalUserKey,
        actions: sortActions(grant.actions),
      })
    }
  }
  return rows
}

export function diffGrants(baselineRows, currentRows) {
  const expand = (rows) => {
    const entries = new Map()
    for (const row of rows ?? []) {
      const versionId = String(row.versionId ?? '').trim()
      const externalUserKey = String(row.externalUserKey ?? '').trim()
      if (!versionId || !externalUserKey) continue
      for (const action of sortActions(row.actions)) {
        entries.set(`${versionId}\u0001${externalUserKey}\u0001${action}`, { versionId, externalUserKey, action })
      }
    }
    return entries
  }
  const before = expand(baselineRows)
  const after = expand(currentRows)
  const added = [...after.entries()].filter(([key]) => !before.has(key)).map(([, value]) => value)
  const removed = [...before.entries()].filter(([key]) => !after.has(key)).map(([, value]) => value)
  const order = (left, right) => left.versionId.localeCompare(right.versionId)
    || left.externalUserKey.localeCompare(right.externalUserKey)
    || ACTION_ORDER.indexOf(left.action) - ACTION_ORDER.indexOf(right.action)
  return { added: added.sort(order), removed: removed.sort(order) }
}

export function buildSourceAclPayload({
  authorizationRef, checkedAt, validUntil, rows, validUntilLimit = null,
}) {
  const proof = String(authorizationRef ?? '').trim()
  if (!proof) throw new Error('请填写授权依据。')
  if (!checkedAt || !validUntil) throw new Error('请填写核验时间和授权有效时间。')
  const checked = Date.parse(checkedAt)
  const valid = Date.parse(validUntil)
  if (Number.isNaN(checked) || Number.isNaN(valid)) throw new Error('核验时间或授权有效时间格式无效。')
  if (checked >= valid) throw new Error('授权有效时间需晚于核验时间。')
  if (validUntilLimit && valid > Date.parse(validUntilLimit)) {
    throw new Error('授权有效时间不能超过来源范围允许的上限。')
  }
  const versions = new Map()
  for (const row of rows ?? []) {
    const versionId = String(row.versionId ?? '').trim()
    const externalUserKey = String(row.externalUserKey ?? '').trim()
    if (!versionId) throw new Error('请填写版本 ID。')
    if (!externalUserKey) throw new Error('请填写已核验的来源员工 ID。')
    const actions = sortActions(row.actions)
    if (!actions.includes('VIEW')) throw new Error('授权动作必须包含查看权限。')
    if (actions.includes('AGENT_READ') && !actions.includes('PREVIEW')) {
      throw new Error('Agent 查用需要同时包含查看和预览权限。')
    }
    if (!versions.has(versionId)) versions.set(versionId, new Map())
    const users = versions.get(versionId)
    if (users.has(externalUserKey)) throw new Error('同一版本不能重复授权同一来源员工。')
    users.set(externalUserKey, actions)
  }
  if (versions.size > MAX_VERSIONS) throw new Error(`单次最多保存 ${MAX_VERSIONS} 个版本的授权。`)
  const payloadVersions = [...versions.entries()]
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([versionId, users]) => {
      if (users.size > MAX_GRANTS_PER_VERSION) {
        throw new Error(`每个版本最多保存 ${MAX_GRANTS_PER_VERSION} 条授权。`)
      }
      return {
        versionId,
        grants: [...users.entries()]
          .sort(([left], [right]) => left.localeCompare(right))
          .map(([externalUserKey, actions]) => ({ externalUserKey, actions })),
      }
    })
  return {
    authorizationRef: proof,
    checkedAt,
    validUntil,
    agentAllowed: payloadVersions.some((version) => version.grants.some((grant) => grant.actions.includes('AGENT_READ'))),
    versions: payloadVersions,
  }
}
