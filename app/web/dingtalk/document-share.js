/** 钉钉工作台消息正文中的文档分享卡。只采用服务端正文已有的钉钉网页地址。 */
import { icon } from '/kb/assets/kb-ui.js';

function shareToken(lines, index) {
  const line = lines[index].trim();
  // 部分导出的卡片把 Markdown 链接的标题和地址分成相邻两行。
  const split = /^!?\[[^\]]*\]$/.test(line) && /^\(\S+\)$/.test(lines[index + 1]?.trim() || '');
  const markup = split ? line + lines[index + 1].trim() : line;
  const link = /^(!?)\[([^\]]*)\]\((\S+)\)$/.exec(markup);
  const address = link ? link[3] : line;
  if (!/^(?:https|dingtalk):\/\//i.test(address) || /\s/.test(address)) return null;
  let url;
  try { url = new URL(address); } catch { return null; }
  if (url.username || url.password || url.port) return null;
  const end = index + (split ? 2 : 1);
  if (url.protocol === 'https:' && url.hostname === 'alidocs.dingtalk.com' && /^\/i\/nodes\/[^/]+\/?$/.test(url.pathname) && !link?.[1]) {
    return { end, url, label: link && !/^\w+:\/\//.test(link[2]) ? link[2] : '' };
  }
  // 导出中的 CDN 图标和客户端唤起参数只在确认属于文档卡时收起，不加载或执行。
  if (link?.[1] && url.protocol === 'https:' && url.hostname === 'img.alicdn.com') return { end };
  if (url.protocol === 'dingtalk:' && url.hostname === 'dingtalkclient' &&
      /^\/action\/(?:openapp|im_open_hybrid_panel)$/.test(url.pathname)) return { end };
  return null;
}

function documentCard(url, title, size, download) {
  const card = document.createElement('div');
  card.className = 'dws-doc-share';
  const visual = icon('document');
  visual.classList.add('dws-doc-icon');
  const copy = document.createElement('span');
  copy.className = 'dws-doc-copy';
  const name = document.createElement('strong');
  name.className = 'dws-doc-name';
  name.textContent = title;
  name.title = title;
  copy.append(name);
  if (size) {
    const detail = document.createElement('small');
    detail.className = 'dws-doc-size';
    detail.textContent = size;
    copy.append(detail);
  }
  const actions = document.createElement('div');
  actions.className = 'dws-doc-actions';
  const open = document.createElement('a');
  open.className = 'dws-doc-open';
  open.href = url.href;
  open.target = '_blank';
  open.rel = 'noopener noreferrer';
  open.setAttribute('aria-label', '在钉钉打开：' + title);
  open.append('打开', icon('right'));
  const save = document.createElement('button');
  save.type = 'button';
  save.className = 'dws-doc-download';
  save.setAttribute('aria-label', '下载文件：' + title);
  const label = document.createElement('span');
  label.textContent = '下载文件';
  save.append(icon('download'), label);
  const error = document.createElement('small');
  error.className = 'dws-doc-error';
  error.setAttribute('role', 'status');
  error.hidden = true;
  // 下载交给当前员工的会话接口，浏览器打开钉钉的地址只用于查看。
  const nodeId = url.pathname.split('/')[3];
  save.addEventListener('click', async () => {
    save.disabled = true;
    label.textContent = '正在下载…';
    error.hidden = true;
    try {
      await download(nodeId, title);
    } catch (cause) {
      if (cause.name !== 'AbortError') {
        error.textContent = cause.message;
        error.hidden = false;
      }
    } finally {
      save.disabled = false;
      label.textContent = '下载文件';
    }
  });
  actions.append(open, save);
  card.append(visual, copy, actions, error);
  return card;
}

export function renderDocumentShare(text, renderPlainPart, download) {
  if (typeof text !== 'string' || !text.includes('alidocs.dingtalk.com')) return null;
  const lines = text.split(/\r?\n/);
  const result = document.createDocumentFragment();
  let plainStart = 0;
  let index = 0;
  while (index < lines.length) {
    const first = index;
    let token = shareToken(lines, index);
    if (!token) { index++; continue; }
    let doc, end = index;
    while (token) {
      // 两份不同的文档即使挨在一起，也应各有一个打开入口。
      if (doc && token.url && doc.url.pathname !== token.url.pathname) break;
      if (token.url && !doc) doc = token;
      end = token.end;
      index = end;
      while (index < lines.length && !lines[index].trim()) index++;
      token = index < lines.length ? shareToken(lines, index) : null;
    }
    if (!doc) continue;
    let start = first;
    while (start > plainStart && !lines[start - 1].trim()) start--;
    const size = start > plainStart && /^\d+(?:\.\d+)?\s*(?:[KMGT]i?)?B$/i.test(lines[start - 1].trim()) ? lines[--start].trim() : '';
    while (start > plainStart && !lines[start - 1].trim()) start--;
    const prior = start > plainStart ? lines[start - 1].trim() : '';
    // 文件标题可能含有方括号（如「预算[终稿].xlsx」），只排除实际链接和媒体引用。
    const hasTitle = prior && !/:\/\/|\]\(mediaId=/i.test(prior) && (size || /\.[\p{L}\d]+$/u.test(prior));
    const title = hasTitle ? lines[--start].trim() : doc.label || '钉钉文档';
    if (start > plainStart) result.append(renderPlainPart(lines.slice(plainStart, start).join('\n')));
    result.append(documentCard(doc.url, title, size, download));
    plainStart = end;
  }
  if (!plainStart) return null;
  if (plainStart < lines.length) result.append(renderPlainPart(lines.slice(plainStart).join('\n')));
  return result;
}
