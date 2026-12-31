import { createWriteAttempt } from './write-attempt.mjs';
import {
  computeTagChanges, normalizeTagText as normalizeText, tagLibrarySignature, tagsMatchFilter,
} from './tag-logic.mjs';

const MAX_VISIBLE_TAGS = 3;
const DEFAULT_COLOR = '#64748B';

function emptyFilter() {
  return { active: false, spaceId: null, ids: new Set(), match: 'ANY', saved: null };
}

function errorText(error) {
  if (!error) return '操作失败，请重试。';
  const context = [error.code, error.traceId && '追踪号 ' + error.traceId].filter(Boolean).join(' · ');
  return context ? `${error.message}（${context}）` : (error.message || '操作失败，请重试。');
}

function tagColor(tag) {
  return /^#[0-9a-f]{6}$/i.test(tag?.color ?? '') ? tag.color : DEFAULT_COLOR;
}

export function createPersonalTags(ctx) {
  const {
    $, model, viewState, node: rawNode, request, notice, failure, publicPath, localWorkspace,
    loadCollection, reloadForTagFilter, restoreAfterTagFilter, onVersionTagsSaved,
  } = ctx;
  const el = (tag, text, className) => {
    const element = rawNode(tag, text);
    if (className) element.className = className;
    return element;
  };

  const panel = $('tag-panel');
  const panelBody = $('tag-panel-body');
  const panelQuery = $('tag-panel-query');
  const panelToggle = $('tag-panel-toggle');
  const panelCollapse = $('tag-panel-collapse');
  const layout = $('collection-layout');
  const filterBar = $('tag-filter-bar');
  const filterChips = $('tag-filter-chips');
  const matchSelect = $('tag-match');
  const keywordNote = $('tag-filter-keyword');
  const emptyClear = $('empty-clear-tags');

  const dialog = $('tag-dialog');
  const dialogForm = $('tag-dialog-form');
  const dialogTitle = $('tag-dialog-title');
  const dialogItem = $('tag-dialog-item');
  const dialogChips = $('tag-dialog-chips');
  const dialogCount = $('tag-dialog-count');
  const dialogQuery = $('tag-dialog-query');
  const dialogError = $('tag-dialog-error');
  const dialogNote = $('tag-dialog-note');
  const dialogOptions = $('tag-dialog-options');
  const dialogManage = $('tag-dialog-manage');
  const dialogClose = $('tag-dialog-close');
  const dialogCancel = $('tag-dialog-cancel');
  const dialogSave = $('tag-dialog-save');

  const defaultCollapsed = typeof window.matchMedia === 'function'
    && window.matchMedia('(max-width: 1000px)').matches;
  const state = {
    spaceId: null,
    library: null,
    signature: '',
    loading: false,
    error: null,
    ticket: 0,
    fetchedAt: 0,
    pending: null,
    panel: { collapsed: defaultCollapsed, query: '', collapsedCategories: new Set() },
    filter: emptyFilter(),
    editor: null,
    editorTicket: 0,
  };

  function ensureSpace(spaceId) {
    if (state.spaceId === spaceId) return;
    ++state.ticket;
    state.spaceId = spaceId;
    state.library = null;
    state.signature = '';
    state.loading = false;
    state.error = null;
    state.fetchedAt = 0;
    state.pending = null;
    state.panel.query = '';
    state.panel.collapsedCategories = new Set();
    if (panelQuery) panelQuery.value = '';
  }

  function isSpaceView() {
    return Boolean(localWorkspace && model.space
      && ['directory', 'search'].includes(viewState().view));
  }

  function currentFilter(space = model.space) {
    const filter = state.filter;
    if (!filter.active || !space || filter.spaceId !== space.id || !filter.ids.size) {
      return null;
    }
    return filter;
  }

  function filterQuery(space) {
    const filter = currentFilter(space);
    if (!filter) return null;
    return { tagIds: [...filter.ids], tagMatch: filter.match };
  }

  function activeWriteFolder() {
    if (!currentFilter()) return undefined;
    const folders = state.filter.saved?.folders;
    return Array.isArray(folders) ? (folders.at(-1) ?? null) : null;
  }

  function selectedTags(filter) {
    const tags = new Map((state.library?.tags ?? []).map((tag) => [tag.id, tag]));
    return [...filter.ids].map((id) => tags.get(id) ?? { id, name: '标签', color: DEFAULT_COLOR });
  }

  function canEditItem(item) {
    if (!item || item.kind !== 'DOCUMENT' || !Array.isArray(item.actions) || !item.actions.includes('RENAME')) {
      return false;
    }
    const space = item.space ?? ctx.findSpace?.(item.spaceId) ?? model.space;
    return space?.kind === 'PERSONAL';
  }

  function createDot(color) {
    const dot = el('span', undefined, 'tag-dot');
    dot.style.backgroundColor = tagColor({ color });
    dot.setAttribute('aria-hidden', 'true');
    return dot;
  }

  function createTagChip(tag, { onSelect } = {}) {
    const chip = el(onSelect ? 'button' : 'span');
    chip.className = 'tag-chip';
    if (onSelect) {
      chip.type = 'button';
      chip.title = `按标签「${tag.name}」筛选`;
      chip.setAttribute('aria-label', `按标签 ${tag.name} 筛选`);
      chip.addEventListener('click', (event) => {
        event.stopPropagation();
        onSelect(tag);
      });
    } else {
      chip.classList.add('tag-chip-static');
    }
    chip.style.setProperty('--tag-color', tagColor(tag));
    const name = el('span', tag.name, 'tag-chip-name');
    chip.append(createDot(tag.color), name);
    return chip;
  }

  function createRemovableChip(tag, onRemove, { disabled = false, label = '标签' } = {}) {
    const chip = el('span');
    chip.className = 'tag-chip tag-chip-removable';
    chip.style.setProperty('--tag-color', tagColor(tag));
    const remove = el('button', '×');
    remove.type = 'button';
    remove.className = 'tag-chip-remove';
    remove.setAttribute('aria-label', `移除${label} ${tag.name}`);
    remove.disabled = disabled;
    remove.addEventListener('click', (event) => {
      event.stopPropagation();
      onRemove(tag);
    });
    chip.append(createDot(tag.color), el('span', tag.name, 'tag-chip-name'), remove);
    return chip;
  }

  function renderPanelBody() {
    if (!panelBody) return;
    panelBody.replaceChildren();
    if (!state.library) {
      if (state.error) {
        const error = el('div', undefined, 'tag-panel-message');
        error.append(el('p', '标签加载失败。', 'tag-panel-error'));
        error.append(el('p', errorText(state.error), 'muted'));
        const retry = el('button', '重试');
        retry.type = 'button';
        retry.className = 'btn btn-outline-secondary';
        retry.addEventListener('click', () => {
          if (state.spaceId) void refreshLibrary(state.spaceId, { force: true, minInterval: 0 });
        });
        error.append(retry);
        panelBody.append(error);
      } else {
        panelBody.append(el('p', '正在加载标签…', 'tag-panel-status'));
      }
      return;
    }

    const filter = currentFilter();
    const allButton = el('button');
    allButton.type = 'button';
    allButton.className = 'tag-all-button';
    allButton.textContent = '全部资料';
    allButton.setAttribute('aria-pressed', String(!filter));
    allButton.addEventListener('click', () => {
      if (currentFilter()) ctx.run(() => clearFilter());
    });
    panelBody.append(allButton);

    const term = normalizeText(panelQuery.value);
    const activeTags = state.library.tags.filter((tag) => tag.active !== false);
    const categories = [...state.library.categories, { id: null, name: '未分类' }];
    const buckets = new Map(categories.map((category) => [category.id, []]));
    for (const tag of activeTags) {
      const key = buckets.has(tag.categoryId) ? tag.categoryId : null;
      buckets.get(key).push(tag);
    }

    let groups = 0;
    for (const category of categories) {
      const bucket = buckets.get(category.id);
      const categoryMatches = Boolean(term) && normalizeText(category.name).includes(term);
      const tags = term && !categoryMatches ? bucket.filter((tag) => normalizeText(tag.name).includes(term)) : bucket;
      if (category.id === null) {
        if (!bucket.length) continue;
        if (term && !categoryMatches && !tags.length) continue;
      } else if (term && !categoryMatches && !tags.length) {
        continue;
      }
      groups += 1;
      const group = el('details', undefined, 'tag-group');
      const categoryKey = category.id ?? '__uncategorized__';
      group.open = Boolean(term) || !state.panel.collapsedCategories.has(categoryKey);
      const summary = el('summary');
      summary.append(el('span', category.name, 'tag-group-name'));
      group.append(summary);
      group.addEventListener('toggle', () => {
        if (term || !group.isConnected) return;
        if (group.open) state.panel.collapsedCategories.delete(categoryKey);
        else state.panel.collapsedCategories.add(categoryKey);
      });
      if (!tags.length) {
        group.append(el('p', '暂无标签', 'tag-group-empty'));
      } else {
        const list = el('div', undefined, 'tag-nav-list');
        for (const tag of tags) {
          const selected = Boolean(filter && filter.ids.has(tag.id));
          const item = el('button');
          item.type = 'button';
          item.className = 'tag-nav-item';
          item.dataset.tagId = tag.id;
          item.setAttribute('aria-pressed', String(selected));
          if (selected) item.classList.add('selected');
          const count = tag.itemCount ?? 0;
          item.title = `${tag.name}（${count} 份资料）`;
          item.append(createDot(tag.color), el('span', tag.name, 'tag-nav-name'), el('span', String(count), 'tag-nav-count'));
          item.addEventListener('click', () => ctx.run(() => toggleTag(tag.id)));
          list.append(item);
        }
        group.append(list);
      }
      panelBody.append(group);
    }
    if (!groups) {
      panelBody.append(el('p', term ? '没有匹配的类目或标签。' : '当前空间暂无标签。', 'tag-panel-status'));
    }
  }

  function renderFilterBar() {
    if (!filterBar) return;
    if (currentFilter()) {
      const filter = state.filter;
      insertFilterChips(filter);
    } else {
      filterBar.hidden = true;
      filterChips.replaceChildren();
      if (keywordNote) keywordNote.hidden = true;
      if (emptyClear) emptyClear.hidden = true;
    }
  }

  function insertFilterChips(filter) {
    filterBar.hidden = false;
    const tags = selectedTags(filter);
    filterChips.replaceChildren(...tags.map((tag) => createRemovableChip(tag, () => ctx.run(() => toggleTag(tag.id)), {
      label: '已选标签',
    })));
    matchSelect.value = filter.match;
    const searchMode = viewState().view === 'search' && viewState().query;
    keywordNote.hidden = !searchMode;
    if (searchMode) keywordNote.textContent = `关键词：${viewState().query}`;
    emptyClear.hidden = false;
  }

  function render() {
    if (!panel || !layout) return;
    if (state.filter.active && model.space && state.filter.spaceId !== model.space.id) {
      state.filter = emptyFilter();
    }
    const visible = isSpaceView();
    const shown = visible && !state.panel.collapsed;
    panel.hidden = !shown;
    panelToggle.hidden = !visible || shown;
    layout.classList.toggle('has-tag-panel', shown);
    if (!visible) {
      filterBar.hidden = true;
      emptyClear.hidden = true;
      return;
    }
    maybeLoad();
    renderPanelBody();
    renderFilterBar();
  }

  function maybeLoad() {
    const spaceId = model.space.id;
    if (state.spaceId !== spaceId) {
      ensureSpace(spaceId);
      void refreshLibrary(spaceId, { minInterval: 0 });
      return;
    }
    if (!state.library && !state.loading && !state.pending && !state.error) {
      void refreshLibrary(spaceId, { minInterval: 0 });
    }
  }

  function reconcileFilter(spaceId, library) {
    const filter = state.filter;
    if (!filter.active || filter.spaceId !== spaceId) return { removed: false };
    const active = new Set((library.tags ?? []).filter((tag) => tag.active !== false).map((tag) => tag.id));
    const next = new Set([...filter.ids].filter((id) => active.has(id)));
    if (next.size === filter.ids.size) return { removed: false };
    if (!next.size) {
      state.filter = emptyFilter();
      return { removed: true, cleared: true, saved: filter.saved };
    }
    state.filter = { ...filter, ids: next };
    return { removed: true, cleared: false, saved: filter.saved };
  }

  async function applyLibrary(spaceId, data, { syncList }) {
    const previous = state.signature;
    const next = tagLibrarySignature(data);
    const changed = Boolean(previous) && previous !== next;
    state.library = data;
    state.signature = next;
    state.fetchedAt = Date.now();
    state.loading = false;
    state.error = null;
    const outcome = reconcileFilter(spaceId, data);
    renderPanelBody();
    renderFilterBar();
    if (outcome.cleared) {
      await restoreAfterTagFilter(outcome.saved);
    } else if (outcome.removed) {
      await reloadForTagFilter();
    } else if (changed && syncList && isSpaceView() && model.space.id === spaceId) {
      await loadCollection({ type: viewState().type });
    }
    return data;
  }

  function refreshLibrary(spaceId, { force = false, minInterval = 3000, syncList = true } = {}) {
    if (!spaceId) return Promise.resolve(null);
    ensureSpace(spaceId);
    if (!force && state.pending) return state.pending;
    if (!force && state.library && Date.now() - state.fetchedAt < minInterval) return Promise.resolve(state.library);
    if (!force && state.loading) return state.pending ?? Promise.resolve(null);
    const ticket = ++state.ticket;
    state.loading = !state.library;
    if (!state.library) {
      state.error = null;
      renderPanelBody();
    }
    const task = (async () => {
      try {
        const response = await request('/api/v1/spaces/' + encodeURIComponent(spaceId) + '/tags');
        if (ticket !== state.ticket || state.spaceId !== spaceId) return null;
        return await applyLibrary(spaceId, response.data, { syncList });
      } catch (error) {
        if (ticket !== state.ticket || state.spaceId !== spaceId) return null;
        state.loading = false;
        if (error.status === 401) {
          failure(error);
          return null;
        }
        if (!state.library) {
          state.error = error;
          renderPanelBody();
        }
        return null;
      } finally {
        if (ticket === state.ticket) state.loading = false;
        if (state.pending === task) state.pending = null;
      }
    })();
    state.pending = task;
    return task;
  }

  async function toggleTag(tagId) {
    const space = model.space;
    if (!isSpaceView() || !tagId) return;
    const filter = currentFilter();
    if (!filter) {
      state.filter = {
        active: true, spaceId: space.id, ids: new Set([tagId]), match: 'ANY', saved: ctx.captureViewState(),
      };
    } else {
      const ids = new Set(filter.ids);
      if (ids.has(tagId)) ids.delete(tagId);
      else ids.add(tagId);
      if (!ids.size) {
        await clearFilter();
        return;
      }
      state.filter = { ...filter, ids };
    }
    renderPanelBody();
    renderFilterBar();
    await reloadForTagFilter();
  }

  async function filterByTag(tagId) {
    const space = model.space;
    if (!isSpaceView() || !tagId) return;
    const filter = currentFilter();
    if (filter && filter.ids.size === 1 && filter.ids.has(tagId)) return;
    state.filter = {
      active: true, spaceId: space.id, ids: new Set([tagId]), match: filter?.match ?? 'ANY',
      saved: filter ? filter.saved : ctx.captureViewState(),
    };
    renderPanelBody();
    renderFilterBar();
    await reloadForTagFilter();
  }

  async function clearFilter() {
    const saved = state.filter.saved;
    state.filter = emptyFilter();
    renderPanelBody();
    renderFilterBar();
    await restoreAfterTagFilter(saved);
  }

  async function setMatch(match) {
    const filter = currentFilter();
    if (!filter || filter.match === match || !['ANY', 'ALL'].includes(match)) return;
    state.filter = { ...filter, match };
    renderFilterBar();
    await reloadForTagFilter();
  }

  function resetFilter() {
    state.filter = emptyFilter();
    if (filterBar) filterBar.hidden = true;
    if (emptyClear) emptyClear.hidden = true;
    if (panel && !panel.hidden) renderPanelBody();
  }

  function reset() {
    ++state.ticket;
    ++state.editorTicket;
    state.pending = null;
    state.loading = false;
    state.error = null;
    state.library = null;
    state.spaceId = null;
    state.signature = '';
    state.fetchedAt = 0;
    state.filter = emptyFilter();
    state.editor = null;
    state.panel.query = '';
    state.panel.collapsedCategories = new Set();
    if (panelQuery) panelQuery.value = '';
    if (dialog.open) dialog.close();
    if (panel) panel.hidden = true;
    if (filterBar) filterBar.hidden = true;
    if (emptyClear) emptyClear.hidden = true;
    if (layout) layout.classList.remove('has-tag-panel');
    if (panelToggle) panelToggle.hidden = true;
  }

  function findRow(itemId) {
    const list = $('list');
    if (!list) return null;
    return Array.from(list.rows).find((row) => row.dataset.itemId === itemId) ?? null;
  }

  function renderTagCellInto(container, item) {
    container.replaceChildren();
    const tags = Array.isArray(item.tags) ? item.tags : [];
    if (item.kind === 'FOLDER') {
      container.append(el('span', '—', 'muted'));
      return;
    }
    if (!tags.length) {
      if (canEditItem(item)) {
        const add = el('button', '+ 添加标签');
        add.type = 'button';
        add.className = 'tag-add-button';
        add.setAttribute('aria-label', `为 ${item.title} 添加标签`);
        add.addEventListener('click', (event) => {
          event.stopPropagation();
          openEditor(item, item.defaultVersionId, { expectDefault: true, opener: add });
        });
        container.append(add);
      } else {
        container.append(el('span', '—', 'muted'));
      }
      return;
    }
    const wrap = el('div', undefined, 'tag-cell');
    const chips = el('div', undefined, 'tag-chips tag-cell-chips');
    for (const tag of tags.slice(0, MAX_VISIBLE_TAGS)) {
      chips.append(createTagChip(tag, { onSelect: (selected) => ctx.run(() => filterByTag(selected.id)) }));
    }
    if (tags.length > MAX_VISIBLE_TAGS) {
      const rest = tags.slice(MAX_VISIBLE_TAGS);
      const more = el('button', `+${rest.length}`);
      more.type = 'button';
      more.className = 'tag-chip tag-more';
      more.setAttribute('aria-expanded', 'false');
      more.setAttribute('aria-label', `其余 ${rest.length} 个标签：${rest.map((tag) => tag.name).join('、')}`);
      more.title = `全部标签：${tags.map((tag) => tag.name).join('、')}`;
      const all = el('div', undefined, 'tag-chips tag-cell-all');
      all.hidden = true;
      for (const tag of tags) {
        all.append(createTagChip(tag, { onSelect: (selected) => ctx.run(() => filterByTag(selected.id)) }));
      }
      more.addEventListener('click', (event) => {
        event.stopPropagation();
        const open = all.hidden;
        all.hidden = !open;
        more.setAttribute('aria-expanded', String(open));
        more.textContent = open ? '收起' : `+${rest.length}`;
      });
      chips.append(more);
      wrap.append(chips, all);
    } else {
      wrap.append(chips);
    }
    container.append(wrap);
  }

  function createTagCell(item) {
    const cell = el('td');
    cell.className = 'tag-column';
    renderTagCellInto(cell, item);
    return cell;
  }

  function refreshRow(item) {
    const row = findRow(item.id);
    if (!row) return;
    const cell = row.querySelector('td.tag-column');
    if (cell) renderTagCellInto(cell, item);
  }

  function matchesFilter(tags, filter) {
    return !filter || tagsMatchFilter(tags, filter.ids, filter.match);
  }

  async function handleSavedFilterMembership(item, result) {
    const filter = currentFilter();
    if (!filter || !result.isDefault) return;
    const view = viewState().view;
    if (view === 'search') {
      await loadCollection({ type: viewState().type });
      return;
    }
    if (view === 'directory' && !matchesFilter(result.tags, filter)) {
      const row = findRow(item.id);
      if (row) {
        row.remove();
        await ctx.afterFilteredRowRemoved();
      }
    }
  }

  async function refreshAfterMutation({ reloadList = true } = {}) {
    const space = model.space;
    if (!isSpaceView()) return;
    await refreshLibrary(space.id, { force: true, syncList: false });
    if (reloadList && isSpaceView() && model.space.id === space.id) {
      await loadCollection({ type: viewState().type });
    }
  }

  function editorTagsById(editor) {
    const tags = new Map();
    for (const tag of editor.currentTags ?? []) tags.set(tag.id, tag);
    for (const tag of editor.library?.tags ?? []) {
      if (tag.active !== false) tags.set(tag.id, tag);
    }
    return tags;
  }

  function formatEditorItem(editor) {
    const version = editor.versionNo ? ` · V${editor.versionNo}${editor.isDefault ? '（默认版本）' : '（历史版本）'}` : '';
    return `当前资料：${editor.item.title}${version}`;
  }

  function renderEditorSelected() {
    const editor = state.editor;
    if (!editor) return;
    const tagsById = editorTagsById(editor);
    const tags = [...editor.selectedIds].map((id) => tagsById.get(id)).filter(Boolean);
    dialogChips.replaceChildren();
    if (!tags.length) {
      dialogChips.append(el('span', '暂未选择标签', 'muted tag-dialog-empty'));
    } else {
      for (const tag of tags) {
        dialogChips.append(createRemovableChip(tag, () => {
          if (!state.editor || state.editor.busy) return;
          setEditorSelection(state.editor, tag.id, false, { focusOption: true });
        }, { disabled: editor.busy || editor.conflict || !editor.canEdit }));
      }
    }
    dialogCount.textContent = `${editor.selectedIds.size} 个`;
  }

  function renderEditorOptions() {
    const editor = state.editor;
    if (!editor || !editor.library) return;
    dialogOptions.replaceChildren();
    const term = normalizeText(editor.query);
    const activeTags = (editor.library.tags ?? []).filter((tag) => tag.active !== false);
    const categories = [...(editor.library.categories ?? []), { id: null, name: '未分类' }];
    const buckets = new Map(categories.map((category) => [category.id, []]));
    for (const tag of activeTags) {
      const key = buckets.has(tag.categoryId) ? tag.categoryId : null;
      buckets.get(key).push(tag);
    }
    let groups = 0;
    for (const category of categories) {
      const bucket = buckets.get(category.id);
      const categoryMatches = Boolean(term) && normalizeText(category.name).includes(term);
      const tags = term && !categoryMatches ? bucket.filter((tag) => normalizeText(tag.name).includes(term)) : bucket;
      if (category.id === null && !bucket.length) continue;
      if (term && !categoryMatches && !tags.length) continue;
      groups += 1;
      const group = el('fieldset', undefined, 'tag-option-group');
      group.append(el('legend', category.name));
      if (!tags.length) {
        group.append(el('p', '暂无标签', 'tag-option-empty'));
      } else {
        for (const tag of tags) {
          const label = el('label', undefined, 'tag-option');
          const box = document.createElement('input');
          box.type = 'checkbox';
          box.className = 'form-check-input';
          box.value = tag.id;
          box.dataset.tagId = tag.id;
          box.checked = editor.selectedIds.has(tag.id);
          box.disabled = editor.busy || editor.loading || !editor.canEdit || editor.conflict || editor.loadFailed;
          box.addEventListener('change', () => {
            if (!state.editor || state.editor.busy) return;
            setEditorSelection(state.editor, tag.id, box.checked);
          });
          label.append(box, createDot(tag.color), el('span', tag.name, 'tag-option-name'));
          group.append(label);
        }
      }
      dialogOptions.append(group);
    }
    if (!groups) {
      dialogOptions.append(el('p', term ? '没有匹配的标签。' : '当前空间暂无可选标签。可前往标签管理新建标签。', 'tag-dialog-status'));
    }
  }

  function setEditorSelection(editor, tagId, checked, { focusOption = false } = {}) {
    if (!editor || editor.busy || editor.loading || !editor.canEdit || editor.conflict || editor.loadFailed) return;
    if (checked) editor.selectedIds.add(tagId);
    else editor.selectedIds.delete(tagId);
    renderEditorSelected();
    const box = dialogOptions.querySelector(`input[data-tag-id="${CSS.escape(tagId)}"]`);
    if (box) {
      box.checked = checked;
      if (focusOption) box.focus();
    }
  }

  function updateEditorControls() {
    const editor = state.editor;
    if (!editor || !dialog.open) return;
    const blocked = editor.loading || editor.busy || !editor.canEdit || editor.conflict || editor.loadFailed;
    dialogSave.disabled = blocked;
    dialogSave.textContent = editor.busy ? '保存中…' : '保存';
    dialogSave.setAttribute('aria-busy', String(editor.busy));
    dialogCancel.disabled = editor.busy;
    dialogClose.disabled = editor.busy;
    dialogQuery.disabled = editor.loading || editor.busy;
    dialogManage.classList.toggle('disabled', editor.busy);
    dialogManage.setAttribute('aria-disabled', String(editor.busy));
    for (const box of dialogOptions.querySelectorAll('input[type="checkbox"]')) box.disabled = blocked;
    for (const chipButton of dialogChips.querySelectorAll('button')) chipButton.disabled = blocked;
  }

  async function loadEditorData(editor, ticket) {
    try {
      const [versionResponse, libraryResponse] = await Promise.all([
        request(`/api/v1/spaces/${encodeURIComponent(editor.spaceId)}/items/${encodeURIComponent(editor.item.id)}/versions/${encodeURIComponent(editor.versionId)}/tags`),
        request(`/api/v1/spaces/${encodeURIComponent(editor.spaceId)}/tags`),
      ]);
      if (state.editor !== editor || ticket !== state.editorTicket) return;
      const info = versionResponse.data;
      editor.library = libraryResponse.data;
      editor.versionNo = info.versionNo;
      editor.isDefault = info.isDefault;
      editor.canEdit = Boolean(info.canEdit);
      editor.currentTags = info.tags ?? [];
      editor.initialIds = new Set(editor.currentTags.map((tag) => tag.id));
      editor.selectedIds = new Set(editor.initialIds);
      editor.loading = false;
      editor.loadFailed = false;
      editor.conflict = editor.expectDefault && !info.isDefault;
      dialogItem.textContent = formatEditorItem(editor);
      if (!editor.canEdit) {
        editor.error = { message: '当前资料暂不可编辑标签。' };
        dialogError.textContent = '当前资料暂不可编辑标签。';
        dialogError.hidden = false;
      } else if (editor.conflict) {
        editor.error = { message: '资料默认版本已更新，请关闭后刷新资料列表再编辑。' };
        dialogError.textContent = '资料默认版本已更新，请关闭后刷新资料列表再编辑。';
        dialogError.hidden = false;
      } else {
        editor.error = null;
        dialogError.hidden = true;
        dialogError.textContent = '';
      }
      dialogNote.hidden = true;
      dialogNote.textContent = '';
      renderEditorSelected();
      renderEditorOptions();
      updateEditorControls();
      dialogQuery.focus();
    } catch (error) {
      if (state.editor !== editor || ticket !== state.editorTicket) return;
      editor.loading = false;
      editor.loadFailed = true;
      editor.error = error;
      dialogError.textContent = errorText(error);
      dialogError.hidden = false;
      dialogOptions.replaceChildren(el('p', '标签加载失败。', 'tag-dialog-status'));
      const retry = el('button', '重试');
      retry.type = 'button';
      retry.className = 'btn btn-outline-secondary';
      retry.addEventListener('click', () => ctx.run(() => retryEditorLoad()));
      dialogOptions.append(retry);
      updateEditorControls();
    }
  }

  function retryEditorLoad() {
    const editor = state.editor;
    if (!editor || editor.busy) return;
    editor.loading = true;
    editor.loadFailed = false;
    editor.error = null;
    dialogError.hidden = true;
    dialogError.textContent = '';
    dialogOptions.replaceChildren(el('p', '正在加载标签…', 'tag-dialog-status'));
    updateEditorControls();
    void loadEditorData(editor, ++state.editorTicket);
  }

  function openEditor(item, versionId, { expectDefault = false, opener = document.activeElement } = {}) {
    if (!item || !versionId || state.editor?.busy) return;
    const space = model.space;
    if (!space || space.kind !== 'PERSONAL') return;
    if (!canEditItem(item)) {
      notice('当前资料暂不可编辑标签。', 'error');
      return;
    }
    const editor = {
      item,
      versionId,
      spaceId: space.id,
      expectDefault,
      opener: opener ?? document.activeElement,
      library: null,
      currentTags: [],
      initialIds: new Set(),
      selectedIds: new Set(),
      versionNo: null,
      isDefault: null,
      query: '',
      loading: true,
      loadFailed: false,
      busy: false,
      canEdit: true,
      conflict: false,
      error: null,
      attempt: createWriteAttempt(),
    };
    state.editor = editor;
    const ticket = ++state.editorTicket;
    dialogQuery.value = '';
    dialogQuery.disabled = true;
    dialogError.hidden = true;
    dialogError.textContent = '';
    dialogNote.hidden = true;
    dialogTitle.textContent = '编辑标签';
    dialogItem.textContent = `当前资料：${item.title}`;
    dialogChips.replaceChildren();
    dialogCount.textContent = '0 个';
    dialogOptions.replaceChildren(el('p', '正在加载标签…', 'tag-dialog-status'));
    dialogManage.href = publicPath('/kb/workspace/tags?spaceId=' + encodeURIComponent(space.id));
    dialogManage.classList.remove('disabled');
    dialogManage.setAttribute('aria-disabled', 'false');
    dialogSave.disabled = true;
    dialogSave.textContent = '保存';
    if (!dialog.open) dialog.showModal();
    updateEditorControls();
    void loadEditorData(editor, ticket);
  }

  function closeEditor() {
    if (state.editor?.busy) return;
    if (dialog.open) dialog.close();
  }

  async function submitEditor() {
    const editor = state.editor;
    if (!editor || editor.busy || editor.loading || editor.loadFailed || !editor.canEdit || editor.conflict) return;
    editor.busy = true;
    editor.error = null;
    dialogError.hidden = true;
    dialogError.textContent = '';
    updateEditorControls();
    const { added, removed } = computeTagChanges(editor.selectedIds, editor.initialIds);
    const body = { addTagIds: added, removeTagIds: removed };
    if (editor.expectDefault) body.expectedDefaultVersionId = editor.versionId;
    const path = `/api/v1/spaces/${encodeURIComponent(editor.spaceId)}/items/${encodeURIComponent(editor.item.id)}/versions/${encodeURIComponent(editor.versionId)}/tags`;
    let response;
    try {
      response = await request(path, { method: 'PUT', key: editor.attempt('PUT', path, body), body });
    } catch (error) {
      if (state.editor !== editor) return;
      editor.busy = false;
      if (error.status === 401) {
        failure(error);
        dialog.close();
        return;
      }
      if (error.status === 409 && error.code === 'VERSION_CONFLICT') editor.conflict = true;
      editor.error = error;
      dialogError.textContent = errorText(error);
      dialogError.hidden = false;
      updateEditorControls();
      return;
    }
    if (state.editor !== editor) return;
    const result = response.data;
    const item = editor.item;
    if (result.isDefault) {
      item.defaultVersionId = result.versionId;
      item.tags = result.tags;
      refreshRow(item);
    }
    onVersionTagsSaved?.(item, result);
    editor.busy = false;
    dialog.close();
    const trace = response.traceId ? '追踪号 ' + response.traceId : '';
    notice(`已更新「${item.title}」的标签。${trace}`);
    await handleSavedFilterMembership(item, result);
    await refreshLibrary(editor.spaceId, { force: true, syncList: false });
  }

  panelToggle?.addEventListener('click', () => {
    state.panel.collapsed = false;
    render();
    panelCollapse.focus();
  });
  panelCollapse?.addEventListener('click', () => {
    state.panel.collapsed = true;
    render();
    panelToggle?.focus();
  });
  panelQuery?.addEventListener('input', () => {
    state.panel.query = panelQuery.value;
    renderPanelBody();
  });
  $('tag-filter-clear')?.addEventListener('click', () => ctx.run(() => clearFilter()));
  matchSelect?.addEventListener('change', () => ctx.run(() => setMatch(matchSelect.value)));
  emptyClear?.addEventListener('click', () => ctx.run(() => clearFilter()));

  dialogClose?.addEventListener('click', closeEditor);
  dialogCancel?.addEventListener('click', closeEditor);
  dialogManage?.addEventListener('click', (event) => {
    if (state.editor?.busy) event.preventDefault();
  });
  dialogQuery?.addEventListener('input', () => {
    const editor = state.editor;
    if (!editor || editor.loading || editor.busy) return;
    editor.query = dialogQuery.value;
    renderEditorOptions();
  });
  dialogForm?.addEventListener('submit', (event) => {
    event.preventDefault();
    void ctx.run(submitEditor);
  });
  dialog?.addEventListener('cancel', (event) => {
    if (state.editor?.busy) event.preventDefault();
  });
  dialog?.addEventListener('close', () => {
    const editor = state.editor;
    const opener = editor?.opener;
    const itemId = editor?.item?.id;
    state.editor = null;
    ++state.editorTicket;
    if (opener && opener.isConnected && !opener.hidden) {
      opener.focus();
    } else if (itemId) {
      const row = findRow(itemId);
      const fallback = row?.querySelector('.tag-column button, .link-button, button.row-more')
        ?? $('detail-title') ?? $('heading');
      fallback?.focus?.();
    } else if (!$('workspace')?.hidden) {
      $('heading')?.focus?.();
    }
  });

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible' || !localWorkspace) return;
    if (!document.getElementById('workspace')) return;
    const space = model.space;
    if (!model.session || !isSpaceView()) return;
    void refreshLibrary(space.id, { minInterval: 1000 });
  });

  return {
    render,
    reset,
    resetFilter,
    filterQuery,
    activeWriteFolder,
    canEditItem,
    createTagChip,
    createTagCell,
    refreshRow,
    openEditor,
    filterByTag,
    refreshAfterMutation,
    refreshLibrary: (options) => {
      const space = model.space;
      if (!isSpaceView()) return Promise.resolve(null);
      return refreshLibrary(space.id, options);
    },
    refreshCounts: () => {
      const space = model.space;
      if (!isSpaceView()) return Promise.resolve(null);
      return refreshLibrary(space.id, { force: true, syncList: false });
    },
  };
}
