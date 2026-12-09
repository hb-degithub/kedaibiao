/* 各平台专属重交互工作区（全部封装在统一滑出抽屉内，关闭自动清理轮询）
 *
 * 包含：
 *   - 通用两步提交（支持可编辑计划与低置信度人工确认）
 *   - U校园：教材树 + 刷任务点 / 刷学习时长 + 一键批量提交
 *   - 东软：study 刷资源
 *   - 超星：考试 / 测验 / 重考就地作答（实时画面、滑块拖动、人工接管、题目表、成绩）
 *   - iTEST：一键自动化（预填 exam_id、步骤条、核验不符、人工补答、两步交卷）
 *   - 批改网：真实评分循环（事件流、轮次卡片、只取分、继续等分、历史轮次）
 *   - 希沃品课：计划 → 复核（digest / 阻断原因）→ 提交
 *   - 平台日志 & 兜底动作执行器
 */

import {
  el, clear, append, btn, safeActionBtn, pill, statusDot, progressBar,
  card, emptyState, skeleton, field, kvList, renderTable, renderEnvelope,
  logView, renderLogsInto, toast, openDrawer, closeDrawer, createPlanEditor,
} from './components.js?v=23';

/* ================================================================ 通用两步提交 */

export async function openSubmitFlowDrawer({ client, platName, platLabel, item, onDone }) {
  const body = el('div', 'stack-md');
  const stepper = el('div', 'stepper');
  const s1 = el('span', 'step-chip active', '1. 干跑预览');
  const s2 = el('span', 'step-chip', '2. 核对与确认');
  const s3 = el('span', 'step-chip', '3. 提交回读');
  append(stepper, s1, s2, s3);
  body.appendChild(stepper);

  const host = el('div', 'stack-sm');
  host.appendChild(skeleton(4));
  body.appendChild(host);

  const foot = el('div', 'row-between btn-block');
  foot.appendChild(el('span', 'small muted', '先干跑生成计划，不会立刻写入平台'));
  foot.appendChild(btn('取消', 'btn-sm', closeDrawer));

  openDrawer({
    eyebrow: `${platLabel} · 两步安全提交`,
    title: item.title,
    sub: item.course || item.id,
    body,
    foot,
  });

  try {
    const plan = await client.submitAssignment(platName, item.id, { confirm: false });
    s1.className = 'step-chip done';
    s2.className = 'step-chip active';
    clear(host);

    const editor = createPlanEditor(plan);
    if (editor) {
      host.appendChild(editor.node);
    } else {
      host.appendChild(el('div', 'alert alert-ok', '干跑完成：请核对以下提交计划后再确认。'));
      host.appendChild(renderEnvelope(plan));
    }

    clear(foot);
    const liveBtn = safeActionBtn('确认正式提交', '确认提交', 'btn-primary btn-sm', async () => {
      if (editor && editor.pending() > 0) {
        toast(`还有 ${editor.pending()} 题需人工确认`, 'danger');
        return;
      }
      const overrides = editor ? editor.collect() : undefined;
      const res = await client.submitAssignment(platName, item.id, {
        confirm: true,
        answers: overrides && overrides.length ? overrides : undefined,
      });
      s2.className = 'step-chip done';
      s3.className = 'step-chip done';
      const finished = res && (res.server_finish === true || res.server_finish === 1 || res.server_finish === '1');
      const accepted = res && res.ok === true;
      toast(finished ? '提交成功 · 平台已回读完成' : (accepted ? '已提交（详见回执）' : '未交卷，请查看回执'),
        finished || accepted ? 'ok' : 'danger');
      clear(host);
      host.appendChild(el('div', `alert ${finished || accepted ? 'alert-ok' : 'alert-warn'}`,
        finished ? '平台已记账（finish=True）' : (accepted ? '已受理提交' : '平台未正式交卷（可能仅存草稿）')));
      host.appendChild(renderEnvelope(res));
      clear(foot);
      foot.appendChild(btn('关闭', 'btn-primary btn-sm', closeDrawer));
      if (onDone) { onDone(finished); }
    });

    if (editor) {
      editor.setOnChange((left) => {
        liveBtn.disabled = left > 0;
        liveBtn.textContent = left > 0 ? `还差 ${left} 题需确认` : '确认正式提交';
      });
    }

    foot.appendChild(btn('取消', 'btn-sm', closeDrawer));
    foot.appendChild(liveBtn);
  } catch (e) {
    s1.className = 'step-chip fail';
    clear(host);
    host.appendChild(el('div', 'alert alert-danger', e.message || '干跑失败'));
  }
}

/* ================================================================ U校园：教材树 + 刷课 / 刷时长 */

function parseHmsToSeconds(text) {
  if (typeof text === 'number' && Number.isFinite(text)) { return Math.max(0, text); }
  const s = String(text || '').trim();
  const m = s.match(/^(\d+):(\d{1,2}):(\d{1,2})$/);
  if (!m) { return null; }
  return Number(m[1]) * 3600 + Number(m[2]) * 60 + Number(m[3]);
}

function formatHms(seconds) {
  if (seconds == null || !Number.isFinite(seconds)) { return '—'; }
  const total = Math.max(0, Math.round(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n) => String(n).padStart(2, '0');
  return `${pad(h)}:${pad(m)}:${pad(s)}`;
}

function formatDurationZh(seconds, { compact = false } = {}) {
  if (seconds == null || !Number.isFinite(seconds)) { return '—'; }
  const total = Math.max(0, Math.round(seconds));
  if (total === 0) { return '0 秒'; }
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) {
    if (compact) { return m > 0 ? `${h} 小时 ${m} 分` : `${h} 小时`; }
    return `${h} 小时 ${m} 分${s ? ` ${s} 秒` : ''}`;
  }
  if (m > 0) {
    if (compact && !s) { return `${m} 分`; }
    return `${m} 分${s ? ` ${s} 秒` : ''}`;
  }
  return `${s} 秒`;
}

function findPlanDurationConfig(node) {
  if (!node || typeof node !== 'object') { return null; }
  const name = String(node.name || '');
  if ((name.includes('时长') || node.item === 30) && node.config && typeof node.config === 'object') {
    return node.config;
  }
  for (const ch of (node.children || [])) {
    const found = findPlanDurationConfig(ch);
    if (found) { return found; }
  }
  return null;
}

function extractUnipusDuration(tree, course) {
  if (!tree || typeof tree !== 'object') { return null; }
  const fullName = String(tree.course || (course && course.name) || '').trim();
  const dotIdx = fullName.lastIndexOf('·');
  const bookTitle = (dotIdx >= 0 ? fullName.slice(dotIdx + 1) : fullName).trim();

  const grade = (tree.grade && typeof tree.grade === 'object') ? tree.grade : {};
  const durItem = (grade.items || []).find((it) => it && String(it.name || '').includes('时长')) || null;

  let classTotalText = '';
  let classTotalSeconds = null;
  let classScore = null;
  let classPercent = null;
  let books = [];
  let matchedBook = null;

  if (durItem) {
    classTotalText = String(durItem.finish_process || '').trim();
    classTotalSeconds = parseHmsToSeconds(classTotalText);
    if (durItem.score != null && durItem.score !== '') { classScore = durItem.score; }
    if (durItem.percent != null && durItem.percent !== '') { classPercent = durItem.percent; }
    books = (durItem.books || []).map((b) => ({
      name: String(b.name || '').trim(),
      duration: String(b.duration || '').trim(),
      seconds: parseHmsToSeconds(b.duration),
      score: b.score,
      percent: b.percent,
      isCurrent: false,
    }));
    matchedBook = books.find((b) => b.name && bookTitle && b.name === bookTitle)
      || books.find((b) => b.name && bookTitle && (bookTitle.includes(b.name) || b.name.includes(bookTitle)))
      || (books.length === 1 ? books[0] : null);
    if (matchedBook) { matchedBook.isCurrent = true; }
  }

  const bookLedgerText = matchedBook ? matchedBook.duration : '';
  const bookLedgerSeconds = matchedBook ? matchedBook.seconds : null;
  const bookScore = matchedBook && matchedBook.score != null ? matchedBook.score : null;
  const bookPercent = matchedBook && matchedBook.percent != null ? matchedBook.percent : null;

  // 考核方案目标时长（小时）
  const planCfg = findPlanDurationConfig(grade.plan);
  let classMaxHours = null;
  let bookMaxHours = null;
  if (planCfg) {
    const cm = Number(planCfg.maxHours);
    if (Number.isFinite(cm) && cm > 0) { classMaxHours = cm; }
    const detailCfg = planCfg.detailConfig;
    const inst = String(tree.instance_id || '').trim();
    if (detailCfg && typeof detailCfg === 'object' && inst) {
      let entry = detailCfg[inst] || null;
      if (!entry) {
        const plusIdx = inst.indexOf('+');
        if (plusIdx >= 0) {
          const suffix = inst.slice(plusIdx);
          for (const [k, v] of Object.entries(detailCfg)) {
            if (k.endsWith(suffix)) { entry = v; break; }
          }
        }
      }
      if (entry && typeof entry === 'object') {
        const bm = Number(entry.maxHours);
        if (Number.isFinite(bm) && bm > 0) { bookMaxHours = bm; }
      }
    }
  }

  // 新版后端返回的近实时学习记录（tree.study_record）
  const sr = (tree.study_record && typeof tree.study_record === 'object') ? tree.study_record : null;
  const realtime = Boolean(sr && sr.realtime);
  const realtimeReqSeconds = sr && typeof sr.required_seconds === 'number' && Number.isFinite(sr.required_seconds)
    ? sr.required_seconds : null;
  const realtimeAllSeconds = sr && typeof sr.total_seconds === 'number' && Number.isFinite(sr.total_seconds)
    ? sr.total_seconds : null;
  const summarySeconds = sr && typeof sr.summary_seconds === 'number' && Number.isFinite(sr.summary_seconds)
    ? sr.summary_seconds : null;
  const unitRecords = (sr && Array.isArray(sr.units)) ? sr.units : [];

  let bookSeconds = null;
  let sourceLabel = '';
  if (realtimeReqSeconds != null) {
    bookSeconds = realtimeReqSeconds;
    sourceLabel = realtime ? '学习记录（近实时）' : '学习记录汇总';
  } else if (summarySeconds != null) {
    bookSeconds = summarySeconds;
    sourceLabel = '学习记录汇总';
  } else if (bookLedgerSeconds != null) {
    bookSeconds = bookLedgerSeconds;
    sourceLabel = '成绩账本';
  }

  if (bookSeconds == null && classTotalSeconds == null && !books.length && !unitRecords.length) {
    return null;
  }

  let targetScope = '';
  let targetHours = null;
  let targetBaseSeconds = null;
  let pct = null;
  let remainingSeconds = null;
  if (bookMaxHours && bookSeconds != null) {
    targetScope = 'book';
    targetHours = bookMaxHours;
    targetBaseSeconds = bookSeconds;
  } else if (classMaxHours && (classTotalSeconds != null || bookSeconds != null)) {
    targetScope = 'class';
    targetHours = classMaxHours;
    targetBaseSeconds = classTotalSeconds != null ? classTotalSeconds : bookSeconds;
  }
  if (targetHours && targetBaseSeconds != null) {
    const targetSec = targetHours * 3600;
    pct = Math.min(100, Math.round((targetBaseSeconds / targetSec) * 100));
    remainingSeconds = Math.max(0, targetSec - targetBaseSeconds);
  }

  return {
    bookTitle,
    bookSeconds,
    sourceLabel,
    realtime,
    realtimeReqSeconds,
    realtimeAllSeconds,
    bookLedgerText,
    bookLedgerSeconds,
    bookScore,
    bookPercent,
    bookMaxHours,
    classTotalText,
    classTotalSeconds,
    classScore,
    classPercent,
    classMaxHours,
    books,
    unitRecords,
    targetScope,
    targetHours,
    targetBaseSeconds,
    pct,
    remainingSeconds,
  };
}

