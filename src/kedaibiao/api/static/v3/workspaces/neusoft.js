/* 东软智慧教育（neusoft）动态前端工作区模块：课程完成度检测与资源刷进度 */

import {
  el, clear, append, btn, safeActionBtn, pill, progressBar,
  skeleton, field, renderTable, renderEnvelope, emptyState,
  toast, openDrawer, closeDrawer,
} from '../components.js?v=25';

export function summarizeNeusoftResources(env) {
  const rows = (env && Array.isArray(env.rows)) ? env.rows : [];
  let total = 0;
  let done = 0;
  let supportedPending = 0;
  let imagePending = 0;
  for (const r of rows) {
    const completable = typeof r.completable_bool === 'boolean'
      ? r.completable_bool
      : r.completable === '是';
    if (!completable) { continue; }
    total += 1;
    const completed = typeof r.completed_bool === 'boolean'
      ? r.completed_bool
      : r.status === '已完成';
    if (completed) {
      done += 1;
    } else {
      const supported = typeof r.supported_bool === 'boolean'
        ? r.supported_bool
        : r.type !== '图片';
      if (supported) { supportedPending += 1; } else { imagePending += 1; }
    }
  }
  const pending = Math.max(0, total - done);
  const progress_pct = total > 0 ? Math.round((done / total) * 100) : null;
  let status = '无资源';
  if (total > 0) {
    if (pending === 0) { status = '已完成'; }
    else if (supportedPending > 0) {
      status = imagePending
        ? `待刷 ${supportedPending} 项（含 ${imagePending} 图）`
        : `待刷 ${supportedPending} 项`;
    } else {
      status = `仅剩 ${imagePending} 张图片`;
    }
  }
  return {
    done,
    total,
    pending,
    supported_pending: supportedPending,
    image_pending: imagePending,
    total_resources: rows.length,
    progress_pct,
    status,
    error: '',
  };
}

function renderProgressSummaryBox(container, info, { loading = false, error = '' } = {}) {
  clear(container);
  if (loading) {
    container.appendChild(skeleton(2));
    return;
  }
  if (error) {
    container.appendChild(el('div', 'alert alert-danger', `检测完成度失败：${error}`));
    return;
  }
  if (!info) {
    container.appendChild(el('div', 'small muted', '尚未检测这门课的资源完成度。'));
    return;
  }
  if (info.total === 0) {
    const row = el('div', 'row-between');
    row.appendChild(el('span', 'small muted', `共 ${info.total_resources} 个附件，没有需要学习打卡的视频/文档资源。`));
    row.appendChild(pill('无学习资源', 'muted'));
    container.appendChild(row);
    return;
  }
  const pct = typeof info.progress_pct === 'number'
    ? info.progress_pct
    : Math.round((info.done / info.total) * 100);
  const cap = `${info.done}/${info.total} · ${pct}%`;
  container.appendChild(progressBar(pct, { label: '学习资源完成度', caption: cap }));
  const meta = el('div', 'row small muted');
  meta.appendChild(pill(
    info.pending === 0 ? '已全部完成' : `待完成 ${info.pending} 项`,
    info.pending === 0 ? 'ok' : 'warn',
  ));
  if (info.supported_pending > 0) {
    meta.appendChild(el('span', '', `可自动刷视频/文档：${info.supported_pending} 项`));
  }
  if (info.image_pending > 0) {
    meta.appendChild(el('span', '', `含 ${info.image_pending} 张图片（平台不支持自动刷）`));
  }
  container.appendChild(meta);
}

export function openNeusoftResourcesDrawer({ client, platLabel, course, onProgressUpdated = null }) {
  const courseKey = course.id || course.name;
  const summaryHost = el('div', 'stack-sm');
  const filterHost = el('div', 'row');
  const tableHost = el('div', 'stack-sm');
  const body = el('div', 'stack-md');
  append(body, summaryHost, filterHost, tableHost);

  let currentEnv = null;
  let currentSummary = null;
  let filterMode = 'all';

  const renderTableByFilter = () => {
    clear(filterHost);
    clear(tableHost);
    if (!currentEnv) { return; }
    const rows = currentEnv.rows || [];
    const pendingRows = rows.filter((r) => (
      typeof r.completable_bool === 'boolean' ? r.completable_bool : r.completable === '是'
    ) && !(typeof r.completed_bool === 'boolean' ? r.completed_bool : r.status === '已完成'));
    const doneRows = rows.filter((r) => (
      typeof r.completed_bool === 'boolean' ? r.completed_bool : r.status === '已完成'
    ));

    [
      { id: 'all', label: `全部 (${rows.length})` },
      { id: 'pending', label: `未完成 (${pendingRows.length})` },
      { id: 'done', label: `已完成 (${doneRows.length})` },
    ].forEach((f) => {
      const b = btn(f.label, filterMode === f.id ? 'btn-primary btn-sm' : 'btn-ghost btn-sm', () => {
        filterMode = f.id;
        renderTableByFilter();
      });
      filterHost.appendChild(b);
    });

    const shown = filterMode === 'pending' ? pendingRows : (filterMode === 'done' ? doneRows : rows);
    if (!shown.length) {
      tableHost.appendChild(emptyState(
        '📚',
        filterMode === 'pending' ? '没有未完成资源' : '暂无资源记录',
        filterMode === 'pending' ? '这门课所有可学习资源均已完成。' : '这门课当前没有学习资源。',
      ));
      return;
    }
    const cols = currentEnv.columns || [
      { key: 'name', label: '名称' },
      { key: 'type', label: '类型' },
      { key: 'status', label: '状态' },
      { key: 'completable', label: '可刷' },
    ];
    tableHost.appendChild(renderTable(cols, shown));
  };

  const load = async () => {
    renderProgressSummaryBox(summaryHost, null, { loading: true });
    clear(filterHost);
    clear(tableHost);
    tableHost.appendChild(skeleton(4));
    try {
      const env = await client.runAction('neusoft', 'resources', { course: courseKey }, { timeoutMs: 30000 });
      currentEnv = env;
      currentSummary = summarizeNeusoftResources(env);
      renderProgressSummaryBox(summaryHost, currentSummary);
      renderTableByFilter();
      if (typeof onProgressUpdated === 'function') {
        onProgressUpdated(courseKey, currentSummary);
      }
    } catch (e) {
      renderProgressSummaryBox(summaryHost, null, { error: (e && e.message) || '获取资源失败' });
      clear(tableHost);
    }
  };

  const foot = el('div', 'row-between btn-block');
  const leftActs = el('div', 'row');
  leftActs.appendChild(btn('关闭', 'btn-sm', closeDrawer));
  leftActs.appendChild(btn('重新检测', 'btn-soft btn-sm', () => { load(); }));
  const goStudyBtn = btn('去刷这门课资源', 'btn-primary btn-sm', () => {
    openNeusoftStudyDrawer({
      client,
      platLabel,
      course,
      progressInfo: currentSummary,
      onProgressUpdated,
    });
  });
  append(foot, leftActs, goStudyBtn);

  openDrawer({
    eyebrow: `${platLabel} · 课程完成度与资源明细`,
    title: course.name,
    sub: `${course.term ? `${course.term} · ` : ''}课程号：${courseKey}`,
    body,
    foot,
  });

  load();
}

