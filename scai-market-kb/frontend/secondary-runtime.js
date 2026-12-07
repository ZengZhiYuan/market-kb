import axios from 'axios';
import { QueryClient } from '@tanstack/query-core';
export { createStore } from 'zustand/vanilla';
export { default as Tab } from 'bootstrap/js/dist/tab.js';

// This bundle is served from <prefix>/kb/assets/vendor/.
const prefix = new URL('../../../', import.meta.url).pathname.slice(0, -1);

export function publicPath(path) {
  return prefix + path;
}

export function internalPath(path) {
  return path.startsWith(prefix + '/') ? path.slice(prefix.length) : '';
}

const http = axios.create({
  adapter: 'fetch',
  responseType: 'text',
  fetchOptions: { cache: 'no-store', mode: 'same-origin' },
});

function readJson(text) {
  try {
    return JSON.parse(text);
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
    return null;
  }
}

export class ApiError extends Error {
  constructor(message, { status = 0, code = 'NETWORK_ERROR', traceId } = {}) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.traceId = traceId;
  }
}

http.interceptors.response.use((response) => response, async (error) => {
  if (!axios.isAxiosError(error) && !axios.isCancel(error)) throw error;
  if (axios.isCancel(error)) throw new DOMException('请求已取消', 'AbortError');
  const response = error.response;
  if (!response) throw new ApiError('无法连接知识库服务。');
  const text = response.data instanceof Blob ? await response.data.text() : response.data;
  const payload = readJson(text);
  throw new ApiError(payload?.error?.message || `服务请求失败（HTTP ${response.status}）。`, {
    status: response.status,
    code: payload?.error?.code ?? response.headers.get('X-Error-Code') ?? 'HTTP_ERROR',
    traceId: payload?.traceId ?? response.headers.get('X-Trace-Id'),
  });
});

const queries = new QueryClient({
  defaultOptions: { queries: { staleTime: 0, gcTime: 0, retry: false, networkMode: 'always' } },
});
let requestNumber = 0;

async function send(path, { method, headers, body, signal, file }) {
  const url = new URL(path, location.origin);
  const apiRoot = publicPath('/api/v1/');
  if (!path.startsWith(apiRoot) || !url.pathname.startsWith(apiRoot) || url.origin !== location.origin) {
    throw new ApiError('接口地址无效。', { code: 'INVALID_API_PATH' });
  }
  signal?.throwIfAborted();
  const response = await http.request({ url: path, method, headers, data: body, signal, responseType: file ? 'blob' : 'text' });
  signal?.throwIfAborted();
  if (file) return { blob: response.data, headers: response.headers, status: response.status };
  if (method === 'HEAD' || response.status === 204) return null;
  const payload = readJson(response.data);
  if (payload && Object.hasOwn(payload, 'data')) return payload;
  throw new ApiError(`服务返回了无法解析的数据（HTTP ${response.status}）。`, {
    status: response.status,
    code: 'INVALID_RESPONSE',
    traceId: response.headers.get('X-Trace-Id'),
  });
}

export function requestApiEnvelope(path, { method = 'GET', headers, body, signal, file = false, query = method === 'GET' } = {}) {
  const options = { method, headers, body, signal, file };
  if (!query || file) return send(path, options);
  // 每次查用重新判权。可取消的 DWS 请求独立执行，切换代办员工后旧请求的取消不会影响新上下文。
  return queries.fetchQuery({
    queryKey: ['api', method, path, body ?? null, signal ? ++requestNumber : 0],
    queryFn: () => send(path, options),
  });
}

export async function requestApi(path, options) {
  const result = await requestApiEnvelope(path, options);
  return options?.file ? result : result?.data;
}
