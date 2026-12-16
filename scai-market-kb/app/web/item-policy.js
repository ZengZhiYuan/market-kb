// 普通资料授权编辑：先读回当前策略，再按员工和版本列出授权差异。
import { createWriteAttempt } from './write-attempt.mjs';

const ACTIONS = ['VIEW', 'PREVIEW', 'DOWNLOAD', 'AGENT_READ'];
const ACTION_LABELS = { VIEW: '查看', PREVIEW: '预览', DOWNLOAD: '下载', AGENT_READ: 'Agent 读取' };
const UUID_PATTERN = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

export function createItemPolicyEditor(ui) {
  const { node, field, button, edit, request, notice, RequestFailure, loadCollection, viewState } = ui;
  let directory = null;

  async function loadDirectory() {
    if (directory) return directory;
    try {
      const { data } = await request('/api/v1/admin/users?limit=100');
      directory = {
        allowed: true,
        users: (data.items || [])
          .filter((user) => user.status === 'ACTIVE')
          .map((user) => ({
            userId: user.userId, displayName: user.displayName, loginName: user.loginName,
          })),
      };
    } catch (error) {
      if (error.status === 401) throw error;
      directory = { allowed: false, users: [] };
    }
    return directory;
  }

  function createSubjectPicker({ value = '' } = {}) {
    const wrapper = node('div');
    wrapper.className = 'subject-picker';
    const listId = 'policy-users-' + crypto.randomUUID();
    const control = Object.assign(node('input'), {
      type: 'text', name: 'subject', maxLength: 64, value, required: true, autocomplete: 'off',
    });
    control.className = 'form-control';
    control.placeholder = '员工 UUID';
    control.setAttribute('list', listId);
    const list = node('datalist');
    list.id = listId;
    const hint = node('small', '');
    hint.className = 'muted';
    const label = node('label');
    label.className = 'field';
    label.append(node('span', '员工'), control, hint);
    wrapper.append(label, list);
    let loaded = false;
    const load = async () => {
      if (loaded) return;
      loaded = true;
      try {
        const result = await loadDirectory();
        if (result.allowed) {
          const counts = new Map();
          for (const user of result.users) {
            counts.set(user.displayName, (counts.get(user.displayName) || 0) + 1);
          }
          list.replaceChildren(...result.users.map((user) => {
            const option = node('option');
            option.value = user.userId;
            option.label = (counts.get(user.displayName) || 0) > 1
              ? `${user.displayName}（${user.loginName}）` : user.displayName;
            return option;
          }));
          hint.textContent = '可从员工目录选择，或输入员工 UUID。';
        } else {
          hint.textContent = '当前账号无员工目录权限，请输入已获准的员工 UUID，由服务端核验。';
        }
      } catch (error) {
        if (error.status === 401) throw error;
        hint.textContent = '读取员工目录失败，可输入员工 UUID 由服务端核验。';
      }
    };
    control.addEventListener('focus', () => { void load(); });
    wrapper.value = () => control.value.trim();
    wrapper.setValue = (next) => { control.value = next ?? ''; };
    wrapper.control = control;
    return wrapper;
  }

  async function openItemPolicy(item, onSaved = null) {
    const path = `/api/v1/items/${item.id}/policy`;
    const { data: policy } = await request(path);
    const attempt = createWriteAttempt();
    const versions = (policy.versions ?? []).map((entry) => entry.versionId);
    const versionLabels = new Map((policy.versions ?? []).map((entry) => [entry.versionId, `V${entry.versionNo}`]));
    const versionKeys = ['', ...versions];
    const cards = [];

    const modeSelect = Object.assign(node('select'), { name: 'mode' });
    for (const [value, label] of [['INHERIT', '继承目录权限'], ['PUBLISHED', '指定员工授权']]) {
      const option = node('option', label);
      option.value = value;
      modeSelect.append(option);
    }
    modeSelect.value = policy.mode === 'INHERIT' ? 'INHERIT' : 'PUBLISHED';
    const proofField = Object.assign(node('label'), { className: 'field' });
    const proofControl = Object.assign(node('input'), {
      name: 'authorizationRef', maxLength: 512, value: policy.authorizationRef ?? '', autocomplete: 'off',
    });
    proofControl.className = 'form-control';
    proofControl.placeholder = policy.authorizationRef === undefined
      ? '原授权依据未回显，需要沿用请重新填写' : '发布或授权依据';
    proofField.append(node('span', '授权依据'), proofControl);
    const agentWrapper = node('label');
    agentWrapper.className = 'd-flex align-items-center gap-2 mb-2';
    const agentControl = Object.assign(node('input'), { type: 'checkbox', name: 'agentAllowed' });
    agentControl.className = 'form-check-input mt-0';
    agentControl.checked = Boolean(policy.agentAllowed);
    agentWrapper.append(agentControl, node('span', '允许 Agent 读取'));
    const inheritImpact = node('p', '继承模式下开启 Agent 读取可能影响所有经目录继承取得该资料相应权限的员工，必须提供授权依据。若只想授权给指定员工，请选择“指定员工授权”并核对显式授权清单。');
    inheritImpact.className = 'settings-note';
    const note = node('p');
    note.className = 'muted';
    const grantsHost = node('div');

    const existing = new Map();
    for (const grant of policy.grants ?? []) {
      if (!existing.has(grant.subjectId)) existing.set(grant.subjectId, new Map());
      const perVersion = existing.get(grant.subjectId);
      const key = grant.versionId ?? '';
      if (!perVersion.has(key)) perVersion.set(key, new Set());
      perVersion.get(key).add(grant.action);
    }

    function syncMode() {
      const inherit = modeSelect.value === 'INHERIT';
      grantsHost.hidden = inherit;
      addButton.hidden = inherit;
      inheritImpact.hidden = !inherit;
      note.textContent = inherit
        ? '继承模式下不保存显式授权清单，权限由所在目录继承决定。'
        : '指定员工授权模式下，仅下方已勾选的员工、版本和动作获得权限。';
    }

    function addEmployeeCard(subjectId = '', actionMap = new Map()) {
      const card = node('fieldset');
      const picker = createSubjectPicker({ value: subjectId });
      const grid = node('div');
      const rows = new Map();
      for (const key of versionKeys) {
        const row = node('div');
        row.className = 'policy-version-row';
        row.append(node('span', `版本 ${key === '' ? '全部已发布版本' : (versionLabels.get(key) || key)}`));
        const checks = {};
        const selected = actionMap.get(key) ?? new Set();
        for (const action of ACTIONS) {
          const wrapper = node('label');
          wrapper.className = 'check-line';
          const checkbox = Object.assign(node('input'), { type: 'checkbox' });
          checkbox.dataset.action = action;
          checkbox.checked = selected.has(action);
          if (action === 'AGENT_READ') checkbox.disabled = !agentControl.checked;
          wrapper.append(checkbox, node('span', ACTION_LABELS[action]));
          row.append(wrapper);
          checks[action] = checkbox;
          checkbox.addEventListener('change', () => {
            if (checkbox.checked) {
              if (action === 'PREVIEW' || action === 'DOWNLOAD') checks.VIEW.checked = true;
              if (action === 'AGENT_READ') {
                checks.VIEW.checked = true;
                checks.PREVIEW.checked = true;
                if (!agentControl.checked) {
                  checkbox.checked = false;
                  notice('启用 Agent 读取前请先勾选“允许 Agent 读取”。', 'error');
                }
              }
            } else if (action === 'VIEW') {
              for (const other of ACTIONS) checks[other].checked = false;
            } else if (action === 'PREVIEW') {
              checks.AGENT_READ.checked = false;
            }
          });
        }
        grid.append(row);
        rows.set(key, { row, checks });
      }
      const record = { card, picker, rows };
      const remove = button('移除此员工授权', () => {
        const index = cards.indexOf(record);
        if (index >= 0) cards.splice(index, 1);
        card.remove();
      });
      card.append(node('legend', '员工授权'), picker, grid, remove);
      grantsHost.append(card);
      cards.push(record);
      return record;
    }

    const addButton = button('添加员工授权', () => { addEmployeeCard(); });
    modeSelect.addEventListener('change', syncMode);
    agentControl.addEventListener('change', () => {
      for (const card of cards) {
        for (const { checks } of card.rows.values()) {
          if (!agentControl.checked) checks.AGENT_READ.checked = false;
          checks.AGENT_READ.disabled = !agentControl.checked;
        }
      }
    });
    for (const [subjectId, actionMap] of existing) addEmployeeCard(subjectId, actionMap);
    syncMode();

    const fields = [
      field('授权模式', modeSelect), proofField, agentWrapper, inheritImpact, note, grantsHost, addButton,
    ];
    edit('管理资料授权', `${item.title || item.id} · 当前修订 ${policy.revision}`, fields, async (form) => {
      const currentMode = modeSelect.value;
      const agentAllowed = agentControl.checked;
      const authorizationRef = proofControl.value.trim() || null;
      if ((currentMode === 'PUBLISHED' || agentAllowed) && !authorizationRef) {
        throw new RequestFailure(currentMode === 'INHERIT'
          ? '继承模式下开启 Agent 读取必须填写授权依据。' : '请填写发布或授权依据。');
      }
      const grants = [];
      if (currentMode === 'PUBLISHED') {
        const seen = new Set();
        for (const card of cards) {
          const subjectId = card.picker.value();
          if (!subjectId) throw new RequestFailure('请选择或填写员工 UUID。');
          if (!UUID_PATTERN.test(subjectId)) throw new RequestFailure('员工标识需为有效的 UUID。');
          if (seen.has(subjectId)) throw new RequestFailure('同一员工只需保留一张授权卡片。');
          seen.add(subjectId);
          for (const [versionKey, { checks }] of card.rows) {
            const actions = ACTIONS.filter((action) => checks[action].checked);
            if (!actions.length) continue;
            if (actions.includes('AGENT_READ') && !agentAllowed) {
              throw new RequestFailure('请先勾选“允许 Agent 读取”。');
            }
            for (const action of actions) {
              grants.push({ subjectType: 'USER', subjectId, action, versionId: versionKey || null });
            }
          }
        }
        if (grants.length > 500) throw new RequestFailure('单次最多保存 500 条动作授权。');
      }
      const body = { mode: currentMode, authorizationRef, agentAllowed, grants };
      const result = await request(path, {
        method: 'PUT', body, revision: policy.revision,
        key: attempt('PUT', path, body, policy.revision),
      });
      if (onSaved) await onSaved(result);
      else if (loadCollection) await loadCollection({ type: viewState().type });
      notice(`资料授权已保存。追踪号 ${result.traceId}`);
    }, '保存授权', true, attempt);
  }

  return { openItemPolicy, createSubjectPicker };
}
