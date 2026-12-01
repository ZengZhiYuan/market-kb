import { sha256 } from './vendor/js-sha256-1.0.0/core.mjs';

const CHUNK_BYTES = 4 * 1024 * 1024;

self.onmessage = async ({ data: file }) => {
  let offset = 0;
  try {
    const hash = sha256.create();
    while (offset < file.size) {
      const end = Math.min(offset + CHUNK_BYTES, file.size);
      const chunk = await file.slice(offset, end).arrayBuffer();
      hash.update(new Uint8Array(chunk));
      offset = end;
      self.postMessage({ bytesHashed: offset });
    }
    self.postMessage({ digest: hash.hex() });
  } catch (error) {
    console.error('UPLOAD_HASH_WORKER_FAILED', { offset, error: error.name });
    self.postMessage({ failed: true });
  }
};
