/* 前端动态工作区模块加载器（按 ui_version 缓存刷新，支持热更新免整页重启） */

const _metaById = new Map();
const _moduleCache = new Map();

export function syncModuleMeta(modulesList = []) {
  const updated = [];
  for (const m of modulesList || []) {
    if (!m || !m.id) { continue; }
    const prev = _metaById.get(m.id);
    const nextVer = String(m.ui_version || '');
    if (prev && prev.ui_version && nextVer && prev.ui_version !== nextVer) {
      updated.push({
        id: m.id,
        display_name: m.display_name || m.id,
        oldVersion: prev.ui_version,
        newVersion: nextVer,
      });
    }
    _metaById.set(m.id, m);
  }
  return updated;
}

export function getModuleMeta(id) {
  return _metaById.get(id) || null;
}

export function isModuleDisabled(id) {
  const m = _metaById.get(id);
  return !!m && (m.state === 'disabled' || m.state === 'draining');
}

export async function loadWorkspace(moduleId) {
  const meta = _metaById.get(moduleId);
  const ver = String((meta && meta.ui_version) || '27');
  const key = `${moduleId}@${ver}`;
  if (!_moduleCache.has(key)) {
    const url = `/static/v3/workspaces/${encodeURIComponent(moduleId)}.js?v=${encodeURIComponent(ver)}`;
    _moduleCache.set(
      key,
      import(url).then((mod) => ({ ...mod, ...(mod.default || {}) })),
    );
  }
  return _moduleCache.get(key);
}
