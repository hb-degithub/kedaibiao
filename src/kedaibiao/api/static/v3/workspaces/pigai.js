/* 批改网（pigai）动态前端工作区模块：真实评分循环 + 按作文号搜题 */

import {
  el, clear, append, btn, safeActionBtn, pill, card, emptyState, skeleton,
  field, kvList, renderTable, logView, renderLogsInto, toast,
  openDrawer, closeDrawer,
} from '../components.js?v=25';

const PIGAI_EVENT_TPL = {
  'attempt.existing': '发现已有稿件（{eid}，{raw_state}）— 先取分',
  'attempt.start': '第 {attempt} 轮：提交稿件（{word_count} 词）',
  'attempt.submitted': '第 {attempt} 轮：已提交（稿件号 {eid}）',
  'attempt.analysis': '第 {attempt} 轮：等待批改中…',
  'attempt.graded': '第 {attempt} 轮：{score} 分（批注 {feedback_count} 条）',
  'attempt.rewriting': '第 {attempt} 轮：按批注改写中…',
  'attempt.rewritten': '第 {attempt} 轮：改写完成（{word_count} 词）',
  'attempt.timeout': '第 {attempt} 轮：等分超时',
  'attempt.error': '第 {attempt} 轮：出错（{error}）',
  'loop.finish': '循环结束：{stop_reason}',
};

function fmtPigaiEvent(ev) {
  const tpl = PIGAI_EVENT_TPL[ev?.kind] || String(ev?.kind || '事件');
  return tpl.replace(/\{(\w+)\}/g, (_, k) => (ev[k] == null || ev[k] === '' ? '—' : String(ev[k])));
}