export function openUnipusBrushDrawer({
  client,
  platLabel,
  course,
  trackJob,
  openJobLog,
  initialMode = 'submit',
  account = null,
  llm = null,
  getRunningJob = null,
  getOtherRunningJobs = null,
  onViewAllJobs = null,
}) {
  let mode = initialMode === 'duration' ? 'duration' : 'submit'; // 'submit' | 'duration'
  let currentScope = 'required';
  let treeState = { loading: true, data: null, error: '' };
  const body = el('div', 'stack-md');
  const acctDisplay = account ? (account.label || account.username || `账号 #${account.id}`) : '';
  const llmReady = !!(llm && llm.enabled);
  const llmModelName = llm && llm.model ? String(llm.model) : '';

  // 当前账号正在跑任务时，顶部直接给入口查看该账号的实时日志与进度
  const existingRunning = typeof getRunningJob === 'function' ? getRunningJob() : null;
  if (existingRunning) {
    const runningBanner = el('div', 'alert row-between');
    runningBanner.appendChild(el(
      'span',
      'small',
      `⚡ 当前账号任务运行中：${existingRunning.summary || existingRunning.title || existingRunning.job_id}`,
    ));
    runningBanner.appendChild(btn('查看实时日志与进度', 'btn-primary btn-sm', () => openJobLog(existingRunning)));
    body.appendChild(runningBanner);
  } else {
    const others = typeof getOtherRunningJobs === 'function' ? (getOtherRunningJobs() || []) : [];
    if (others.length) {
      const parallelBanner = el('div', 'alert row-between');
      parallelBanner.appendChild(el(
        'span',
        'small',
        `⚡ 其他账号已有 ${others.length} 个任务在后台并行运行；当前账号「${acctDisplay || '本号'}」可直接独立并发启动。`,
      ));
      if (typeof onViewAllJobs === 'function') {
        parallelBanner.appendChild(btn('查看全部任务', 'btn-ghost btn-sm', () => { closeDrawer(); onViewAllJobs(); }));
      }
      body.appendChild(parallelBanner);
    }
  }

  // 1. 模式切换（放顶部，避免被长教材树顶出视野）
  const seg = el('div', 'segmented');
  const m1 = el('button', 'seg-btn', '刷未完成任务点'); m1.type = 'button';
  const m2 = el('button', 'seg-btn', '刷学习时长'); m2.type = 'button';
  append(seg, m1, m2);
  body.appendChild(seg);

  const formHost = el('div', 'stack-sm');
  body.appendChild(formHost);

  // 2. 教材结构树（带完成度进度条 + 单元/组时长）
  const treeHost = el('div', 'stack-sm');
  body.appendChild(treeHost);

  const minutesInput = el('input', 'input mono'); minutesInput.type = 'number'; minutesInput.value = '15'; minutesInput.min = '1'; minutesInput.max = '240';
  const targetHoursInput = el('input', 'input mono'); targetHoursInput.type = 'number'; targetHoursInput.min = '0.1'; targetHoursInput.max = '48'; targetHoursInput.step = '0.5'; targetHoursInput.placeholder = '留空自动按门户考核方案';
  let untilTarget = true;
  const strategySel = el('select', 'select');
  const optTask = el('option', '', '真实任务模式（推荐 · 计入本教材必修时长，1× 实时）');
  optTask.value = 'task';
  const optPool = el('option', '', '旧版房间池（账号级打点，不计入单本教材必修时长）');
  optPool.value = 'pool';
  append(strategySel, optTask, optPool);
  const maxGroupsInput = el('input', 'input mono'); maxGroupsInput.type = 'number'; maxGroupsInput.value = '60';
  const onlyReqCb = el('input'); onlyReqCb.type = 'checkbox'; onlyReqCb.checked = true;
  const llmSubjCb = el('input'); llmSubjCb.type = 'checkbox'; llmSubjCb.checked = llmReady;
  const placeholderCb = el('input'); placeholderCb.type = 'checkbox'; placeholderCb.checked = false;
  const resubmitCb = el('input'); resubmitCb.type = 'checkbox'; resubmitCb.checked = false;

  const durationCardHost = el('div', '');

  function renderDurationCard() {
    clear(durationCardHost);
    const refreshBtn = btn(treeState.loading ? '读取中…' : '刷新时长', 'btn-ghost btn-sm', () => loadTree(currentScope));
    refreshBtn.disabled = treeState.loading;

    if (treeState.loading && !treeState.data) {
      const box = el('div', 'stack-xs');
      box.appendChild(skeleton(2));
      box.appendChild(el('div', 'small muted', '正在读取这门课目前已经累计的学习时长…'));
      durationCardHost.appendChild(card('当前已累计学习时长', box, { aside: refreshBtn }));
      return;
    }
    if (treeState.error && !treeState.data) {
      durationCardHost.appendChild(card(
        '当前已累计学习时长',
        el('div', 'alert alert-warn', `暂未读到当前学习时长：${treeState.error}`),
        { aside: refreshBtn },
      ));
      return;
    }

    const info = extractUnipusDuration(treeState.data, course);
    if (!info) {
      durationCardHost.appendChild(card(
        '当前已累计学习时长',
        el('div', 'small muted', '平台暂未返回这门课的学习时长记录。'),
        { aside: refreshBtn },
      ));
      return;
    }

    const wrap = el('div', 'stack-sm');
    const hero = el('div', 'dur-hero');
    const main = el('div', 'dur-main');
    const primarySec = info.bookSeconds != null ? info.bookSeconds : info.classTotalSeconds;
    const primaryLabel = info.bookSeconds != null ? '本教材已累计必修时长' : '同班已累计必修时长';
    main.appendChild(el('span', 'small muted', primaryLabel));
    main.appendChild(el('div', 'dur-val', formatDurationZh(primarySec)));

    const sub = el('div', 'dur-sub');
    if (primarySec != null) { sub.appendChild(pill(formatHms(primarySec), 'accent')); }
    if (info.sourceLabel) { sub.appendChild(pill(info.sourceLabel)); }
    if (info.bookScore != null) { sub.appendChild(pill(`时长得分 ${info.bookScore}`, info.bookScore >= 60 ? 'ok' : '')); }
    main.appendChild(sub);
    hero.appendChild(main);

    if (info.remainingSeconds != null) {
      hero.appendChild(
        info.remainingSeconds <= 0
          ? pill('已达目标时长', 'ok')
          : pill(`距目标还差 ${formatDurationZh(info.remainingSeconds, { compact: true })}`, 'warn'),
      );
    }
    wrap.appendChild(hero);

    if (info.pct != null && info.targetHours) {
      const scopeText = info.targetScope === 'book' ? '本教材时长目标' : '同班总时长目标';
      wrap.appendChild(progressBar(info.pct, {
        label: `${scopeText}（${info.targetHours} 小时）`,
        caption: `${formatHms(info.targetBaseSeconds)} / ${info.targetHours}:00:00 (${info.pct}%)`,
      }));
    }

    const kvRows = [];
    if (info.bookSeconds != null) {
      const mText = `${(info.bookSeconds / 60).toFixed(1)} 分钟`;
      kvRows.push(['本教材必修时长', `${formatDurationZh(info.bookSeconds)}（约 ${mText}）`]);
    }
    if (info.realtimeAllSeconds != null && info.bookSeconds != null && info.realtimeAllSeconds - info.bookSeconds >= 10) {
      kvRows.push([
        '含非必修累计时长',
        `${formatDurationZh(info.realtimeAllSeconds)}（考核仅计必修时长）`,
      ]);
    }
    if (info.classTotalText) {
      const parts = [info.classTotalText];
      if (info.classMaxHours) { parts.push(`目标 ${info.classMaxHours} 小时`); }
      if (info.classScore != null) { parts.push(`得分 ${info.classScore}`); }
      kvRows.push(['同班合计必修时长', parts.join(' · ')]);
    }
    if (info.realtimeReqSeconds != null && info.bookLedgerSeconds != null
        && Math.abs(info.realtimeReqSeconds - info.bookLedgerSeconds) >= 5) {
      kvRows.push(['成绩账本同步值', `${info.bookLedgerText}（账本同步略有延迟）`]);
    }
    if (kvRows.length) { wrap.appendChild(kvList(kvRows)); }

    const hasUnits = info.unitRecords.some((u) => (u.required_seconds || 0) > 0 || (u.total_seconds || 0) > 0);
    const hasMultiBooks = info.books.length > 1;
    if (hasUnits || hasMultiBooks) {
      const det = el('details', 'details-box');
      det.appendChild(el('summary', '', hasUnits && hasMultiBooks
        ? '查看各单元与同班各教材时长明细'
        : (hasUnits ? '查看各单元学习时长' : '查看同班各教材时长')));
      const inner = el('div', 'details-stack');
      if (hasUnits) {
        const showAllCol = info.unitRecords.some(
          (u) => u.total_seconds != null && u.required_seconds != null && u.total_seconds - u.required_seconds >= 10,
        );
        const cols = [
          { key: 'name', label: '单元' },
          { key: 'req', label: '必修时长', mono: true },
          ...(showAllCol ? [{ key: 'all', label: '含非必修', mono: true }] : []),
        ];
        const rows = info.unitRecords.map((u) => ({
          name: u.name || u.id,
          req: u.required_seconds != null ? formatDurationZh(u.required_seconds) : '—',
          all: u.total_seconds != null ? formatDurationZh(u.total_seconds) : '—',
        }));
        const sec = el('div', 'stack-xs');
        if (hasMultiBooks) { sec.appendChild(el('div', 'small muted', '本教材各单元时长')); }
        sec.appendChild(renderTable(cols, rows));
        inner.appendChild(sec);
      }
      if (hasMultiBooks) {
        const bCols = [
          { key: 'name', label: '同班教材' },
          { key: 'duration', label: '必修时长', mono: true },
          { key: 'score', label: '得分', mono: true },
          { key: 'percent', label: '权重', mono: true },
        ];
        const bRows = info.books.map((b) => ({
          name: b.isCurrent ? `${b.name}（当前）` : b.name,
          duration: b.duration || '00:00:00',
          score: b.score != null ? String(b.score) : '—',
          percent: b.percent != null ? `${b.percent}%` : '—',
        }));
        const sec = el('div', 'stack-xs');
        if (hasUnits) { sec.appendChild(el('div', 'small muted', '同班各教材必修时长')); }
        sec.appendChild(renderTable(bCols, bRows));
        inner.appendChild(sec);
      }
      det.appendChild(inner);
      wrap.appendChild(det);
    }

    durationCardHost.appendChild(card('当前已累计学习时长', wrap, { aside: refreshBtn }));
  }

  function renderTreeHost() {
    clear(treeHost);
    if (treeState.loading && !treeState.data) {
      treeHost.appendChild(card('教材结构与必修进度', skeleton(3)));
      return;
    }
    if (treeState.error && !treeState.data) {
      treeHost.appendChild(el('div', 'alert alert-warn', `教材结构暂未读取：${treeState.error}`));
      return;
    }
    const tree = treeState.data;
    if (!tree) { return; }

    const wrap = el('div', 'stack-sm');
    let reqTotal = 0; let reqDone = 0; let historyOnly = 0; let hasState = false;
    for (const u of (tree.units || [])) {
      for (const g of (u.groups || [])) {
        if (g.finished !== undefined && g.finished !== null) { hasState = true; }
        if (g.required) {
          reqTotal += 1;
          if (g.finished) { reqDone += 1; }
          else if (g.history_finished) { historyOnly += 1; }
        }
      }
    }
    if (hasState && reqTotal > 0) {
      const pct = Math.round((reqDone / reqTotal) * 100);
      wrap.appendChild(progressBar(pct, {
        label: `本班必修完成度${tree.class_name ? ` · ${tree.class_name}` : ''}`,
        caption: `${reqDone} / ${reqTotal} 组 (${pct}%)`,
      }));
      if (historyOnly > 0) {
        wrap.appendChild(el(
          'div',
          'alert alert-warn',
          `检测到 ${historyOnly} 个必修组为「跨学期历史已做，但本班门户未计入完成」（常见于不同学期共用同一本教材）。进度条已与外层门户真实考核口径保持一致。`,
        ));
      }
    } else {
      const pills = el('div', 'row');
      pills.appendChild(pill(`必修 ${tree.required_count || reqTotal} 组`, 'accent'));
      pills.appendChild(pill(`全部 ${tree.group_count || 0} 组`));
      wrap.appendChild(pills);
    }

    // 在刷任务点模式下也给出一个精简已累计时长徽标，方便一眼看到
    const durInfo = extractUnipusDuration(tree, course);
    if (mode !== 'duration' && durInfo) {
      const sec = durInfo.bookSeconds != null ? durInfo.bookSeconds : durInfo.classTotalSeconds;
      if (sec != null) {
        const durRow = el('div', 'row-between');
        const label = durInfo.bookSeconds != null ? '已累计必修时长' : '同班已累计时长';
        const targetPart = durInfo.targetHours ? ` / 目标 ${durInfo.targetHours} 小时` : '';
        durRow.appendChild(pill(`${label} ${formatDurationZh(sec, { compact: true })}${targetPart}`, 'accent'));
        durRow.appendChild(btn('查看时长详情', 'btn-ghost btn-sm', () => { mode = 'duration'; paintMode(); }));
        wrap.appendChild(durRow);
      }
    }

    const unitsBox = el('div', 'stack-xs');
    (tree.units || []).forEach((unit, idx) => {
      const det = el('details', 'tree-unit');
      if (idx === 0 && mode === 'submit') { det.open = true; }
      const sum = el('summary');
      const uDur = typeof unit.duration_seconds === 'number' && unit.duration_seconds > 0
        ? ` · 已学 ${formatDurationZh(unit.duration_seconds, { compact: true })}`
        : '';
      append(
        sum,
        el('span', '', unit.name || `单元 ${idx + 1}`),
        el('span', 'small muted mono', `${(unit.groups || []).length} 组${uDur}`),
      );
      det.appendChild(sum);
      const gs = el('div', 'tree-groups');
      for (const g of (unit.groups || [])) {
        const row = el('div', 'tree-group');
        row.appendChild(statusDot(g.finished ? 'ok' : ((g.required || g.history_finished) ? 'warn' : '')));
        const m = el('div', '');
        m.appendChild(el('div', '', g.name || g.group_name || g.id));
        if (g.total_items) {
          m.appendChild(el('div', 'small faint mono', `完成 ${g.correct_items || 0}/${g.total_items}`));
        }
        const side = el('div', 'row');
        if (typeof g.duration_seconds === 'number' && g.duration_seconds > 0) {
          side.appendChild(pill(formatDurationZh(g.duration_seconds, { compact: true })));
        }
        if (g.required) { side.appendChild(pill('必修', 'accent')); }
        if (g.finished) {
          side.appendChild(pill('已完成', 'ok'));
        } else if (g.history_finished) {
          side.appendChild(pill('历史已做 · 本班未计', 'warn'));
        }
        if (g.score != null) { side.appendChild(pill(`${g.score} 分`)); }
        append(row, m, side);
        gs.appendChild(row);
      }
      det.appendChild(gs);
      unitsBox.appendChild(det);
    });
    wrap.appendChild(unitsBox);
    treeHost.appendChild(card('教材结构', wrap, {
      aside: btn(
        currentScope === 'all' ? '仅查必修状态' : '查全部状态',
        'btn-ghost btn-sm',
        () => loadTree(currentScope === 'all' ? 'required' : 'all'),
      ),
    }));
  }

  let closed = false;
  let treeCtrl = null;
  let minutesHintEl = null;
  let goalBannerEl = null;
  let targetHoursHintEl = null;

  function durationHintText() {
    const info = extractUnipusDuration(treeState.data, course);
    if (info && info.remainingSeconds > 0) {
      return `建议单次 10 ~ 240 分钟；距目标还差约 ${Math.ceil(info.remainingSeconds / 60)} 分钟`;
    }
    if (info && info.remainingSeconds === 0 && info.targetHours) {
      return '当前已达到考核目标时长，无需继续刷取（仍可按需补充）';
    }
    return '建议单次 10 ~ 240 分钟';
  }

  function updateGoalSummary() {
    const info = extractUnipusDuration(treeState.data, course);
    if (info && info.targetHours) {
      targetHoursInput.placeholder = `自动读取：${info.targetHours} 小时（留空即用此目标）`;
    } else {
      targetHoursInput.placeholder = '留空自动按门户考核方案（未读到时请手填）';
    }
    if (!goalBannerEl) { return; }
    if (treeState.loading && !treeState.data) {
      goalBannerEl.className = 'alert';
      goalBannerEl.textContent = '正在读取门户考核目标时长与已累计时长…将按真实任务模式每 60 分钟一轮自动续跑直至达标，不受 240 分钟单次上限限制。';
      return;
    }
    if (info && info.targetHours) {
      const scopeLabel = info.targetScope === 'book' ? '本教材考核要求' : '班级考核要求';
      if (info.remainingSeconds > 0) {
        goalBannerEl.className = 'alert';
        goalBannerEl.textContent = `目标：${info.targetHours} 小时（${scopeLabel}）· 当前已累计 ${formatDurationZh(info.targetBaseSeconds)}，还差约 ${formatDurationZh(info.remainingSeconds, { compact: true })}。将按真实任务模式每 60 分钟一轮自动续跑、回读门户核验并自动刷新会话，刷满自动停止（随时可手动中断并结算）。`;
      } else {
        goalBannerEl.className = 'alert alert-ok';
        goalBannerEl.textContent = `✓ 当前已达到考核目标时长（${info.targetHours} 小时，已累计 ${formatDurationZh(info.targetBaseSeconds)}）；如需继续补充，可在下方填自定义目标小时数或切换「指定单次时长」。`;
      }
      if (targetHoursHintEl) {
        targetHoursHintEl.textContent = `已自动识别门户目标 ${info.targetHours} 小时；留空即可直接按门户目标刷满`;
      }
    } else {
      goalBannerEl.className = 'alert alert-warn';
      goalBannerEl.textContent = '暂未从门户考核方案读到该课程的自动目标小时数；请在下方填写「目标总时长（小时）」后再启动，或切换到「指定单次时长」。';
      if (targetHoursHintEl) {
        targetHoursHintEl.textContent = '请输入目标总时长（0.1 ~ 48 小时）';
      }
    }
  }

  function loadTree(scope = 'required') {
    if (treeCtrl) { try { treeCtrl.abort(); } catch { /* ignore */ } }
    const ctrl = new AbortController();
    treeCtrl = ctrl;
    currentScope = scope;
    treeState = { loading: true, data: treeState.data, error: '' };
    renderDurationCard();
    updateGoalSummary();
    renderTreeHost();
    client.getCourseTree('unipus', course.id, scope, { signal: ctrl.signal }).then((tree) => {
      if (closed || treeCtrl !== ctrl) { return; }
      treeState = { loading: false, data: tree, error: '' };
      renderDurationCard();
      if (minutesHintEl) { minutesHintEl.textContent = durationHintText(); }
      updateGoalSummary();
      renderTreeHost();
    }).catch((e) => {
      if (closed || treeCtrl !== ctrl || (e && e.kind === 'aborted')) { return; }
      treeState = { loading: false, data: treeState.data, error: (e && e.message) || '读取失败' };
      renderDurationCard();
      updateGoalSummary();
      renderTreeHost();
    });
  }

  function paintMode() {
    m1.classList.toggle('active', mode === 'submit');
    m2.classList.toggle('active', mode === 'duration');
    clear(formHost);
    minutesHintEl = null;
    goalBannerEl = null;
    targetHoursHintEl = null;

    if (mode === 'duration') {
      renderDurationCard();
      formHost.appendChild(durationCardHost);

      const durSeg = el('div', 'segmented');
      const dAuto = el('button', `seg-btn ${untilTarget ? 'active' : ''}`, '自动刷到目标为止（推荐）');
      dAuto.type = 'button';
      const dFixed = el('button', `seg-btn ${!untilTarget ? 'active' : ''}`, '指定单次时长');
      dFixed.type = 'button';
      dAuto.addEventListener('click', () => { untilTarget = true; paintMode(); });
      dFixed.addEventListener('click', () => { untilTarget = false; paintMode(); });
      append(durSeg, dAuto, dFixed);
      formHost.appendChild(durSeg);

      if (untilTarget) {
        goalBannerEl = el('div', 'alert', '');
        formHost.appendChild(goalBannerEl);
        const thField = field('目标总时长（小时，留空自动按门户）', targetHoursInput, '留空自动读取门户考核目标；也可手动指定 0.1 ~ 48 小时');
        targetHoursHintEl = thField.querySelector('.field-hint');
        formHost.appendChild(thField);
        updateGoalSummary();
      } else {
        const minutesField = field('本次刷取时长（分钟）', minutesInput, durationHintText());
        minutesHintEl = minutesField.querySelector('.field-hint');
        formHost.appendChild(minutesField);
        formHost.appendChild(el(
          'div',
          'alert',
          '默认走「真实任务模式（/unipusio/）」，自动分段计时本教材必修任务组，1× 实时计入「本教材已累计必修时长」；结束后自动回读门户核验实增秒数，随时可停止（会先发 stop 结算已挂时长）。',
        ));
        const durAdv = el('details', 'details-box');
        durAdv.appendChild(el('summary', '', '高级：计时通道（默认真实任务模式）'));
        const durInner = el('div', 'details-inner');
        durInner.appendChild(field('计时协议', strategySel, '只有「真实任务模式」会真正增加本教材必修时长'));
        durAdv.appendChild(durInner);
        formHost.appendChild(durAdv);
      }
      renderTreeHost();
      return;
    }

    formHost.appendChild(el(
      'div',
      'alert',
      llmReady
        ? `自动提交本教材下未完成任务点：有标准答案直接转发，无标准答案的主观/简答题默认调用大模型（${llmModelName || '已配置'}）自动作答。`
        : '自动提交本教材下未完成的标准答案组；如需自动作答无标准答案的主观/简答题，请先在「账号与设置 → 大模型」配置并勾选下方开关。',
    ));
    const mainChips = el('div', 'row');
    const reqChip = el('label', `toggle-chip ${onlyReqCb.checked ? 'active' : ''}`);
    append(reqChip, onlyReqCb, el('span', '', '只处理必修任务点'));
    onlyReqCb.onchange = () => reqChip.classList.toggle('active', onlyReqCb.checked);
    const llmChip = el('label', `toggle-chip ${llmSubjCb.checked ? 'active' : ''}`);
    const llmLabel = llmReady
      ? `主观题用大模型作答${llmModelName ? `（${llmModelName}）` : ''}`
      : '主观题用大模型作答（未配置）';
    append(llmChip, llmSubjCb, el('span', '', llmLabel));
    llmSubjCb.onchange = () => llmChip.classList.toggle('active', llmSubjCb.checked);
    append(mainChips, reqChip, llmChip);
    formHost.appendChild(mainChips);

    const adv = el('details', 'details-box');
    adv.appendChild(el('summary', '', '高级参数（一般保持默认）'));
    const inner = el('div', 'details-inner');
    inner.appendChild(field('本轮最多组数', maxGroupsInput));
    const c2 = el('label', `toggle-chip ${placeholderCb.checked ? 'active' : ''}`);
    append(c2, placeholderCb, el('span', '', '主观题填占位文本'));
    placeholderCb.onchange = () => c2.classList.toggle('active', placeholderCb.checked);
    const c3 = el('label', `toggle-chip ${resubmitCb.checked ? 'active' : ''}`);
    append(c3, resubmitCb, el('span', '', '未满分也重交'));
    resubmitCb.onchange = () => c3.classList.toggle('active', resubmitCb.checked);
    append(inner, c2, c3);
    adv.appendChild(inner);
    formHost.appendChild(adv);
    renderTreeHost();
  }
  m1.addEventListener('click', () => { mode = 'submit'; paintMode(); });
  m2.addEventListener('click', () => { mode = 'duration'; paintMode(); });
  paintMode();
  loadTree('required');

  async function fire(confirm) {
    try {
      const isUntilTarget = mode === 'duration' && untilTarget;
      const customTargetVal = String(targetHoursInput.value || '').trim();
      const job = await client.startBrush('unipus', {
        course: course.id,
        mode,
        confirm,
        minutes: isUntilTarget ? 60 : (Number(minutesInput.value) || 15),
        submit_pending: mode === 'submit',
        only_required: onlyReqCb.checked,
        max_groups: Number(maxGroupsInput.value) || 60,
        rooms: 6,
        interval: 20,
        duration_strategy: isUntilTarget ? 'task' : (strategySel.value || 'task'),
        until_target: isUntilTarget,
        ...(isUntilTarget && customTargetVal ? { target_hours: Number(customTargetVal) } : {}),
        llm_subjective: llmSubjCb.checked,
        subjective_placeholder: placeholderCb.checked ? '[已提交]' : '',
        resubmit_incomplete: resubmitCb.checked,
        ...(account && account.id ? { account_id: account.id } : {}),
      });
      trackJob(job);
      toast(
        confirm
          ? (isUntilTarget
            ? `已启动${acctDisplay ? `（${acctDisplay}）` : ''}自动刷满目标时长（达标即停）`
            : `已开始${acctDisplay ? `（${acctDisplay}）` : ''}刷课/刷时长任务`)
          : '已启动干跑预览',
        'ok',
      );
      openJobLog(job);
    } catch (e) {
      toast((e && e.message) || '启动刷课失败', 'danger');
    }
  }

  const dryBtn = btn('先预览计划（干跑）', 'btn-soft btn-sm', async () => {
    dryBtn.disabled = true;
    dryBtn.textContent = '启动预览中…';
    try { await fire(false); } finally { dryBtn.disabled = false; dryBtn.textContent = '先预览计划（干跑）'; }
  });
  const foot = el('div', 'row-between btn-block');
  foot.appendChild(dryBtn);
  foot.appendChild(safeActionBtn('开始真跑', '确认真跑', 'btn-primary btn-sm', () => fire(true)));

  openDrawer({
    eyebrow: `${platLabel} · 课程刷课`,
    title: course.name,
    sub: acctDisplay
      ? `目标账号：${acctDisplay} · 多账号可后台并发，切换其他账号不中断`
      : '后台执行，关闭窗口或切页均不中断',
    body,
    foot,
    onClose: () => {
      closed = true;
      if (treeCtrl) { try { treeCtrl.abort(); } catch { /* ignore */ } treeCtrl = null; }
    },
  });
}

