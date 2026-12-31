import { createWriteAttempt } from './write-attempt.mjs';
import {
  ACTION_LABELS, ACTION_OPTIONS, buildSourceAclPayload, diffGrants, snapshotGrants, sortActions,
} from './source-review.mjs';

const sourcePath = '/api/v1/admin/sources';
const scopePath = (id) => `/api/v1/admin/scopes/${id}`;
const alertsPath = '/api/v1/admin/ingest-alerts';
const alertStates = { OPEN: '未确认', ACKNOWLEDGED: '已确认待恢复', RESOLVED: '已恢复' };
const alertFilters = { '': '全部', OPEN: '未确认', ACKNOWLEDGED: '已确认待恢复', RESOLVED: '已恢复' };
const providers = {
  DINGTALK: '钉钉', WECOM: '企业微信', FEISHU: '飞书', DINGTALK_MEETING: '钉钉会议',
  TENCENT_MEETING: '腾讯会议', FEISHU_MEETING: '飞书会议',
};
const states = { ACTIVE: '启用', PAUSED: '暂停', REVOKED: '已撤销' };
const collaborationKinds = { CONVERSATION: '群或会话', DOCUMENT_FOLDER: '文档目录' };
const fileKinds = { DOCUMENT: '文档', CHAT_MESSAGE: '聊天消息', CHAT_ATTACHMENT: '聊天附件' };
const meetingKinds = { MEETING_RECORDING: '会议录制', MEETING_MINUTES: '源纪要', MEETING_TRANSCRIPT: '逐字稿', MEETING_ATTACHMENT: '会议附件' };

function selectorKinds(provider) {
  if (provider === 'TENCENT_MEETING') return { MEETING: '会议场次', MEETING_HOST: '主持人' };
  if (provider.endsWith('_MEETING')) return { MINUTES: '听记或妙记', MEETING: '会议场次（授权导入）', MEETING_HOST: '主持人（授权导入）' };
  return collaborationKinds;
}

function localTime(value) {
  const date = new Date(value);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 23);
}

function displayTime(value) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString('zh-CN', { hour12: false });
}

