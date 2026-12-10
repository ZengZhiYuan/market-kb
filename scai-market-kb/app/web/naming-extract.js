import { ApiError, publicPath, requestApiEnvelope } from './vendor/secondary-runtime.js';

export async function extractNamingValues(spaceId, file, draftRule, csrfToken, revision) {
  if (!file?.size) throw new Error('请选择有内容的文件。');
  if (file.size > 16 * 1024 * 1024) throw new Error('字段提取支持最大 16 MiB 的文件。');
  const metadata = new TextEncoder().encode(JSON.stringify({ fileName: file.name, draftRule, revision }));
  if (metadata.byteLength > 512 * 1024) throw new Error('字段配置超过提取请求的大小限制。');
  const path = publicPath('/api/v1/spaces/' + encodeURIComponent(spaceId) + '/naming-rule/extract');
  const { data, traceId } = await requestApiEnvelope(path, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/octet-stream',
      'X-CSRF-Token': csrfToken,
      'X-Naming-Metadata-Length': String(metadata.byteLength),
    },
    body: new Blob([metadata, file]),
  });
  if (!data?.values || typeof data.values !== 'object' || Array.isArray(data.values)
      || Object.values(data.values).some((value) => typeof value !== 'string')
      || !Array.isArray(data.missing) || data.missing.some((name) => typeof name !== 'string')) {
    throw new ApiError('服务返回了无效的字段提取结果。', { code: 'INVALID_RESPONSE', traceId });
  }
  return { namingValues: data.values, missing: data.missing };
}
