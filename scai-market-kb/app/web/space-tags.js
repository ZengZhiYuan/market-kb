import { bindForm, bindSync, button, byId, el, notice, spaceApi, start } from './space-settings.js';
import { icon } from './kb-ui.js';

const presets = [
  ['蓝色', '#2563EB'], ['青色', '#0F766E'], ['绿色', '#15803D'], ['橙色', '#C2410C'],
  ['红色', '#BE123C'], ['紫色', '#7C3AED'], ['灰色', '#64748B'],
];
const tagForm = byId('tag-form');
const categoryForm = byId('category-form');
const colorInput = tagForm.elements.color;
const collapsed = new Set();
let library;
let editing;
let deleting;

function confirmDelete(tag) {
  deleting = tag;
  byId('delete-description').textContent = '删除「' + tag.name + '」后，本空间资料上的该标签也会移除。资料文件和其他空间的标签将保留。';
  byId('delete-form').querySelector('[data-message]').textContent = '';
  byId('delete-dialog').showModal();
}

function dot(color) {
  const swatch = el('span', undefined, 'color-dot');
  swatch.style.backgroundColor = color;
  swatch.setAttribute('aria-hidden', 'true');
  return swatch;
}

function chooseColor(color) {
  colorInput.value = color;
  byId('color-value').textContent = color.toUpperCase();
  for (const choice of byId('preset-colors').children) {
    choice.setAttribute('aria-pressed', String(choice.dataset.color === color.toUpperCase()));
  }
}

function editTag(tag, categoryId = '') {
  if (!tag && !library.canCreate) {
    notice('您暂无此权限，请向管理员申请开通后添加', true);
    return;
  }
  editing = tag;
  byId('delete-edited-tag').hidden = !tag || !library.canManage;
  tagForm.reset();
  byId('tag-heading').textContent = tag ? '编辑标签' : '新建标签';
  tagForm.querySelector('[data-message]').textContent = '';
  tagForm.elements.name.value = tag?.name ?? '';
  const select = tagForm.elements.categoryId;
  select.replaceChildren(new Option('未分类', ''));
  for (const category of library.categories) select.add(new Option(category.name, category.id));
  select.value = tag?.categoryId ?? categoryId;
  tagForm.elements.active.checked = tag?.active ?? true;
  chooseColor(tag?.color ?? presets[0][1]);
  byId('tag-dialog').showModal();
}

function renderLibrary() {
  const groups = byId('tag-groups');
  const term = byId('tag-search').value.trim().toLocaleLowerCase();
  const categories = [...library.categories, { id: null, name: '未分类' }];
  const buckets = new Map(categories.map((category) => [category.id, []]));
  for (const tag of library.tags) buckets.get(tag.categoryId).push(tag);
  groups.replaceChildren();
  let tagCount = 0;
  for (const category of categories) {
    const matches = category.name.toLocaleLowerCase().includes(term);
    const tags = buckets.get(category.id).filter((tag) => matches || tag.name.toLocaleLowerCase().includes(term));
    if (!tags.length && (!matches || category.id === null)) continue;
    const group = el('details', undefined, 'tag-group');
    group.open = Boolean(term) || !collapsed.has(category.id);
    const summary = el('summary');
    const count = el('span', tags.length + ' 个标签', 'group-count');
    summary.append(category.name, count);
    group.append(summary);
    group.ontoggle = () => {
      if (term || !group.isConnected) return;
      if (group.open) collapsed.delete(category.id);
      else collapsed.add(category.id);
    };
    const list = el('div', undefined, 'tag-list');
    if (!tags.length) list.append(el('p', '此类目暂无标签。', 'settings-note'));
    for (const tag of tags) {
      const pill = library.canManage ? button('', () => editTag(tag)) : el('span');
      pill.className = 'tag-pill';
      pill.append(dot(tag.color), tag.name);
      if (!tag.active) pill.append(el('span', '已停用', 'settings-note'));
      if (library.canManage) {
        pill.dataset.tagId = tag.id;
        pill.setAttribute('aria-label', '编辑标签 ' + tag.name + (tag.active ? '' : '（已停用）'));
        pill.append(icon('right'));
      }
      const entry = el('div', undefined, 'tag-entry');
      entry.append(pill);
      if (library.canManage) {
        const remove = button('删除', () => confirmDelete(tag));
        remove.className = 'tag-delete';
        remove.setAttribute('aria-label', '删除标签 ' + tag.name);
        entry.append(remove);
      }
      list.append(entry);
    }
    group.append(list);
    const section = el('section', undefined, 'tag-category');
    const add = button('＋ 新建标签', () => editTag(null, category.id ?? ''));
    add.classList.add('category-add');
    add.setAttribute('aria-label', '在「' + category.name + '」中新建标签');
    section.append(group, add);
    groups.append(section);
    tagCount += tags.length;
  }
  byId('tag-count').textContent = groups.children.length + ' 个类目，' + tagCount + ' 个标签';
  if (!groups.childElementCount) groups.append(el('p', term ? '没有匹配的类目或标签。' : '当前空间暂无类目或标签。', 'empty-list'));
}

