// 个人空间的新上传可在对话框中手动选择目标目录；上传新版本仍跟随原资料所在目录。
export function canChooseUploadFolder(item, space) {
  return !item && space?.kind === 'PERSONAL';
}

// 与新建子文件夹一致，只允许选择可手动写入的文件夹作为上传目录。
export function acceptsUploadFolder(folder) {
  return Boolean(folder?.actions?.includes('CREATE_FOLDER'));
}

// 默认上传目录：菜单指定的文件夹 > 标签筛选时的活动目录 > 当前浏览目录。
export function defaultUploadFolder(folder, activeWriteFolder, currentFolder) {
  if (folder) return folder;
  if (activeWriteFolder !== undefined) return activeWriteFolder;
  return currentFolder ?? null;
}
