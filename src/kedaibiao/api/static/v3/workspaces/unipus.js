/* U校园 AI 版（unipus）动态前端工作区模块：教材树 + 刷课 / 刷时长 + 一键统计全清 */

import {
  el, clear, append, btn, safeActionBtn, pill, statusDot, progressBar,
  card, emptyState, skeleton, field, kvList, renderTable, toast,
  openDrawer, closeDrawer,
} from '../components.js?v=25';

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
  let mode = initialMode === 'duration' ? 'duration' : 'submit';
  let currentScope = 'required';
  let treeState = { loading: true, data: null, error: '' };
  const body = el('div', 'stack-md');
  const acctDisplay = account ? (account.label || account.username || `账号 #${account.id}`) : '';
  const llmReady = !!(llm && llm.enabled);
  const llmModelName = llm && llm.model ? String(llm.model) : '';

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

  const seg = el('div', 'segmented');
  const m1 = el('button', 'seg-btn', '刷未完成任务点'); m1.type = 'button';
  const m2 = el('button', 'seg-btn', '刷学习时长'); m2.type = 'button';
  append(seg, m1, m2);
  body.appendChild(seg);

  const formHost = el('div', 'stack-sm');
  body.appendChild(formHost);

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

export default {
  id: 'unipus',
  label: 'U校园 AI 版',
  openUnipusBrushDrawer,
  openUnipusAccountPendingDrawer,
  drawers: {
    brush: openUnipusBrushDrawer,
    pending: openUnipusAccountPendingDrawer,
  },
};
