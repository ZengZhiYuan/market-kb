import { internalPath, publicPath, requestApi } from './vendor/secondary-runtime.js';

const $ = (id) => document.getElementById(id);
const actionLabels = { create_folder: '新建目录', rename: '重命名', move: '同空间移动' };
const statusLabels = {
  PENDING_CONFIRMATION: '待本人确认', CONFIRMED: '已确认，等待助理执行', EXECUTED: '已执行',
  CANCELLED: '已取消', EXPIRED: '已过期',
};
const match = /^\/kb\/actions\/([0-9a-f-]{36})$/i.exec(internalPath(location.pathname));
let csrfToken = null;
let current = null;

function notice(message = '', failed = false) {
  $('notice').textContent = message;
  $('notice').hidden = !message;
  $('notice').classList.toggle('alert-danger', failed);
  $('notice').classList.toggle('alert-light', !failed);
}

function render() {
  if (!current) return;
  $('action-details').textContent = JSON.stringify({
    approvalId: current.approvalId,
    action: actionLabels[current.action] || current.action,
    status: statusLabels[current.status] || current.status,
    params: current.params,
    targetRevision: current.targetRevision,
    digest: current.digest,
    expiresAt: current.expiresAt,
    confirmedAt: current.confirmedAt,
    cancelledAt: current.cancelledAt,
    consumedAt: current.consumedAt,
  }, null, 2);
  const pending = current.status === 'PENDING_CONFIRMATION' || current.status === 'CONFIRMED';
  $('confirm-action').hidden = current.status !== 'PENDING_CONFIRMATION';
  $('cancel-action').hidden = !pending;
}

async function call(path, method = 'GET') {
  const headers = new Headers();
  if (method !== 'GET') headers.set('X-CSRF-Token', csrfToken || '');
  const response = await requestApi(publicPath(path), { method, headers });
  return response;
}

async function load() {
  const response = await requestApi(publicPath(`/api/v1/agent-actions/${match?.[1]}`));
  const data = response?.data ?? response;
  current = data;
  render();
}

$('confirm-action').addEventListener('click', async () => {
  if (!current) return;
  $('confirm-action').disabled = true;
  notice();
  try {
    const response = await call(`/api/v1/agent-actions/${current.approvalId}/confirm`, 'POST');
    current = response?.data ?? response;
    render();
    notice('已确认。请让助理使用原批准编号执行；此批准仅可执行一次。');
  } catch (error) {
    notice(`${error.message || '确认失败'}${error.traceId ? ` · 追踪号 ${error.traceId}` : ''}`, true);
  } finally {
    $('confirm-action').disabled = false;
  }
});

$('cancel-action').addEventListener('click', async () => {
  if (!current) return;
  $('cancel-action').disabled = true;
  notice();
  try {
    const response = await call(`/api/v1/agent-actions/${current.approvalId}/cancel`, 'POST');
    current = response?.data ?? response;
    render();
    notice('已取消批准。');
  } catch (error) {
    notice(`${error.message || '取消失败'}${error.traceId ? ` · 追踪号 ${error.traceId}` : ''}`, true);
  } finally {
    $('cancel-action').disabled = false;
  }
});

async function initialize() {
  if (!match) {
    notice('批准编号无效。', true);
    return;
  }
  try {
    const session = await requestApi(publicPath('/api/v1/session'));
    csrfToken = (session?.data ?? session)?.csrfToken ?? null;
    await load();
  } catch (error) {
    notice(`${error.message || '无法打开批准'}${error.traceId ? ` · 追踪号 ${error.traceId}` : ''}`, true);
  }
}

initialize();
