export const fileTypes = {
  FOLDER: 'folder', DOCUMENT: 'document', CHAT_MESSAGE: 'chat', CHAT_ATTACHMENT: 'chat',
  MEETING_RECORDING: 'meeting', MEETING_TRANSCRIPT: 'meeting', MEETING_MINUTES: 'meeting', MEETING_ATTACHMENT: 'meeting',
};

export function kindsForType(type) {
  return Object.keys(fileTypes).filter((kind) => fileTypes[kind] === type);
}

// 目录树中“文档”标签需要保留文件夹结构，以树形方式展开后只展示文档。
export function catalogKinds(type) {
  const kinds = kindsForType(type);
  return type === 'document' ? [...kinds, 'FOLDER'] : kinds;
}

export function isTreeType(type) {
  return type === 'all' || type === 'document';
}