/* ================================================================ U校园：一键统计未完成 & 一键全清 */

export function openUnipusAccountPendingDrawer({
  client,
  platLabel = 'U校园 AI 版 (Unipus)',
  account = null,
  itestAccounts = null,
  llm = null,
  trackJob,
  openJobLog,
  onOpenItest = null,
}) {
  const acctDisplay = account ? (account.label || account.username || `账号 #${account.id}`) : '当前账号';
  const llmReady = !!(llm && llm.enabled);
  const llmModelName = llm && llm.model ? String(llm.model) : '';

  let closed = false;
  let loadCtrl = null;
  let includeEnded = false;
  let summaryData = null;
  let selectedIds = new Set();

  const body = el('div', 'stack-md');
  const statusHost = el('div', 'stack-sm');
  const coursesHost = el('div', 'stack-sm');
  const examsHost = el('div', 'stack-sm');

  const doTasksCb = el('input'); doTasksCb.type = 'checkbox'; doTasksCb.checked = true;
  const doDurCb = el('input'); doDurCb.type = 'checkbox'; doDurCb.checked = true;
  const llmCb = el('input'); llmCb.type = 'checkbox'; llmCb.checked = llmReady;
  const incEndedCb = el('input'); incEndedCb.type = 'checkbox'; incEndedCb.checked = false;

  const optsWrap = el('div', 'stack-sm');
  const optChips = el('div', 'row');
  const tChip = el('label', 'toggle-chip active');
  append(tChip, doTasksCb, el('span', '', '自动清完未完成必修任务点'));
  doTasksCb.onchange = () => tChip.classList.toggle('active', doTasksCb.checked);

  const dChip = el('label', 'toggle-chip active');
  append(dChip, doDurCb, el('span', '', '自动逐本刷满考核目标时长'));
  doDurCb.onchange = () => dChip.classList.toggle('active', doDurCb.checked);

  const lChip = el('label', `toggle-chip ${llmCb.checked ? 'active' : ''}`);
  append(
    lChip,
    llmCb,
    el('span', '', llmReady
      ? `主观题用大模型作答（${llmModelName || '已配置'}）`
      : '主观题用大模型作答（未配置）'),
  );
  llmCb.onchange = () => lChip.classList.toggle('active', llmCb.checked);
  append(optChips, tChip, dChip, lChip);
  optsWrap.appendChild(optChips);
  optsWrap.appendChild(el(
    'div',
    'alert',
    '同账号不同教材将自动按序清完（先提交所有选中教材的未完成必修任务点，再逐本 1× 实时刷满目标时长，避免同账号并发限流与时长摊薄）；切换其他账号可独立并发跑另一套全清队列。',
  ));

  append(body, statusHost, coursesHost, examsHost, card('一键全清执行策略', optsWrap));

  function renderSummary() {
    clear(statusHost);
    clear(coursesHost);
    clear(examsHost);
    if (!summaryData) { return; }

    const tot = summaryData.totals || {};
    const statRow = el('div', 'row');
    statRow.appendChild(pill(
      `待补任务点 ${tot.pending_tasks || 0} 组（${tot.courses_with_pending_tasks || 0} 门）`,
      tot.pending_tasks ? 'warn' : 'ok',
    ));
    statRow.appendChild(pill(
      tot.remaining_duration_seconds
        ? `待补时长 ${formatDurationZh(tot.remaining_duration_seconds, { compact: true })}（${tot.courses_with_pending_duration || 0} 门）`
        : '考核时长已达标',
      tot.remaining_duration_seconds ? 'accent' : 'ok',
    ));
    const curUsername = String(summaryData.account_username || account?.username || '').trim().toLowerCase();
    const matchedItestAcct = Array.isArray(itestAccounts)
      ? (curUsername
        ? (itestAccounts.find((a) => a.is_active && String(a.username || '').trim().toLowerCase() === curUsername)
          || itestAccounts.find((a) => String(a.username || '').trim().toLowerCase() === curUsername)
          || null)
        : null)
      : null;
    const examsMatched = summaryData.itest_account_matched === false
      ? false
      : (Array.isArray(itestAccounts) ? Boolean(matchedItestAcct) : true);
    const matchedItestId = summaryData.itest_account_id || (matchedItestAcct ? matchedItestAcct.id : null);
    const exams = examsMatched ? (summaryData.exams || []) : [];
    const pendingExamsCount = examsMatched ? (tot.pending_exams || exams.length || 0) : 0;
    if (pendingExamsCount) {
      statRow.appendChild(pill(`门户待办考试 ${pendingExamsCount} 场`, 'warn'));
    }
    const refreshBtn = btn('重新扫描', 'btn-ghost btn-sm', () => loadSummary());
    const endedChip = el('label', `toggle-chip ${incEndedCb.checked ? 'active' : ''}`);
    append(endedChip, incEndedCb, el('span', '', `显示已结课历史学期 (${tot.ended_courses || 0})`));
    incEndedCb.onchange = () => {
      includeEnded = incEndedCb.checked;
      endedChip.classList.toggle('active', includeEnded);
      loadSummary();
    };
    const topBox = el('div', 'stack-sm');
    topBox.appendChild(statRow);
    topBox.appendChild(el(
      'div',
      'small muted',
      `本账号共 ${tot.courses_total || 0} 门教材（本学期活跃 ${tot.active_courses || 0} 门；已累计必修时长 ${formatDurationZh(tot.current_duration_seconds || 0, { compact: true })} / 总目标 ${formatDurationZh(tot.target_duration_seconds || 0, { compact: true })}）。`,
    ));
    topBox.appendChild(endedChip);
    statusHost.appendChild(card('账号未完成总览', topBox, { aside: refreshBtn }));

    const allCourses = summaryData.courses || [];
    const visibleCourses = includeEnded ? allCourses : allCourses.filter((c) => !c.ended);
    const listWrap = el('div', 'stack-xs');
    if (!visibleCourses.length) {
      listWrap.appendChild(emptyState('✓', '没有待处理教材', '当前账号活跃课程均已完成。'));
    } else {
      for (const c of visibleCourses) {
        const cid = String(c.course_id);
        const row = el('div', 'tree-group');
        const cb = el('input');
        cb.type = 'checkbox';
        cb.checked = selectedIds.has(cid);
        cb.disabled = !c.activated;
        cb.onchange = () => {
          if (cb.checked) { selectedIds.add(cid); } else { selectedIds.delete(cid); }
        };

        const infoBox = el('div', 'stack-xs');
        infoBox.appendChild(el('div', '', c.name || cid));
        const subMeta = el('div', 'row');
        if (!c.activated) {
          subMeta.appendChild(pill('未激活', 'danger'));
        }
        if (c.ended) {
          subMeta.appendChild(pill('已结课', ''));
        }
        if (c.total_points > 0) {
          subMeta.appendChild(pill(
            c.pending_tasks > 0
              ? `任务 ${c.finish_points}/${c.total_points}（差 ${c.pending_tasks} 组）`
              : `任务 ${c.finish_points}/${c.total_points} 已满`,
            c.pending_tasks > 0 ? 'warn' : 'ok',
          ));
        }
        if (c.target_hours) {
          subMeta.appendChild(pill(
            c.remaining_seconds > 0
              ? `时长 ${formatDurationZh(c.current_seconds, { compact: true })} / ${c.target_hours}h（差 ${formatDurationZh(c.remaining_seconds, { compact: true })}）`
              : `时长已满 ${c.target_hours}h`,
            c.remaining_seconds > 0 ? 'accent' : 'ok',
          ));
        } else if (c.current_seconds > 0) {
          subMeta.appendChild(pill(`已学 ${formatDurationZh(c.current_seconds, { compact: true })}`));
        }
        infoBox.appendChild(subMeta);

        const leftWrap = el('label', 'row');
        append(leftWrap, cb, infoBox);
        row.appendChild(leftWrap);
        listWrap.appendChild(row);
      }
    }
    const selAllBtn = btn('全选未完成', 'btn-ghost btn-sm', () => {
      selectedIds = new Set(visibleCourses.filter((c) => c.needs_action && c.activated).map((c) => String(c.course_id)));
      renderSummary();
    });
    coursesHost.appendChild(card(`涉及教材清单（${visibleCourses.length} 门）`, listWrap, { aside: selAllBtn }));

    if (exams.length) {
      const exList = el('div', 'stack-xs');
      for (const ex of exams) {
        const exRow = el('div', 'row-between');
        const exInfo = el('div', '');
        exInfo.appendChild(el('div', '', ex.name || `考试 ${ex.exam_id || ''}`));
        exInfo.appendChild(el('div', 'small muted mono', `截止：${ex.end_at || '—'} · 本体在 iTEST`));
        exRow.appendChild(exInfo);
        if (typeof onOpenItest === 'function') {
          exRow.appendChild(btn('去 iTEST 处理', 'btn-soft btn-sm', () => {
            closeDrawer();
            onOpenItest(matchedItestId);
          }));
        }
        exList.appendChild(exRow);
      }
      examsHost.appendChild(card(`门户待办考试（${exams.length} 场 · 需在 iTEST 确认交卷）`, exList));
    }
  }

  function loadSummary() {
    if (loadCtrl) { try { loadCtrl.abort(); } catch { /* ignore */ } }
    const ctrl = new AbortController();
    loadCtrl = ctrl;
    clear(statusHost);
    clear(coursesHost);
    clear(examsHost);
    statusHost.appendChild(card('正在统计该账号全部未完成项…', skeleton(4)));
    client.getPendingSummary(
      'unipus',
      { accountId: account && account.id ? account.id : null, includeEnded },
      { signal: ctrl.signal },
    ).then((res) => {
      if (closed || loadCtrl !== ctrl) { return; }
      summaryData = res;
      selectedIds = new Set(
        (res.courses || [])
          .filter((c) => c.needs_action && c.activated)
          .map((c) => String(c.course_id)),
      );
      renderSummary();
    }).catch((e) => {
      if (closed || loadCtrl !== ctrl || (e && e.kind === 'aborted')) { return; }
      clear(statusHost);
      statusHost.appendChild(card('统计失败', el('div', 'alert alert-danger', (e && e.message) || '读取失败'), {
        aside: btn('重试', 'btn-sm', () => loadSummary()),
      }));
    });
  }

  async function fire(confirm) {
    const courseIds = Array.from(selectedIds);
    if (!doTasksCb.checked && !doDurCb.checked) {
      toast('请至少勾选「任务点」或「目标时长」之一', 'danger');
      return;
    }
    if (summaryData && !courseIds.length) {
      toast('当前没有选中的未完成教材', 'danger');
      return;
    }
    try {
      const job = await client.startAutoCompleteAll('unipus', {
        courses: courseIds.length ? courseIds : undefined,
        do_tasks: doTasksCb.checked,
        do_duration: doDurCb.checked,
        confirm,
        only_required: true,
        llm_subjective: llmCb.checked,
        include_ended: includeEnded,
        ...(account && account.id ? { account_id: account.id } : {}),
      });
      trackJob(job);
      toast(confirm ? `已启动「${acctDisplay}」一键全清任务` : '已启动一键全清干跑预览', 'ok');
      openJobLog(job);
    } catch (e) {
      toast((e && e.message) || '启动一键全清失败', 'danger');
    }
  }

  const dryBtn = btn('先预览全清计划（干跑）', 'btn-soft btn-sm', async () => {
    dryBtn.disabled = true;
    dryBtn.textContent = '启动预览中…';
    try { await fire(false); } finally { dryBtn.disabled = false; dryBtn.textContent = '先预览全清计划（干跑）'; }
  });
  const foot = el('div', 'row-between btn-block');
  foot.appendChild(dryBtn);
  foot.appendChild(safeActionBtn('一键全部完成', '确认一键全清', 'btn-primary btn-sm', () => fire(true)));

  openDrawer({
    eyebrow: `${platLabel} · 全账号未完成汇总`,
    title: '一键统计未完成 & 一键全清',
    sub: `目标账号：${acctDisplay} · 后台按序清完，切页或切号不中断`,
    body,
    foot,
    onClose: () => {
      closed = true;
      if (loadCtrl) { try { loadCtrl.abort(); } catch { /* ignore */ } loadCtrl = null; }
    },
  });
  loadSummary();
}