export function openPigaiDrawer({ client, item, account = null, trackJob = null, onRefresh = null }) {
  let pollTimer = null;
  let lastEid = String(item.eid || '');
  let lastAttemptsSig = '';
  let closed = false;
  const stopPoll = () => { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } };
  const acctId = account && account.id ? account.id : null;
  const acctDisplay = account ? (account.label || account.username || `账号 #${account.id}`) : '';

  const body = el('div', 'stack-md');
  const promptHost = el('div', 'stack-sm');
  body.appendChild(promptHost);

  const targetInp = el('input', 'input mono'); targetInp.type = 'number'; targetInp.value = '90';
  const attemptsInp = el('input', 'input mono'); attemptsInp.type = 'number'; attemptsInp.value = '3';
  const timeoutInp = el('input', 'input mono'); timeoutInp.type = 'number'; timeoutInp.value = '180';
  const draftInp = el('textarea', 'textarea'); draftInp.placeholder = '留空则由大模型按题目要求起草初稿…';
  const resubmitCb = el('input'); resubmitCb.type = 'checkbox';
  const resubmitChip = el('label', 'toggle-chip');
  append(resubmitChip, resubmitCb, el('span', '', '未出分也直接按批注改写重交'));
  resubmitCb.onchange = () => resubmitChip.classList.toggle('active', resubmitCb.checked);

  function renderPromptInfo(info) {
    clear(promptHost);
    if (!info) { return; }
    if (info.eid && !lastEid) { lastEid = String(info.eid); }
    const pills = el('div', 'row');
    if (info.in_list === 'unadded') {
      pills.appendChild(pill('未在列表 · 按作文号搜出', 'accent'));
    } else if (info.in_list === 'pending') {
      pills.appendChild(pill('待办作业', 'warn'));
    } else if (info.in_list === 'finished') {
      pills.appendChild(pill(info.submit_count ? `已提交 ${info.submit_count} 次` : '已提交', 'ok'));
    }
    if (info.word_range) { pills.appendChild(pill(`字数 ${info.word_range}`)); }
    if (info.full_marks != null) { pills.appendChild(pill(`满分 ${info.full_marks}`)); }
    if (info.deadline) { pills.appendChild(pill(`截止 ${info.deadline}`)); }

    const box = el('div', 'stack-xs');
    if (pills.childNodes.length) { box.appendChild(pills); }
    if (info.requirement) {
      box.appendChild(el('pre', 'code-block', info.requirement));
    } else {
      box.appendChild(el('div', 'small muted', '页面未返回详细题目要求，将按作文标题作答。'));
    }
    if (info.essay_text) {
      const draftRow = el('div', 'row-between');
      draftRow.appendChild(el('span', 'small muted', `写作页已有正文（${info.essay_text.length} 字符）`));
      draftRow.appendChild(btn('载入到初始正文框', 'btn-ghost btn-sm', () => {
        draftInp.value = info.essay_text;
        toast('已载入写作页现有正文', 'ok');
      }));
      box.appendChild(draftRow);
    }
    promptHost.appendChild(card(`题目与要求 · ${info.title || item.title || item.id}`, box));
  }

  if (item.requirement || item.word_range || item.in_list) {
    renderPromptInfo(item);
  } else if (item.id) {
    promptHost.appendChild(card('正在读取作文题目与要求…', skeleton(2)));
    client.lookupPigaiEssay(item.id, acctId).then((info) => {
      if (!closed) { renderPromptInfo(info); }
    }).catch(() => {
      if (!closed) { clear(promptHost); }
    });
  }

  const grid = el('div', 'form-grid-2');
  grid.appendChild(field('目标分', targetInp, '达标即停'));
  grid.appendChild(field('最多轮次 (1~10)', attemptsInp));
  grid.appendChild(field('等分上限（秒）', timeoutInp));
  grid.appendChild(field('初始正文（可选）', draftInp, '', 'form-span-2'));
  body.appendChild(grid);
  body.appendChild(resubmitChip);

  const resultHost = el('div', 'stack-sm');
  const logBox = logView([]);
  body.appendChild(resultHost);
  body.appendChild(logBox);

  function renderSnapshotCard(cardTitle, snap) {
    const inner = el('div', 'stack-xs');
    inner.appendChild(kvList([
      ['分数', snap.score != null ? `${snap.score} / ${snap.full_marks || 100}` : '未出分'],
      ['稿件号', snap.eid || '—'],
      ['状态', snap.raw_state || (snap.graded ? '已批改' : '未出分')],
      ['字数', snap.word_count != null ? `${snap.word_count}` : '—'],
      ['总评', snap.overall_comment || '—'],
    ]));
    if (snap.dimensions && snap.dimensions.length) {
      const pRow = el('div', 'row');
      snap.dimensions.forEach((d) => pRow.appendChild(
        pill(`${d.name} ${Math.round((Number(d.ratio) || 0) * 100)}%`),
      ));
      inner.appendChild(pRow);
    }
    const errTip = snap.analysis_error || snap.detail_error || snap.message;
    if (errTip) {
      inner.appendChild(el('div', snap.timed_out ? 'alert' : 'small muted', String(errTip)));
    }
    const fb = snap.feedback_lines || [];
    if (fb.length) {
      const ul = el('ul', 'bullet-list');
      fb.forEach((f) => ul.appendChild(el('li', '', String(f))));
      inner.appendChild(ul);
    }
    if (snap.essay_text) {
      const det = el('details', 'tree-unit');
      det.appendChild(el('summary', '', `查看当前正文（${snap.word_count || 0} 词）`));
      det.appendChild(el('div', 'card-body', el('pre', 'code-block', snap.essay_text)));
      inner.appendChild(det);
    }
    return card(cardTitle, inner);
  }

  function renderAttempts(attempts, jobSnap = null) {
    const list = attempts || [];
    const statusSig = jobSnap ? `${jobSnap.status || ''}:${jobSnap.stop_reason || ''}:${jobSnap.message || ''}` : '';
    const sig = `${statusSig}::` + list.map((a) => `${a.attempt}:${a.score ?? ''}:${a.graded}:${a.eid || ''}`).join('|');
    if (sig === lastAttemptsSig) { return; }
    lastAttemptsSig = sig;
    clear(resultHost);
    if (jobSnap && jobSnap.status && jobSnap.status !== 'running' && jobSnap.message) {
      const cls = jobSnap.status === 'succeeded' ? 'alert alert-ok' : 'alert';
      resultHost.appendChild(el('div', cls, jobSnap.message));
    }
    for (const a of list) {
      if (a.eid) { lastEid = a.eid; }
      const det = el('details', 'tree-unit');
      det.open = true;
      const sum = el('summary');
      const scoreStr = a.graded && a.score != null ? `${a.score} 分` : (a.raw_state || '未出分');
      append(sum, el('span', '', `${Number(a.attempt) === 0 ? '现有稿件' : `第 ${a.attempt} 轮`} · ${scoreStr}`),
        el('span', 'small muted mono', `${a.word_count || 0} 词`));
      det.appendChild(sum);
      const inner = el('div', 'card-body stack-xs');
      if (a.dimensions && a.dimensions.length) {
        const pRow = el('div', 'row');
        a.dimensions.forEach((d) => pRow.appendChild(pill(`${d.name} ${Math.round((Number(d.ratio) || 0) * 100)}%`)));
        inner.appendChild(pRow);
      }
      if (a.overall) { inner.appendChild(el('div', 'small', `总评：${a.overall}`)); }
      if (a.feedback && a.feedback.length) {
        const ul = el('ul', 'bullet-list');
        a.feedback.forEach((f) => ul.appendChild(el('li', '', String(f))));
        inner.appendChild(ul);
      }
      if (a.essay_text) { inner.appendChild(el('pre', 'code-block', a.essay_text)); }
      det.appendChild(inner);
      resultHost.appendChild(det);
    }
  }

  async function startLoop() {
    stopPoll();
    const job = await client.startPigaiLoop({
      platform: 'pigai',
      assignment_id: item.id,
      target_score: Number(targetInp.value) || 90,
      max_attempts: Number(attemptsInp.value) || 3,
      analysis_timeout: Number(timeoutInp.value) || 180,
      initial_essay: draftInp.value,
      resubmit_without_score: resubmitCb.checked,
      ...(acctId != null ? { account_id: acctId } : {}),
    });
    if (typeof trackJob === 'function') { trackJob(job); }
    toast('已启动批改网评分循环', 'ok');
    const paint = (snap) => {
      if (snap.final_eid) { lastEid = String(snap.final_eid); }
      const lines = (snap.events || []).map((ev) => ({
        at: ev.at, level: ev.kind === 'attempt.graded' ? 'ok' : (String(ev.kind).includes('error') ? 'error' : 'info'),
        text: fmtPigaiEvent(ev),
      }));
      renderLogsInto(logBox, lines.length ? lines : (snap.logs || []));
      if ((snap.attempts && snap.attempts.length) || (snap.status && snap.status !== 'running')) {
        renderAttempts(snap.attempts || [], snap);
      }
    };
    paint(job);
    pollTimer = setInterval(async () => {
      try {
        const snap = await client.getEssayJob(job.job_id);
        paint(snap);
        if (snap.status !== 'running') {
          stopPoll();
          toast(snap.best_score != null ? `评分循环结束 · 最高 ${snap.best_score} 分` : (snap.message || '评分循环已结束'), snap.status === 'succeeded' ? 'ok' : '');
          if (typeof onRefresh === 'function') { onRefresh(); }
        }
      } catch { /* ignore */ }
    }, 1500);
  }

  const fetchOnlyBtn = btn('只取分', 'btn-sm', async () => {
    fetchOnlyBtn.disabled = true;
    fetchOnlyBtn.textContent = '取分中…';
    try {
      const snap = await client.fetchEssayGrade({
        platform: 'pigai',
        assignment_id: item.id,
        eid: lastEid,
        ...(acctId != null ? { account_id: acctId } : {}),
      });
      if (snap.eid) { lastEid = snap.eid; }
      lastAttemptsSig = '';
      clear(resultHost);
      resultHost.appendChild(renderSnapshotCard('最新评分快照', snap));
      toast(snap.score != null ? `当前分数：${snap.score}` : (snap.analysis_error || '暂未出分'));
    } catch (e) {
      toast((e && e.message) || '取分失败', 'danger');
    } finally {
      fetchOnlyBtn.disabled = false;
      fetchOnlyBtn.textContent = '只取分';
    }
  });

  const waitBtn = btn('继续等待', 'btn-ghost btn-sm', async () => {
    waitBtn.disabled = true;
    waitBtn.textContent = '等待出分…';
    try {
      const snap = await client.waitEssayGrade({
        platform: 'pigai',
        assignment_id: item.id,
        eid: lastEid,
        timeout: Number(timeoutInp.value) || 180,
        ...(acctId != null ? { account_id: acctId } : {}),
      });
      if (snap.eid) { lastEid = snap.eid; }
      lastAttemptsSig = '';
      clear(resultHost);
      resultHost.appendChild(renderSnapshotCard(snap.timed_out ? '等待超时（稿件已提交）' : '批改结果', snap));
      if (snap.timed_out) {
        toast('仍在批改排队中，可稍后再点「只取分」', '');
      } else {
        toast(snap.score != null ? `已出分：${snap.score}` : (snap.analysis_error || '暂未出分'), snap.score != null ? 'ok' : '');
      }
    } catch (e) {
      toast((e && e.message) || '等待出分失败', 'danger');
    } finally {
      waitBtn.disabled = false;
      waitBtn.textContent = '继续等待';
    }
  });

  const historyBtn = btn('历史轮次', 'btn-ghost btn-sm', async () => {
    historyBtn.disabled = true;
    historyBtn.textContent = '读取中…';
    try {
      const data = await client.getEssayHistory(item.id);
      const list = (data && data.attempts) || [];
      lastAttemptsSig = '';
      clear(resultHost);
      if (!list.length) {
        resultHost.appendChild(emptyState('·', '暂无本地历史轮次'));
        return;
      }
      resultHost.appendChild(card('本地历史轮次', renderTable([
        { key: 'attempt', label: '轮次', mono: true },
        { key: 'score', label: '分数', mono: true },
        { key: 'raw_state', label: '状态' },
        { key: 'created_at', label: '时间', mono: true },
      ], list), { flush: true }));
    } catch (e) {
      toast((e && e.message) || '读取历史失败', 'danger');
    } finally {
      historyBtn.disabled = false;
      historyBtn.textContent = '历史轮次';
    }
  });

  const foot = el('div', 'row-between btn-block');
  foot.appendChild(append(el('div', 'row'), fetchOnlyBtn, waitBtn, historyBtn));
  foot.appendChild(safeActionBtn('开始提分循环', '确认启动', 'btn-primary btn-sm', startLoop));

  openDrawer({
    eyebrow: '批改网 · 评分提分循环',
    title: item.title || `作文 ${item.id}`,
    sub: [acctDisplay ? `账号 ${acctDisplay}` : '', `作文号 ${item.id}`, item.score ? `当前分 ${item.score}` : ''].filter(Boolean).join(' · '),
    body,
    foot,
    onClose: () => { closed = true; stopPoll(); },
  });
}