export function openNeusoftStudyDrawer({ client, platLabel, course, progressInfo = null, onProgressUpdated = null }) {
  const courseKey = course.id || course.name;
  const summaryHost = el('div', 'stack-sm');
  const limitInp = el('input', 'input mono');
  limitInp.type = 'number';
  limitInp.min = '1';
  const defaultLimit = progressInfo && progressInfo.supported_pending > 0
    ? Math.min(10, progressInfo.supported_pending)
    : 5;
  limitInp.value = String(defaultLimit);
  const resultHost = el('div', 'stack-sm');
  const body = el('div', 'stack-md');
  body.appendChild(el('div', 'alert', '调用东软 study 动作刷视频/文档资源，完成后自动回读 studyStatus 确认并刷新完成度。'));
  body.appendChild(summaryHost);
  body.appendChild(field('本次最多刷几个资源', limitInp, '建议先 3~10 个试水；图片类资源会自动跳过不占名额'));
  body.appendChild(resultHost);

  const refreshCourseProgress = async () => {
    renderProgressSummaryBox(summaryHost, null, { loading: true });
    try {
      const env = await client.runAction('neusoft', 'resources', { course: courseKey }, { timeoutMs: 30000 });
      const info = summarizeNeusoftResources(env);
      renderProgressSummaryBox(summaryHost, info);
      if (info.supported_pending > 0 && (!limitInp.dataset.touched)) {
        limitInp.value = String(Math.min(10, info.supported_pending));
      }
      if (typeof onProgressUpdated === 'function') {
        onProgressUpdated(courseKey, info);
      }
      return info;
    } catch (e) {
      renderProgressSummaryBox(summaryHost, null, { error: (e && e.message) || '拉取完成度失败' });
      return null;
    }
  };
  limitInp.addEventListener('input', () => { limitInp.dataset.touched = '1'; });

  if (progressInfo) {
    renderProgressSummaryBox(summaryHost, progressInfo);
  } else {
    refreshCourseProgress();
  }

  const foot = el('div', 'row-between btn-block');
  const leftActs = el('div', 'row');
  leftActs.appendChild(btn('关闭', 'btn-sm', closeDrawer));
  leftActs.appendChild(btn('查看资源明细', 'btn-soft btn-sm', () => {
    openNeusoftResourcesDrawer({ client, platLabel, course, onProgressUpdated });
  }));
  foot.appendChild(leftActs);
  foot.appendChild(safeActionBtn('开始刷资源', '确认开始', 'btn-primary btn-sm', async () => {
    const limit = Math.max(1, Number(limitInp.value) || 1);
    clear(resultHost);
    resultHost.appendChild(skeleton(3));
    try {
      const env = await client.runStudyAction('neusoft', {
        course: courseKey,
        limit,
      });
      clear(resultHost);
      resultHost.appendChild(el('div', 'alert alert-ok', '刷课执行完成，正在回读最新完成度…'));
      resultHost.appendChild(renderEnvelope(env));
      toast('东软刷资源完成', 'ok');
      await refreshCourseProgress();
    } catch (e) {
      clear(resultHost);
      resultHost.appendChild(el('div', 'alert alert-danger', e.message || '执行失败'));
    }
  }));

  openDrawer({
    eyebrow: `${platLabel} · 刷课程资源`,
    title: course.name,
    sub: `${course.term ? `${course.term} · ` : ''}课程号：${courseKey}`,
    body,
    foot,
  });
}

export default {
  summarizeNeusoftResources,
  openNeusoftResourcesDrawer,
  openNeusoftStudyDrawer,
};