/* ================================================================ 一键全部提交 */

export function openBatchSubmitDrawer({
  client, platName, platLabel, courseFilter = '', account = null, llm = null, trackJob, openJobLog,
}) {
  const acctDisplay = account ? (account.label || account.username || `账号 #${account.id}`) : '';
  const llmReady = !!(llm && llm.enabled);
  const llmModelName = llm && llm.model ? String(llm.model) : '';
  const limitInp = el('input', 'input mono'); limitInp.type = 'number'; limitInp.value = '50';
  const intervalInp = el('input', 'input mono'); intervalInp.type = 'number'; intervalInp.value = '8'; intervalInp.step = '0.5';
  const skipCb = el('input'); skipCb.type = 'checkbox'; skipCb.checked = true;
  const skipChip = el('label', 'toggle-chip active');
  append(skipChip, skipCb, el('span', '', '自动跳过已完成'));
  skipCb.onchange = () => skipChip.classList.toggle('active', skipCb.checked);
  const llmCb = el('input'); llmCb.type = 'checkbox'; llmCb.checked = llmReady;
  const llmChip = el('label', `toggle-chip ${llmCb.checked ? 'active' : ''}`);
  append(
    llmChip,
    llmCb,
    el('span', '', llmReady
      ? `主观题用大模型作答${llmModelName ? `（${llmModelName}）` : ''}`
      : '主观题用大模型作答（未配置）'),
  );
  llmCb.onchange = () => llmChip.classList.toggle('active', llmCb.checked);

  const body = el('div', 'stack-md');
  body.appendChild(el('div', 'alert', '批量处理当前筛选范围内的未完成作业；先干跑预检，确认后再逐组真交（支持多账号并发）。'));
  const grid = el('div', 'form-grid-2');
  grid.appendChild(field('最多处理数 (0=不限)', limitInp));
  grid.appendChild(field('组间间隔（秒）', intervalInp, '避免触发限流，建议 ≥ 5'));
  body.appendChild(grid);
  const chipRow = el('div', 'row');
  append(chipRow, skipChip, llmChip);
  body.appendChild(chipRow);

  async function fire(confirm) {
    try {
      const job = await client.startBatchSubmit(platName, {
        course: courseFilter,
        confirm,
        limit: Number(limitInp.value) || 0,
        interval: Number(intervalInp.value) || 8,
        skip_done: skipCb.checked,
        llm_subjective: llmCb.checked,
        ...(account && account.id ? { account_id: account.id } : {}),
      });
      trackJob(job);
      toast(confirm ? '批量提交任务已启动' : '批量干跑已启动', 'ok');
      openJobLog(job);
    } catch (e) {
      toast((e && e.message) || '启动批量提交失败', 'danger');
    }
  }

  const dryBtn = btn('先干跑预检', 'btn-soft btn-sm', async () => {
    dryBtn.disabled = true;
    dryBtn.textContent = '启动预检中…';
    try { await fire(false); } finally { dryBtn.disabled = false; dryBtn.textContent = '先干跑预检'; }
  });
  const foot = el('div', 'row-between btn-block');
  foot.appendChild(dryBtn);
  foot.appendChild(safeActionBtn('确认全部真交', '确认真交', 'btn-primary btn-sm', () => fire(true)));

  openDrawer({
    eyebrow: `${platLabel} · 批量提交`,
    title: '一键全部提交',
    sub: `${acctDisplay ? `目标账号：${acctDisplay} · ` : ''}${courseFilter ? `限定课程：${courseFilter}` : '范围：全部课程'}`,
    body,
    foot,
  });
}

