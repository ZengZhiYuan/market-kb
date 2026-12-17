// Pure helpers for personal-space tag filtering and incremental tag edits.

export function normalizeTagText(value) {
  return String(value ?? '').normalize('NFKC').trim().toLocaleLowerCase();
}

export function tagLibrarySignature(data) {
  const categories = (data.categories ?? [])
    .map((category) => [category.id, category.name])
    .sort((left, right) => String(left[0]).localeCompare(String(right[0])));
  const tags = (data.tags ?? [])
    .map((tag) => [tag.id, tag.name, tag.color, tag.categoryId, tag.active, tag.itemCount ?? 0])
    .sort((left, right) => String(left[0]).localeCompare(String(right[0])));
  return JSON.stringify({ categories, tags });
}

export function computeTagChanges(selectedIds, initialIds) {
  const selected = selectedIds instanceof Set ? selectedIds : new Set(selectedIds);
  const initial = initialIds instanceof Set ? initialIds : new Set(initialIds);
  return {
    added: [...selected].filter((id) => !initial.has(id)).sort(),
    removed: [...initial].filter((id) => !selected.has(id)).sort(),
  };
}

export function tagsMatchFilter(tags, selectedIds, match = 'ANY') {
  const selected = [...selectedIds];
  if (!selected.length) return true;
  const ids = new Set((tags ?? []).map((tag) => tag.id));
  return match === 'ALL' ? selected.every((id) => ids.has(id)) : selected.some((id) => ids.has(id));
}