export function createIngestWorkspace(ui) {
  const { $, model, viewState, button, node, input, field, edit: showEditor, request, notice, closeDetails, loadCollection, openJob, upload, RequestFailure, allows } = ui;

  function edit(title, description, fields, submit, confirmLabel) {
    showEditor(title, description, fields, submit, confirmLabel, true);
  }

  function choice(label, name, options, value, required = true) {
    const control = Object.assign(node('select'), { name, required });
    for (const [key, title] of Object.entries(options)) control.append(Object.assign(node('option', title), { value: key }));
    if (value !== undefined) control.value = value;
    return field(label, control);
  }

  function textArea(label, name) {
    return field(label, Object.assign(node('textarea'), { name, rows: 3 }));
  }

  function time(label, name, value = null, required = true) {
    return input(label, name, { type: 'datetime-local', step: 0.001, required, value: value ? localTime(value) : '' });
  }

  function iso(values, name, original = null) {
    const value = values.get(name);
    if (!value) return null;
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) throw new RequestFailure('请输入有效的日期和时间。');
    if (original && Date.parse(original) === date.getTime()) return original;
    return date.toISOString();
  }

  function metadata(value, allowed) {
    if (!value.trim()) return {};
    let body;
    try { body = JSON.parse(value); }
    catch { throw new RequestFailure('来源元数据需要使用有效的 JSON。'); }
    if (!body || typeof body !== 'object' || Array.isArray(body) || Object.keys(body).some((key) => !allowed.includes(key))) {
      throw new RequestFailure(`允许的来源元数据字段为 ${allowed.join('、')}。`);
    }
    return body;
  }

  function retryableWrite() {
    const keyFor = createWriteAttempt();
    return (path, method, body, revision, connectionRevision) => {
      const key = keyFor(method, path, body, revision, connectionRevision);
      return request(path, { method, body, revision, connectionRevision, key });
    };
  }

  async function refreshSources(message, action) {
    const ticket = model.details;
    const result = await action;
    if (ticket === model.details) await open();
    notice(`${message}。追踪号 ${result.traceId}`);
  }

  function editConnection(source) {
    const write = retryableWrite();
    const fields = [input('凭据引用', 'credentialRef', {
      value: source?.credentialRef ?? '', placeholder: 'env:KB_DINGTALK_PROFILE', maxLength: 250,
      pattern: 'env:[A-Z][A-Z0-9_]+',
    }), choice('连接状态', 'state', { ACTIVE: states.ACTIVE, PAUSED: states.PAUSED }, source?.state)];
    if (!source) fields.unshift(choice('来源平台', 'provider', providers), input('租户标识', 'providerTenantKey', { maxLength: 256 }));
    edit(source ? '更新来源连接' : '新建来源连接', '凭据由运维在采集进程配置。这里填写环境变量引用。', fields,
      (form) => refreshSources('来源连接已保存', write(source ? `${sourcePath}/${source.id}` : sourcePath,
        source ? 'PUT' : 'POST', Object.fromEntries(form), source?.revision)), '保存连接');
  }

  async function allSpaces() {
    const spaces = {};
    let cursor;
    do {
      const query = new URLSearchParams({ limit: '100' });
      if (cursor) query.set('cursor', cursor);
      const { data } = await request(`/api/v1/admin/spaces?${query}`);
      for (const entry of data.items) if (entry.active) spaces[entry.id] = entry.name;
      cursor = data.nextCursor;
    } while (cursor);
    if (!Object.keys(spaces).length) throw new RequestFailure('请先初始化至少一个启用的知识空间。');
    return spaces;
  }

  async function editScope(connection, scope) {
    const write = retryableWrite();
    const choices = { ACTIVE: states.ACTIVE, PAUSED: states.PAUSED, ...(scope ? { REVOKED: states.REVOKED } : {}) };
    const fields = [input('授权依据', 'authorizationRef', { value: scope?.authorizationRef ?? '', maxLength: 512 }),
      time('授权到期时间（选填）', 'authorizationExpiresAt', scope?.authorizationExpiresAt, false),
      input('资料权限最长有效时长（秒）', 'aclMaxAgeSeconds', { type: 'number', min: 1, max: 2147483647, value: scope?.aclMaxAgeSeconds ?? 3600 }),
      choice('范围状态', 'state', choices, scope?.state)];
    if (!scope) fields.unshift(choice('目标空间', 'spaceId', model.space ? { [model.space.id]: model.space.name } : await allSpaces(), model.space?.id),
      input('目标文件夹 ID（选填）', 'parentId', { required: false }), choice('来源类型', 'selectorKind', selectorKinds(connection.provider)),
      textArea('来源 ID（每行一个）', 'ids'), time('可回补开始时间', 'from'), time('可回补结束时间（选填）', 'to', null, false),
      ...(selectorKinds(connection.provider).MINUTES ? [textArea('场次映射 JSON（选填，填写 meetingLinks）', 'meetingLinks')] : []));
    edit(scope ? '更新采集范围' : '登记采集范围', scope ? '撤销后停止取件，并收回该范围资料的查用权限。' : '', fields,
      (form) => {
        const body = { authorizationRef: form.get('authorizationRef'), authorizationExpiresAt: iso(form, 'authorizationExpiresAt', scope?.authorizationExpiresAt),
          aclMaxAgeSeconds: Number(form.get('aclMaxAgeSeconds')), state: form.get('state') };
        if (!scope) {
          const ids = form.get('ids').split(/\r?\n/).map((entry) => entry.trim()).filter(Boolean);
          if (!ids.length) throw new RequestFailure('请至少提供一个已获准的来源 ID。');
          Object.assign(body, { spaceId: form.get('spaceId'), parentId: form.get('parentId').trim() || null,
            selector: { kind: form.get('selectorKind'), ids, ...metadata(form.get('meetingLinks') ?? '', ['meetingLinks']) },
            historicalWindow: { from: iso(form, 'from'), to: iso(form, 'to') } });
        }
        return refreshSources('采集范围已保存', write(scope ? scopePath(scope.id) : `${sourcePath}/${connection.id}/scopes`,
          scope ? 'PUT' : 'POST', body, scope?.revision));
      }, '保存范围');
  }

  async function showNewRun(result) {
    if (viewState().view !== 'ops') return;
    await loadCollection();
    if (viewState().view === 'ops') await openJob(result.data.runId);
  }

  function editRun(connection, scope) {
    const write = retryableWrite();
    const now = new Date().toISOString();
    edit('发起采集', '时间范围须在已批准的历史窗口内。', [choice('任务类型', 'kind', { BACKFILL: '历史回补', INCREMENTAL: '增量采集' }),
      time('开始时间', 'from', scope.historicalWindow.from), time('结束时间', 'to', scope.historicalWindow.to ?? now)], async (form) => {
      const result = await write(`${scopePath(scope.id)}/runs`, 'POST', { kind: form.get('kind'),
        from: iso(form, 'from', scope.historicalWindow.from), to: iso(form, 'to', scope.historicalWindow.to) }, scope.revision, connection.revision);
      await showNewRun(result);
      notice(`采集任务已排队。追踪号 ${result.traceId}`);
    }, '开始采集');
  }

  function replay(scopeId, { from, to, scopeRevision, connectionRevision }) {
    const write = retryableWrite();
    edit('补跑增量窗口', `采集窗口 ${from} 至 ${to}`, [], async () => {
      const result = await write(`${scopePath(scopeId)}/runs`, 'POST', { kind: 'INCREMENTAL', from, to }, scopeRevision, connectionRevision);
      await showNewRun(result);
      notice(`采集任务已排队。追踪号 ${result.traceId}`);
    }, '提交补跑');
  }

  function editImport(connection, scope) {
    const write = retryableWrite();
    const register = (entry, key = null) => key
      ? request(`${scopePath(scope.id)}/imports`, {
        method: 'POST', body: { items: [entry] }, revision: scope.revision, connectionRevision: connection.revision, key,
      })
      : write(`${scopePath(scope.id)}/imports`, 'POST', { items: [entry] }, scope.revision, connection.revision);
    const kinds = connection.provider.endsWith('_MEETING') ? meetingKinds : fileKinds;
    edit('授权导入', '填写来源系统的标识和授权依据。正文与原件分别登记。', [
      choice('产物类型', 'kind', kinds), input('范围内的来源 ID', 'selectorId', { maxLength: 256 }),
      input('产物 ID', 'sourceId', { maxLength: 256 }), input('源版本标识', 'sourceRevision', { maxLength: 256 }),
      time('来源时间', 'sourceTime'), input('资料标题', 'title', { maxLength: 255 }), input('授权依据', 'authorizationRef', { maxLength: 512 }),
      textArea('获准正文', 'bodyText'),
      ...(allows('upload') ? [input('原件文件', 'file', { type: 'file', required: false })]
        : [node('p', '当前可导入正文或逐字稿，导入原件需要上传权限。')]),
      textArea('消息、逐字稿或会议元数据 JSON（选填）', 'metadata'),
    ], async (form) => {
      const { metadata: extra, file, bodyText, ...entry } = Object.fromEntries(form);
      entry.sourceTime = iso(form, 'sourceTime');
      Object.assign(entry, metadata(extra, ['message', 'meeting', 'attachmentOf', 'transcript']));
      if (!file?.name) {
        if (bodyText) entry.bodyText = bodyText;
        const result = await register(entry);
        await showNewRun(result);
        notice(`授权导入已登记。追踪号 ${result.traceId}`);
        return;
      }
      if (bodyText || entry.transcript?.length) throw new RequestFailure('正文、逐字稿与文件请分开登记。');
      let result;
      const state = await upload(null, file, async (declaration) => {
        const { key, ...fileDeclaration } = declaration;
        result = await register({ ...entry, file: fileDeclaration }, key);
        const { spaceId, parentId, items, runId } = result.data;
        return { spaceId, parentId, importItemId: items[0].importItemId, runId };
      });
      const runId = result?.data?.runId ?? state?.runId;
      if (runId) await showNewRun({ data: { runId } });
    }, '登记导入');
  }

  function sourceSection(connection) {
    const section = node('section');
    const heading = node('header');
    heading.className = 'source-heading';
    const title = [providers[connection.provider], connection.providerTenantKey].filter(Boolean).join(' · ');
    const state = node('span', states[connection.state]);
    state.className = 'badge rounded-pill';
    state.dataset.state = connection.state;
    heading.append(node('h3', title), state);
    if (model.systemAdmin && allows('source_config')) {
      const controls = node('div');
      controls.className = 'actions';
      if (!model.space) controls.append(button('更新连接', () => editConnection(connection)));
      controls.append(button('登记范围', () => editScope(connection)));
      heading.append(controls);
    }
    section.append(heading);
    for (const scope of connection.scopes) {
      const row = node('div');
      row.className = 'actions source-scope';
      const space = model.spaces.find(({ id }) => id === scope.spaceId);
      const label = node('p');
      label.append(node('strong', space?.name ?? model.ingestSpaces.find((s) => s.id === scope.spaceId)?.name ?? scope.spaceId), node('span', states[scope.state]),
        node('code', scope.selector?.ids.join('、') ?? scope.id));
      row.append(label);
      if (model.systemAdmin && allows('source_config')) row.append(button('更新范围', () => editScope(connection, scope)));
      const active = connection.state === 'ACTIVE' && scope.state === 'ACTIVE'
        && (!scope.authorizationExpiresAt || Date.parse(scope.authorizationExpiresAt) > Date.now());
      const manualMeetingScope = ['DINGTALK_MEETING', 'FEISHU_MEETING'].includes(connection.provider) && scope.selector?.kind !== 'MINUTES';
      if (active && allows('source_tasks') && model.systemAdmin && !manualMeetingScope) row.append(button('发起采集', () => editRun(connection, scope)));
      if (active && allows('source_tasks') && space?.role === 'SPACE_ADMIN') row.append(button('授权导入', () => editImport(connection, scope)));
      section.append(row);
    }
    return section;
  }

  async function open(cursor = null) {
    if (!cursor) closeDetails();
    const ticket = model.details;
    const query = new URLSearchParams({ includeConfiguration: String(allows('source_config')) });
    if (model.space) query.set('spaceId', model.space.id);
    if (cursor) query.set('cursor', cursor);
    const { data } = await request(`${sourcePath}?${query}`);
    if (ticket !== model.details) return;
    const list = $('source-connections');
    list.append(...data.items.map(sourceSection));
    if (!list.children.length) list.append(node('p', '暂无已登记的来源。'));
    $('source-title').textContent = '来源与范围';
    const actions = $('source-actions');
    actions.replaceChildren();
    if (allows('source_tasks')) actions.append(button('查看来源告警', () => openAlerts()));
    if (!model.space && model.systemAdmin && allows('source_config')) actions.append(button('新建连接', () => editConnection(), 'primary'));
    if (data.nextCursor) actions.append(button('加载更多来源', () => open(data.nextCursor)));
    $('source-details').hidden = false;
    if (!cursor) $('source-title').focus();
  }

  let alertState = { status: '', scopeId: '' };

  function confirmAlert(alert) {
    const write = retryableWrite();
    edit('确认来源告警', '确认仅记录已核对，不改变采集任务或资料状态；异常消失需等待下一轮巡检才会标记已恢复。', [
      node('p', `异常 ${alert.code} · 范围 ${alert.scopeId} · 追踪号 ${alert.traceId}`),
      input('核对依据', 'reference', { placeholder: '例如工单号或处理说明', maxLength: 160 }),
    ], async (form) => {
      const reference = form.get('reference');
      if (!reference || reference !== reference.trim() || reference.length > 160) {
        throw new RequestFailure('确认依据需为 1–160 个可打印字符，且不能有首尾空格。');
      }
      const result = await write(`${alertsPath}/${alert.id}/ack`, 'POST', { reference });
      await openAlerts(null, alertState);
      notice(`${result.data.changed ? '告警已确认' : '告警此前已确认，状态未变化'}。追踪号 ${result.traceId}`);
    }, '确认告警');
  }

  async function openAlerts(cursor = null, filter = null) {
    if (!cursor) closeDetails();
    if (filter) alertState = { status: filter.status ?? '', scopeId: filter.scopeId ?? '' };
    else if (!cursor) alertState = { status: '', scopeId: '' };
    const ticket = model.details;
    const query = new URLSearchParams({ limit: '50' });
    if (model.space) query.set('spaceId', model.space.id);
    if (alertState.status) query.set('status', alertState.status);
    if (alertState.scopeId) query.set('scopeId', alertState.scopeId);
    if (cursor) query.set('cursor', cursor);
    const { data } = await request(`${alertsPath}?${query}`);
    if (ticket !== model.details) return;
    const list = $('source-connections');
    if (!cursor) {
      list.replaceChildren();
      const controls = node('div');
      controls.className = 'actions';
      for (const [value, label] of Object.entries(alertFilters)) {
        controls.append(button(label, () => openAlerts(null, { ...alertState, status: value }),
          value === alertState.status ? 'primary' : ''));
      }
      if (alertState.scopeId) {
        const checked = data.lastCheckedAt
          ? `最近巡检：${displayTime(data.lastCheckedAt)}`
          : '最近巡检：未核验（暂无该范围的巡检记录）';
        const note = node('p', `范围 ${alertState.scopeId} · ${checked}`);
        note.className = 'settings-note';
        controls.append(note, button('清除范围筛选', () => openAlerts(null, { ...alertState, scopeId: '' })));
      }
      list.append(controls);
      const hint = node('p', '恢复以来源巡检结果为准。增量发现失败请在任务详情沿用同一窗口补跑；授权导入缺少原件请在任务详情补交原件。');
      hint.className = 'settings-note';
      list.append(hint);
    }
    for (const alert of data.items) {
      const phase = alert.resolvedAt ? 'RESOLVED' : alert.acknowledgedAt ? 'ACKNOWLEDGED' : 'OPEN';
      const row = node('div');
      row.className = 'actions source-scope';
      row.dataset.alertState = phase;
      const label = node('p');
      const badge = node('span', alertStates[phase]);
      badge.className = 'badge rounded-pill';
      badge.dataset.state = phase;
      label.append(node('strong', alert.code), badge,
        node('span', `范围 ${alert.scopeId} · 对象 ${alert.subjectId} · 追踪号 ${alert.traceId}`),
        node('span', `出现 ${displayTime(alert.openedAt)} · 最近出现 ${displayTime(alert.lastSeenAt)}`
          + (alert.acknowledgedAt ? ` · 确认 ${displayTime(alert.acknowledgedAt)}` : '')
          + (alert.resolvedAt ? ` · 恢复 ${displayTime(alert.resolvedAt)}` : '')));
      row.append(label);
      if (phase === 'OPEN') row.append(button('确认告警', () => confirmAlert(alert)));
      row.append(button('查看范围巡检', () => openAlerts(null, { ...alertState, scopeId: alert.scopeId })));
      if (alert.runId) row.append(button('查看任务', () => openJob(alert.runId)));
      if (alert.subjectType === 'ARTIFACT' && alert.acquisitionMode === 'AUTHORIZED_EXPORT') {
        const hint = node('p', '授权导入产物：原件缺失时请打开任务补交原件；补交前不会自动完成归档。');
        hint.className = 'settings-note';
        row.append(hint);
      }
      if (alert.runKind === 'INCREMENTAL') {
        const hint = node('p', '增量发现失败：请打开原任务，沿用失败窗口补跑，失败窗口不会推进游标。');
        hint.className = 'settings-note';
        row.append(hint);
      }
      if (phase === 'ACKNOWLEDGED') {
        const hint = node('p', '已确认，等待下一次巡检核对是否恢复；确认不会改变采集状态。');
        hint.className = 'settings-note';
        row.append(hint);
      }
      list.append(row);
    }
    if (!data.items.length) list.append(node('p', cursor ? '没有更多来源告警。' : '当前筛选条件下暂无来源告警。'));
    const actions = $('source-actions');
    actions.replaceChildren(button('刷新告警', () => openAlerts(null, alertState)));
    if (data.nextCursor) actions.append(button('加载更多告警', () => openAlerts(data.nextCursor)));
    $('source-title').textContent = '来源告警';
    $('source-details').hidden = false;
    if (!cursor) $('source-title').focus();
  }

  async function review(runId, entry, onSaved = null) {
    const response = await request(`/api/v1/items/${entry.itemId}/source-acl`);
    const snapshot = response?.data;
    if (!snapshot || typeof snapshot !== 'object') throw new RequestFailure('来源授权回读数据无效。');
    if (!snapshot.editable) {
      const reasons = {
        LINK_REVOKED: '来源账号已撤销', LINK_INACTIVE: '来源账号绑定未生效',
        ACCOUNT_INACTIVE: '员工账号已停用', LINK_MISSING: '缺少来源绑定',
      };
      const details = (snapshot.invalidLinks ?? []).map((link) => {
        const reason = reasons[link.reason] ?? link.reason;
        return link.externalUserKey ? `${link.externalUserKey}（${reason}）` : reason;
      });
      throw new RequestFailure('来源授权记录不完整或存在失效绑定，暂不能覆盖保存。'
        + (details.length ? ' ' + details.join('；') : ''));
    }
    let baseline = snapshotGrants(snapshot);
    let digest = snapshot.snapshotDigest;
    let revision = snapshot.revision;
    let validUntilLimit = snapshot.validUntilLimit ?? null;
    let blocked = false;
    let withdrawing = false;
    let attempt = createWriteAttempt();
    const baselineVersions = new Set((snapshot.versions ?? []).map((version) => version.versionId));
    const description = '保存整份资料授权。未列入的旧版本或旧员工授权会被收回。';
    const grants = node('div');
    const diffHost = node('div');
    diffHost.className = 'source-diff-host';
    diffHost.setAttribute('role', 'status');
    const rows = [];

    function readRows() {
      return rows.map((record) => ({
        versionId: record.versionInput.value.trim(),
        externalUserKey: record.keyInput.value.trim(),
        actions: record.select.value.split(' '),
      }));
    }

    function updateDiff() {
      const current = readRows().filter((row) => row.versionId && row.externalUserKey);
      const diff = diffGrants(baseline, current);
      diffHost.replaceChildren();
      if (!diff.added.length && !diff.removed.length) {
        diffHost.append(node('p', '授权清单与当前记录一致。'));
        return;
      }
      const list = node('ul');
      list.className = 'source-diff';
      for (const item of diff.added) {
        const line = node('li', `新增授权 · 版本 ${item.versionId} · 员工 ${item.externalUserKey} · ${ACTION_LABELS[item.action] ?? item.action}`);
        line.dataset.diff = 'added';
        list.append(line);
      }
      for (const item of diff.removed) {
        const line = node('li', `将收回 · 版本 ${item.versionId} · 员工 ${item.externalUserKey} · ${ACTION_LABELS[item.action] ?? item.action}`);
        line.dataset.diff = 'removed';
        list.append(line);
      }
      diffHost.append(node('p', `将新增 ${diff.added.length} 项，收回 ${diff.removed.length} 项。`), list);
    }

    function addGrant(versionId, externalUserKey = '', actions = ['VIEW']) {
      const row = node('fieldset');
      const newVersion = !baselineVersions.has(versionId);
      const legend = versionId === entry.versionId
        ? (newVersion ? '当前审核版本（尚未授权）' : '当前审核版本')
        : '版本授权';
      const versionField = input('版本 ID', 'versionId', { value: versionId });
      const keyField = input('已核验的来源员工 ID', 'externalUserKey', { value: externalUserKey, maxLength: 256 });
      const chosen = sortActions(actions).join(' ') || 'VIEW';
      const actionsField = choice('允许操作', 'actions', ACTION_OPTIONS, chosen in ACTION_OPTIONS ? chosen : 'VIEW');
      const versionInput = versionField.querySelector('input');
      const keyInput = keyField.querySelector('input');
      const select = actionsField.querySelector('select');
      const record = { row, versionInput, keyInput, select };
      const remove = button('移除这项', () => {
        const index = rows.indexOf(record);
        if (index >= 0) rows.splice(index, 1);
        row.remove();
        updateDiff();
      });
      row.append(node('legend', legend), versionField, keyField, actionsField, remove);
      grants.append(row);
      rows.push(record);
      for (const control of [versionInput, keyInput, select]) {
        control.addEventListener('input', updateDiff);
        control.addEventListener('change', updateDiff);
      }
      updateDiff();
      return record;
    }

    const action = button('添加版本或员工授权', () => {
      withdrawing = false;
      revoke.disabled = false;
      $('editor-description').textContent = description;
      addGrant(entry.versionId);
      updateDiff();
    });
    const revoke = button('收回全部授权', () => {
      grants.replaceChildren();
      rows.splice(0, rows.length);
      withdrawing = true;
      revoke.disabled = true;
      $('editor-description').textContent = '保存后，所有已授权员工都将失去该资料的来源访问权限。';
      updateDiff();
    });

    for (const version of snapshot.versions ?? []) {
      for (const grant of version.grants ?? []) {
        addGrant(version.versionId, grant.externalUserKey, grant.actions);
      }
    }
    if (!baselineVersions.has(entry.versionId)) {
      const hint = node('p', '当前选中的版本尚未授权，请填写已核验的来源员工后保存。');
      hint.className = 'settings-note';
      grants.append(hint);
      addGrant(entry.versionId, '', ['VIEW']);
    }
    updateDiff();

    async function reloadSnapshot() {
      const fresh = (await request(`/api/v1/items/${entry.itemId}/source-acl`))?.data;
      if (!fresh || typeof fresh !== 'object') throw new RequestFailure('重新读取来源授权失败。');
      baseline = snapshotGrants(fresh);
      digest = fresh.snapshotDigest;
      revision = fresh.revision;
      validUntilLimit = fresh.validUntilLimit ?? null;
      attempt = createWriteAttempt();
      if (fresh.editable === true) {
        blocked = false;
        updateDiff();
        return;
      }
      blocked = true;
      diffHost.replaceChildren(node('p', '最新来源授权记录不完整或存在失效绑定，暂不能保存。请关闭后重新核对绑定。'));
    }

    const now = new Date();
    const previousNote = node('p', snapshot.checkedAt
      ? `上次核验：${snapshot.checkedAt}；原有效至：${snapshot.validUntil ?? '—'}。请重新核验授权依据与有效期。`
      : '请重新核验授权依据与有效期。');
    previousNote.className = 'settings-note';
    edit('审核来源授权', description, [
      previousNote, input('授权依据', 'authorizationRef', { maxLength: 512 }),
      time('核验时间', 'checkedAt', now), time('授权有效至', 'validUntil', new Date(now.getTime() + 5 * 60000)),
      grants, diffHost, action, revoke,
    ], async (form) => {
      if (blocked) throw new RequestFailure('来源授权记录已变化且不完整，请关闭后重新核对。');
      if (!rows.length && !withdrawing) throw new RequestFailure('请添加来源授权，或明确选择收回全部授权。');
      const payload = buildSourceAclPayload({
        authorizationRef: form.get('authorizationRef'),
        checkedAt: iso(form, 'checkedAt'),
        validUntil: iso(form, 'validUntil'),
        rows: withdrawing && !rows.length ? [] : readRows(),
        validUntilLimit,
      });
      const path = `/api/v1/items/${entry.itemId}/source-acl`;
      let result;
      try {
        result = await request(path, {
          method: 'PUT', body: payload, revision,
          key: attempt('PUT', path, payload, revision, digest),
          headers: { 'X-Source-ACL-Digest': digest },
        });
      } catch (error) {
        if (error.status === 409) {
          await reloadSnapshot();
          throw new RequestFailure('来源授权或员工绑定已变化，已重新加载最新清单并展示差异，请核对后重新保存。', {
            code: error.code, traceId: error.traceId,
          });
        }
        throw error;
      }
      if (onSaved) await onSaved(result);
      else if (runId && viewState().view === 'ops') await openJob(runId);
      notice(`来源授权已保存。追踪号 ${result.traceId}`);
    }, '保存授权');
  }

  return { open, review, replay, openAlerts };
}