/* ================================================================ 东软：study 刷资源 */

export function openNeusoftStudyDrawer({ client, platLabel, course }) {
  const limitInp = el('input', 'input mono'); limitInp.type = 'number'; limitInp.value = '5'; limitInp.min = '0';
  const resultHost = el('div', 'stack-sm');
  const body = el('div', 'stack-md');
  body.appendChild(el('div', 'alert', '调用东软 study 动作刷视频/文档资源，完成后回读 studyStatus 确认。'));
  body.appendChild(field('本次最多刷几个资源（0 = 不限）', limitInp, '建议先 3~5 个试水'));
  body.appendChild(resultHost);

  const foot = el('div', 'row-between btn-block');
  foot.appendChild(btn('关闭', 'btn-sm', closeDrawer));
  foot.appendChild(safeActionBtn('开始刷资源', '确认开始', 'btn-primary btn-sm', async () => {
    clear(resultHost);
    resultHost.appendChild(skeleton(3));
    try {
      const env = await client.runStudyAction('neusoft', {
        course: course.id || course.name,
        limit: Number(limitInp.value) || 0,
      });
      clear(resultHost);
      resultHost.appendChild(el('div', 'alert alert-ok', '刷课执行完成'));
      resultHost.appendChild(renderEnvelope(env));
      toast('东软刷资源完成', 'ok');
    } catch (e) {
      clear(resultHost);
      resultHost.appendChild(el('div', 'alert alert-danger', e.message || '执行失败'));
    }
  }));

  openDrawer({
    eyebrow: `${platLabel} · 刷课程资源`,
    title: course.name,
    sub: `课程号：${course.id || course.name}`,
    body,
    foot,
  });
}