start(async (targets) => {
  library = await spaceApi('tags');
  byId('create-tag').hidden = false;
  byId('create-category').hidden = !library.canManage;
  byId('tag-permission').textContent = library.canCreate ? '' : library.canManage
    ? '可编辑标签和类目。创建标签与同步标签库需要新建标签权限。' : '当前为只读权限。';
  for (const [name, value] of presets) {
    const choice = button(name, () => chooseColor(value));
    choice.prepend(dot(value));
    choice.dataset.color = value;
    byId('preset-colors').append(choice);
  }
  colorInput.oninput = () => chooseColor(colorInput.value);
  byId('tag-search').oninput = renderLibrary;
  byId('create-tag').onclick = () => editTag(null);
  byId('delete-edited-tag').onclick = () => confirmDelete(editing);
  bindForm(byId('delete-form'), async () => {
    const tag = deleting;
    await spaceApi('tags/' + tag.id, 'DELETE');
    library.tags = library.tags.filter((row) => row.id !== tag.id);
    byId('delete-dialog').close();
    if (byId('tag-dialog').open) byId('tag-dialog').close();
    renderLibrary();
    byId('tag-search').focus();
    notice('已删除标签「' + tag.name + '」。');
  });
  byId('create-category').onclick = () => {
    categoryForm.reset();
    categoryForm.querySelector('[data-message]').textContent = '';
    byId('category-dialog').showModal();
  };
  bindForm(categoryForm, async () => {
    const name = categoryForm.elements.name.value.trim();
    if (!name) throw new Error('请输入类目名称。');
    const category = await spaceApi('tag-categories', 'POST', { name });
    if (!library.categories.some((row) => row.id === category.id)) library.categories.push(category);
    byId('category-dialog').close();
    renderLibrary();
    notice('已保存类目「' + category.name + '」。');
  });
  bindForm(tagForm, async () => {
    const { name, categoryId, active } = tagForm.elements;
    if (!name.value.trim()) throw new Error('请输入标签名称。');
    const body = { name: name.value.trim(), categoryId: categoryId.value || null, color: colorInput.value.toUpperCase(), active: active.checked };
    const saved = await spaceApi(editing ? 'tags/' + editing.id : 'tags', editing ? 'PUT' : 'POST', body);
    collapsed.delete(saved.categoryId);
    byId('tag-search').value = '';
    library.tags = [...library.tags.filter((tag) => tag.id !== saved.id), saved];
    byId('tag-dialog').close();
    renderLibrary();
    if (editing) (document.querySelector('[data-tag-id="' + CSS.escape(saved.id) + '"]') ?? byId('tag-search')).focus();
    notice('已保存标签「' + saved.name + '」。');
  });
  if (library.canCreate) bindSync({
    targets,
    description: '复制本空间的类目和标签。目标空间已有的同名标签将更新颜色和类目，并保留原启停状态。目标空间独有的标签和类目将保留。',
    send: (selected) => spaceApi('tags/sync', 'POST', { targetSpaceIds: selected.map((space) => space.id) }),
  });
  renderLibrary();
});