export function openPigaiLookupDrawer({ client, account = null, trackJob = null, onRefresh = null }) {
  const acctId = account && account.id ? account.id : null;
  const body = el('div', 'stack-md');
  body.appendChild(el(
    'div',
    'alert',
    '输入老师给的批改网作文号（即使尚未出现在你的待办/历史列表里），系统会先只读拉取题目要求、字数区间与截止时间，确认后直接进入作答与提分循环。',
  ));

  const ridInp = el('input', 'input mono');
  ridInp.placeholder = '输入作文号（如 3475878）或粘贴批改网链接…';
  const resultHost = el('div', 'stack-sm');

  async function doSearch() {
    const raw = ridInp.value.trim();
    if (!raw) { toast('请先输入作文号', 'danger'); return; }
    searchBtn.disabled = true;
    searchBtn.textContent = '搜索中…';
    clear(resultHost);
    resultHost.appendChild(skeleton(3));
    try {
      const info = await client.lookupPigaiEssay(raw, acctId);
      clear(resultHost);
      const pills = el('div', 'row');
      pills.appendChild(pill(`作文号 ${info.rid}`));
      if (info.in_list === 'unadded') {
        pills.appendChild(pill('未在列表 · 已搜出', 'accent'));
      } else if (info.in_list === 'pending') {
        pills.appendChild(pill('已在待办列表', 'warn'));
      } else {
        pills.appendChild(pill(info.submit_count ? `已提交 ${info.submit_count} 次` : '已提交', 'ok'));
      }
      if (info.word_range) { pills.appendChild(pill(`字数 ${info.word_range}`)); }
      if (info.full_marks != null) { pills.appendChild(pill(`满分 ${info.full_marks}`)); }
      if (info.deadline) { pills.appendChild(pill(`截止 ${info.deadline}`)); }

      const detailBox = el('div', 'stack-sm');
      detailBox.appendChild(pills);
      if (info.requirement) {
        detailBox.appendChild(el('pre', 'code-block', info.requirement));
      } else {
        detailBox.appendChild(el('div', 'small muted', '页面未返回详细题目要求。'));
      }
      if (info.essay_text) {
        detailBox.appendChild(el('div', 'small muted', `写作页已有正文（${info.essay_text.length} 字符），进入作答页后可一键载入。`));
      }
      const goBtn = btn(info.done ? '打开作答 / 继续提分' : '立即作答 / 开始提分', 'btn-primary btn-sm', () => {
        openPigaiDrawer({ client, item: info, account, trackJob, onRefresh });
      });
      resultHost.appendChild(card(info.title || `作文 ${info.rid}`, detailBox, { aside: goBtn }));
    } catch (e) {
      clear(resultHost);
      resultHost.appendChild(el('div', 'alert alert-danger', (e && e.message) || '查询作文号失败'));
    } finally {
      searchBtn.disabled = false;
      searchBtn.textContent = '搜索作文号';
    }
  }

  const searchBtn = btn('搜索作文号', 'btn-primary btn-sm', doSearch);
  ridInp.addEventListener('keydown', (ev) => { if (ev.key === 'Enter') { ev.preventDefault(); doSearch(); } });

  const searchRow = el('div', 'toolbar');
  ridInp.classList.add('toolbar-search');
  append(searchRow, ridInp, searchBtn);
  append(body, searchRow, resultHost);

  openDrawer({
    eyebrow: '批改网 · 按作文号搜题',
    title: '搜索未添加的新作文号',
    sub: account ? `当前账号：${account.label || account.username}` : '输入作文号只读拉取题目要求后直接作答',
    body,
    foot: btn('关闭', 'btn-sm', closeDrawer),
  });
  ridInp.focus();
}

export default {
  id: 'pigai',
  label: '批改网',
  openPigaiDrawer,
  openPigaiLookupDrawer,
  drawers: {
    gradeLoop: openPigaiDrawer,
    lookup: openPigaiLookupDrawer,
  },
};