/* ================================================================ 超星：实时作答窗口 */

export function openChaoxingDrawer({ client, item, courseHint = '', account = null, trackJob, onRefresh }) {
  const isQuiz = String(item.id).startsWith('quiz:');
  const action = isQuiz ? 'quiz' : 'exam';
  const examOrChapterId = item.retake && item.retake_exam_id ? item.retake_exam_id : item.id;

  let pollTimer = null;
  let currentJobId = '';
  let blocked = false;
  let lastItemsSig = '';

  const stopPoll = () => { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } };

  const body = el('div', 'stack-md');
  const metaHost = el('div', '');
  metaHost.appendChild(skeleton(2));
  body.appendChild(card('考试 / 测验信息', metaHost));

  const scoreBanner = el('div', 'alert alert-ok'); scoreBanner.hidden = true;
  body.appendChild(scoreBanner);

  // 滑块策略
  const capSel = el('select', 'select select-sm');
  capSel.appendChild(el('option', '', '自动过滑块（推荐）')).value = 'auto';
  const optH = el('option', '', '人工拖滑块（在下方实时画面拖动）'); optH.value = 'human';
  capSel.appendChild(optH);
  try { if (localStorage.getItem('kdb.chaoxing.captcha') === 'human') { capSel.value = 'human'; } } catch { /* ignore */ }
  capSel.addEventListener('change', () => { try { localStorage.setItem('kdb.chaoxing.captcha', capSel.value); } catch { /* ignore */ } });
  body.appendChild(field('安全验证处理方式', capSel));

  // 实时浏览器画面 + 拖动支持
  const liveWrap = el('div', 'stack-xs'); liveWrap.hidden = true;
  const liveFrame = el('div', 'live-frame');
  const liveImg = el('img', 'live-img'); liveImg.alt = '超星实时画面'; liveImg.draggable = false;
  liveFrame.appendChild(liveImg);
  liveWrap.appendChild(liveFrame);
  liveWrap.appendChild(el('div', 'small muted', '遇到滑块时可直接在画面上按住拖动，完成后点击下方「我已完成，继续」。'));
  body.appendChild(liveWrap);

  const sendPtr = (type, nx, ny) => {
    if (!currentJobId) { return; }
    client.chaoxingPointer({ job: currentJobId, type, nx, ny }).catch(() => {});
  };
  let dragging = false; let lastMove = 0;
  const ptrCoords = (ev) => {
    const r = liveImg.getBoundingClientRect();
    return r.width && r.height ? { nx: (ev.clientX - r.left) / r.width, ny: (ev.clientY - r.top) / r.height } : null;
  };
  liveImg.addEventListener('pointerdown', (ev) => {
    const c = ptrCoords(ev); if (!c) { return; }
    ev.preventDefault(); dragging = true;
    liveImg.setPointerCapture?.(ev.pointerId);
    sendPtr('down', c.nx, c.ny);
  });
  liveImg.addEventListener('pointermove', (ev) => {
    if (!dragging || Date.now() - lastMove < 40) { return; }
    lastMove = Date.now();
    const c = ptrCoords(ev); if (c) { sendPtr('move', c.nx, c.ny); }
  });
  liveImg.addEventListener('pointerup', (ev) => {
    if (!dragging) { return; }
    dragging = false;
    const c = ptrCoords(ev); sendPtr('up', c ? c.nx : 0.5, c ? c.ny : 0.5);
  });

  // 人工接管区 + 滑块图片
  const humanHost = el('div', 'stack-sm'); humanHost.hidden = true;
  body.appendChild(humanHost);

  const itemsHost = el('div', '');
  body.appendChild(itemsHost);

  const logBox = logView([]);
  body.appendChild(logBox);

  // 读取考试元信息
  const metaPayload = {
    action,
    course: courseHint || item.course || '',
    relation_id: item.answer_id || '',
    ...(action === 'quiz' ? { chapter: String(examOrChapterId).replace(/^quiz:/, '') } : { exam_id: String(examOrChapterId) }),
  };
  client.chaoxingMeta(metaPayload).then((m) => {
    clear(metaHost);
    const rem = m.attempts_unlimited ? '不限' : (m.attempts_remaining != null ? `剩 ${m.attempts_remaining} 次` : (m.attempts_note || '—'));
    metaHost.appendChild(kvList([
      ['开始时间', m.start_text || '—'],
      ['截止时间', m.end_text || item.deadline || '—'],
      ['考试时长', m.duration_text || '—'],
      ['剩余次数', rem],
    ]));
  }).catch(() => {
    clear(metaHost);
    metaHost.appendChild(el('div', 'small muted', '暂未读到考试元信息（可直接尝试干跑）。'));
  });

  const dryBtn = btn('干跑作答', 'btn-soft btn-sm', () => start(false));
  const liveBtn = safeActionBtn('交卷', '确认交卷', 'btn-primary btn-sm', () => start(true));
  const stopBtn = btn('停止', 'btn-danger-ghost btn-sm', async () => {
    if (!currentJobId) { return; }
    stopBtn.disabled = true;
    try {
      await client.cancelJob(currentJobId);
      toast('已请求停止');
    } catch (e) {
      toast((e && e.message) || '停止失败', 'danger');
    } finally {
      stopBtn.disabled = false;
    }
  });
  stopBtn.hidden = true;

  function renderHuman(msg) {
    clear(humanHost);
    humanHost.hidden = false;
    humanHost.appendChild(el('div', 'alert alert-warn', `⏸ ${msg}`));
    const actRow = el('div', 'row');
    const contBtn = btn('我已完成，继续', 'btn-primary btn-sm', async () => {
      contBtn.disabled = true;
      try {
        await client.markJobHuman(currentJobId);
        humanHost.hidden = true;
      } catch (e) {
        toast((e && e.message) || '继续失败', 'danger');
        contBtn.disabled = false;
      }
    });
    actRow.appendChild(contBtn);
    const capHost = el('div', 'captcha-row');
    const readCapBtn = btn('读取滑块缺口', 'btn-sm', async () => {
      readCapBtn.disabled = true;
      readCapBtn.textContent = '读取中…';
      try {
        const info = await client.chaoxingCaptcha(currentJobId);
        clear(capHost);
        if (!info || !info.ok) { capHost.textContent = info?.error || '未检测到滑块'; return; }
        const bg = el('img', 'captcha-img'); bg.src = info.bg_image; bg.alt = '背景';
        capHost.appendChild(bg);
        capHost.appendChild(btn(`按缺口 (${info.gap_px}px) 自动拖`, 'btn-primary btn-sm', () => {
          const { handle_nx: nx, handle_ny: ny, gap_ratio: ratio } = info;
          const target = nx + ratio;
          sendPtr('down', nx, ny);
          let step = 0;
          const t = setInterval(() => {
            step += 1;
            sendPtr('move', nx + (target - nx) * (step / 20), ny);
            if (step >= 20) { clearInterval(t); sendPtr('up', target, ny); }
          }, 35);
        }));
      } catch (e) {
        toast(e.message || '读取失败', 'danger');
      } finally {
        readCapBtn.disabled = false;
        readCapBtn.textContent = '读取滑块缺口';
      }
    });
    actRow.appendChild(readCapBtn);
    humanHost.appendChild(actRow);
    humanHost.appendChild(capHost);
  }

  async function start(confirm) {
    if (!confirm) { blocked = false; }
    stopPoll();
    scoreBanner.hidden = true;
    dryBtn.disabled = true; liveBtn.disabled = true; stopBtn.hidden = false;
    const payload = {
      action,
      course: courseHint || item.course || '',
      title: item.title,
      confirm: !!confirm,
      captcha_mode: capSel.value,
      ...(confirm && blocked ? { force: true } : {}),
      ...(item.retake ? { retake: true } : {}),
      ...(item.answer_id ? { relation_id: item.answer_id } : {}),
      ...(account && account.id ? { account_id: account.id } : {}),
      ...(action === 'quiz' ? { chapter: String(examOrChapterId).replace(/^quiz:/, '') } : { exam_id: String(examOrChapterId) }),
    };
    try {
      const job = await client.chaoxingStartJob(payload);
      currentJobId = job.job_id;
      trackJob(job);
      pollTimer = setInterval(async () => {
        try {
          const snap = await client.getJob(currentJobId);
          renderLogsInto(logBox, snap.logs || []);
          if (snap.items && snap.items.length) {
            const sig = snap.items.map((x) => `${x.number}:${x.answer || ''}`).join('|');
            if (sig !== lastItemsSig) {
              lastItemsSig = sig;
              clear(itemsHost);
              itemsHost.appendChild(card(`已识别题目 (${snap.items.length})`, renderTable([
                { key: 'number', label: '#', mono: true },
                { key: 'type', label: '题型' },
                { key: 'answer', label: '答案', mono: true },
                { key: 'source', label: '来源' },
                { key: 'text', label: '题干' },
              ], snap.items), { flush: true }));
            }
          }
          if (snap.has_live) {
            liveWrap.hidden = false;
            liveImg.src = `/api/platforms/chaoxing/live?job=${encodeURIComponent(currentJobId)}&t=${Date.now()}`;
          } else {
            liveWrap.hidden = true;
          }
          if (snap.human) {
            if (humanHost.hidden) { renderHuman(snap.human); }
          } else {
            humanHost.hidden = true;
          }
          if (snap.score_text) {
            scoreBanner.textContent = `交卷结果：${snap.score_text}`;
            scoreBanner.hidden = false;
          }
          if (snap.status !== 'running') {
            stopPoll();
            dryBtn.disabled = false; liveBtn.disabled = false; stopBtn.hidden = true;
            liveWrap.hidden = true; humanHost.hidden = true;
            if (snap.submit_note && !snap.submitted) {
              blocked = true;
              liveBtn.textContent = '强制交卷';
              toast(snap.submit_note, 'danger');
            } else if (snap.submitted && onRefresh) {
              onRefresh();
            }
          }
        } catch { /* ignore transient */ }
      }, 1200);
    } catch (e) {
      dryBtn.disabled = false; liveBtn.disabled = false; stopBtn.hidden = true;
      toast(e.message || '启动失败', 'danger');
    }
  }

  const foot = el('div', 'row-between btn-block');
  foot.appendChild(btn('关闭', 'btn-ghost btn-sm', closeDrawer));
  foot.appendChild(append(el('div', 'row'), stopBtn, dryBtn, liveBtn));

  openDrawer({
    eyebrow: `超星学习通 · ${isQuiz ? '章节测验' : '课程考试'}`,
    title: item.title,
    sub: [account ? `账号：${account.label || account.username}` : '', item.course || ''].filter(Boolean).join(' · '),
    body,
    foot,
    onClose: () => { stopPoll(); liveImg.removeAttribute('src'); },
  });
}

/* ================================================================ iTEST：一键自动化 + 人工补答 */

export function openItestAutoDrawer({ client, item, account = null, trackJob, onRefresh }) {
  let pollTimer = null;
  let currentJob = null;
  let lastManualSig = '';
  const stopPoll = () => { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } };

  const body = el('div', 'stack-md');
  body.appendChild(el('div', 'alert alert-warn', `已自动填入考试号 ${item.id}（无需复制）。先自动取卷、听力转写、作答与核验，最后再人工确认交卷。`));

  const stepsHost = el('div', 'stepper');
  const verifyHost = el('div', 'stack-sm');
  const manualHost = el('div', 'stack-sm');
  const logBox = logView([]);
  append(body, stepsHost, verifyHost, manualHost, logBox);

  const startBtn = btn('开始（取卷 → 听力 → 作答 → 核验）', 'btn-primary btn-sm', startAuto);
  const saveManualBtn = btn('保存人工答案', 'btn-soft btn-sm', saveManual);
  saveManualBtn.hidden = true;
  const submitExamBtn = safeActionBtn('确认交卷（不可逆）', '真的交卷', 'btn-danger btn-sm', submitExam);
  submitExamBtn.disabled = true;

  function renderVerify(verify) {
    clear(verifyHost);
    if (!verify) { return; }
    const row = el('div', 'row');
    row.appendChild(pill(verify.persisted !== false && (verify.matched || 0) > 0 ? '服务端已保存' : '交卷时重填', 'ok'));
    row.appendChild(pill(`缺答案 ${(verify.missing || []).length}`, (verify.missing || []).length ? 'warn' : 'ok'));
    row.appendChild(pill(`核验不符 ${(verify.checked?.total) || 0}`, (verify.checked?.total) ? 'danger' : 'ok'));
    verifyHost.appendChild(row);
    if (verify.mismatched && verify.mismatched.length) {
      verifyHost.appendChild(renderTable([
        { key: 'qid', label: '题号', mono: true },
        { key: 'want', label: '答案单', mono: true },
        { key: 'got', label: '页面读回', mono: true },
      ], verify.mismatched));
    }
  }

  function renderManual(rows, force = false) {
    const list = Array.isArray(rows) ? rows : [];
    const sig = list.map((r) => `${r.qid}:${r.kind}:${(r.options || []).length}`).join('|');
    if (!force && sig === lastManualSig) {
      saveManualBtn.hidden = !list.length;
      return;
    }
    lastManualSig = sig;
    clear(manualHost);
    if (!list.length) {
      saveManualBtn.hidden = true;
      return;
    }
    saveManualBtn.hidden = false;
    manualHost.appendChild(el('div', 'alert alert-warn', `还有 ${list.length} 题需要人工补答，选完点「保存人工答案」即可解锁交卷。`));
    for (const row of list) {
      const box = el('div', 'plan-card todo');
      box.appendChild(append(el('div', 'row'), pill(row.kind_label || row.kind || '题目'), el('strong', 'mono', row.qid)));
      if (row.stem) { box.appendChild(el('div', 'q-stem', row.stem)); }
      if (row.kind === 'radio' && Array.isArray(row.options) && row.options.length) {
        const subs = {};
        row.options.forEach((o) => { if (o && o.letter) { (subs[o.sub] = subs[o.sub] || []).push(o); } });
        Object.keys(subs).sort((a, b) => Number(a) - Number(b)).forEach((sub, i) => {
          const sel = el('select', 'select select-sm mono');
          sel.dataset.manualQid = row.qid;
          sel.dataset.manualSub = sub;
          sel.appendChild(el('option', '', '— 请选择 —')).value = '';
          for (const o of subs[sub]) {
            const opt = el('option', '', `${o.letter}. ${o.text || ''}`);
            opt.value = o.letter;
            sel.appendChild(opt);
          }
          box.appendChild(field(`第 ${i + 1} 小题`, sel));
        });
      } else {
        const inp = el(row.kind === 'write' ? 'textarea' : 'input', row.kind === 'write' ? 'textarea mono' : 'input mono');
        inp.placeholder = row.kind === 'write' ? '输入作文/简答内容' : '按空顺序填字母，空格分隔如 A C D';
        inp.dataset.manualQid = row.qid;
        inp.dataset.manualSub = '1';
        box.appendChild(inp);
      }
      manualHost.appendChild(box);
    }
  }

  function paintJob(job) {
    currentJob = job;
    clear(stepsHost);
    for (const st of (job.steps || [])) {
      const detail = String(st.detail || '').replace(/槽位/g, '空/小题');
      stepsHost.appendChild(el('span', `step-chip ${st.ok ? 'done' : 'fail'}`, `${st.name} ${detail}`.trim()));
    }
    renderVerify(job.verify);
    // 只有不在运行中、或手动题列表真正变化时才更新，绝不在轮询中销毁用户正在选的下拉框
    if (job.status !== 'running' || (job.manual && job.manual.length)) {
      renderManual(job.manual || []);
    }
    renderLogsInto(logBox, job.logs || []);
    const missing = (job.manual || []).length;
    saveManualBtn.disabled = job.status === 'running';
    submitExamBtn.disabled = job.status === 'running' || missing > 0;
    if (job.status === 'running') {
      startBtn.textContent = '自动作答运行中…';
    } else if (job.status === 'succeeded') {
      startBtn.textContent = '重新运行';
    } else if (job.status === 'failed') {
      startBtn.textContent = '重试自动作答';
    }
  }

  async function startAuto() {
    stopPoll();
    lastManualSig = '';
    clear(manualHost);
    saveManualBtn.hidden = true;
    startBtn.disabled = true;
    startBtn.textContent = '启动中…';
    try {
      const job = await client.startItestAuto(item.id, account && account.id ? account.id : null);
      trackJob(job);
      paintJob(job);
      if (job.status === 'running') {
        pollTimer = setInterval(async () => {
          try {
            const snap = await client.getJob(job.job_id);
            paintJob(snap);
            if (snap.status !== 'running') {
              stopPoll();
              startBtn.disabled = false;
            }
          } catch { /* ignore */ }
        }, 900);
      } else {
        startBtn.disabled = false;
      }
    } catch (e) {
      startBtn.disabled = false;
      startBtn.textContent = '开始（取卷 → 听力 → 作答 → 核验）';
      toast(e.message || '启动失败', 'danger');
    }
  }

  async function saveManual() {
    const byQid = {};
    manualHost.querySelectorAll('[data-manual-qid]').forEach((node) => {
      const qid = node.dataset.manualQid;
      const sub = Number(node.dataset.manualSub || 1);
      const val = String(node.value || '').trim();
      if (!val) { return; }
      (byQid[qid] = byQid[qid] || {})[sub] = val;
    });
    const answers = {};
    for (const [qid, subs] of Object.entries(byQid)) {
      answers[qid] = Object.keys(subs).sort((a, b) => Number(a) - Number(b)).map((k) => subs[k]).join(' ');
    }
    if (!Object.keys(answers).length) { toast('请先选择或填写答案', 'danger'); return; }
    saveManualBtn.disabled = true;
    try {
      const res = await client.saveItestManual(item.id, answers);
      const left = (res && res.missing) || [];
      if (currentJob) {
        currentJob.manual = left;
        if (currentJob.verify) {
          currentJob.verify.missing = left.map((m) => m.qid || m);
        }
        renderVerify(currentJob.verify);
      }
      renderManual(left, true);
      if (!left.length) {
        stepsHost.appendChild(el('span', 'step-chip done', '人工补答已保存（交卷自动填入）'));
        manualHost.appendChild(el('div', 'alert alert-ok', '人工补答已全部保存，交卷时会自动填入，现在可以点击右下角「确认交卷」。'));
      }
      submitExamBtn.disabled = left.length > 0;
      toast(`已保存人工答案，剩余缺答 ${left.length} 题`, 'ok');
    } catch (e) {
      toast(e.message || '保存人工答案失败', 'danger');
    } finally {
      saveManualBtn.disabled = false;
    }
  }

  async function submitExam() {
    const res = await client.submitAssignment('itest', item.id, { confirm: true });
    const done = res && (res.server_finish === 1 || res.server_finish === '1' || res.server_finish === true);
    toast(done ? '交卷成功（服务端 finish=1）' : '已发送交卷请求，请确认结果', done ? 'ok' : '');
    if (onRefresh) { onRefresh(); }
    closeDrawer();
  }

  const foot = el('div', 'row-between btn-block');
  foot.appendChild(startBtn);
  foot.appendChild(append(el('div', 'row'), saveManualBtn, submitExamBtn));

  openDrawer({
    eyebrow: 'iTEST 一键自动化',
    title: item.title,
    sub: `exam_id: ${item.id}`,
    body,
    foot,
    onClose: stopPoll,
  });
}

/* ================================================================ 批改网：真实评分循环 */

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

export function openPigaiDrawer({ client, item }) {
  let pollTimer = null;
  let lastEid = '';
  let lastAttemptsSig = '';
  const stopPoll = () => { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } };

  const body = el('div', 'stack-md');
  const targetInp = el('input', 'input mono'); targetInp.type = 'number'; targetInp.value = '90';
  const attemptsInp = el('input', 'input mono'); attemptsInp.type = 'number'; attemptsInp.value = '3';
  const timeoutInp = el('input', 'input mono'); timeoutInp.type = 'number'; timeoutInp.value = '180';
  const draftInp = el('textarea', 'textarea'); draftInp.placeholder = '留空则由大模型按题目要求起草初稿…';
  const resubmitCb = el('input'); resubmitCb.type = 'checkbox';
  const resubmitChip = el('label', 'toggle-chip');
  append(resubmitChip, resubmitCb, el('span', '', '未出分也直接按批注改写重交'));
  resubmitCb.onchange = () => resubmitChip.classList.toggle('active', resubmitCb.checked);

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

  function renderAttempts(attempts) {
    const list = attempts || [];
    const sig = list.map((a) => `${a.attempt}:${a.score ?? ''}:${a.graded}:${a.eid || ''}`).join('|');
    if (sig === lastAttemptsSig) { return; }
    lastAttemptsSig = sig;
    clear(resultHost);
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
    });
    toast('已启动批改网评分循环', 'ok');
    const paint = (snap) => {
      const lines = (snap.events || []).map((ev) => ({
        at: ev.at, level: ev.kind === 'attempt.graded' ? 'ok' : (String(ev.kind).includes('error') ? 'error' : 'info'),
        text: fmtPigaiEvent(ev),
      }));
      renderLogsInto(logBox, lines.length ? lines : (snap.logs || []));
      if (snap.attempts && snap.attempts.length) { renderAttempts(snap.attempts); }
    };
    paint(job);
    pollTimer = setInterval(async () => {
      try {
        const snap = await client.getEssayJob(job.job_id);
        paint(snap);
        if (snap.status !== 'running') {
          stopPoll();
          toast(snap.best_score != null ? `评分循环结束 · 最高 ${snap.best_score} 分` : '评分循环已结束', 'ok');
        }
      } catch { /* ignore */ }
    }, 1500);
  }

  const fetchOnlyBtn = btn('只取分', 'btn-sm', async () => {
    fetchOnlyBtn.disabled = true;
    fetchOnlyBtn.textContent = '取分中…';
    try {
      const snap = await client.fetchEssayGrade({ platform: 'pigai', assignment_id: item.id, eid: lastEid });
      if (snap.eid) { lastEid = snap.eid; }
      lastAttemptsSig = '';
      clear(resultHost);
      resultHost.appendChild(card('最新评分快照', kvList([
        ['分数', snap.score != null ? `${snap.score} / ${snap.full_marks || 100}` : '未出分'],
        ['状态', snap.raw_state || '—'],
        ['字数', snap.word_count],
        ['总评', snap.overall_comment || '—'],
      ])));
      toast(snap.score != null ? `当前分数：${snap.score}` : '暂未出分');
    } catch (e) {
      toast((e && e.message) || '取分失败', 'danger');
    } finally {
      fetchOnlyBtn.disabled = false;
      fetchOnlyBtn.textContent = '只取分';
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
  foot.appendChild(append(el('div', 'row'), fetchOnlyBtn, historyBtn));
  foot.appendChild(safeActionBtn('开始提分循环', '确认启动', 'btn-primary btn-sm', startLoop));

  openDrawer({
    eyebrow: '批改网 · 评分提分循环',
    title: item.title,
    sub: `作文号 ${item.id} · 当前分 ${item.score || '—'}`,
    body,
    foot,
    onClose: stopPoll,
  });
}

/* ================================================================ 希沃品课：计划 → 复核 → 提交 */

export function openPincoPlanDrawer({ client, course = '', onRefresh }) {
  const body = el('div', 'stack-md');
  const host = el('div', 'stack-sm');
  body.appendChild(host);

  async function loadPlan() {
    clear(host);
    host.appendChild(skeleton(4));
    try {
      const env = await client.pincoPlan(course);
      clear(host);
      const counts = env.counts || {};
      const digest = String(env.digest || '');

      const pills = el('div', 'row');
      pills.appendChild(pill(`共 ${counts.total ?? (env.rows || []).length} 项`));
      pills.appendChild(pill(`可提交 ${counts.planned || 0}`, 'ok'));
      if (counts.needs_human) { pills.appendChild(pill(`需人工 ${counts.needs_human}`, 'warn')); }
      if (digest) { pills.appendChild(pill(`摘要 ${digest.slice(0, 14)}…`)); }
      host.appendChild(pills);

      if (env.human_reasons && env.human_reasons.length) {
        const ul = el('ul', 'bullet-list');
        env.human_reasons.forEach((r) => ul.appendChild(el('li', '', String(r))));
        host.appendChild(card('需人工介入原因', ul));
      }

      const list = el('div', 'list');
      const rows = env.rows || [];
      if (!rows.length) {
        list.appendChild(emptyState('✓', '计划里没有待提交作业', '指定课程下没有符合条件的作业。'));
      } else {
        for (const r of rows) {
          const item = el('div', 'list-row');
          const ok = r.state === 'planned';
          item.appendChild(statusDot(ok ? 'ok' : (r.state === 'needs_human' ? 'warn' : 'danger')));
          const main = el('div', 'list-main');
          const tl = el('div', 'list-title-line');
          tl.appendChild(el('span', 'list-title', r.title || r.assignment_id));
          tl.appendChild(pill(r.state_label || r.state, ok ? 'ok' : 'warn'));
          const meta = el('div', 'list-meta');
          if (r.course) { meta.appendChild(el('span', '', r.course)); }
          meta.appendChild(el('span', '', `${r.question_count || 0} 题`));
          if (r.reason) { meta.appendChild(el('span', '', r.reason)); }
          append(main, tl, meta);

          const side = el('div', 'list-side');
          if (ok && digest) {
            side.appendChild(safeActionBtn('复核并提交', '确认提交', 'btn-primary btn-sm', async () => {
              const res = await client.pincoSubmitReviewed(r.assignment_id, digest, course);
              toast(res.submitted ? '品课提交并回读校验完成' : '已返回提交结果', res.submitted ? 'ok' : '');
              if (onRefresh) { onRefresh(); }
              loadPlan();
            }));
          } else {
            side.appendChild(el('span', 'small muted', r.state === 'needs_human' ? '需人工处理' : '不可提交'));
          }
          append(item, main, side);
          list.appendChild(item);
        }
      }
      host.appendChild(card('逐项复核（提交会校验摘要一致性）', list, { flush: true }));
    } catch (e) {
      clear(host);
      host.appendChild(el('div', 'alert alert-danger', e.message || '生成计划失败'));
    }
  }

  const foot = el('div', 'row-between btn-block');
  foot.appendChild(btn('重新生成计划', 'btn-soft btn-sm', loadPlan));
  foot.appendChild(btn('关闭', 'btn-sm', closeDrawer));

  openDrawer({
    eyebrow: '希沃品课 · 计划复核提交',
    title: '提交计划（人工复核）',
    sub: course ? `课程筛选：${course}` : '全部课程',
    body,
    foot,
  });
  loadPlan();
}

/* ================================================================ 平台日志 & 兜底动作 */

export function openPlatformLogsDrawer({ client, platName, platLabel }) {
  const host = el('div', 'stack-sm');
  const load = async () => {
    clear(host);
    host.appendChild(skeleton(4));
    try {
      const res = await client.getPlatformLogs(platName, 200);
      clear(host);
      host.appendChild(logView((res && res.logs) || []));
    } catch (e) {
      clear(host);
      host.appendChild(el('div', 'alert alert-danger', e.message || '读取日志失败'));
    }
  };
  const foot = el('div', 'row-between btn-block');
  foot.appendChild(btn('刷新日志', 'btn-soft btn-sm', load));
  foot.appendChild(btn('关闭', 'btn-sm', closeDrawer));
  openDrawer({ eyebrow: '平台运行留痕', title: `${platLabel} · 平台日志`, sub: '最近 200 条执行记录', body: host, foot });
  load();
}

export function openExtraActionsDrawer({ client, platName, platLabel, actions }) {
  const hiddenBuiltins = new Set(['courses', 'assignments', 'detail', 'attendance', 'sign', 'signin', 'study', 'duration']);
  const extras = (actions || []).filter((a) => !hiddenBuiltins.has(a.name));

  const body = el('div', 'stack-md');
  if (!extras.length) {
    body.appendChild(emptyState('✓', '所有常用能力均已集成到工作区', '该平台没有额外的独立兜底动作。'));
    openDrawer({ eyebrow: platLabel, title: '更多平台动作', body });
    return;
  }

  const sel = el('select', 'select');
  extras.forEach((a) => {
    const isMut = !!(a.mutates || a.write);
    const opt = el('option', '', `${a.label || a.name}${isMut ? '（写操作）' : ''}`);
    opt.value = a.name;
    sel.appendChild(opt);
  });
  body.appendChild(field('选择动作', sel));

  const formHost = el('div', 'stack-sm');
  const outHost = el('div', 'stack-sm');
  append(body, formHost, outHost);

  function renderSelected() {
    clear(formHost); clear(outHost);
    const spec = extras.find((a) => a.name === sel.value) || extras[0];
    if (!spec) { return; }
    if (spec.description) { formHost.appendChild(el('div', 'alert', spec.description)); }
    const inputs = {};
    for (const p of (spec.params || [])) {
      const inp = el('input', 'input mono');
      inp.placeholder = p.placeholder || p.default || '';
      inputs[p.name] = inp;
      formHost.appendChild(field(`${p.label || p.name}${p.required ? ' *' : ''}`, inp, p.hint || ''));
    }
    const run = async (triggerBtn) => {
      const payload = {};
      for (const [k, node] of Object.entries(inputs)) {
        if (node.value.trim()) { payload[k] = node.value.trim(); }
      }
      if (triggerBtn) { triggerBtn.disabled = true; }
      clear(outHost); outHost.appendChild(skeleton(3));
      try {
        const res = await client.runAction(platName, spec.name, payload);
        clear(outHost);
        outHost.appendChild(renderEnvelope(res));
      } catch (e) {
        clear(outHost);
        outHost.appendChild(el('div', 'alert alert-danger', e.message || '执行失败'));
      } finally {
        if (triggerBtn) { triggerBtn.disabled = false; }
      }
    };
    const isMut = !!(spec.mutates || spec.write);
    if (isMut) {
      formHost.appendChild(safeActionBtn(`执行 ${spec.label || spec.name}`, '确认执行', 'btn-danger btn-sm', () => run(null)));
    } else {
      const runBtn = btn(`执行 ${spec.label || spec.name}`, 'btn-primary btn-sm', () => run(runBtn));
      formHost.appendChild(runBtn);
    }
  }
  sel.addEventListener('change', renderSelected);
  renderSelected();

  openDrawer({
    eyebrow: `${platLabel} · 扩展动作`,
    title: '更多平台动作',
    sub: '适配器声明的其他独立接口',
    body,
  });
}
