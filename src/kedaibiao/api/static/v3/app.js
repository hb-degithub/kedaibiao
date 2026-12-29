/* 课代表 kedaibiao · v3 控制台主应用
 *
 * 5 个清晰的核心分区：
 *   1. 工作台 (hub)       —— 6 大平台状态卡片、账号状态、快捷入口、活跃任务
 *   2. 平台工作区 (plat)  —— 待办与作业 | 课程与刷课 | 考勤签到 + 各平台专属抽屉工作区
 *   3. 任务与记录 (jobs)  —— 后台任务 | 运行记录 | 提交记录 | 跨平台统计
 *   4. 题库 (bank)        —— 题库指标、来源/平台分布、条目检索
 *   5. 账号与设置 (settings) —— 平台账号（智能向导）| 大模型配置 | 系统与定时任务 | 用户管理(超管)
 */

import { ConsoleClient } from './api.js?v=37';
import {
  $, el, clear, append, btn, safeActionBtn, pill, statusDot,
  progressBar, widthClass, renderBars, card, emptyState, skeleton, field,
  kvList, renderTable, renderEnvelope, logView, renderLogsInto, toast,
  openDrawer, closeDrawer, initDrawerEvents, openAccountWizard,
} from './components.js?v=25';
import { renderModulesPanel } from './modules_panel.js?v=26';
import {
  openSubmitFlowDrawer,
  openBatchSubmitDrawer,
  openPlatformLogsDrawer,
  openExtraActionsDrawer,
} from './workspaces.js?v=29';
import { syncModuleMeta, loadWorkspace, isModuleDisabled } from './workspaces/registry.js?v=29';

const client = new ConsoleClient();

const state = {
  route: { view: 'hub', platform: null, tab: 'assignments', courseFilter: '' },
  user: null,
  isSuper: false,
  users: [],
  platforms: [],
  accounts: [],
  jobs: [],
  overview: null,
  doneOverrides: {},
  filters: {
    search: '',
    onlyPending: false,
    sort: 'pending_first',
    withState: false,
    bankSearch: '',
    bankPlatform: '',
    acctSearch: '',
    acctPlatform: '',
    acctGroupBy: 'platform', // 'platform' | 'user' | 'flat'
    jobAccount: '',
  },
  syncingAccounts: new Set(),
  switchingAccount: false,
  bulkSync: { active: false, done: 0, total: 0, current: '', cancel: false },
  activeJobId: null,
  dockDismissed: false,
  pollTimer: null,
  theme: 'dark',
  seq: 0,
};

/* ================================================================ 辅助 */

function platformOf(name) {
  return state.platforms.find((p) => p.name === name) || null;
}

function platformLabel(name) {
  const p = platformOf(name);
  return p ? (p.display_name || p.name) : (name || '全部平台');
}

function accountsOf(platform) {
  return state.accounts.filter((a) => a.platform === platform);
}

function activeAccountOf(platform) {
  const list = accountsOf(platform);
  return list.find((a) => a.is_active) || list[0] || null;
}

function runningJobs() {
  return state.jobs.filter((j) => j.status === 'running');
}

function runningJobsOfPlatform(platform) {
  return state.jobs.filter((j) => j.status === 'running' && j.platform === platform);
}

function runningJobOfAccount(accountId) {
  if (accountId == null) { return null; }
  return state.jobs.find((j) => j.status === 'running' && j.account_id === accountId) || null;
}

/**
 * 统一的多账号切换入口：
 *   - 防止双击并发切换；
 *   - 立即在本地同步 is_active 状态，不闪烁、不中断其他账号正在跑的后台任务；
 *   - 只清理目标平台的课程/作业缓存，并重置旧账号遗留的 courseFilter；
 *   - 支持直接切完后跳转到平台工作区或留在当前页刷新。
 */
async function switchPlatformAccount(accountId, { navigateTo = null, silent = false } = {}) {
  const id = Number(accountId);
  const target = state.accounts.find((a) => a.id === id);
  if (!target || state.switchingAccount) { return false; }

  const prevActive = activeAccountOf(target.platform);
  const prevRunning = prevActive ? runningJobOfAccount(prevActive.id) : null;
  if (target.is_active && !navigateTo) { return true; }

  state.switchingAccount = true;
  try {
    if (!target.is_active) {
      const updated = await client.activateAccount(id);
      const ownerId = updated?.owner_id ?? target.owner_id;
      for (const a of state.accounts) {
        if (a.platform === target.platform && a.owner_id === ownerId) {
          a.is_active = a.id === id;
        }
      }
      if (updated) {
        const idx = state.accounts.findIndex((a) => a.id === id);
        if (idx >= 0) { state.accounts[idx] = { ...state.accounts[idx], ...updated, is_active: true }; }
      }
      const platObj = platformOf(target.platform);
      if (platObj) { platObj.has_credentials = true; }
      client.clearCache(target.platform);
      if (state.route.view === 'platform' && state.route.platform === target.platform) {
        state.route.courseFilter = '';
      }
      if (!silent) {
        const name = target.label || target.username || `账号 #${id}`;
        const bgNote = prevRunning
          ? `（${prevActive.label || prevActive.username} 的后台任务继续并行运行）`
          : '';
        toast(`已切换 ${platformLabel(target.platform)} 当前账号为「${name}」${bgNote}`, 'ok');
      }
    }
    if (navigateTo) {
      renderShell();
      navigate(navigateTo.view, navigateTo.opts || {});
    } else {
      renderShell();
      renderCurrentView();
    }
    return true;
  } catch (e) {
    toast((e && e.message) || '切换账号失败', 'danger');
    return false;
  } finally {
    state.switchingAccount = false;
  }
}

function formatStudySeconds(sec) {
  if (sec == null || !Number.isFinite(Number(sec))) { return ''; }
  const total = Math.max(0, Math.round(Number(sec)));
  if (total === 0) { return '0 秒'; }
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) { return m > 0 ? `${h} 小时 ${m} 分` : `${h} 小时`; }
  if (m > 0) { return s > 0 ? `${m} 分 ${s} 秒` : `${m} 分`; }
  return `${s} 秒`;
}

function accountProgressCaption(p) {
  if (!p || !p.ok) { return null; }
  if (p.points_total > 0) {
    const pct = p.progress_pct != null ? p.progress_pct : Math.round((p.points_done / p.points_total) * 100);
    return {
      pct,
      label: `总体${p.points_label || '任务'}进度`,
      caption: `${p.points_done}/${p.points_total} (${pct}%)`,
    };
  }
  if (p.assignment_total > 0) {
    const pct = p.progress_pct != null ? p.progress_pct : Math.round((p.assignment_done / p.assignment_total) * 100);
    return {
      pct,
      label: '作业 / 考试完成度',
      caption: `${p.assignment_done}/${p.assignment_total} 项 (${pct}%)`,
    };
  }
  if (p.progress_pct != null) {
    return { pct: p.progress_pct, label: '总体完成度', caption: `${p.progress_pct}%` };
  }
  return null;
}

function isDoneState(s) {
  return /已完成|已提交|已交卷|已结束/.test(String(s || ''));
}

function isExpiredState(s) {
  return /已过期|已截止/.test(String(s || ''));
}

function stateTone(s) {
  if (isDoneState(s)) { return 'ok'; }
  if (isExpiredState(s)) { return 'danger'; }
  if (/未完成|进行中|待/.test(String(s || ''))) { return 'warn'; }
  return '';
}

function formatScoreLabel(raw) {
  const s = String(raw || '').trim();
  if (!s || s === '—') { return ''; }
  if (/^\d+(?:\.\d+)?$/.test(s)) { return `${s} 分`; }
  return s;
}

function isNumericScore(raw) {
  const s = String(raw || '').trim();
  return /^\d+(?:\.\d+)?(?:\s*\/\s*\d+(?:\.\d+)?)?\s*分?$/.test(s);
}

function primaryActionMeta(platName, item) {
  const st = state.doneOverrides[`${platName}|${item.id}`] ? '已完成' : item.state;
  const done = isDoneState(st);
  if (isExpiredState(st)) {
    return { label: '已截止', cls: 'btn-ghost btn-sm', kind: 'disabled' };
  }
  switch (platName) {
    case 'itest':
      if (done) {
        return { label: '查看详情', cls: 'btn-ghost btn-sm', kind: 'inspect' };
      }
      return {
        label: '一键作答',
        cls: 'btn-primary btn-sm',
        kind: 'itest',
      };
    case 'pigai':
      return {
        label: done ? '继续提分' : '开始提分',
        cls: done ? 'btn-soft btn-sm' : 'btn-primary btn-sm',
        kind: 'pigai',
      };
    case 'pinco':
      return {
        label: '复核并提交',
        cls: done ? 'btn-soft btn-sm' : 'btn-primary btn-sm',
        kind: 'pinco',
      };
    case 'chaoxing':
      if (done && !item.retake) {
        return { label: '查看详情', cls: 'btn-ghost btn-sm', kind: 'inspect' };
      }
      return {
        label: item.retake && done ? '重考' : (String(item.id).startsWith('quiz:') ? '做测验' : '做考试'),
        cls: 'btn-primary btn-sm',
        kind: 'chaoxing',
      };
    default: {
      const caps = platformOf(platName)?.capabilities || {};
      if (caps.submit === false) {
        return { label: '查看详情', cls: 'btn-ghost btn-sm', kind: 'inspect' };
      }
      return {
        label: done ? '重新预览' : '预览并提交',
        cls: done ? 'btn-soft btn-sm' : 'btn-primary btn-sm',
        kind: 'submit',
      };
    }
  }
}

/* ================================================================ 主题 & 路由 */

function applyTheme(theme) {
  state.theme = theme === 'light' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', state.theme);
  try { localStorage.setItem('kdb.theme', state.theme); } catch { /* ignore */ }
  const b = $('theme-toggle-btn');
  if (b) { b.textContent = state.theme === 'light' ? '☾' : '☀'; }
}

function navigate(view, { platform = null, tab = '', courseFilter = '' } = {}) {
  const defaultTab = view === 'platform' ? 'assignments'
    : (view === 'settings' ? 'accounts' : (view === 'jobs' ? 'active' : ''));
  const resolvedTab = tab || defaultTab;
  state.route = { view, platform, tab: resolvedTab, courseFilter };
  let hash = `#/${view}`;
  if (view === 'platform' && platform) {
    hash = `#/platform/${encodeURIComponent(platform)}/${encodeURIComponent(resolvedTab)}`;
    if (courseFilter) { hash += `?course=${encodeURIComponent(courseFilter)}`; }
  } else if ((view === 'settings' || view === 'jobs') && resolvedTab) {
    hash = `#/${view}/${encodeURIComponent(resolvedTab)}`;
  }
  if (location.hash !== hash) {
    history.replaceState(null, '', hash);
  }
  closeMobileSidebar();
  renderShell();
  renderCurrentView();
}

function parseHash() {
  const raw = String(location.hash || '').replace(/^#\/?/, '');
  if (!raw) { return { view: 'hub', platform: null, tab: '', courseFilter: '' }; }
  const [pathPart, queryPart] = raw.split('?');
  const parts = pathPart.split('/').filter(Boolean);
  const params = new URLSearchParams(queryPart || '');
  if (parts[0] === 'platform' && parts[1]) {
    return {
      view: 'platform',
      platform: decodeURIComponent(parts[1]),
      tab: parts[2] ? decodeURIComponent(parts[2]) : 'assignments',
      courseFilter: params.get('course') || '',
    };
  }
  if (parts[0] === 'settings') {
    return { view: 'settings', platform: null, tab: parts[1] || 'accounts', courseFilter: '' };
  }
  if (parts[0] === 'jobs') {
    return { view: 'jobs', platform: null, tab: parts[1] || 'active', courseFilter: '' };
  }
  if (parts[0] === 'bank' || parts[0] === 'hub' || parts[0] === 'accounts' || parts[0] === 'wjx') {
    return { view: parts[0], platform: null, tab: '', courseFilter: '' };
  }
  return { view: 'hub', platform: null, tab: '', courseFilter: '' };
}

/* ================================================================ 侧栏与顶栏 */

function renderShell() {
  // 超管数据归属筛选
  const ownerSel = $('owner-scope-sel');
  if (ownerSel) {
    if (state.isSuper && state.users.length > 1) {
      ownerSel.hidden = false;
      clear(ownerSel);
      const optAll = el('option', '', '归属：全部用户');
      optAll.value = '';
      ownerSel.appendChild(optAll);
      for (const u of state.users) {
        const opt = el('option', '', `归属：${u.username}`);
        opt.value = String(u.id);
        if (String(client.ownerId ?? '') === String(u.id)) { opt.selected = true; }
        ownerSel.appendChild(opt);
      }
    } else {
      ownerSel.hidden = true;
    }
  }

  const uname = state.user?.username || '—';
  $('user-name').textContent = uname;
  $('user-avatar').textContent = uname.slice(0, 1).toUpperCase();

  const nav = $('nav-primary');
  clear(nav);
  const runningCount = state.jobs.filter((j) => j.status === 'running').length;
  const primaryItems = [
    { id: 'hub', ico: '⌂', label: '工作台' },
    { id: 'accounts', ico: '◉', label: '多账号', badge: state.accounts.length ? String(state.accounts.length) : '' },
    { id: 'jobs', ico: '⚡', label: '任务与记录', badge: runningCount ? String(runningCount) : '' },
    { id: 'bank', ico: '▤', label: '题库', badge: state.overview?.bank?.total ? String(state.overview.bank.total) : '' },
    { id: 'settings', ico: '⚙', label: '设置' },
  ];

  for (const item of primaryItems) {
    const b = el('button', `nav-item ${state.route.view === item.id ? 'active' : ''}`);
    b.type = 'button';
    append(b, el('span', 'nav-ico', item.ico), el('span', '', item.label));
    if (item.badge) {
      b.appendChild(el('span', `nav-badge ${item.id === 'jobs' && runningCount ? 'accent' : ''}`, item.badge));
    }
    b.addEventListener('click', () => navigate(item.id));
    nav.appendChild(b);
  }

  const pNav = $('nav-platforms');
  clear(pNav);
  for (const p of state.platforms) {
    const acct = activeAccountOf(p.name);
    const expired = acct && acct.last_login_ok === false;
    const ok = p.has_credentials && !expired;
    const platRunning = runningJobsOfPlatform(p.name);
    const active = state.route.view === 'platform' && state.route.platform === p.name;
    const item = el('button', `plat-nav-item ${active ? 'active' : ''}`);
    item.type = 'button';
    append(
      item,
      statusDot(platRunning.length ? 'pulse' : (ok ? 'ok' : (expired ? 'danger' : ''))),
      el('span', 'truncate', p.display_name || p.name),
    );
    if (platRunning.length) {
      item.appendChild(el('span', 'plat-nav-running', `${platRunning.length} 运行中`));
    } else if (expired) {
      item.appendChild(el('span', 'plat-nav-pending', '过期'));
    }
    item.addEventListener('click', () => navigate('platform', { platform: p.name, tab: 'assignments' }));
    pNav.appendChild(item);
  }

  // 平台列表下方附加「问卷星」独立工具入口（免账号、按链接解析并支持人工接管）
  const wjxRunning = runningJobsOfPlatform('wjx');
  const wjxActive = state.route.view === 'wjx';
  const wjxItem = el('button', `plat-nav-item ${wjxActive ? 'active' : ''}`);
  wjxItem.type = 'button';
  append(
    wjxItem,
    statusDot(wjxRunning.length ? 'pulse' : 'ok'),
    el('span', 'truncate', '问卷星'),
  );
  if (wjxRunning.length) {
    wjxItem.appendChild(el('span', 'plat-nav-running', `${wjxRunning.length} 运行中`));
  }
  wjxItem.addEventListener('click', () => navigate('wjx'));
  pNav.appendChild(wjxItem);

  // 东软教务系统（成绩 / GPA / 课表 / 考试，支持企业微信扫码或账号密码登录）
  const jwActive = state.route.view === 'platform' && state.route.platform === 'neusoft' && state.route.tab === 'jw';
  const jwItem = el('button', `plat-nav-item ${jwActive ? 'active' : ''}`);
  jwItem.type = 'button';
  append(jwItem, statusDot('ok'), el('span', 'truncate', '东软教务成绩'));
  jwItem.addEventListener('click', () => navigate('platform', { platform: 'neusoft', tab: 'jw' }));
  pNav.appendChild(jwItem);

  const xkActive = state.route.view === 'platform' && state.route.platform === 'neusoft' && state.route.tab === 'xk';
  const xkItem = el('button', `plat-nav-item ${xkActive ? 'active' : ''}`);
  xkItem.type = 'button';
  append(xkItem, statusDot('ok'), el('span', 'truncate', '东软选课助手'));
  xkItem.addEventListener('click', () => navigate('platform', { platform: 'neusoft', tab: 'xk' }));
  pNav.appendChild(xkItem);

  const bc = $('topbar-breadcrumb');
  clear(bc);
  const titleMap = { hub: '工作台', accounts: '多账号管理', jobs: '任务与记录', bank: '题库', settings: '设置', wjx: '问卷星' };
  if (state.route.view === 'platform') {
    const tabMap = { assignments: '待办与作业', courses: '课程与刷课', attendance: '考勤签到', jw: '教务成绩与课表', xk: '选课助手' };
    append(
      bc,
      el('span', '', platformLabel(state.route.platform)),
      el('span', 'breadcrumb-sep', '/'),
      el('span', 'muted', tabMap[state.route.tab] || '待办与作业'),
    );
  } else {
    bc.appendChild(el('span', '', titleMap[state.route.view] || '工作台'));
  }

  renderJobDock();
}

/* ================================================================ 全局浮动任务条 */

function isJobSuccess(status) {
  return status === 'succeeded' || status === 'done';
}

function isJobStopped(status) {
  return status === 'cancelled' || status === 'stopped';
}

function jobStatusText(status) {
  if (status === 'running') { return '运行中'; }
  if (isJobSuccess(status)) { return '已完成'; }
  if (isJobStopped(status)) { return '已停止'; }
  if (status === 'failed') { return '失败'; }
  return status || '未知';
}

function jobStatusTone(status) {
  if (status === 'running') { return 'accent'; }
  if (isJobSuccess(status)) { return 'ok'; }
  if (isJobStopped(status)) { return 'warn'; }
  return 'danger';
}

function formatClockSec(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${String(m).padStart(2, '0')}:${String(rem).padStart(2, '0')}`;
}

function latestJobLogText(job) {
  const logs = job && Array.isArray(job.logs) ? job.logs : [];
  if (!logs.length) { return ''; }
  const last = logs[logs.length - 1];
  return (last && last.text) ? String(last.text) : '';
}

function computeJobProgress(job) {
  if (!job) { return 0; }
  if (typeof job.progress === 'number' && Number.isFinite(job.progress)) {
    return Math.max(0, Math.min(100, Math.round(job.progress)));
  }
  const c = job.counts || {};
  if (c.total_seconds > 0 && typeof c.elapsed_seconds === 'number') {
    return Math.max(0, Math.min(100, Math.round((c.elapsed_seconds / c.total_seconds) * 100)));
  }
  if (isJobSuccess(job.status)) { return 100; }
  return job.status === 'running' ? 5 : 100;
}

function renderJobDock() {
  const dock = $('job-dock');
  const tabsEl = $('job-dock-tabs');
  const activeList = runningJobs();
  let job = state.jobs.find((j) => j.job_id === state.activeJobId);
  if (!job || (job.status !== 'running' && activeList.length && state.dockDismissed)) {
    job = activeList[0] || job;
  }
  if (!job) {
    job = activeList[0] || null;
  }

  if (!job || (job.status !== 'running' && !activeList.length && state.dockDismissed)) {
    dock.hidden = true;
    if (tabsEl) { tabsEl.hidden = true; }
    return;
  }
  if (job.status !== 'running' && activeList.length && state.dockDismissed) {
    job = activeList[0];
  }
  state.activeJobId = job.job_id;

  dock.hidden = false;
  // 多账号并行跑时，顶部展开可点击的并发任务切换条
  if (tabsEl) {
    if (activeList.length > 1) {
      tabsEl.hidden = false;
      clear(tabsEl);
      for (const r of activeList) {
        const rPct = computeJobProgress(r);
        const label = r.account_label || platformLabel(r.platform);
        const chip = el('button', `job-dock-chip ${r.job_id === job.job_id ? 'active' : ''}`.trim());
        chip.type = 'button';
        append(
          chip,
          statusDot('pulse'),
          el('span', '', label),
          el('span', 'job-dock-chip-meta mono', `${rPct}%`),
        );
        chip.addEventListener('click', () => {
          state.activeJobId = r.job_id;
          state.dockDismissed = false;
          renderJobDock();
        });
        tabsEl.appendChild(chip);
      }
      const allLink = btn(`全部并行 (${activeList.length})`, 'btn-ghost btn-sm job-dock-tabs-count', () => navigate('jobs', { tab: 'active' }));
      tabsEl.appendChild(allLink);
    } else {
      tabsEl.hidden = true;
      clear(tabsEl);
    }
  }

  const running = job.status === 'running';
  const ok = isJobSuccess(job.status);
  const stopped = isJobStopped(job.status);
  $('job-dock-dot').className = `status-dot ${running ? 'pulse' : (ok ? 'ok' : (stopped ? 'warn' : 'danger'))}`;
  const acctSuffix = job.account_label ? ` · ${job.account_label}` : '';
  const pct = computeJobProgress(job);
  const pctSuffix = running ? ` · ${pct}%` : '';
  $('job-dock-title').textContent = `${job.title || `${platformLabel(job.platform)} 后台任务`}${acctSuffix}${pctSuffix}`;
  $('job-dock-sub').textContent = job.summary || latestJobLogText(job) || (running ? '正在执行…' : jobStatusText(job.status));
  const fill = $('job-dock-fill');
  fill.className = `progress-fill ${widthClass(pct)} ${ok ? 'ok' : (job.status === 'failed' ? 'danger' : (stopped ? 'warn' : ''))}`.trim();

  $('job-dock-stop').hidden = !running;
  $('job-dock-close').hidden = running;
}

function trackJob(job) {
  if (!job || !job.job_id) { return; }
  state.activeJobId = job.job_id;
  state.dockDismissed = false;
  const idx = state.jobs.findIndex((j) => j.job_id === job.job_id);
  if (idx >= 0) { state.jobs[idx] = job; } else { state.jobs.unshift(job); }
  renderShell();
  startJobPolling();
}

let activePageAbort = null;

function resetPageAbort() {
  if (activePageAbort) {
    try { activePageAbort.abort(); } catch { /* ignore */ }
  }
  activePageAbort = new AbortController();
  return activePageAbort.signal;
}

function stopAllBackgroundPolling() {
  if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
  activeJobDrawerSync = null;
}

let activeJobDrawerSync = null;

let _lastLiveSyncAt = 0;
let _liveSyncInFlight = null;

async function syncLiveState({ force = false, rerenderCurrent = false } = {}) {
  const now = Date.now();
  if (!force && now - _lastLiveSyncAt < 1500) { return; }
  if (_liveSyncInFlight) { return _liveSyncInFlight; }
  _lastLiveSyncAt = now;
  const startSeq = state.seq;
  _liveSyncInFlight = (async () => {
    try {
      const [ovRes, jobRes, acctRes] = await Promise.all([
        client.get('/api/overview').catch(() => null),
        client.get('/api/jobs').catch(() => null),
        client.get('/api/accounts').catch(() => null),
      ]);
      if (ovRes) { state.overview = ovRes; }
      if (jobRes && Array.isArray(jobRes.jobs)) { state.jobs = jobRes.jobs; }
      if (acctRes && Array.isArray(acctRes.accounts)) { state.accounts = acctRes.accounts; }
      renderShell();
      if (rerenderCurrent && state.seq === startSeq) {
        const view = state.route.view;
        if (view === 'hub') {
          paintHubView($('main-content'));
        } else if (view === 'accounts') {
          renderAccountsView($('main-content'));
        } else if (view === 'jobs' || view === 'bank') {
          renderCurrentView();
        }
      } else if (state.seq === startSeq && state.route.view === 'hub') {
        paintHubView($('main-content'));
      } else if (state.seq === startSeq && state.route.view === 'jobs' && state.route.tab === 'active') {
        refreshActiveJobsListDom();
      }
      if (state.jobs.some((j) => j.status === 'running')) { startJobPolling(); }
    } finally {
      _liveSyncInFlight = null;
    }
  })();
  return _liveSyncInFlight;
}

function formatActivitySub(act) {
  const parts = [`成功 ${act.succeeded ?? 0}`, `失败 ${act.failed ?? 0}`];
  if (act.skipped) { parts.push(`跳过 ${act.skipped}`); }
  if (act.cancelled) { parts.push(`取消 ${act.cancelled}`); }
  if (act.submissions) { parts.push(`提交 ${act.submissions}`); }
  return parts.join(' · ');
}

function startJobPolling() {
  if (state.pollTimer) { return; }
  state.pollTimer = setInterval(async () => {
    const running = state.jobs.filter((j) => j.status === 'running');
    if (!running.length) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
      return;
    }
    let anyFinished = false;
    const finishedPlatforms = new Set();
    for (const r of running) {
      try {
        const fresh = await client.getJob(r.job_id);
        Object.assign(r, fresh);
        if (fresh.status !== 'running') {
          anyFinished = true;
          if (r.platform) { finishedPlatforms.add(r.platform); }
          const tone = isJobSuccess(fresh.status) ? 'ok' : (isJobStopped(fresh.status) ? 'warn' : 'danger');
          toast(`${r.title || r.job_id}：${fresh.summary || jobStatusText(fresh.status)}`, tone);
        }
      } catch { /* ignore transient */ }
    }
    // 轮询期间只做局部更新（底部任务条、日志抽屉、任务列表容器、多账号卡片运行条），绝不重建顶栏下拉框或整页 DOM
    renderJobDock();
    if (anyFinished) {
      for (const pf of finishedPlatforms) { client.clearCache(pf); }
      renderShell();
      syncLiveState({ force: true, rerenderCurrent: true });
    }
    if (activeJobDrawerSync) { activeJobDrawerSync(); }
    refreshActiveJobsListDom();
    refreshAccountRunningHostsDom();
  }, 900);
}

function renderAccountRunningSlot(host, accountId) {
  const runningJob = runningJobOfAccount(accountId);
  clear(host);
  if (!runningJob) {
    host.hidden = true;
    return;
  }
  host.hidden = false;
  const pct = computeJobProgress(runningJob);
  const box = el('div', 'acct-running-live');
  const head = el('div', 'acct-running-live-head');
  const titleText = `⚡ ${runningJob.title || runningJob.job_id} · ${pct}%`;
  head.appendChild(el('span', 'small', titleText));
  const acts = el('div', 'row');
  acts.appendChild(btn('看日志', 'btn-soft btn-sm', () => openJobLogDrawer(runningJob)));
  acts.appendChild(btn('停止', 'btn-danger-ghost btn-sm', async () => {
    await client.cancelJob(runningJob.job_id).catch((e) => toast((e && e.message) || '停止失败', 'danger'));
    toast('已发送停止指令');
  }));
  head.appendChild(acts);
  box.appendChild(head);
  if (runningJob.summary) {
    box.appendChild(el('div', 'small muted', runningJob.summary));
  }
  box.appendChild(progressBar(pct));
  host.appendChild(box);
}

function refreshAccountRunningHostsDom() {
  const nodes = document.querySelectorAll('[data-acct-running-host]');
  for (const host of nodes) {
    const acctId = Number(host.dataset.acctRunningHost);
    if (Number.isFinite(acctId)) { renderAccountRunningSlot(host, acctId); }
  }
}

function filteredJobsList() {
  const filterKey = state.filters.jobAccount || '';
  if (!filterKey) { return state.jobs; }
  return state.jobs.filter((j) => String(j.account_id || '') === filterKey || (j.account_label || '') === filterKey);
}

function refreshActiveJobsListDom() {
  const jobsContainer = document.querySelector('[data-active-jobs-list]');
  if (!jobsContainer) { return; }
  const rows = filteredJobsList();
  clear(jobsContainer);
  if (!rows.length) {
    jobsContainer.appendChild(emptyState(
      '⚡',
      state.jobs.length ? '该账号暂无后台任务' : '暂无后台任务',
      state.jobs.length
        ? '试试切回「全部账号」查看其他正在并发运行的后台任务。'
        : '从平台工作区发起刷课、批量提交或 iTEST 自动化后，会在这里实时显示。',
    ));
  } else {
    rows.forEach((j) => jobsContainer.appendChild(buildJobRow(j)));
  }
}

function openJobLogDrawer(job) {
  const jobId = job.job_id;
  const body = el('div', 'stack-md');
  const parallelHost = el('div', 'job-drawer-switcher');
  parallelHost.hidden = true;
  const statusRow = el('div', 'row');
  const progressHost = el('div', '');
  const summaryBox = el('div', 'alert');
  const errorBox = el('div', 'alert alert-danger');
  const box = logView([]);
  append(body, parallelHost, statusRow, progressHost, summaryBox, errorBox, box);

  const foot = el('div', 'row-between btn-block');
  foot.appendChild(el('span', 'small faint mono', `任务号 ${jobId}`));
  const acts = el('div', 'row');
  const stopBtn = btn('停止任务', 'btn-danger-ghost btn-sm', async () => {
    await client.cancelJob(jobId);
    toast('已发送停止指令');
    const fresh = await client.getJob(jobId).catch(() => null);
    const cur = state.jobs.find((j) => j.job_id === jobId) || job;
    if (fresh) { Object.assign(cur, fresh); }
    renderShell();
    sync();
  });
  acts.appendChild(stopBtn);
  acts.appendChild(btn('关闭', 'btn-sm', closeDrawer));
  foot.appendChild(acts);

  function sync() {
    const cur = state.jobs.find((j) => j.job_id === jobId) || job;
    const running = cur.status === 'running';
    const ok = isJobSuccess(cur.status);
    const titleEl = $('drawer-title');
    if (titleEl && cur.title) { titleEl.textContent = cur.title; }

    // 多个账号并行运行时，抽屉顶部提供一键切换不同账号的实时日志
    const parallel = runningJobs();
    if (parallel.length > 1) {
      parallelHost.hidden = false;
      clear(parallelHost);
      parallelHost.appendChild(el('span', 'small muted', `并行中 (${parallel.length})：`));
      for (const r of parallel) {
        const rPct = computeJobProgress(r);
        const chip = el('button', `job-dock-chip ${r.job_id === jobId ? 'active' : ''}`.trim());
        chip.type = 'button';
        append(
          chip,
          statusDot('pulse'),
          el('span', '', r.account_label || platformLabel(r.platform)),
          el('span', 'job-dock-chip-meta mono', `${rPct}%`),
        );
        if (r.job_id !== jobId) {
          chip.addEventListener('click', () => {
            state.activeJobId = r.job_id;
            renderJobDock();
            openJobLogDrawer(r);
          });
        }
        parallelHost.appendChild(chip);
      }
    } else {
      parallelHost.hidden = true;
    }

    clear(statusRow);
    statusRow.appendChild(pill(jobStatusText(cur.status), jobStatusTone(cur.status)));
    statusRow.appendChild(pill(platformLabel(cur.platform)));
    if (cur.account_label) { statusRow.appendChild(pill(`账号 ${cur.account_label}`, 'accent')); }

    const c = cur.counts || {};
    const isDurationOnly = cur.kind === 'brush' && cur.mode === 'duration';
    const strategy = c.duration_strategy || cur.duration_strategy || (c.rooms > 0 ? 'pool' : 'task');
    if (isDurationOnly || c.total_seconds > 0) {
      if (strategy === 'task') {
        statusRow.appendChild(pill('真实任务模式（计入教材必修）', 'ok'));
        if (c.targets > 0) {
          statusRow.appendChild(pill(`分段 ${c.targets_done || 0}/${c.targets} 组`, 'accent'));
        }
        if (c.total_seconds > 0) {
          statusRow.appendChild(pill(`时长 ${formatClockSec(c.elapsed_seconds || 0)} / ${formatClockSec(c.total_seconds)}`));
        }
        statusRow.appendChild(pill(`已结算 ${c.timed_seconds || 0} 秒`, (c.timed_seconds || 0) > 0 ? 'ok' : ''));
        if (c.verified_seconds > 0) {
          statusRow.appendChild(pill(`门户实增 +${c.verified_seconds} 秒`, 'ok'));
        }
      } else {
        const roomsTotal = c.rooms || c.targets || 0;
        if (roomsTotal > 0) {
          const online = running ? (c.alive_rooms ?? c.rooms_connected ?? 0) : (c.rooms_connected ?? 0);
          statusRow.appendChild(pill(running ? `在线房间 ${online}/${roomsTotal}` : `连接房间 ${online}/${roomsTotal}`, 'accent'));
        }
        if (c.total_seconds > 0) {
          statusRow.appendChild(pill(`时长 ${formatClockSec(c.elapsed_seconds || 0)} / ${formatClockSec(c.total_seconds)}`));
        }
        statusRow.appendChild(pill(`实时记账 ${c.credited_seconds || 0} 秒`, c.credited_seconds > 0 ? 'ok' : ''));
        if (c.r_set > 0) { statusRow.appendChild(pill(`r_set ${c.r_set} 条`, 'ok')); }
      }
    }
    if (!isDurationOnly && cur.counts) {
      statusRow.appendChild(pill(`提交 ${c.submitted || 0} · 跳过 ${c.skipped || 0} · 失败 ${c.failed || 0}`));
      if (c.credited_seconds && !(c.total_seconds > 0)) {
        statusRow.appendChild(pill(`记账 ${c.credited_seconds} 秒`, 'ok'));
      }
    }

    // 实时进度条（挂时长 / 刷课均展示）
    clear(progressHost);
    const hasProgress = typeof cur.progress === 'number' || c.total_seconds > 0 || cur.kind === 'brush';
    if (hasProgress) {
      const pct = computeJobProgress(cur);
      const caption = c.total_seconds > 0
        ? `${pct}% · ${formatClockSec(c.elapsed_seconds || 0)} / ${formatClockSec(c.total_seconds)}`
        : `${pct}%`;
      progressHost.appendChild(progressBar(pct, {
        label: isDurationOnly ? '刷时长进度' : '执行进度',
        caption,
      }));
    }

    summaryBox.textContent = cur.summary || '';
    summaryBox.className = `alert ${ok ? 'alert-ok' : (isJobStopped(cur.status) ? 'alert-warn' : '')}`.trim();
    summaryBox.hidden = !cur.summary;
    errorBox.textContent = cur.error || '';
    errorBox.hidden = !cur.error;
    renderLogsInto(box, cur.logs || []);
    stopBtn.hidden = !running;
  }

  openDrawer({
    eyebrow: '后台任务日志',
    title: job.title || '任务详情',
    sub: '任务在服务端后台运行，关闭此窗口不会中断执行',
    body,
    foot,
    onClose: () => {
      if (activeJobDrawerSync === sync) { activeJobDrawerSync = null; }
    },
  });
  // 必须在 openDrawer 之后注册 sync，避免上一个抽屉的 onClose 把新回调清空
  activeJobDrawerSync = sync;
  sync();

  // 打开抽屉立即拉一次最新快照，不等下一拍轮询
  client.getJob(jobId).then((fresh) => {
    if (!fresh) { return; }
    const idx = state.jobs.findIndex((j) => j.job_id === jobId);
    if (idx >= 0) { Object.assign(state.jobs[idx], fresh); } else { state.jobs.unshift(fresh); }
    renderJobDock();
    if (activeJobDrawerSync === sync) { sync(); }
    if (fresh.status === 'running') { startJobPolling(); }
  }).catch(() => {});
}

/* ================================================================ 视图 1：工作台 (Hub) */

function renderHubView(root) {
  paintHubView(root);
  syncLiveState();
}

function paintHubView(root) {
  if (!root) { return; }
  clear(root);

  const head = el('div', 'page-header');
  const left = el('div', '');
  append(
    left,
    el('h1', 'page-title', '工作台'),
    el('p', 'page-desc', '一眼看清各平台登录状态，点卡片直接进入作业、刷课或考勤。'),
  );
  const headActs = el('div', 'row');
  headActs.appendChild(btn('多账号进度看板', 'btn-soft', () => navigate('accounts')));
  headActs.appendChild(btn('+ 绑定平台账号', 'btn-primary', () => {
    openAccountWizard({ client, platforms: state.platforms, onSuccess: () => reloadBootstrap() });
  }));
  append(head, left, headActs);
  root.appendChild(head);

  const activeCount = state.platforms.filter((p) => {
    const a = activeAccountOf(p.name);
    return p.has_credentials && (!a || a.last_login_ok !== false);
  }).length;
  const expiredCount = state.accounts.filter((a) => a.is_active && a.last_login_ok === false).length;
  const runningCount = state.jobs.filter((j) => j.status === 'running').length;
  const bank = state.overview?.bank || {};
  const act = state.overview?.activity || state.overview?.runs || {};

  const kpis = el('div', 'kpi-grid');
  [
    { label: '已就绪平台', val: `${activeCount} / ${state.platforms.length}`, sub: expiredCount ? `${expiredCount} 个会话已过期` : '账号状态良好' },
    { label: '进行中任务', val: String(runningCount), sub: runningCount > 1 ? '多账号并发运行中，底部可一键切换' : (runningCount ? '底部任务条可随时查看' : '当前空闲') },
    { label: '题库沉淀', val: String(bank.total ?? '—'), sub: bank.accuracy != null ? `判分准确率 ${(bank.accuracy * 100).toFixed(1)}%` : '每次作答自动入库' },
    { label: '累计执行', val: String(act.total ?? '—'), sub: formatActivitySub(act) },
  ].forEach((k) => {
    const c = el('div', 'kpi-card');
    append(c, el('span', 'kpi-label', k.label), el('span', 'kpi-value mono', k.val), el('span', 'kpi-sub', k.sub));
    kpis.appendChild(c);
  });
  root.appendChild(kpis);

  const platGrid = el('div', 'platform-grid');
  const platHintMap = {
    unipus: '教材任务点标准答案提交 + 教材结构树 + 任务模式学习计时',
    neusoft: '课程资源刷进度、单元测试可编辑计划提交、课堂定位签到',
    chaoxing: '字体混淆解码 + 实时画面答题窗口 + 滑块人工/自动过验',
    itest: '一键取卷 → 听力转写 → AI 作答 → 人工补答 → 核验交卷',
    pigai: '作文评分循环：取分 → 按批注改写 → 提分重交与历史轮次',
    pinco: '计划复核回读提交（防篡改摘要）+ 签到码解析',
  };

  for (const p of state.platforms) {
    const allAccts = accountsOf(p.name);
    const acct = activeAccountOf(p.name);
    const expired = acct && acct.last_login_ok === false;
    const ready = p.has_credentials && !expired;
    const platRunning = runningJobsOfPlatform(p.name);

    const c = el('div', 'plat-card');
    const cHead = el('div', 'plat-card-head');
    const titleWrap = el('div', '');
    const nameRow = el('div', 'row');
    nameRow.appendChild(el('div', 'plat-card-name', p.display_name || p.name));
    if (allAccts.length > 1) { nameRow.appendChild(pill(`${allAccts.length} 个号`, 'accent')); }
    if (platRunning.length) { nameRow.appendChild(pill(`⚡ ${platRunning.length} 运行中`, 'accent')); }
    titleWrap.appendChild(nameRow);
    titleWrap.appendChild(el('div', 'plat-card-acct', acct ? `${acct.label || acct.username} · ${acct.username}` : '尚未绑定账号'));
    const badge = ready ? pill('已就绪', 'ok') : (expired ? pill('会话过期', 'danger') : pill('未绑定', 'warn'));
    append(cHead, titleWrap, badge);

    const summary = el('div', 'plat-card-summary', platHintMap[p.name] || '已接入平台适配器');

    // 多账号快速切换下拉（该平台绑了 ≥2 个号时直接在工作台卡片就能切，切号不中断运行中账号）
    let switcher = null;
    if (allAccts.length > 1) {
      switcher = el('div', 'plat-card-switcher');
      const sel = el('select', 'select select-sm');
      for (const a of allAccts) {
        const cap = accountProgressCaption(a.progress);
        const aRun = runningJobOfAccount(a.id);
        const runTag = aRun ? ` · ⚡${computeJobProgress(aRun)}%` : '';
        const pctTag = !aRun && cap ? ` · ${cap.pct}%` : '';
        const opt = el('option', '', `${a.label || a.username}${runTag}${pctTag}`);
        opt.value = String(a.id);
        if (acct && a.id === acct.id) { opt.selected = true; }
        sel.appendChild(opt);
      }
      sel.addEventListener('change', async () => {
        sel.disabled = true;
        try {
          await switchPlatformAccount(Number(sel.value));
        } finally {
          sel.disabled = false;
        }
      });
      switcher.appendChild(sel);
    }

    // 当前号若已同步过独立进度，卡片内直接展示进度条
    let progWrap = null;
    const progCap = acct && acct.progress && acct.progress.ok ? accountProgressCaption(acct.progress) : null;
    if (progCap) {
      progWrap = el('div', 'plat-card-progress');
      progWrap.appendChild(progressBar(progCap.pct, { label: progCap.label, caption: progCap.caption }));
    }

    const acts = el('div', 'plat-card-actions');
    if (!ready) {
      acts.appendChild(btn(expired ? '原地重登' : '去绑定登录', 'btn-primary btn-sm', () => {
        openAccountWizard({
          client, platforms: state.platforms, defaultPlatform: p.name,
          reloginAccount: expired ? acct : null, onSuccess: () => reloadBootstrap(),
        });
      }));
    } else {
      acts.appendChild(btn('查看作业', 'btn-primary btn-sm', () => navigate('platform', { platform: p.name, tab: 'assignments' })));
      if (p.capabilities?.list_courses !== false) {
        acts.appendChild(btn(p.name === 'unipus' || p.name === 'neusoft' ? '课程 / 刷课' : '课程', 'btn-soft btn-sm',
          () => navigate('platform', { platform: p.name, tab: 'courses' })));
      }
      if (p.name === 'neusoft' || p.name === 'pinco') {
        acts.appendChild(btn('考勤', 'btn-ghost btn-sm', () => navigate('platform', { platform: p.name, tab: 'attendance' })));
      }
    }

    append(c, cHead, summary, switcher, progWrap, acts);
    platGrid.appendChild(c);
  }
  root.appendChild(platGrid);

  const jobList = el('div', 'list');
  if (!state.jobs.length) {
    jobList.appendChild(emptyState('⚡', '暂无后台任务', '发起刷课、批量提交或 iTEST 自动化后，实时进度会显示在这里和底部任务条。'));
  } else {
    state.jobs.slice(0, 4).forEach((j) => jobList.appendChild(buildJobRow(j)));
  }
  root.appendChild(card('最近后台任务', jobList, {
    flush: true,
    aside: btn('查看全部', 'btn-ghost btn-sm', () => navigate('jobs')),
  }));
}

/* ================================================================ 视图 2：统一平台工作区 */

async function renderPlatformView(root, seq) {
  const platName = state.route.platform;
  const plat = platformOf(platName);
  clear(root);

  if (!plat) {
    root.appendChild(emptyState('?', '未找到该平台', '请从左侧选择一个已接入的平台。', [
      btn('回到工作台', 'btn-primary', () => navigate('hub')),
    ]));
    return;
  }

  const actionSpecs = await client.getPlatformActions(platName);
  const actionNames = actionSpecs.map((a) => a.name);
  if (seq !== state.seq) { return; }

  const acct = activeAccountOf(platName);
  const allAccts = accountsOf(platName);
  const expired = acct && acct.last_login_ok === false;
  const platLabel = plat.display_name || platName;

  // 平台头：平台名 + 账号切换 + 专属快捷按钮 + 日志/扩展动作
  const head = el('div', 'page-header');
  const titleBlock = el('div', '');
  const titleRow = el('div', 'row');
  titleRow.appendChild(el('h1', 'page-title', platLabel));
  titleRow.appendChild(expired ? pill('会话过期', 'danger') : (plat.has_credentials ? pill('已连接', 'ok') : pill('未绑定账号', 'warn')));
  titleBlock.appendChild(titleRow);
  titleBlock.appendChild(el('p', 'page-desc', acct ? `当前账号：${acct.label || acct.username} (${acct.username})` : '绑定账号后即可拉取课程与待办作业'));

  const rightActs = el('div', 'row');
  if (allAccts.length > 6) {
    const sel = el('select', 'select select-sm toolbar-select');
    for (const a of allAccts) {
      const cap = accountProgressCaption(a.progress);
      const aRun = runningJobOfAccount(a.id);
      const tag = aRun ? ` ⚡${computeJobProgress(aRun)}%` : (cap ? ` (${cap.pct}%)` : '');
      const opt = el('option', '', `账号：${a.label || a.username}${tag}`);
      opt.value = String(a.id);
      if (a.is_active) { opt.selected = true; }
      sel.appendChild(opt);
    }
    sel.addEventListener('change', async () => {
      sel.disabled = true;
      try {
        await switchPlatformAccount(Number(sel.value));
      } finally {
        sel.disabled = false;
      }
    });
    rightActs.appendChild(sel);
  }
  if (plat.has_credentials && !expired) {
    if (platName === 'unipus') {
      rightActs.appendChild(btn('一键统计 / 全清', 'btn-primary btn-sm', async () => {
        if (isModuleDisabled('unipus')) { toast('U校园模块当前已禁用或正在排水', 'danger'); return; }
        const mod = await loadWorkspace('unipus');
        mod.openUnipusAccountPendingDrawer({
          client, platLabel, account: acct,
          itestAccounts: state.accounts.filter((a) => a.platform === 'itest'),
          llm: state.overview?.llm || null,
          trackJob, openJobLog: openJobLogDrawer,
          onOpenItest: (itestAcctId) => {
            const nav = { view: 'platform', opts: { platform: 'itest', tab: 'assignments' } };
            if (itestAcctId && activeAccountOf('itest')?.id !== Number(itestAcctId)) {
              switchPlatformAccount(Number(itestAcctId), { navigateTo: nav });
            } else {
              navigate('platform', nav.opts);
            }
          },
        });
      }));
    }
    if (plat.native_submit_flow) {
      rightActs.appendChild(btn('一键全部提交', 'btn-soft btn-sm', () => {
        openBatchSubmitDrawer({
          client, platName, platLabel, courseFilter: state.route.courseFilter,
          account: acct, llm: state.overview?.llm || null, trackJob, openJobLog: openJobLogDrawer,
        });
      }));
    }
    if (platName === 'pigai') {
      rightActs.appendChild(btn('按作文号搜题', 'btn-primary btn-sm', async () => {
        if (isModuleDisabled('pigai')) { toast('批改网模块当前已禁用或正在排水', 'danger'); return; }
        const mod = await loadWorkspace('pigai');
        mod.openPigaiLookupDrawer({
          client,
          account: acct,
          trackJob,
          onRefresh: () => { client.clearCache('pigai'); renderCurrentView(); },
        });
      }));
    }
    if (platName === 'pinco') {
      rightActs.appendChild(btn('生成提交计划', 'btn-soft btn-sm', async () => {
        if (isModuleDisabled('pinco')) { toast('希沃品课模块当前已禁用或正在排水', 'danger'); return; }
        const mod = await loadWorkspace('pinco');
        mod.openPincoPlanDrawer({
          client, course: state.route.courseFilter,
          onRefresh: () => { client.clearCache('pinco'); renderCurrentView(); },
        });
      }));
    }
    rightActs.appendChild(btn('平台日志', 'btn-ghost btn-sm', () => openPlatformLogsDrawer({ client, platName, platLabel })));
    rightActs.appendChild(btn('更多动作', 'btn-ghost btn-sm', () => openExtraActionsDrawer({ client, platName, platLabel, actions: actionSpecs })));
  }
  rightActs.appendChild(btn('+ 添新号', 'btn-sm', () => {
    openAccountWizard({
      client, platforms: state.platforms, defaultPlatform: platName,
      reloginAccount: null,
      onSuccess: () => { client.clearCache(platName); reloadBootstrap(); },
    });
  }));
  if (acct) {
    rightActs.appendChild(btn(expired ? '立即重登' : '多账号', expired ? 'btn-primary btn-sm' : 'btn-ghost btn-sm', () => {
      if (expired) {
        openAccountWizard({
          client, platforms: state.platforms, defaultPlatform: platName,
          reloginAccount: acct,
          onSuccess: () => { client.clearCache(platName); reloadBootstrap(); },
        });
      } else {
        state.filters.acctPlatform = platName;
        navigate('accounts');
      }
    }));
  }
  append(head, titleBlock, rightActs);
  root.appendChild(head);

  // 多账号一键切换条（2~6 个号用胶囊条一键直切；可同时看每个号的在线/并发运行状态与独立进度）
  if (allAccts.length > 1 && allAccts.length <= 6) {
    const quickBar = el('div', 'acct-quick-bar');
    quickBar.appendChild(el('span', 'acct-quick-label', `切换账号 (${allAccts.length})：`));
    for (const a of allAccts) {
      const aExp = a.last_login_ok === false;
      const aRun = runningJobOfAccount(a.id);
      const cap = accountProgressCaption(a.progress);
      const isCur = !!(acct && acct.id === a.id);
      const chip = el(
        'button',
        `acct-quick-chip ${isCur ? 'active' : ''} ${aRun ? 'is-running' : (aExp ? 'is-expired' : '')}`.trim(),
      );
      chip.type = 'button';
      chip.appendChild(statusDot(aRun ? 'pulse' : (aExp ? 'danger' : 'ok')));
      chip.appendChild(el('span', '', a.label || a.username || `账号 #${a.id}`));
      if (aRun) {
        chip.appendChild(el('span', 'acct-quick-chip-tag mono', `⚡ ${computeJobProgress(aRun)}%`));
      } else if (aExp) {
        chip.appendChild(el('span', 'acct-quick-chip-tag', '过期'));
      } else if (cap) {
        chip.appendChild(el('span', 'acct-quick-chip-tag mono', `${cap.pct}%`));
      }
      chip.addEventListener('click', async () => {
        if (isCur) { return; }
        chip.disabled = true;
        try {
          await switchPlatformAccount(a.id);
        } finally {
          chip.disabled = false;
        }
      });
      quickBar.appendChild(chip);
    }
    root.appendChild(quickBar);
  }

  if (!plat.has_credentials || expired) {
    if (!(platName === 'neusoft' && (state.route.tab === 'jw' || state.route.tab === 'xk'))) {
      root.appendChild(card(null, emptyState(
        '🔑',
        expired ? '该平台会话已过期' : '还没有绑定该平台的账号',
        expired ? '点击下方按钮原地重新登录，完成后自动恢复当前页面。' : '只需完成一次绑定，即可自动拉取课程、作业与考勤。',
        [btn(expired ? '原地重新登录' : '立即绑定登录', 'btn-primary', () => {
          openAccountWizard({
            client, platforms: state.platforms, defaultPlatform: platName,
            reloginAccount: expired ? acct : null,
            onSuccess: () => { client.clearCache(platName); reloadBootstrap(); },
          });
        })],
      )));
      return;
    }
  }

  const hasCourses = plat.capabilities?.list_courses !== false;
  const hasAttendance = actionNames.includes('attendance') || actionNames.includes('signin') || platName === 'neusoft' || platName === 'pinco';
  const tabs = [{ id: 'assignments', label: '待办与作业' }];
  if (hasCourses) {
    const brushable = platName === 'unipus' || platName === 'neusoft' || actionNames.includes('study');
    tabs.push({ id: 'courses', label: brushable ? '课程与刷课' : '课程列表' });
  }
  if (hasAttendance) {
    tabs.push({ id: 'attendance', label: '考勤签到' });
  }
  if (platName === 'neusoft') {
    tabs.push({ id: 'jw', label: '教务成绩与课表' });
    tabs.push({ id: 'xk', label: '选课助手' });
  }

  let currentTab = state.route.tab;
  if (!tabs.some((t) => t.id === currentTab)) { currentTab = tabs[0].id; }

  const tabBar = el('div', 'tabs');
  for (const t of tabs) {
    const b = el('button', `tab-btn ${t.id === currentTab ? 'active' : ''}`, t.label);
    b.type = 'button';
    b.addEventListener('click', () => navigate('platform', { platform: platName, tab: t.id, courseFilter: state.route.courseFilter }));
    tabBar.appendChild(b);
  }
  root.appendChild(tabBar);

  const tabHost = el('div', 'stack-md');
  root.appendChild(tabHost);

  if (currentTab === 'assignments') {
    await renderAssignmentsTab(tabHost, platName, seq);
  } else if (currentTab === 'courses') {
    await renderCoursesTab(tabHost, platName, seq);
  } else if (currentTab === 'attendance') {
    await renderAttendanceTab(tabHost, platName, seq);
  } else if (currentTab === 'jw' && platName === 'neusoft') {
    try {
      const mod = await import('./workspaces/neusoft_jw.js?v=3');
      if (seq !== state.seq) { return; }
      await mod.renderNeusoftJwTab(tabHost, { client, isCurrentSeq: () => seq === state.seq });
    } catch (e) {
      if (seq !== state.seq) { return; }
      tabHost.appendChild(card('加载失败', emptyState('!', (e && e.message) || '加载东软教务成绩工作区失败')));
    }
  } else if (currentTab === 'xk' && platName === 'neusoft') {
    try {
      const mod = await import('./workspaces/neusoft_xk.js?v=20');
      if (seq !== state.seq) { return; }
      await mod.renderNeusoftXkTab(tabHost, { client, isCurrentSeq: () => seq === state.seq });
    } catch (e) {
      if (seq !== state.seq) { return; }
      tabHost.appendChild(card('加载失败', emptyState('!', (e && e.message) || '加载东软选课助手失败')));
    }
  }
}

/* ---------------- Tab 1：待办与作业 ---------------- */

async function renderAssignmentsTab(host, platName, seq) {
  const platLabel = platformLabel(platName);
  const toolbar = el('div', 'toolbar');

  const searchInput = el('input', 'input input-sm toolbar-search');
  searchInput.type = 'search';
  searchInput.placeholder = '搜索作业名称或课程名…';
  searchInput.value = state.filters.search;

  const courseSel = el('select', 'select select-sm toolbar-select');
  courseSel.appendChild(el('option', '', '全部课程'));

  const sortSel = el('select', 'select select-sm toolbar-select');
  [
    ['pending_first', '未完成优先'],
    ['deadline', '按截止时间'],
    ['default', '平台默认顺序'],
  ].forEach(([val, lbl]) => {
    const opt = el('option', '', lbl);
    opt.value = val;
    if (state.filters.sort === val) { opt.selected = true; }
    sortSel.appendChild(opt);
  });

  const pendingCb = el('input'); pendingCb.type = 'checkbox'; pendingCb.checked = state.filters.onlyPending;
  const pendingChip = el('label', `toggle-chip ${state.filters.onlyPending ? 'active' : ''}`);
  append(pendingChip, pendingCb, el('span', '', '仅看未完成'));

  // U校园核对完成状态开关（with_state=1）
  let stateChip = null;
  if (platName === 'unipus') {
    const stCb = el('input'); stCb.type = 'checkbox'; stCb.checked = state.filters.withState;
    stateChip = el('label', `toggle-chip ${state.filters.withState ? 'active' : ''}`);
    stateChip.title = '逐组回读真实完成状态（较慢但准确）';
    append(stateChip, stCb, el('span', '', '核对完成状态'));
    stCb.addEventListener('change', () => {
      state.filters.withState = stCb.checked;
      stateChip.classList.toggle('active', stCb.checked);
      loadData(true);
    });
  }

  const reloadBtn = btn('重新拉取', 'btn-sm', () => { client.clearCache(platName); loadData(true); });

  append(toolbar, searchInput, courseSel, sortSel, pendingChip, stateChip, reloadBtn);
  host.appendChild(toolbar);

  // 批改网：支持直接输入尚未添加到列表的新作文号，只读搜出题目要求后立刻作答
  if (platName === 'pigai') {
    const ridBarHost = el('div', 'stack-sm');
    const ridInp = el('input', 'input input-sm mono toolbar-search');
    ridInp.placeholder = '输入还没添加的批改网作文号（如 3475878）或粘贴作文链接…';
    const lookupOut = el('div', 'stack-sm');
    const runLookup = async () => {
      const raw = ridInp.value.trim();
      if (!raw) { toast('请先输入批改网作文号', 'danger'); return; }
      lookupBtn.disabled = true;
      lookupBtn.textContent = '搜索中…';
      clear(lookupOut);
      lookupOut.appendChild(skeleton(2));
      try {
        const curAcct = activeAccountOf('pigai');
        const info = await client.lookupPigaiEssay(raw, curAcct ? curAcct.id : null);
        clear(lookupOut);
        const pills = el('div', 'row');
        pills.appendChild(pill(`作文号 ${info.rid}`));
        if (info.in_list === 'unadded') {
          pills.appendChild(pill('未在列表 · 按作文号搜出', 'accent'));
        } else if (info.in_list === 'pending') {
          pills.appendChild(pill('已在待办列表', 'warn'));
        } else {
          pills.appendChild(pill(info.submit_count ? `已提交 ${info.submit_count} 次` : '已提交', 'ok'));
        }
        if (info.word_range) { pills.appendChild(pill(`字数 ${info.word_range}`)); }
        if (info.full_marks != null) { pills.appendChild(pill(`满分 ${info.full_marks}`)); }
        if (info.deadline) { pills.appendChild(pill(`截止 ${info.deadline}`)); }

        const detailWrap = el('div', 'stack-xs');
        detailWrap.appendChild(pills);
        if (info.requirement) {
          detailWrap.appendChild(el('pre', 'code-block', info.requirement));
        }
        const answerBtn = btn(info.done ? '打开作答 / 继续提分' : '立即作答 / 开始提分', 'btn-primary btn-sm', async () => {
          if (isModuleDisabled('pigai')) { toast('批改网模块当前已禁用或正在排水', 'danger'); return; }
          const mod = await loadWorkspace('pigai');
          mod.openPigaiDrawer({
            client,
            item: info,
            account: activeAccountOf('pigai'),
            trackJob,
            onRefresh: () => { client.clearCache('pigai'); loadData(true); },
          });
        });
        const closeResBtn = btn('收起', 'btn-ghost btn-sm', () => clear(lookupOut));
        lookupOut.appendChild(card(
          `搜到作文：${info.title || info.rid}`,
          detailWrap,
          { aside: append(el('div', 'row'), answerBtn, closeResBtn) },
        ));
      } catch (e) {
        clear(lookupOut);
        lookupOut.appendChild(el('div', 'alert alert-danger', (e && e.message) || '搜索作文号失败'));
      } finally {
        lookupBtn.disabled = false;
        lookupBtn.textContent = '搜索作文号';
      }
    };
    const lookupBtn = btn('搜索作文号', 'btn-primary btn-sm', runLookup);
    ridInp.addEventListener('keydown', (ev) => { if (ev.key === 'Enter') { ev.preventDefault(); runLookup(); } });
    const bar = el('div', 'toolbar');
    append(bar, ridInp, lookupBtn);
    ridBarHost.appendChild(card('按作文号搜索新作文（支持未添加到列表的作文号）', append(el('div', 'stack-sm'), bar, lookupOut)));
    host.appendChild(ridBarHost);
  }

  const listCardHost = el('div', '');
  host.appendChild(listCardHost);

  let allRows = [];
  let courses = [];

  function paintList() {
    clear(listCardHost);
    const q = state.filters.search.trim().toLowerCase();
    const selectedCourse = state.route.courseFilter || '';
    const matchedCourse = selectedCourse
      ? courses.find((c) => c.id === selectedCourse || c.name === selectedCourse)
      : null;

    let filtered = allRows.filter((item) => {
      const effectiveState = state.doneOverrides[`${platName}|${item.id}`] ? '已完成' : item.state;
      if (state.filters.onlyPending && (isDoneState(effectiveState) || isExpiredState(effectiveState))) {
        return false;
      }
      if (selectedCourse) {
        const cId = matchedCourse ? matchedCourse.id : selectedCourse;
        const cName = matchedCourse ? matchedCourse.name : selectedCourse;
        const hit = (item.course_id && (item.course_id === cId || item.course_id === cName))
          || (item.course && (item.course === cId || item.course === cName))
          || (cId && item.id && item.id.includes(cId));
        if (!hit) { return false; }
      }
      if (q) {
        const hay = `${item.title} ${item.course} ${item.kind}`.toLowerCase();
        if (!hay.includes(q)) { return false; }
      }
      return true;
    });

    if (state.filters.sort === 'pending_first') {
      filtered = [...filtered].sort((a, b) => {
        const sa = state.doneOverrides[`${platName}|${a.id}`] ? '已完成' : a.state;
        const sb = state.doneOverrides[`${platName}|${b.id}`] ? '已完成' : b.state;
        return Number(isDoneState(sa)) - Number(isDoneState(sb));
      });
    } else if (state.filters.sort === 'deadline') {
      filtered = [...filtered].sort((a, b) => String(a.deadline || '9999').localeCompare(String(b.deadline || '9999')));
    }

    const listEl = el('div', 'list');
    if (!filtered.length) {
      listEl.appendChild(emptyState(
        '✓',
        allRows.length ? '没有符合筛选条件的作业' : '当前没有待办作业',
        allRows.length ? '试试取消“仅看未完成”或切换为“全部课程”。' : '该平台暂未返回作业记录。',
        allRows.length ? [btn('重置筛选', 'btn-sm', () => {
          state.filters.search = '';
          state.filters.onlyPending = false;
          state.route.courseFilter = '';
          searchInput.value = '';
          pendingCb.checked = false;
          pendingChip.classList.remove('active');
          courseSel.value = '';
          paintList();
        })] : [],
      ));
    } else {
      filtered.forEach((item, index) => {
        const effectiveState = state.doneOverrides[`${platName}|${item.id}`] ? '已完成' : item.state;
        const row = el('div', 'list-row clickable');
        const tone = stateTone(effectiveState);
        row.appendChild(statusDot(tone));

        const main = el('div', 'list-main');
        const tLine = el('div', 'list-title-line');
        tLine.appendChild(el('span', 'list-title', item.title));
        if (item.kind) { tLine.appendChild(pill(item.kind)); }
        if (effectiveState && effectiveState !== '—') { tLine.appendChild(pill(effectiveState, tone)); }
        const scoreLabel = formatScoreLabel(item.score);
        if (scoreLabel) {
          tLine.appendChild(pill(scoreLabel, isNumericScore(scoreLabel) ? 'accent' : ''));
        }

        const meta = el('div', 'list-meta');
        if (item.course) { meta.appendChild(el('span', '', item.course)); }
        if (item.deadline && item.deadline !== '—') {
          meta.appendChild(el('span', 'mono', `截止 ${item.deadline}`));
        }
        if (item.submitted_at && item.submitted_at !== '—') {
          meta.appendChild(el('span', 'mono', `提交 ${item.submitted_at}`));
        }
        append(main, tLine, meta);

        const side = el('div', 'list-side');
        const act = primaryActionMeta(platName, item);
        const actBtn = btn(act.label, act.cls, (ev) => {
          ev.stopPropagation();
          handleAssignmentAction(platName, platLabel, item, filtered, index, () => loadData(true));
        });
        if (act.kind === 'disabled') { actBtn.disabled = true; }
        side.appendChild(actBtn);

        row.addEventListener('click', () => openAssignmentDetailDrawer(platName, platLabel, filtered, index, () => loadData(true)));
        append(row, main, side);
        listEl.appendChild(row);
      });
    }

    const pendingTotal = allRows.filter((r) => {
      const s = state.doneOverrides[`${platName}|${r.id}`] ? '已完成' : r.state;
      return !isDoneState(s) && !isExpiredState(s);
    }).length;
    const summaryText = `显示 ${filtered.length} / ${allRows.length} 条${pendingTotal ? ` · ${pendingTotal} 项待完成` : ''}`;
    listCardHost.appendChild(card('作业与考试', listEl, {
      flush: true,
      aside: pill(summaryText, pendingTotal ? 'warn' : 'ok'),
    }));
  }

  let loadTimer = null;
  let listLoaded = false;
  let currentFetchAbort = null;

  function stopLoadTimer() {
    if (loadTimer) { clearInterval(loadTimer); loadTimer = null; }
  }

  function fillCourseDropdown(cList) {
    courses = cList || [];
    clear(courseSel);
    const optAll = el('option', '', `全部课程 (${courses.length || '自动'})`);
    optAll.value = '';
    courseSel.appendChild(optAll);
    for (const c of courses) {
      const opt = el('option', '', c.name);
      opt.value = c.id || c.name;
      if (opt.value === state.route.courseFilter || c.name === state.route.courseFilter) { opt.selected = true; }
      courseSel.appendChild(opt);
    }
  }

  async function loadData(force = false, singleCourse = '') {
    stopLoadTimer();
    if (currentFetchAbort) { try { currentFetchAbort.abort(); } catch { /* ignore */ } }
    currentFetchAbort = new AbortController();
    const signal = currentFetchAbort.signal;

    // 切页时自动中止
    if (activePageAbort) {
      activePageAbort.signal.addEventListener('abort', () => {
        stopLoadTimer();
        currentFetchAbort?.abort();
      }, { once: true });
    }

    const startedAt = Date.now();
    const statusMsg = el('div', 'small muted',
      singleCourse ? '正在拉取该门课程作业…' : '正在从平台拉取作业…（课程较多时可先从上方下拉框选单门课程加速）');
    const cancelBtn = btn('取消拉取', 'btn-ghost btn-sm', () => {
      stopLoadTimer();
      currentFetchAbort?.abort();
      clear(listCardHost);
      listCardHost.appendChild(card('已取消拉取', emptyState('·', '已中止本次全量拉取',
        '你可以从上方「全部课程」下拉框选定一门课单独拉取，速度会快很多。',
        [btn('重新拉取', 'btn-primary btn-sm', () => loadData(true, state.route.courseFilter))])));
    });
    const loadingWrap = el('div', 'stack-sm');
    const headRow = el('div', 'row-between');
    append(headRow, statusMsg, cancelBtn);
    append(loadingWrap, headRow, skeleton(3));

    clear(listCardHost);
    listCardHost.appendChild(card('作业与考试', loadingWrap));
    reloadBtn.disabled = true;

    loadTimer = setInterval(() => {
      const sec = Math.floor((Date.now() - startedAt) / 1000);
      if (sec >= 2) {
        statusMsg.textContent = singleCourse
          ? `正在拉取该门课程作业… 已等待 ${sec} 秒`
          : `正在从平台拉取全部作业… 已等待 ${sec} 秒（也可直接选上方单门课程加速）`;
      }
    }, 1000);

    // 课程列表独立拉取：先到先填下拉框，不被慢作业接口阻塞
    client.getCourses(platName, { force, signal }).then((cList) => {
      if (seq !== state.seq) { return; }
      fillCourseDropdown(cList);
    }).catch(() => {});

    try {
      const targetCourse = singleCourse || state.route.courseFilter || '';
      const aList = await client.getAssignments(platName, {
        course: targetCourse,
        withState: state.filters.withState,
        force,
        signal,
      });
      stopLoadTimer();
      if (seq !== state.seq) { return; }
      allRows = aList;
      listLoaded = true;
      paintList();
    } catch (e) {
      stopLoadTimer();
      if (seq !== state.seq || e.kind === 'aborted') { return; }
      listLoaded = false;
      clear(listCardHost);
      const isAuth = e.kind === 'platform_error' || e.kind === 'no_credentials' || e.kind === 'unauthorized';
      const acts = [btn('重试', 'btn-sm', () => loadData(true, state.route.courseFilter))];
      if (isAuth) {
        acts.unshift(btn('原地重新登录', 'btn-primary btn-sm', () => {
          openAccountWizard({
            client, platforms: state.platforms, defaultPlatform: platName,
            reloginAccount: activeAccountOf(platName),
            onSuccess: () => { client.clearCache(platName); loadData(true); },
          });
        }));
      }
      listCardHost.appendChild(card('加载失败', emptyState('!', e.message || '拉取作业失败', e.detail || '', acts)));
    } finally {
      reloadBtn.disabled = false;
    }
  }

  searchInput.addEventListener('input', () => { state.filters.search = searchInput.value; if (listLoaded) { paintList(); } });
  courseSel.addEventListener('change', () => {
    state.route.courseFilter = courseSel.value;
    loadData(false, courseSel.value);
  });
  sortSel.addEventListener('change', () => { state.filters.sort = sortSel.value; if (listLoaded) { paintList(); } });
  pendingCb.addEventListener('change', () => {
    state.filters.onlyPending = pendingCb.checked;
    pendingChip.classList.toggle('active', pendingCb.checked);
    if (listLoaded) { paintList(); }
  });

  await loadData(false, state.route.courseFilter || '');
}

function handleAssignmentAction(platName, platLabel, item, list, index, onRefresh) {
  const act = primaryActionMeta(platName, item);
  if (act.kind === 'inspect') {
    openAssignmentDetailDrawer(platName, platLabel, list, index, onRefresh);
    return;
  }
  if (act.kind === 'submit') {
    openSubmitFlowDrawer({
      client, platName, platLabel, item,
      onDone: (finished) => {
        if (finished) { state.doneOverrides[`${platName}|${item.id}`] = true; }
        client.clearCache(platName);
        if (onRefresh) { onRefresh(); }
      },
    });
    return;
  }
  if (act.kind === 'pinco') {
    if (isModuleDisabled('pinco')) { toast('希沃品课模块当前已禁用或正在排水', 'danger'); return; }
    loadWorkspace('pinco').then((mod) => {
      mod.openPincoPlanDrawer({
        client, course: state.route.courseFilter || item.course_id || item.course || '',
        onRefresh: () => { client.clearCache('pinco'); if (onRefresh) { onRefresh(); } },
      });
    });
    return;
  }
  if (act.kind === 'itest') {
    if (isModuleDisabled('itest')) { toast('iTEST 模块当前已禁用或正在排水', 'danger'); return; }
    loadWorkspace('itest').then((mod) => {
      mod.openItestAutoDrawer({ client, item, account: activeAccountOf('itest'), trackJob, onRefresh });
    });
    return;
  }
  if (act.kind === 'pigai') {
    if (isModuleDisabled('pigai')) { toast('批改网模块当前已禁用或正在排水', 'danger'); return; }
    loadWorkspace('pigai').then((mod) => {
      mod.openPigaiDrawer({
        client,
        item,
        account: activeAccountOf('pigai'),
        trackJob,
        onRefresh: () => { client.clearCache('pigai'); if (onRefresh) { onRefresh(); } },
      });
    });
    return;
  }
  if (act.kind === 'chaoxing') {
    if (isModuleDisabled('chaoxing')) { toast('超星学习通模块当前已禁用或正在排水', 'danger'); return; }
    loadWorkspace('chaoxing').then((mod) => {
      mod.openChaoxingDrawer({
        client, item, courseHint: state.route.courseFilter || item.course || '',
        account: activeAccountOf('chaoxing'), trackJob, onRefresh,
      });
    });
  }
}

function openAssignmentDetailDrawer(platName, platLabel, list, index, onRefresh) {
  const item = list[index];
  if (!item) { return; }

  const body = el('div', 'stack-md');
  const effectiveState = state.doneOverrides[`${platName}|${item.id}`] ? '已完成' : item.state;
  const badges = el('div', 'row');
  if (item.kind) { badges.appendChild(pill(item.kind)); }
  if (effectiveState) { badges.appendChild(pill(effectiveState, stateTone(effectiveState))); }
  const initialScore = formatScoreLabel(item.score);
  if (initialScore) {
    badges.appendChild(pill(isNumericScore(initialScore) ? `得分 ${initialScore}` : initialScore, isNumericScore(initialScore) ? 'accent' : ''));
  }
  body.appendChild(badges);

  const summaryRows = [
    ['所属课程', item.course],
    ['截止时间', item.deadline],
    ['当前状态', effectiveState],
    ['成绩', initialScore || '—'],
    ...(item.submitted_at ? [['提交时间', item.submitted_at]] : []),
    ['任务编号', item.id],
  ];
  const summaryHost = el('div', '');
  summaryHost.appendChild(card('摘要', kvList(summaryRows)));
  body.appendChild(summaryHost);

  const remoteDetailHost = el('div', '');
  const isDone = isDoneState(effectiveState);
  if (platName === 'itest' && !isDone) {
    remoteDetailHost.appendChild(el('div', 'alert', 'iTEST 试卷需进入考场窗口后才能读取（会触发计时），请点右下角「一键作答」开始流程。'));
  } else {
    remoteDetailHost.appendChild(card('平台详情', skeleton(2)));
    client.getAssignmentDetail(platName, item.id).then((env) => {
      clear(remoteDetailHost);
      // 若平台详情补查到了更新的成绩（如批改网未截止作文或学习通结果页），同步刷新摘要
      const scoreField = Array.isArray(env?.fields) ? env.fields.find((f) => f && f.label === '成绩' && f.value && f.value !== '—') : null;
      if (scoreField) {
        const freshScore = formatScoreLabel(scoreField.value);
        if (freshScore && freshScore !== initialScore) {
          item.score = freshScore;
          const updatedRows = summaryRows.map((pair) => (pair[0] === '成绩' ? ['成绩', freshScore] : pair));
          clear(summaryHost);
          summaryHost.appendChild(card('摘要', kvList(updatedRows)));
        }
      }
      remoteDetailHost.appendChild(card('平台详情', renderEnvelope(env)));
    }).catch(() => {
      clear(remoteDetailHost);
    });
  }
  body.appendChild(remoteDetailHost);

  const foot = el('div', 'row-between btn-block');
  const pager = el('div', 'row');
  const prevBtn = btn('← 上一条', 'btn-sm', () => openAssignmentDetailDrawer(platName, platLabel, list, index - 1, onRefresh));
  prevBtn.disabled = index <= 0;
  const nextBtn = btn('下一条 →', 'btn-sm', () => openAssignmentDetailDrawer(platName, platLabel, list, index + 1, onRefresh));
  nextBtn.disabled = index >= list.length - 1;
  append(pager, prevBtn, nextBtn, el('span', 'small faint mono', `${index + 1} / ${list.length}`));

  const act = primaryActionMeta(platName, item);
  const rightActs = el('div', 'row');
  if (act.kind !== 'inspect' && act.kind !== 'disabled') {
    rightActs.appendChild(btn(act.label, 'btn-primary btn-sm', () => {
      handleAssignmentAction(platName, platLabel, item, list, index, onRefresh);
    }));
  }
  append(foot, pager, rightActs);

  openDrawer({
    eyebrow: `${platLabel} · 支持 ← → 键切换`,
    title: item.title,
    sub: item.course || '',
    body,
    foot,
    onKey: (e) => {
      if (e.key === 'ArrowLeft' && index > 0) { openAssignmentDetailDrawer(platName, platLabel, list, index - 1, onRefresh); }
      if (e.key === 'ArrowRight' && index < list.length - 1) { openAssignmentDetailDrawer(platName, platLabel, list, index + 1, onRefresh); }
    },
  });
}

/* ---------------- Tab 2：课程与刷课 ---------------- */

const neusoftProgressCache = new Map();

async function renderCoursesTab(host, platName, seq) {
  const platLabel = platformLabel(platName);
  clear(host);
  host.appendChild(card('课程列表', skeleton(4)));

  try {
    const courses = await client.getCourses(platName, { signal: activePageAbort?.signal });
    if (seq !== state.seq) { return; }
    clear(host);

    if (!courses.length) {
      host.appendChild(card(null, emptyState('📚', '暂无课程数据', '该平台未返回课程列表。')));
      return;
    }

    if (platName === 'unipus') {
      const curAcct = activeAccountOf('unipus');
      const banner = el('div', 'alert row-between');
      banner.appendChild(el(
        'span',
        'small',
        '需要清完当前账号下所有未完成教材的任务点与考核学习时长？点右侧按钮一键汇总并按序自动全清（同账号按序防限流与时长摊薄，多账号可独立并发）。',
      ));
      banner.appendChild(btn('一键统计未完成 / 一键全清', 'btn-primary btn-sm', async () => {
        if (isModuleDisabled('unipus')) { toast('U校园模块当前已禁用或正在排水', 'danger'); return; }
        const mod = await loadWorkspace('unipus');
        mod.openUnipusAccountPendingDrawer({
          client, platLabel, account: curAcct,
          itestAccounts: state.accounts.filter((a) => a.platform === 'itest'),
          llm: state.overview?.llm || null,
          trackJob, openJobLog: openJobLogDrawer,
          onOpenItest: (itestAcctId) => {
            const nav = { view: 'platform', opts: { platform: 'itest', tab: 'assignments' } };
            if (itestAcctId && activeAccountOf('itest')?.id !== Number(itestAcctId)) {
              switchPlatformAccount(Number(itestAcctId), { navigateTo: nav });
            } else {
              navigate('platform', nav.opts);
            }
          },
        });
      }));
      host.appendChild(banner);
    }

    const neusoftAcctKey = platName === 'neusoft'
      ? String(activeAccountOf('neusoft')?.id || 'default')
      : '';
    const neusoftCacheKey = (cid) => `${neusoftAcctKey}:${cid}`;

    if (platName === 'neusoft') {
      const savedCourses = activeAccountOf('neusoft')?.progress?.courses;
      if (Array.isArray(savedCourses)) {
        for (const sc of savedCourses) {
          const cid = String(sc.id || '');
          if (!cid || neusoftProgressCache.has(neusoftCacheKey(cid))) { continue; }
          if (typeof sc.done === 'number' && typeof sc.total === 'number') {
            const pending = Math.max(0, sc.total - sc.done);
            neusoftProgressCache.set(neusoftCacheKey(cid), {
              done: sc.done,
              total: sc.total,
              pending,
              supported_pending: pending,
              image_pending: 0,
              total_resources: sc.total,
              progress_pct: sc.total > 0 ? Math.round((sc.done / sc.total) * 100) : null,
              status: sc.total === 0 ? '无资源' : (pending === 0 ? '已完成' : `待刷 ${pending} 项`),
              error: '',
              cached: true,
            });
          }
        }
      }
    }

    let neusoftFilter = 'all';
    const neusoftBannerHost = platName === 'neusoft' ? el('div', 'stack-sm') : null;
    if (neusoftBannerHost) { host.appendChild(neusoftBannerHost); }
    const gridHost = el('div', '');
    host.appendChild(gridHost);

    const renderNeusoftToolbar = (scanning = false) => {
      if (!neusoftBannerHost) { return; }
      clear(neusoftBannerHost);
      let checked = 0;
      let withPending = 0;
      let totalPending = 0;
      let totalSupportedPending = 0;
      let completedCourses = 0;
      let emptyCourses = 0;
      for (const c of courses) {
        const info = neusoftProgressCache.get(neusoftCacheKey(c.id || c.name));
        if (!info) { continue; }
        checked += 1;
        if (info.pending > 0) {
          withPending += 1;
          totalPending += info.pending;
          totalSupportedPending += (typeof info.supported_pending === 'number' ? info.supported_pending : info.pending);
        } else if (info.total > 0) {
          completedCourses += 1;
        } else if (!info.error) {
          emptyCourses += 1;
        }
      }

      const banner = el('div', 'alert row-between');
      const left = el('div', 'stack-sm');
      if (scanning) {
        left.appendChild(el('span', 'small', `正在并发检测全部 ${courses.length} 门东软课程的视频/文档资源完成度，请稍候…`));
      } else if (checked > 0) {
        const scopeText = checked === courses.length ? `已检测全部 ${checked} 门课` : `已检测 ${checked}/${courses.length} 门课`;
        left.appendChild(el(
          'span',
          'small',
          `${scopeText}：${withPending} 门有待完成资源（共 ${totalPending} 项，其中可自动刷 ${totalSupportedPending} 项），${completedCourses} 门已全完，${emptyCourses} 门无学习资源。`,
        ));
      } else {
        left.appendChild(el(
          'span',
          'small',
          `东软课程列表接口不自带完成度；点击右侧按钮可并发检测全部 ${courses.length} 门课的视频/文档资源完成进度，也可对单门课点「检测完成度」。`,
        ));
      }

      if (checked > 0 && !scanning) {
        const filters = el('div', 'row');
        [
          { id: 'all', label: `全部课程 (${courses.length})` },
          { id: 'pending', label: `仅有待完成 (${withPending})` },
          { id: 'has_res', label: `仅有学习资源 (${withPending + completedCourses})` },
        ].forEach((f) => {
          filters.appendChild(btn(f.label, neusoftFilter === f.id ? 'btn-primary btn-sm' : 'btn-ghost btn-sm', () => {
            neusoftFilter = f.id;
            renderNeusoftToolbar(false);
            renderGrid();
          }));
        });
        left.appendChild(filters);
      }

      const scanBtn = btn(
        scanning ? '检测中…' : (checked > 0 ? '重新检测全部完成度' : '检测全部课程完成度'),
        'btn-primary btn-sm',
        async () => {
          if (isModuleDisabled('neusoft')) { toast('东软智慧教育模块当前已禁用或正在排水', 'danger'); return; }
          renderNeusoftToolbar(true);
          try {
            const env = await client.runAction('neusoft', 'progress', {}, {
              timeoutMs: 60000,
              signal: activePageAbort?.signal,
            });
            if (seq !== state.seq) { return; }
            for (const r of (env && env.rows) || []) {
              const cid = String(r.id || r.name || '');
              if (!cid) { continue; }
              neusoftProgressCache.set(neusoftCacheKey(cid), {
                done: Number(r.done || 0),
                total: Number(r.total || 0),
                pending: Number(r.pending || 0),
                supported_pending: Number(r.supported_pending ?? r.pending ?? 0),
                image_pending: Number(r.image_pending || 0),
                total_resources: Number(r.total_resources || 0),
                progress_pct: typeof r.progress_pct === 'number' ? r.progress_pct : null,
                status: String(r.status || ''),
                error: String(r.error || ''),
              });
            }
            toast(env?.title || '东软全部课程完成度检测完成', 'ok');
          } catch (e) {
            if (seq !== state.seq || e.kind === 'aborted') { return; }
            toast((e && e.message) || '检测东软课程完成度失败', 'danger');
          }
          if (seq === state.seq) {
            renderNeusoftToolbar(false);
            renderGrid();
          }
        },
      );
      scanBtn.disabled = scanning;
      append(banner, left, scanBtn);
      neusoftBannerHost.appendChild(banner);
    };

    const renderGrid = () => {
      clear(gridHost);
      let shownCourses = courses;
      if (platName === 'neusoft') {
        if (neusoftFilter === 'pending') {
          shownCourses = courses.filter((c) => {
            const info = neusoftProgressCache.get(neusoftCacheKey(c.id || c.name));
            return info && info.pending > 0;
          });
        } else if (neusoftFilter === 'has_res') {
          shownCourses = courses.filter((c) => {
            const info = neusoftProgressCache.get(neusoftCacheKey(c.id || c.name));
            return info && info.total > 0;
          });
        }
        // 已检测时把有待完成资源的课程置顶，方便一眼找到要刷的课
        shownCourses = [...shownCourses].sort((a, b) => {
          const ia = neusoftProgressCache.get(neusoftCacheKey(a.id || a.name));
          const ib = neusoftProgressCache.get(neusoftCacheKey(b.id || b.name));
          const pa = ia ? (ia.pending > 0 ? 2 : (ia.total > 0 ? 1 : 0)) : -1;
          const pb = ib ? (ib.pending > 0 ? 2 : (ib.total > 0 ? 1 : 0)) : -1;
          return pb - pa;
        });
      }

      if (!shownCourses.length) {
        gridHost.appendChild(card(null, emptyState('📚', '当前筛选下没有课程', '可切换上方筛选条件查看全部课程。')));
        return;
      }

      const grid = el('div', 'course-grid');
      for (const c of shownCourses) {
        const box = el('div', 'course-card');
        const top = el('div', 'row-between');
        top.appendChild(el('div', 'course-title', c.name));
        const topBadges = el('div', 'row');
        const nInfo = platName === 'neusoft'
          ? neusoftProgressCache.get(neusoftCacheKey(c.id || c.name))
          : null;

        if (c.activated) {
          topBadges.appendChild(pill(c.activated, c.activated === '已激活' ? 'ok' : 'warn'));
        }
        if (nInfo) {
          if (nInfo.error) {
            topBadges.appendChild(pill('检测失败', 'danger'));
          } else if (nInfo.total === 0) {
            topBadges.appendChild(pill('无学习资源', 'muted'));
          } else if (nInfo.pending === 0) {
            topBadges.appendChild(pill('已全部完成', 'ok'));
          } else if (nInfo.supported_pending > 0) {
            topBadges.appendChild(pill(`待刷 ${nInfo.supported_pending} 项`, 'warn'));
          } else {
            topBadges.appendChild(pill(`仅剩 ${nInfo.image_pending} 图`, 'warn'));
          }
        } else if (typeof c.pending === 'number') {
          topBadges.appendChild(pill(c.pending ? `${c.pending} 项待办` : '已全部完成', c.pending ? 'warn' : 'ok'));
        }
        if (topBadges.childNodes.length) { top.appendChild(topBadges); }

        const meta = el('div', 'course-meta');
        if (c.teacher) { meta.appendChild(el('span', '', `教师：${c.teacher}`)); }
        if (c.term) { meta.appendChild(el('span', '', c.term)); }

        box.appendChild(top);
        if (meta.childNodes.length) { box.appendChild(meta); }

        if (nInfo) {
          if (nInfo.error) {
            box.appendChild(el('div', 'small muted', `完成度检测失败：${nInfo.error}`));
          } else if (nInfo.total > 0) {
            const pct = typeof nInfo.progress_pct === 'number'
              ? nInfo.progress_pct
              : Math.round((nInfo.done / nInfo.total) * 100);
            const cap = `${nInfo.done}/${nInfo.total} · ${pct}%${nInfo.cached ? '（上次同步）' : ''}`;
            box.appendChild(progressBar(pct, { label: '学习资源完成度', caption: cap }));
            if (nInfo.image_pending > 0) {
              box.appendChild(el('div', 'small muted', `其中 ${nInfo.image_pending} 项为图片资源（暂不支持自动刷）`));
            }
          } else {
            box.appendChild(el(
              'div',
              'small muted',
              nInfo.total_resources > 0
                ? `无视频/文档打卡资源（共 ${nInfo.total_resources} 个其他附件）`
                : '本课程暂无学习资源',
            ));
          }
        } else if (typeof c.progress === 'number') {
          const cap = c.progress_text
            ? `${c.progress_text} · ${c.progress}%`
            : (c.total_points ? `${c.done_points}/${c.total_points} · ${c.progress}%` : `${c.progress}%`);
          box.appendChild(progressBar(c.progress, { label: '完成进度', caption: cap }));
        } else if (c.progress_text) {
          box.appendChild(el('div', 'small muted mono', `进度：${c.progress_text}`));
        }

        const acts = el('div', 'row');
        acts.appendChild(btn('查看这门课作业', 'btn-soft btn-sm', () => {
          navigate('platform', { platform: platName, tab: 'assignments', courseFilter: c.id || c.name });
        }));
        if (platName === 'unipus') {
          const curAcct = activeAccountOf('unipus');
          const runningBrush = () => state.jobs.find(
            (j) => j.status === 'running'
              && j.platform === 'unipus'
              && j.kind === 'brush'
              && (!curAcct || !j.account_id || j.account_id === curAcct.id),
          ) || null;
          const otherRunning = () => state.jobs.filter(
            (j) => j.status === 'running'
              && (!curAcct || j.account_id !== curAcct.id),
          );
          acts.appendChild(btn('教材树 / 刷课', 'btn-primary btn-sm', async () => {
            if (isModuleDisabled('unipus')) { toast('U校园模块当前已禁用或正在排水', 'danger'); return; }
            const mod = await loadWorkspace('unipus');
            mod.openUnipusBrushDrawer({
              client, platLabel, course: c, account: curAcct, llm: state.overview?.llm || null,
              trackJob, openJobLog: openJobLogDrawer,
              initialMode: 'submit', getRunningJob: runningBrush, getOtherRunningJobs: otherRunning,
              onViewAllJobs: () => navigate('jobs', { tab: 'active' }),
            });
          }));
          acts.appendChild(btn('刷时长', 'btn-soft btn-sm', async () => {
            if (isModuleDisabled('unipus')) { toast('U校园模块当前已禁用或正在排水', 'danger'); return; }
            const mod = await loadWorkspace('unipus');
            mod.openUnipusBrushDrawer({
              client, platLabel, course: c, account: curAcct, llm: state.overview?.llm || null,
              trackJob, openJobLog: openJobLogDrawer,
              initialMode: 'duration', getRunningJob: runningBrush, getOtherRunningJobs: otherRunning,
              onViewAllJobs: () => navigate('jobs', { tab: 'active' }),
            });
          }));
        } else if (platName === 'neusoft') {
          const onProgressUpdated = (cid, info) => {
            neusoftProgressCache.set(neusoftCacheKey(cid), info);
            if (seq === state.seq) {
              renderNeusoftToolbar(false);
              renderGrid();
            }
          };
          acts.appendChild(btn(nInfo ? '资源明细' : '检测完成度', 'btn-soft btn-sm', async () => {
            if (isModuleDisabled('neusoft')) { toast('东软智慧教育模块当前已禁用或正在排水', 'danger'); return; }
            const mod = await loadWorkspace('neusoft');
            mod.openNeusoftResourcesDrawer({ client, platLabel, course: c, onProgressUpdated });
          }));
          acts.appendChild(btn('刷课程资源', 'btn-primary btn-sm', async () => {
            if (isModuleDisabled('neusoft')) { toast('东软智慧教育模块当前已禁用或正在排水', 'danger'); return; }
            const mod = await loadWorkspace('neusoft');
            mod.openNeusoftStudyDrawer({
              client,
              platLabel,
              course: c,
              progressInfo: neusoftProgressCache.get(neusoftCacheKey(c.id || c.name)) || null,
              onProgressUpdated,
            });
          }));
        }
        box.appendChild(acts);
        grid.appendChild(box);
      }
      gridHost.appendChild(grid);
    };

    if (platName === 'neusoft') { renderNeusoftToolbar(false); }
    renderGrid();
  } catch (e) {
    if (seq !== state.seq || e.kind === 'aborted') { return; }
    clear(host);
    host.appendChild(card('加载失败', emptyState('!', e.message || '获取课程失败', '', [
      btn('重试', 'btn-sm', () => renderCoursesTab(host, platName, seq)),
    ])));
  }
}

/* ---------------- Tab 3：考勤签到 ---------------- */

async function renderAttendanceTab(host, platName, seq) {
  clear(host);

  if (platName === 'pinco') {
    const codeInput = el('input', 'input mono');
    codeInput.placeholder = '粘贴希沃品课签到码或签到链接…';
    const resultHost = el('div', 'stack-sm');

    const wrap = el('div', 'stack-md');
    wrap.appendChild(field('签到码 / 链接', codeInput, '先点击解析确认场次，再正式签到'));
    wrap.appendChild(resultHost);

    const row = el('div', 'row');
    const parseBtn = btn('解析预览', 'btn-soft', async () => {
      if (!codeInput.value.trim()) { toast('请输入签到码或链接', 'danger'); return; }
      parseBtn.disabled = true; parseBtn.textContent = '解析中…';
      try {
        const res = await client.signAttendance('pinco', { code: codeInput.value.trim(), confirm: '' });
        clear(resultHost);
        resultHost.appendChild(renderEnvelope(res));
      } catch (e) {
        toast((e && e.message) || '解析失败', 'danger');
      } finally {
        parseBtn.disabled = false; parseBtn.textContent = '解析预览';
      }
    });
    row.appendChild(parseBtn);
    row.appendChild(safeActionBtn('确认签到', '立即签到', 'btn-primary', async () => {
      if (!codeInput.value.trim()) { toast('请输入签到码或链接', 'danger'); return; }
      const res = await client.signAttendance('pinco', { code: codeInput.value.trim(), confirm: 'true' });
      clear(resultHost);
      resultHost.appendChild(renderEnvelope(res));
      toast(res.message || '已发送签到请求', 'ok');
    }));
    wrap.appendChild(row);
    host.appendChild(card('希沃品课签到', wrap));
    return;
  }

  host.appendChild(card('考勤场次', skeleton(3)));
  try {
    const rows = await client.getAttendance(platName, { signal: activePageAbort?.signal });
    if (seq !== state.seq) { return; }
    clear(host);
    const list = el('div', 'list');
    if (!rows.length) {
      list.appendChild(emptyState('✓', '暂无待签到场次', '有新的课堂签到时会出现在这里。'));
    } else {
      for (const r of rows) {
        const canSign = String(r.status || '').includes('可签');
        const item = el('div', 'list-row');
        item.appendChild(statusDot(canSign ? 'warn' : 'ok'));
        const main = el('div', 'list-main');
        const tl = el('div', 'list-title-line');
        tl.appendChild(el('span', 'list-title', r.title || r.course || '考勤'));
        tl.appendChild(pill(r.status || '—', canSign ? 'warn' : 'ok'));
        if (r.need_location) { tl.appendChild(pill('需定位', 'accent')); }
        const meta = el('div', 'list-meta');
        if (r.course) { meta.appendChild(el('span', '', r.course)); }
        if (r.attendance_id) { meta.appendChild(el('span', 'mono', `#${r.attendance_id}`)); }
        if (r.time) { meta.appendChild(el('span', 'mono', r.time)); }
        append(main, tl, meta);

        const side = el('div', 'list-side');
        if (canSign) {
          const signBtn = btn('立即签到', 'btn-primary btn-sm', async () => {
            if (!r.need_location) {
              signBtn.disabled = true; signBtn.textContent = '签到中…';
              try {
                const res = await client.signAttendance(platName, { attendance_id: r.attendance_id });
                toast(res.message || '签到请求已受理', 'ok');
                renderAttendanceTab(host, platName, seq);
              } catch (e) {
                toast((e && e.message) || '签到失败', 'danger');
                signBtn.disabled = false; signBtn.textContent = '立即签到';
              }
              return;
            }
            const lng = el('input', 'input mono'); lng.value = '121.53';
            const lat = el('input', 'input mono'); lat.value = '38.88';
            const addr = el('input', 'input'); addr.placeholder = '教学楼名称（可选）';
            const body = el('div', 'form-grid-2');
            body.appendChild(field('经度 (longitude)', lng));
            body.appendChild(field('纬度 (latitude)', lat));
            body.appendChild(field('地址描述（可选）', addr, '', 'form-span-2'));
            const foot = el('div', 'row-between btn-block');
            foot.appendChild(btn('取消', 'btn-sm', closeDrawer));
            foot.appendChild(safeActionBtn('确认定位签到', '立即提交', 'btn-primary btn-sm', async () => {
              const res = await client.signAttendance(platName, {
                attendance_id: r.attendance_id,
                longitude: lng.value.trim(),
                latitude: lat.value.trim(),
                address: addr.value.trim(),
              });
              toast(res.message || '签到请求已受理', 'ok');
              closeDrawer();
              renderAttendanceTab(host, platName, seq);
            }));
            openDrawer({ eyebrow: '东软定位签到', title: r.title, sub: `${r.course} · 场次 ${r.attendance_id}`, body, foot });
          });
          side.appendChild(signBtn);
        }
        append(item, main, side);
        list.appendChild(item);
      }
    }
    host.appendChild(card('课堂考勤', list, { flush: true }));
  } catch (e) {
    if (seq !== state.seq || e.kind === 'aborted') { return; }
    clear(host);
    host.appendChild(card('加载失败', emptyState('!', e.message || '获取考勤失败', '', [
      btn('重试', 'btn-sm', () => renderAttendanceTab(host, platName, seq)),
    ])));
  }
}

/* ================================================================ 视图 3：任务与记录（含统计） */

function buildJobRow(j) {
  const running = j.status === 'running';
  const ok = isJobSuccess(j.status);
  const stopped = isJobStopped(j.status);
  const row = el('div', 'list-row clickable');
  row.appendChild(statusDot(running ? 'pulse' : (ok ? 'ok' : (stopped ? 'warn' : 'danger'))));

  const main = el('div', 'list-main');
  const tl = el('div', 'list-title-line');
  tl.appendChild(el('span', 'list-title', j.title || `${platformLabel(j.platform)} · ${j.kind || '任务'}`));
  tl.appendChild(pill(platformLabel(j.platform)));
  if (j.account_label) { tl.appendChild(pill(j.account_label, 'accent')); }
  tl.appendChild(pill(jobStatusText(j.status), jobStatusTone(j.status)));
  const meta = el('div', 'list-meta');
  const subText = j.summary || latestJobLogText(j);
  if (subText) { meta.appendChild(el('span', '', subText)); }
  if (j.started_at) { meta.appendChild(el('span', 'mono', j.started_at)); }
  append(main, tl, meta);
  if (running) {
    const pct = computeJobProgress(j);
    main.appendChild(progressBar(pct, { label: '', caption: `${pct}%` }));
  }

  const side = el('div', 'list-side');
  if (running) {
    side.appendChild(btn('停止', 'btn-danger-ghost btn-sm', async (ev) => {
      ev.stopPropagation();
      await client.cancelJob(j.job_id).catch((e) => toast((e && e.message) || '停止失败', 'danger'));
      toast('已发送停止指令');
    }));
  }
  side.appendChild(btn('查看日志', 'btn-sm', (ev) => { ev.stopPropagation(); openJobLogDrawer(j); }));
  row.addEventListener('click', () => openJobLogDrawer(j));
  append(row, main, side);
  return row;
}

async function renderJobsView(root, seq) {
  clear(root);
  const currentTab = state.route.tab || 'active';

  const head = el('div', 'page-header');
  const left = el('div', '');
  const parallelN = runningJobs().length;
  append(
    left,
    el('h1', 'page-title', '任务与记录'),
    el('p', 'page-desc', parallelN > 1
      ? `当前有 ${parallelN} 个账号正在并发运行后台任务，点击任意一行可查看实时日志与进度。`
      : '集中查看多账号并发后台任务、历史跑批、提交记录与跨平台统计。'),
  );
  head.appendChild(left);
  root.appendChild(head);

  const tabBar = el('div', 'tabs');
  [
    ['active', '后台任务'],
    ['runs', '运行记录'],
    ['submissions', '提交记录'],
    ['stats', '跨平台统计'],
  ].forEach(([id, label]) => {
    const b = el('button', `tab-btn ${currentTab === id ? 'active' : ''}`, label);
    b.type = 'button';
    b.addEventListener('click', () => navigate('jobs', { tab: id }));
    tabBar.appendChild(b);
  });
  root.appendChild(tabBar);

  if (currentTab === 'active') {
    // 多账号存在任务时提供按账号快速筛选胶囊
    const acctBuckets = new Map();
    for (const j of state.jobs) {
      const key = String(j.account_id || j.account_label || '');
      if (!key) { continue; }
      const prev = acctBuckets.get(key) || { label: j.account_label || `账号 #${key}`, count: 0, running: 0 };
      prev.count += 1;
      if (j.status === 'running') { prev.running += 1; }
      acctBuckets.set(key, prev);
    }
    if (acctBuckets.size > 1) {
      const bar = el('div', 'jobs-filter-bar');
      const allBtn = el('button', `job-dock-chip ${!state.filters.jobAccount ? 'active' : ''}`.trim());
      allBtn.type = 'button';
      allBtn.textContent = `全部账号 (${state.jobs.length})`;
      allBtn.addEventListener('click', () => {
        state.filters.jobAccount = '';
        renderJobsView(root, seq);
      });
      bar.appendChild(allBtn);
      for (const [key, info] of acctBuckets.entries()) {
        const b = el('button', `job-dock-chip ${state.filters.jobAccount === key ? 'active' : ''}`.trim());
        b.type = 'button';
        if (info.running) { b.appendChild(statusDot('pulse')); }
        b.appendChild(el('span', '', `${info.label} (${info.count})`));
        b.addEventListener('click', () => {
          state.filters.jobAccount = key;
          renderJobsView(root, seq);
        });
        bar.appendChild(b);
      }
      root.appendChild(bar);
    }

    const jobsList = el('div', 'list');
    jobsList.dataset.activeJobsList = '1';
    root.appendChild(card(
      parallelN ? `后台任务列表（${parallelN} 个并发运行中）` : '后台任务列表',
      jobsList,
      { flush: true },
    ));
    refreshActiveJobsListDom();
    syncLiveState();
    return;
  }

  const host = el('div', 'stack-md');
  host.appendChild(card(null, skeleton(4)));
  root.appendChild(host);

  try {
    if (currentTab === 'runs') {
      const res = await client.getRuns();
      if (seq !== state.seq) { return; }
      clear(host);
      const runs = (res && res.runs) || [];
      const list = el('div', 'list');
      if (!runs.length) { list.appendChild(emptyState('·', '暂无运行记录')); }
      for (const r of runs) {
        const row = el('div', 'list-row');
        const ok = r.status === 'succeeded' || r.status === 'ok';
        const skipped = r.status === 'skipped';
        const running = r.status === 'running';
        const dotTone = ok ? 'ok' : (skipped ? 'warn' : (running ? 'pulse' : 'danger'));
        const badgeTone = ok ? 'ok' : (skipped ? 'warn' : (running ? 'accent' : 'danger'));
        const badgeText = ok ? '成功' : (skipped ? '跳过' : (running ? '运行中' : (r.status === 'failed' ? '失败' : r.status)));
        row.appendChild(statusDot(dotTone));
        const main = el('div', 'list-main');
        const tl = el('div', 'list-title-line');
        tl.appendChild(el('span', 'list-title', r.assignment_id || `#${r.id}`));
        tl.appendChild(pill(platformLabel(r.platform)));
        if (r.dry_run) { tl.appendChild(pill('干跑')); }
        const meta = el('div', 'list-meta');
        meta.appendChild(el('span', 'mono', r.started_at || r.created_at || '—'));
        if (r.attempts) { meta.appendChild(el('span', '', `尝试 ${r.attempts} 次`)); }
        if (r.error || r.note) { meta.appendChild(el('span', '', r.error || r.note)); }
        append(main, tl, meta);
        append(row, main, el('div', 'list-side', pill(badgeText, badgeTone)));
        list.appendChild(row);
      }
      host.appendChild(card(`运行记录 (${runs.length})`, list, { flush: true }));
    } else if (currentTab === 'submissions') {
      const res = await client.getSubmissions();
      if (seq !== state.seq) { return; }
      clear(host);
      const subs = (res && res.submissions) || [];
      if (!subs.length) {
        host.appendChild(card('提交记录', emptyState('·', '暂无提交记录')));
      } else {
        host.appendChild(card(`提交记录 (${subs.length})`, renderTable([
          { key: 'platform', label: '平台' },
          { key: 'assignment_id', label: '作业号', mono: true },
          { key: 'score', label: '得分', mono: true },
          { key: 'ok', label: '结果' },
          { key: 'message', label: '说明' },
          { key: 'time', label: '提交时间', mono: true },
        ], subs.map((s) => ({
          ...s,
          platform: platformLabel(s.platform),
          ok: s.ok ? '成功' : '失败',
          time: s.created_at || s.submitted_at || '—',
        }))), { flush: true }));
      }
    } else {
      const res = await client.getStatistics();
      if (seq !== state.seq) { return; }
      clear(host);
      if (res?.summary && state.overview) {
        state.overview.activity = res.summary;
        if (res.bank) { state.overview.bank = res.bank; }
        renderShell();
      }
      const sum = res?.summary || null;
      if (sum) {
        const kpis = el('div', 'kpi-grid');
        [
          { label: '累计执行', val: String(sum.total ?? 0), sub: `后台任务 ${sum.jobs_total ?? 0} · 跑批 ${sum.runs_total ?? 0}` },
          { label: '成功 / 失败', val: `${sum.succeeded ?? 0} / ${sum.failed ?? 0}`, sub: `跳过 ${sum.skipped ?? 0} · 取消 ${sum.cancelled ?? 0}` },
          { label: '累计提交', val: String(sum.submissions ?? 0), sub: `成功提交 ${sum.submit_ok ?? 0}` },
          { label: '题库沉淀', val: String(sum.questions ?? res?.bank?.total ?? 0), sub: res?.bank?.accuracy != null ? `判分准确率 ${(res.bank.accuracy * 100).toFixed(1)}%` : '每次作答自动入库' },
        ].forEach((k) => {
          const c = el('div', 'kpi-card');
          append(c, el('span', 'kpi-label', k.label), el('span', 'kpi-value mono', k.val), el('span', 'kpi-sub', k.sub));
          kpis.appendChild(c);
        });
        host.appendChild(kpis);
      }
      const rows = Array.isArray(res?.platforms) ? res.platforms
        : (Array.isArray(res?.by_platform) ? res.by_platform : []);
      if (!rows.length) {
        host.appendChild(card('跨平台统计', emptyState('·', '暂无统计数据')));
      } else {
        host.appendChild(card('跨平台运行统计', renderTable([
          { key: 'platform', label: '平台' },
          { key: 'jobs_total', label: '后台任务', mono: true },
          { key: 'runs_total', label: '跑批记录', mono: true },
          { key: 'total', label: '总执行', mono: true },
          { key: 'succeeded', label: '成功', mono: true },
          { key: 'failed', label: '失败', mono: true },
          { key: 'skipped_cancelled', label: '跳过/取消', mono: true },
          { key: 'submissions', label: '提交数', mono: true },
          { key: 'questions', label: '题库数', mono: true },
          { key: 'accuracy', label: '准确率', mono: true },
        ], rows.map((r) => ({
          ...r,
          platform: platformLabel(r.platform),
          jobs_total: r.jobs_total ?? 0,
          runs_total: r.runs_total ?? 0,
          total: r.total ?? r.runs ?? 0,
          skipped_cancelled: (r.skipped ?? 0) + (r.cancelled ?? 0),
          questions: r.questions ?? r.bank_total ?? 0,
          accuracy: r.accuracy != null ? `${(Number(r.accuracy) * 100).toFixed(1)}%` : '—',
        }))), { flush: true }));
      }
    }
  } catch (e) {
    clear(host);
    host.appendChild(card('加载失败', emptyState('!', e.message || '')));
  }
}

/* ================================================================ 视图 4：题库 */

async function renderBankView(root, seq) {
  clear(root);
  const head = el('div', 'page-header');
  const left = el('div', '');
  append(left, el('h1', 'page-title', '题库'), el('p', 'page-desc', '判分准确率、来源构成与题目沉淀。'));
  head.appendChild(left);
  root.appendChild(head);

  const toolbar = el('div', 'toolbar');
  const platSel = el('select', 'select select-sm toolbar-select');
  platSel.appendChild(el('option', '', '全部平台'));
  for (const p of state.platforms) {
    const opt = el('option', '', p.display_name || p.name);
    opt.value = p.name;
    if (state.filters.bankPlatform === p.name) { opt.selected = true; }
    platSel.appendChild(opt);
  }
  const searchInput = el('input', 'input input-sm toolbar-search');
  searchInput.type = 'search';
  searchInput.placeholder = '搜索题干或答案关键词（有条目时可用）…';
  searchInput.value = state.filters.bankSearch;
  append(toolbar, platSel, searchInput);
  root.appendChild(toolbar);

  const host = el('div', 'stack-md');
  host.appendChild(card(null, skeleton(4)));
  root.appendChild(host);

  try {
    const b = await client.getBank(state.filters.bankPlatform || '');
    if (seq !== state.seq) { return; }
    if (!state.filters.bankPlatform && state.overview) {
      state.overview.bank = b;
      renderShell();
    }
    clear(host);

    const kpis = el('div', 'kpi-grid');
    [
      { label: '题目总数', val: String(b.total ?? '—'), sub: b.db_path || '' },
      { label: '已判分', val: String(b.graded ?? '—'), sub: `正确 ${b.correct ?? 0}` },
      { label: '准确率', val: b.accuracy != null ? `${(b.accuracy * 100).toFixed(1)}%` : '—', sub: '仅统计平台已判分题目' },
      { label: '未判分', val: String(b.ungraded ?? '—'), sub: '待平台出分回填' },
    ].forEach((k) => {
      const c = el('div', 'kpi-card');
      append(c, el('span', 'kpi-label', k.label), el('span', 'kpi-value mono', k.val), el('span', 'kpi-sub', k.sub));
      kpis.appendChild(c);
    });
    host.appendChild(kpis);

    const sources = Object.entries(b.by_source || {}).map(([label, value]) => ({ label, value })).sort((a, x) => x.value - a.value);
    const plats = Object.entries(b.by_platform || {}).map(([k, value]) => ({ label: platformLabel(k), value })).sort((a, x) => x.value - a.value);
    if (sources.length || plats.length) {
      const grid = el('div', 'course-grid');
      if (sources.length) { grid.appendChild(card('按答案来源构成', renderBars(sources))); }
      if (plats.length) { grid.appendChild(card('按平台分布（全量）', renderBars(plats))); }
      host.appendChild(grid);
    }

    const items = b.items || b.questions || [];
    if (items.length) {
      const itemsHost = el('div', '');
      host.appendChild(itemsHost);
      const paintItems = () => {
        clear(itemsHost);
        const q = state.filters.bankSearch.trim().toLowerCase();
        const filtered = items.filter((it) => !q || `${it.stem || ''} ${it.answer || ''}`.toLowerCase().includes(q));
        const list = el('div', 'list');
        if (!filtered.length) { list.appendChild(emptyState('▤', '没有匹配的题目')); }
        for (const it of filtered) {
          const row = el('div', 'list-row');
          row.appendChild(statusDot(it.verified ? 'ok' : 'accent'));
          const main = el('div', 'list-main');
          main.appendChild(el('div', 'list-title', it.stem || '—'));
          const meta = el('div', 'list-meta');
          meta.appendChild(el('span', '', `答案：${it.answer || '—'}`));
          if (it.platform) { meta.appendChild(pill(platformLabel(it.platform))); }
          if (it.verified) { meta.appendChild(pill('已验证', 'ok')); }
          main.appendChild(meta);
          append(row, main, el('div', 'list-side', el('span', 'small faint mono', it.hits ? `命中 ${it.hits}` : '')));
          list.appendChild(row);
        }
        itemsHost.appendChild(card(`题库条目 (${filtered.length})`, list, { flush: true }));
      };
      searchInput.addEventListener('input', () => { state.filters.bankSearch = searchInput.value; paintItems(); });
      paintItems();
    }

    platSel.addEventListener('change', () => {
      state.filters.bankPlatform = platSel.value;
      renderBankView(root, seq);
    });
  } catch (e) {
    clear(host);
    host.appendChild(card('题库加载失败', emptyState('!', e.message || '')));
  }
}

/* ================================================================ 视图 5：多账号管理与独立进度 */

function upsertAccountLocal(fresh) {
  if (!fresh || !fresh.id) { return; }
  const idx = state.accounts.findIndex((a) => a.id === fresh.id);
  if (idx >= 0) {
    state.accounts[idx] = fresh;
  } else {
    state.accounts.push(fresh);
  }
}

function openAccountEditDrawer(acct, onSaved) {
  const body = el('div', 'stack-md');
  const labelInp = el('input', 'input');
  labelInp.value = acct.label || '';
  labelInp.placeholder = '例如：张三主力号 / 小号（方便识别）';
  const userInp = el('input', 'input mono');
  userInp.value = acct.username || '';
  userInp.placeholder = '平台用户名 / 手机号 / 学号';

  body.appendChild(field('账号备注 / 昵称', labelInp, '同一人的多个平台填相同备注前缀，按人员分组会自动归在一起'));
  body.appendChild(field('平台用户名', userInp));

  // 自动续期设置
  const autoBox = el('div', 'stack-sm');
  const autoCb = el('input');
  autoCb.type = 'checkbox';
  autoCb.checked = !!acct.auto_login;
  const autoChip = el('label', `toggle-chip ${autoCb.checked ? 'active' : ''}`);
  append(autoChip, autoCb, el('span', '', '会话过期时自动重登（本机加密保存密码）'));
  const pwInp = el('input', 'input mono');
  pwInp.type = 'password';
  pwInp.placeholder = acct.auto_login ? '留空保持已记住的密码；填写则更新' : '开启自动续期需输入一次平台密码';
  const pwField = field('平台密码（开启自动续期用）', pwInp);
  pwField.hidden = !autoCb.checked;
  autoCb.addEventListener('change', () => {
    autoChip.classList.toggle('active', autoCb.checked);
    pwField.hidden = !autoCb.checked;
  });
  append(autoBox, autoChip, pwField);
  body.appendChild(card('自动续期', autoBox));

  const errBox = el('div', 'alert alert-danger');
  errBox.hidden = true;
  body.appendChild(errBox);

  const saveBtn = btn('保存修改', 'btn-primary btn-sm', async () => {
    errBox.hidden = true;
    saveBtn.disabled = true;
    saveBtn.textContent = '保存中…';
    try {
      const updated = await client.updateAccount(acct.id, {
        label: labelInp.value.trim(),
        username: userInp.value.trim() || acct.username,
      });
      upsertAccountLocal(updated);
      const wantAuto = autoCb.checked;
      if (wantAuto !== !!acct.auto_login || (wantAuto && pwInp.value)) {
        await client.setAutoLogin(acct.id, { enabled: wantAuto, password: pwInp.value });
      }
      toast('账号信息已更新', 'ok');
      closeDrawer();
      if (onSaved) { onSaved(); }
    } catch (e) {
      errBox.textContent = (e && e.message) || '保存失败';
      errBox.hidden = false;
    } finally {
      saveBtn.disabled = false;
      saveBtn.textContent = '保存修改';
    }
  });

  const foot = el('div', 'row-between btn-block');
  foot.appendChild(btn('取消', 'btn-sm', closeDrawer));
  foot.appendChild(saveBtn);

  openDrawer({
    eyebrow: `${platformLabel(acct.platform)} · 编辑账号`,
    title: acct.label || acct.username,
    sub: `账号 ID #${acct.id} · ${acct.username || ''}`,
    body,
    foot,
  });
}

function renderAccountsBoard(root, { standalone = true } = {}) {
  const wrap = el('div', 'stack-lg');
  if (standalone) {
    const head = el('div', 'page-header');
    const left = el('div', '');
    append(
      left,
      el('h1', 'page-title', '多账号管理'),
      el('p', 'page-desc', '同一平台可绑定多个账号，每个账号独立保存会话并单独拉取、展示自己的学习与作业进度。'),
    );
    const headActs = el('div', 'row');
    headActs.appendChild(btn('+ 添加新账号', 'btn-primary', () => {
      openAccountWizard({
        client,
        platforms: state.platforms,
        defaultPlatform: state.filters.acctPlatform || '',
        onSuccess: () => reloadBootstrap(),
      });
    }));
    append(head, left, headActs);
    wrap.appendChild(head);
  }

  const kpiHost = el('div', '');
  const toolbarHost = el('div', '');
  const bulkBanner = el('div', 'alert');
  bulkBanner.hidden = true;
  const gridHost = el('div', 'stack-lg');
  append(wrap, kpiHost, toolbarHost, bulkBanner, gridHost);
  root.appendChild(wrap);

  function filteredAccounts() {
    const q = state.filters.acctSearch.trim().toLowerCase();
    const pf = state.filters.acctPlatform;
    return state.accounts.filter((a) => {
      if (pf && a.platform !== pf) { return false; }
      if (q) {
        const hay = `${a.label || ''} ${a.username || ''} ${a.platform || ''} ${platformLabel(a.platform)}`.toLowerCase();
        if (!hay.includes(q)) { return false; }
      }
      return true;
    });
  }

  async function syncSingle(acct, { silent = false } = {}) {
    if (state.syncingAccounts.has(acct.id)) { return; }
    state.syncingAccounts.add(acct.id);
    paintAll();
    try {
      const res = await client.syncAccountProgress(acct.id);
      if (res && res.account) { upsertAccountLocal(res.account); }
      if (!silent) {
        if (res && res.ok) {
          toast(`已更新「${acct.label || acct.username}」进度`, 'ok');
        } else {
          toast(`「${acct.label || acct.username}」同步失败：${(res && res.error) || '请检查会话'}`, 'danger');
        }
      }
    } catch (e) {
      if (!silent) {
        toast(`「${acct.label || acct.username}」同步异常：${(e && e.message) || ''}`, 'danger');
      }
    } finally {
      state.syncingAccounts.delete(acct.id);
      paintAll();
    }
  }

  async function syncAllVisible() {
    if (state.bulkSync.active) {
      state.bulkSync.cancel = true;
      paintBulkBanner();
      return;
    }
    const list = filteredAccounts();
    if (!list.length) { toast('当前筛选下没有可同步的账号'); return; }
    state.bulkSync = { active: true, done: 0, total: list.length, current: '', cancel: false };
    paintToolbar();
    paintBulkBanner();
    let okCount = 0;
    let failCount = 0;
    for (const a of list) {
      if (state.bulkSync.cancel) { break; }
      state.bulkSync.current = `${platformLabel(a.platform)} · ${a.label || a.username}`;
      paintBulkBanner();
      await syncSingle(a, { silent: true });
      const fresh = state.accounts.find((x) => x.id === a.id) || a;
      if (fresh.progress && fresh.progress.ok) { okCount += 1; } else { failCount += 1; }
      state.bulkSync.done += 1;
      paintBulkBanner();
    }
    const cancelled = state.bulkSync.cancel;
    state.bulkSync = { active: false, done: 0, total: 0, current: '', cancel: false };
    paintAll();
    toast(
      cancelled
        ? `已停止批量同步（成功 ${okCount}，失败 ${failCount}）`
        : `全部进度同步完成：成功 ${okCount} 个${failCount ? `，失败 ${failCount} 个` : ''}`,
      failCount ? 'danger' : 'ok',
    );
  }

  function paintKpis() {
    clear(kpiHost);
    const all = state.accounts;
    const platSet = new Set(all.map((a) => a.platform));
    const expired = all.filter((a) => a.last_login_ok === false).length;
    const synced = all.filter((a) => a.progress && a.progress.ok);
    const pcts = synced.map((a) => a.progress.progress_pct).filter((n) => typeof n === 'number');
    const avgPct = pcts.length ? Math.round(pcts.reduce((s, n) => s + n, 0) / pcts.length) : null;
    const totalPending = synced.reduce((s, a) => s + (Number(a.progress.assignment_pending) || 0), 0);
    const totalStudySec = synced.reduce((s, a) => s + (Number(a.progress.study_seconds) || 0), 0);

    const runningN = runningJobs().length;
    const kpis = el('div', 'kpi-grid');
    [
      { label: '已绑定账号', val: String(all.length), sub: `覆盖 ${platSet.size} 个平台` },
      { label: '并发运行中', val: `${runningN} 个`, sub: runningN ? '多账号并行执行互不干扰' : `会话正常 ${all.length - expired}/${all.length}` },
      { label: '已同步独立进度', val: `${synced.length} / ${all.length}`, sub: avgPct != null ? `已同步平均进度 ${avgPct}%` : '点「全部刷新进度」拉取' },
      {
        label: '跨账号待办 / 时长',
        val: totalPending ? `${totalPending} 项` : (totalStudySec ? formatStudySeconds(totalStudySec) : '0 项'),
        sub: totalStudySec ? `U校园累计必修时长 ${formatStudySeconds(totalStudySec)}` : '汇总已同步账号的待办作业',
      },
    ].forEach((k) => {
      const c = el('div', 'kpi-card');
      append(c, el('span', 'kpi-label', k.label), el('span', 'kpi-value mono', k.val), el('span', 'kpi-sub', k.sub));
      kpis.appendChild(c);
    });
    kpiHost.appendChild(kpis);
  }

  function paintBulkBanner() {
    if (!state.bulkSync.active) {
      bulkBanner.hidden = true;
      return;
    }
    bulkBanner.hidden = false;
    bulkBanner.textContent = state.bulkSync.cancel
      ? `正在停止同步（已完成 ${state.bulkSync.done}/${state.bulkSync.total}）…`
      : `正在独立同步各账号进度（${state.bulkSync.done}/${state.bulkSync.total}）：${state.bulkSync.current}…`;
  }

  function paintToolbar() {
    clear(toolbarHost);
    const bar = el('div', 'toolbar');

    const searchInp = el('input', 'input input-sm toolbar-search');
    searchInp.type = 'search';
    searchInp.placeholder = '按备注、用户名或平台搜索账号…';
    searchInp.value = state.filters.acctSearch;
    searchInp.addEventListener('input', () => {
      state.filters.acctSearch = searchInp.value;
      paintGrid();
    });

    const platSel = el('select', 'select select-sm toolbar-select');
    const optAll = el('option', '', `全部平台 (${state.accounts.length})`);
    optAll.value = '';
    platSel.appendChild(optAll);
    for (const p of state.platforms) {
      const cnt = accountsOf(p.name).length;
      const opt = el('option', '', `${p.display_name || p.name} (${cnt})`);
      opt.value = p.name;
      if (state.filters.acctPlatform === p.name) { opt.selected = true; }
      platSel.appendChild(opt);
    }
    platSel.addEventListener('change', () => {
      state.filters.acctPlatform = platSel.value;
      paintGrid();
    });

    const seg = el('div', 'segmented');
    [
      ['platform', '按平台分组'],
      ['user', '按账号归属分组'],
      ['flat', '平铺对比'],
    ].forEach(([id, lbl]) => {
      const b = el('button', `seg-btn ${state.filters.acctGroupBy === id ? 'active' : ''}`, lbl);
      b.type = 'button';
      b.addEventListener('click', () => {
        state.filters.acctGroupBy = id;
        paintToolbar();
        paintGrid();
      });
      seg.appendChild(b);
    });

    const syncAllBtn = btn(
      state.bulkSync.active ? '停止同步' : '全部刷新进度',
      state.bulkSync.active ? 'btn-danger-ghost btn-sm' : 'btn-soft btn-sm',
      syncAllVisible,
    );

    append(bar, searchInp, platSel, seg, syncAllBtn);
    toolbarHost.appendChild(bar);
  }

  function buildAccountCard(a) {
    const expired = a.last_login_ok === false;
    const syncing = state.syncingAccounts.has(a.id);
    const runningJob = state.jobs.find((j) => j.status === 'running' && j.account_id === a.id);

    const cardEl = el('div', `acct-card ${a.is_active ? 'is-active' : ''}`.trim());

    // 卡片头
    const head = el('div', 'acct-card-head');
    const idWrap = el('div', 'acct-card-id');
    idWrap.appendChild(statusDot(runningJob ? 'pulse' : (expired ? 'danger' : 'ok')));
    const titleCol = el('div', '');
    titleCol.appendChild(el('div', 'acct-card-title', a.label || a.username || `账号 #${a.id}`));
    const subParts = [];
    if (a.username) { subParts.push(a.username); }
    if (a.last_login_at) { subParts.push(`登录 ${a.last_login_at}`); }
    titleCol.appendChild(el('div', 'small muted mono', subParts.join(' · ') || '—'));
    idWrap.appendChild(titleCol);

    const badges = el('div', 'row');
    badges.appendChild(pill(platformLabel(a.platform)));
    if (a.is_active) { badges.appendChild(pill('当前号', 'accent')); }
    if (a.auto_login) { badges.appendChild(pill('自动续期', 'ok')); }
    if (expired) { badges.appendChild(pill('会话过期', 'danger')); }
    append(head, idWrap, badges);
    cardEl.appendChild(head);

    // 该账号实时后台任务容器（轮询时原地局部刷新，不重建整页）
    const runningHost = el('div', '');
    runningHost.dataset.acctRunningHost = String(a.id);
    renderAccountRunningSlot(runningHost, a.id);
    cardEl.appendChild(runningHost);

    // 独立进度区块
    const pBox = el('div', 'acct-progress-box');
    const p = a.progress;
    if (syncing) {
      pBox.appendChild(skeleton(2));
      pBox.appendChild(el('div', 'small muted', '正在独立拉取该账号的课程与作业进度…'));
    } else if (p && p.ok) {
      const cap = accountProgressCaption(p);
      if (cap) {
        pBox.appendChild(progressBar(cap.pct, { label: cap.label, caption: cap.caption }));
      }
      const statRow = el('div', 'row');
      statRow.appendChild(pill(`课程 ${p.course_count ?? 0} 门`));
      if (p.assignment_total > 0) {
        statRow.appendChild(pill(`待办 ${p.assignment_pending ?? 0} 项`, p.assignment_pending > 0 ? 'warn' : 'ok'));
        statRow.appendChild(pill(`已完成 ${p.assignment_done ?? 0}/${p.assignment_total}`));
        if (p.assignment_overdue > 0) {
          statRow.appendChild(pill(`已过期 ${p.assignment_overdue}`, 'danger'));
        }
      }
      if (p.points_total > 0) {
        statRow.appendChild(pill(`${p.points_label || '任务点'} ${p.points_done}/${p.points_total}`, 'accent'));
      }
      if (p.study_seconds != null) {
        statRow.appendChild(pill(`必修时长 ${formatStudySeconds(p.study_seconds)}`, 'accent'));
      }
      pBox.appendChild(statRow);

      const courses = Array.isArray(p.courses) ? p.courses : [];
      if (courses.length) {
        const det = el('details', 'details-box');
        det.appendChild(el('summary', '', `展开各课程独立进度（${courses.length} 门）`));
        const list = el('div', 'details-stack');
        const cList = el('div', 'acct-course-list');
        for (const c of courses) {
          const item = el('div', 'acct-course-item');
          const top = el('div', 'acct-course-top');
          top.appendChild(el('span', 'truncate', c.name || c.id));
          const rightMeta = el('div', 'row');
          if (c.study_duration && c.study_duration !== '00:00:00') {
            rightMeta.appendChild(pill(c.study_duration, 'accent'));
          }
          if (c.pending > 0) { rightMeta.appendChild(pill(`待办 ${c.pending}`, 'warn')); }
          if (c.progress_text) { rightMeta.appendChild(el('span', 'small muted mono', c.progress_text)); }
          top.appendChild(rightMeta);
          item.appendChild(top);
          if (typeof c.progress_pct === 'number') {
            item.appendChild(progressBar(c.progress_pct));
          }
          cList.appendChild(item);
        }
        list.appendChild(cList);
        det.appendChild(list);
        pBox.appendChild(det);
      }

      if (p.synced_at || a.progress_updated_at) {
        pBox.appendChild(el('div', 'small faint mono', `独立进度同步于 ${p.synced_at || a.progress_updated_at}`));
      }
    } else if (p && p.ok === false) {
      pBox.appendChild(el('div', 'alert alert-warn', `进度同步失败：${p.error || '会话已失效，请重新登录'}`));
      if (p.synced_at) {
        pBox.appendChild(el('div', 'small faint mono', `尝试于 ${p.synced_at}`));
      }
    } else {
      pBox.appendChild(el('div', 'small muted', '尚未同步该账号进度，点下方「刷新进度」即可独立读取（不会切换其他账号）。'));
    }
    cardEl.appendChild(pBox);

    // 操作按钮区
    const acts = el('div', 'acct-actions');
    acts.appendChild(btn('进入工作区', 'btn-primary btn-sm', async () => {
      await switchPlatformAccount(a.id, {
        silent: true,
        navigateTo: { view: 'platform', opts: { platform: a.platform, tab: a.platform === 'unipus' ? 'courses' : 'assignments' } },
      });
    }));

    const syncBtn = btn(syncing ? '同步中…' : '刷新进度', 'btn-soft btn-sm', () => syncSingle(a));
    syncBtn.disabled = syncing;
    acts.appendChild(syncBtn);

    if (!a.is_active) {
      acts.appendChild(btn('设为当前', 'btn-sm', async () => {
        await switchPlatformAccount(a.id);
      }));
    }

    acts.appendChild(btn('编辑', 'btn-ghost btn-sm', () => {
      openAccountEditDrawer(a, () => reloadBootstrap());
    }));
    acts.appendChild(btn('重登', 'btn-ghost btn-sm', () => {
      openAccountWizard({
        client, platforms: state.platforms, reloginAccount: a,
        onSuccess: () => { client.clearCache(a.platform); reloadBootstrap(); },
      });
    }));
    acts.appendChild(safeActionBtn('删除', '确认删除', 'btn-ghost btn-sm', async () => {
      try {
        await client.deleteAccount(a.id);
        client.clearCache(a.platform);
        toast('账号已删除', 'ok');
        await reloadBootstrap();
      } catch (e) {
        toast((e && e.message) || '删除账号失败', 'danger');
      }
    }));

    cardEl.appendChild(acts);
    return cardEl;
  }

  function paintGrid() {
    clear(gridHost);
    const list = filteredAccounts();
    if (!list.length) {
      gridHost.appendChild(card(null, emptyState(
        '🔑',
        state.accounts.length ? '没有匹配的账号' : '还没有绑定任何平台账号',
        state.accounts.length
          ? '试试清空搜索关键词或切换平台筛选。'
          : '点右上角「添加新账号」，可给同一平台绑定多个号并分别跟踪各自进度。',
        [btn('+ 添加新账号', 'btn-primary btn-sm', () => {
          openAccountWizard({ client, platforms: state.platforms, onSuccess: () => reloadBootstrap() });
        })],
      )));
      return;
    }

    const mode = state.filters.acctGroupBy;
    if (mode === 'flat') {
      const g = el('div', 'acct-grid');
      list.forEach((a) => g.appendChild(buildAccountCard(a)));
      gridHost.appendChild(g);
      return;
    }

    const groups = new Map();
    for (const a of list) {
      const key = mode === 'platform'
        ? a.platform
        : (a.username || a.label || `账号 #${a.id}`);
      if (!groups.has(key)) { groups.set(key, []); }
      groups.get(key).push(a);
    }

    for (const [key, items] of groups.entries()) {
      const sec = el('section', 'acct-group');
      const gHead = el('div', 'acct-group-head');
      const titleText = mode === 'platform' ? platformLabel(key) : `账号：${key}`;
      const leftRow = el('div', 'row');
      leftRow.appendChild(el('h2', 'acct-group-title', titleText));
      leftRow.appendChild(pill(`${items.length} 个账号`));

      const syncedItems = items.filter((x) => x.progress && x.progress.ok);
      const gPcts = syncedItems.map((x) => x.progress.progress_pct).filter((n) => typeof n === 'number');
      if (gPcts.length) {
        const avg = Math.round(gPcts.reduce((s, n) => s + n, 0) / gPcts.length);
        leftRow.appendChild(pill(`平均进度 ${avg}%`, avg >= 80 ? 'ok' : 'accent'));
      }
      gHead.appendChild(leftRow);

      if (mode === 'platform') {
        gHead.appendChild(btn('+ 给该平台添新号', 'btn-ghost btn-sm', () => {
          openAccountWizard({
            client, platforms: state.platforms, defaultPlatform: key,
            onSuccess: () => { client.clearCache(key); reloadBootstrap(); },
          });
        }));
      }

      const gGrid = el('div', 'acct-grid');
      items.forEach((a) => gGrid.appendChild(buildAccountCard(a)));
      append(sec, gHead, gGrid);
      gridHost.appendChild(sec);
    }
  }

  function paintAll() {
    paintKpis();
    paintToolbar();
    paintBulkBanner();
    paintGrid();
  }

  paintAll();
}

function renderAccountsView(root) {
  clear(root);
  renderAccountsBoard(root, { standalone: true });
}

/* ================================================================ 视图 6：账号与设置 */

async function renderSettingsView(root, seq) {
  clear(root);
  const currentTab = state.route.tab || 'accounts';

  const head = el('div', 'page-header');
  const left = el('div', '');
  append(left, el('h1', 'page-title', '账号与设置'), el('p', 'page-desc', '管理平台账号、大模型配置、系统运行参数与用户权限。'));
  const headActs = el('div', 'row');
  if (currentTab === 'accounts') {
    headActs.appendChild(btn('+ 绑定平台账号', 'btn-primary', () => {
      openAccountWizard({ client, platforms: state.platforms, onSuccess: () => reloadBootstrap() });
    }));
  }
  append(head, left, headActs);
  root.appendChild(head);

  const tabs = [
    ['accounts', '平台账号'],
    ['monitor', '智能提醒与飞书'],
    ['llm', '大模型 (LLM)'],
    ['modules', '模块管理'],
    ['system', '系统与定时任务'],
  ];
  if (state.isSuper) { tabs.push(['users', '用户管理']); }

  const tabBar = el('div', 'tabs');
  tabs.forEach(([id, label]) => {
    const b = el('button', `tab-btn ${currentTab === id ? 'active' : ''}`, label);
    b.type = 'button';
    b.addEventListener('click', () => navigate('settings', { tab: id }));
    tabBar.appendChild(b);
  });
  root.appendChild(tabBar);

  if (currentTab === 'accounts') {
    renderAccountsBoard(root, { standalone: false });
    return;
  }

  if (currentTab === 'monitor') {
    const monHost = el('div', 'stack-md');
    root.appendChild(monHost);
    try {
      const mod = await import('./workspaces/monitor.js?v=5');
      if (seq !== state.seq) { return; }
      await mod.renderMonitorSettingsTab(monHost, {
        client,
        isSuper: state.isSuper,
        seq,
        isCurrentSeq: () => seq === state.seq,
      });
    } catch (e) {
      if (seq !== state.seq) { return; }
      monHost.appendChild(card('加载失败', emptyState('!', (e && e.message) || '加载智能提醒页面失败')));
    }
    return;
  }

  const host = el('div', 'stack-md');
  host.appendChild(card(null, skeleton(4)));
  root.appendChild(host);

  try {
    if (currentTab === 'modules') {
      await renderModulesPanel({
        host,
        client,
        isSuper: state.isSuper,
        onRefresh: () => renderSettingsView(root, seq),
      });
      return;
    }

    if (currentTab === 'users') {
      const res = await client.getUsers();
      if (seq !== state.seq) { return; }
      clear(host);
      const users = (res && res.users) || [];
      state.users = users;

      // 新建用户卡片
      const uInp = el('input', 'input mono'); uInp.placeholder = '用户名';
      const pInp = el('input', 'input mono'); pInp.type = 'password'; pInp.placeholder = '至少 8 位';
      const rSel = el('select', 'select');
      rSel.appendChild(el('option', '', '普通用户')).value = 'user';
      const oAdm = el('option', '', '超级管理员'); oAdm.value = 'superadmin'; rSel.appendChild(oAdm);
      const nInp = el('input', 'input'); nInp.placeholder = '备注（可选）';
      const fGrid = el('div', 'form-grid-2');
      fGrid.appendChild(field('用户名', uInp));
      fGrid.appendChild(field('初始密码', pInp));
      fGrid.appendChild(field('角色', rSel));
      fGrid.appendChild(field('备注', nInp));
      const addWrap = el('div', 'stack-md');
      addWrap.appendChild(fGrid);
      addWrap.appendChild(btn('创建用户', 'btn-primary btn-sm', async () => {
        if (!uInp.value.trim() || pInp.value.length < 8) { toast('用户名必填且密码至少 8 位', 'danger'); return; }
        try {
          await client.createUser({ username: uInp.value.trim(), password: pInp.value, role: rSel.value, note: nInp.value.trim() });
          toast('用户已创建', 'ok');
          renderSettingsView(root, seq);
        } catch (e) {
          toast((e && e.message) || '创建用户失败', 'danger');
        }
      }));
      host.appendChild(card('新建控制台用户', addWrap));

      const uList = el('div', 'list');
      for (const u of users) {
        const row = el('div', 'list-row');
        row.appendChild(statusDot(u.disabled ? 'danger' : 'ok'));
        const main = el('div', 'list-main');
        const tl = el('div', 'list-title-line');
        tl.appendChild(el('span', 'list-title mono', u.username));
        tl.appendChild(pill(u.role === 'superadmin' ? '超管' : '普通用户', u.role === 'superadmin' ? 'accent' : ''));
        if (u.disabled) { tl.appendChild(pill('已停用', 'danger')); }
        const meta = el('div', 'list-meta');
        meta.appendChild(el('span', '', `${u.account_count || 0} 个平台账号`));
        if (u.note) { meta.appendChild(el('span', '', u.note)); }
        append(main, tl, meta);

        const side = el('div', 'list-side');
        side.appendChild(btn(u.disabled ? '启用' : '停用', 'btn-sm', async () => {
          await client.updateUser(u.id, { disabled: !u.disabled });
          toast(u.disabled ? '已启用' : '已停用', 'ok');
          renderSettingsView(root, seq);
        }));
        side.appendChild(safeActionBtn('删除', '确认删除', 'btn-ghost btn-sm', async () => {
          await client.deleteUser(u.id);
          toast('用户已删除');
          renderSettingsView(root, seq);
        }));
        append(row, main, side);
        uList.appendChild(row);
      }
      host.appendChild(card(`用户列表 (${users.length})`, uList, { flush: true }));
      return;
    }

    const data = await client.getSettings();
    if (seq !== state.seq) { return; }
    clear(host);

    if (currentTab === 'llm') {
      const llm = data.llm || {};
      const editable = !!(llm.editable && state.isSuper);
      const baseUrl = el('input', 'input mono'); baseUrl.value = llm.api_base || ''; baseUrl.placeholder = 'https://api.deepseek.com/v1';
      const model = el('input', 'input mono'); model.value = llm.model || ''; model.placeholder = 'deepseek-chat';
      const apiKey = el('input', 'input mono'); apiKey.type = 'password'; apiKey.placeholder = llm.api_key_set ? '已设置（留空不改）' : '输入 API Key';
      const timeout = el('input', 'input mono'); timeout.type = 'number'; timeout.value = String(llm.timeout || 60);
      const temp = el('input', 'input mono'); temp.type = 'number'; temp.step = '0.1'; temp.value = String(llm.temperature ?? 0);

      const mainGrid = el('div', 'form-grid-2');
      mainGrid.appendChild(field('接口地址 (OpenAI 兼容)', baseUrl));
      mainGrid.appendChild(field('主力答题模型', model));
      mainGrid.appendChild(field('API Key', apiKey, '只写不读，保存在本机数据库'));
      mainGrid.appendChild(field('超时（秒）', timeout));
      mainGrid.appendChild(field('温度 (temperature)', temp, '答题建议 0'));

      const ocrModel = el('input', 'input mono'); ocrModel.value = llm.ocr_model || ''; ocrModel.placeholder = '留空跟随主模型';
      const ocrBase = el('input', 'input mono'); ocrBase.value = llm.ocr_api_base || ''; ocrBase.placeholder = '留空同主接口';
      const ocrKey = el('input', 'input mono'); ocrKey.type = 'password'; ocrKey.placeholder = llm.ocr_api_key_set ? '已设置' : '留空继承主 Key';
      const escThreshold = el('input', 'input mono'); escThreshold.type = 'number'; escThreshold.step = '0.05'; escThreshold.value = String(llm.escalate_threshold || 0);
      const fbModel = el('input', 'input mono'); fbModel.value = llm.fallback_model || ''; fbModel.placeholder = '更强备用模型名';
      const fbBase = el('input', 'input mono'); fbBase.value = llm.fallback_api_base || ''; fbBase.placeholder = '留空同主接口';
      const fbKey = el('input', 'input mono'); fbKey.type = 'password'; fbKey.placeholder = llm.fallback_api_key_set ? '已设置' : '留空继承主 Key';

      const adv = el('details', 'details-box');
      adv.appendChild(el('summary', '', '进阶配置：读图 OCR 与低置信度升级（按需展开）'));
      const advInner = el('div', 'details-inner');
      advInner.appendChild(field('OCR / 视觉模型', ocrModel));
      advInner.appendChild(field('OCR 接口地址', ocrBase));
      advInner.appendChild(field('OCR API Key', ocrKey));
      advInner.appendChild(field('升级阈值 (0=关闭)', escThreshold));
      advInner.appendChild(field('升级备用模型', fbModel));
      advInner.appendChild(field('备用模型地址', fbBase));
      advInner.appendChild(field('备用模型 Key', fbKey, '', 'form-span-2'));
      adv.appendChild(advInner);

      const formWrap = el('div', 'stack-md');
      formWrap.appendChild(mainGrid);
      formWrap.appendChild(adv);

      if (editable) {
        const actRow = el('div', 'row');
        const saveLlmBtn = btn('保存全部配置', 'btn-primary', async () => {
          saveLlmBtn.disabled = true; saveLlmBtn.textContent = '保存中…';
          try {
            const savedLlm = await client.saveLlm({
              base_url: baseUrl.value.trim(), model: model.value.trim(), api_key: apiKey.value,
              timeout: Number(timeout.value) || 60, temperature: Number(temp.value) || 0,
              ocr_model: ocrModel.value.trim(), ocr_base_url: ocrBase.value.trim(), ocr_api_key: ocrKey.value,
              escalate_threshold: Number(escThreshold.value) || 0,
              fallback_model: fbModel.value.trim(), fallback_base_url: fbBase.value.trim(), fallback_api_key: fbKey.value,
            });
            state.overview = { ...(state.overview || {}), llm: savedLlm };
            toast('大模型配置已保存，立即生效', 'ok');
            renderSettingsView(root, seq);
          } catch (e) {
            toast((e && e.message) || '保存大模型配置失败', 'danger');
            saveLlmBtn.disabled = false; saveLlmBtn.textContent = '保存全部配置';
          }
        });
        actRow.appendChild(saveLlmBtn);
        const testLlmBtn = btn('测试主模型连通', 'btn-soft', async () => {
          testLlmBtn.disabled = true; testLlmBtn.textContent = '测试中…';
          try {
            const r = await client.testLlm();
            toast(`连通成功${r.latency_ms ? ` (${r.latency_ms}ms)` : ''}`, 'ok');
          } catch (e) {
            toast((e && e.message) || '测试失败', 'danger');
          } finally {
            testLlmBtn.disabled = false; testLlmBtn.textContent = '测试主模型连通';
          }
        });
        actRow.appendChild(testLlmBtn);
        actRow.appendChild(safeActionBtn('清除主 Key', '确认清除', 'btn-ghost btn-sm', async () => {
          const savedLlm = await client.saveLlm({ clear_api_key: true });
          state.overview = { ...(state.overview || {}), llm: savedLlm };
          toast('已清除主 Key');
          renderSettingsView(root, seq);
        }));
        formWrap.appendChild(actRow);
      } else {
        formWrap.appendChild(el('div', 'alert', '当前账号为只读视图，只有超级管理员可修改全局大模型配置。'));
      }

      host.appendChild(card('大模型配置中心（全局共用）', formWrap, {
        aside: pill(llm.enabled && llm.configured ? '已启用' : '未配置', llm.enabled && llm.configured ? 'ok' : 'warn'),
      }));
      return;
    }

    // 系统与定时任务
    const s = data.settings || {};
    host.appendChild(card('运行环境', kvList([
      ['版本', s.version || '0.1.0'],
      ['运行模式', s.dry_run === false ? '真提交模式' : '干跑保护（默认）'],
      ['无头浏览器', s.headless ? '是' : '否'],
      ['并发上限', s.max_concurrency],
      ['最低置信度', s.min_confidence],
      ['Python', s.python],
      ['数据库', s.db_path],
    ])));

    const deps = s.optional_deps || {};
    if (Object.keys(deps).length) {
      const depRow = el('div', 'row');
      for (const [k, on] of Object.entries(deps)) {
        depRow.appendChild(pill(k, on ? 'ok' : ''));
      }
      host.appendChild(card('可选依赖状态', depRow));
    }

    const sched = data.schedule || {};
    const jobs = sched.jobs || [];
    const sList = el('div', 'list');
    if (!jobs.length) {
      sList.appendChild(emptyState('⏰', '未配置定时任务', '可在 config/local.toml 的 [[schedule.jobs]] 中添加周期跑批任务。'));
    } else {
      for (const sj of jobs) {
        const row = el('div', 'list-row');
        row.appendChild(statusDot(sj.enabled ? 'ok' : ''));
        const main = el('div', 'list-main');
        main.appendChild(el('div', 'list-title', sj.name));
        main.appendChild(el('div', 'list-meta', `${platformLabel(sj.platform)} · 每 ${sj.every} · ${sj.live ? '真提交' : '干跑'}`));
        append(row, main, el('div', 'list-side', pill(sj.enabled ? '启用' : '暂停', sj.enabled ? 'ok' : '')));
        sList.appendChild(row);
      }
    }
    host.appendChild(card('定时跑批', sList, {
      flush: true,
      aside: pill(sched.enabled ? '调度器已开启' : '调度器未开启', sched.enabled ? 'ok' : ''),
    }));
  } catch (e) {
    clear(host);
    host.appendChild(card('加载失败', emptyState('!', e.message || '')));
  }
}

/* ================================================================ 路由分发 */

function renderCurrentView() {
  resetPageAbort();
  const seq = ++state.seq;
  const root = $('main-content');
  if (state.route.view === 'hub') {
    renderHubView(root);
  } else if (state.route.view === 'accounts') {
    renderAccountsView(root);
  } else if (state.route.view === 'platform') {
    renderPlatformView(root, seq);
  } else if (state.route.view === 'jobs') {
    renderJobsView(root, seq);
  } else if (state.route.view === 'bank') {
    renderBankView(root, seq);
  } else if (state.route.view === 'wjx') {
    import('./workspaces/wjx.js?v=4').then((mod) => {
      if (state.seq !== seq) { return; }
      mod.renderWjxView(root, { client, trackJob });
    }).catch((e) => {
      toast((e && e.message) || '加载问卷星工作区失败', 'danger');
    });
  } else if (state.route.view === 'settings') {
    renderSettingsView(root, seq);
  }
}

/* ================================================================ 命令面板 ⌘K */

function openPalette() {
  const layer = $('palette');
  const input = $('palette-input');
  layer.hidden = false;
  input.value = '';
  renderPaletteItems('');
  input.focus();
}

function closePalette() { $('palette').hidden = true; }

function renderPaletteItems(query) {
  const list = $('palette-list');
  clear(list);
  const q = query.trim().toLowerCase();
  const entries = [
    { label: '工作台（全部平台概览）', tag: '页面', run: () => navigate('hub') },
    { label: '多账号管理与独立进度看板', tag: '多账号', run: () => navigate('accounts') },
    { label: '任务与记录', tag: '页面', run: () => navigate('jobs', { tab: 'active' }) },
    { label: '跨平台统计', tag: '分析', run: () => navigate('jobs', { tab: 'stats' }) },
    { label: '题库检索与分布', tag: '页面', run: () => navigate('bank') },
    { label: '账号管理 / 绑定新账号', tag: '设置', run: () => navigate('settings', { tab: 'accounts' }) },
    { label: '大模型 (LLM) 配置', tag: '设置', run: () => navigate('settings', { tab: 'llm' }) },
    { label: '模块热插拔与热重载管理', tag: '设置', run: () => navigate('settings', { tab: 'modules' }) },
    { label: '智能提醒轮询与飞书远程控制', tag: '飞书', run: () => navigate('settings', { tab: 'monitor' }) },
    { label: '东软教务系统 · 成绩 / GPA / 课表 / 考试（支持企微扫码）', tag: 'neusoft', run: () => navigate('platform', { platform: 'neusoft', tab: 'jw' }) },
    { label: '东软选课助手 · 余量监控 / 抢课 / 任意未满 / A→B 换课', tag: 'neusoft', run: () => navigate('platform', { platform: 'neusoft', tab: 'xk' }) },
    { label: '问卷星 · 读取题目 / 多题型作答 / 人工接管', tag: 'wjx', run: () => navigate('wjx') },
    ...state.platforms.flatMap((p) => [
      { label: `${p.display_name || p.name} · 待办与作业`, tag: p.name, run: () => navigate('platform', { platform: p.name, tab: 'assignments' }) },
      { label: `${p.display_name || p.name} · 课程与刷课`, tag: p.name, run: () => navigate('platform', { platform: p.name, tab: 'courses' }) },
    ]),
  ];

  const matched = entries.filter((e) => !q || `${e.label} ${e.tag}`.toLowerCase().includes(q));
  if (!matched.length) {
    list.appendChild(el('div', 'empty-state small muted', '没有匹配的入口'));
    return;
  }
  for (const item of matched.slice(0, 14)) {
    const b = el('button', 'palette-item');
    b.type = 'button';
    append(b, el('span', '', item.label), pill(item.tag));
    b.addEventListener('click', () => { closePalette(); item.run(); });
    list.appendChild(b);
  }
}

/* ================================================================ 生命周期与模式切换 */

function closeMobileSidebar() {
  $('sidebar')?.classList.remove('open');
  const bd = $('sidebar-backdrop');
  if (bd) { bd.hidden = true; }
}

async function reloadBootstrap() {
  const [data, modData] = await Promise.all([
    client.loadBootstrap(),
    client.getModules().catch(() => null),
  ]);
  if (modData && Array.isArray(modData.modules)) {
    const changed = syncModuleMeta(modData.modules);
    for (const item of changed) {
      toast(`模块「${item.display_name}」工作区已热更新，下次打开即用新版`, 'ok');
    }
  }
  state.platforms = data.platforms || [];
  state.accounts = data.accounts || [];
  state.jobs = data.jobs || [];
  state.overview = data.overview || {};
  state.users = data.users || [];
  renderShell();
  renderCurrentView();
  if (state.jobs.some((j) => j.status === 'running')) { startJobPolling(); }
}

async function boot() {
  initDrawerEvents();
  try {
    const saved = localStorage.getItem('kdb.theme');
    if (saved) { applyTheme(saved); }
  } catch { /* ignore */ }

  $('theme-toggle-btn')?.addEventListener('click', () => applyTheme(state.theme === 'dark' ? 'light' : 'dark'));
  $('owner-scope-sel')?.addEventListener('change', (e) => {
    client.setOwnerId(e.target.value);
    reloadBootstrap();
  });
  const refreshBtn = $('global-refresh-btn');
  refreshBtn?.addEventListener('click', async () => {
    refreshBtn.disabled = true;
    refreshBtn.textContent = '刷新中…';
    client.clearCache();
    try {
      await reloadBootstrap();
      toast('已刷新最新数据');
    } catch (e) {
      toast((e && e.message) || '刷新失败', 'danger');
    } finally {
      refreshBtn.disabled = false;
      refreshBtn.textContent = '刷新';
    }
  });
  $('logout-btn')?.addEventListener('click', async () => {
    stopAllBackgroundPolling();
    closeDrawer();
    if (activePageAbort) { try { activePageAbort.abort(); } catch { /* ignore */ } }
    await client.logout().catch(() => {});
    $('app-shell').hidden = true;
    $('login-view').hidden = false;
    toast('已退出登录');
  });

  $('mobile-menu-btn')?.addEventListener('click', () => {
    $('sidebar').classList.add('open');
    $('sidebar-backdrop').hidden = false;
  });
  $('sidebar-backdrop')?.addEventListener('click', closeMobileSidebar);

  $('open-palette-btn')?.addEventListener('click', openPalette);
  $('palette-backdrop')?.addEventListener('click', closePalette);
  $('palette-input')?.addEventListener('input', (e) => renderPaletteItems(e.target.value));
  document.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      if ($('palette').hidden) { openPalette(); } else { closePalette(); }
    } else if (e.key === 'Escape' && !$('palette').hidden) {
      closePalette();
    }
  });

  $('job-dock-view')?.addEventListener('click', () => {
    const job = state.jobs.find((j) => j.job_id === state.activeJobId) || state.jobs[0];
    if (job) { openJobLogDrawer(job); }
  });
  $('job-dock-stop')?.addEventListener('click', async () => {
    const job = state.jobs.find((j) => j.job_id === state.activeJobId) || state.jobs.find((j) => j.status === 'running');
    if (job) {
      await client.cancelJob(job.job_id).catch((e) => toast((e && e.message) || '停止失败', 'danger'));
      toast('已停止后台任务');
      renderShell();
    }
  });
  $('job-dock-close')?.addEventListener('click', () => {
    state.dockDismissed = true;
    renderJobDock();
  });

  $('login-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const err = $('login-error');
    err.hidden = true;
    const btnSub = $('login-submit');
    btnSub.disabled = true;
    btnSub.textContent = '登录中…';
    try {
      await client.login($('login-user').value.trim(), $('login-pass').value);
      const me = await client.me();
      state.user = me.user;
      state.isSuper = !!me.is_superadmin;
      $('login-view').hidden = true;
      $('app-shell').hidden = false;
      await reloadBootstrap();
      toast('登录成功', 'ok');
    } catch (ex) {
      err.textContent = ex.message || '用户名或密码错误';
      err.hidden = false;
    } finally {
      btnSub.disabled = false;
      btnSub.textContent = '登录';
    }
  });

  client.onUnauthorized = () => {
    stopAllBackgroundPolling();
    closeDrawer();
    $('app-shell').hidden = true;
    $('login-view').hidden = false;
  };

  window.addEventListener('hashchange', () => {
    state.route = parseHash();
    renderShell();
    renderCurrentView();
  });

  state.route = parseHash();

  try {
    const me = await client.me();
    if (me && me.user) {
      state.user = me.user;
      state.isSuper = !!me.is_superadmin;
      $('app-shell').hidden = false;
      await reloadBootstrap();
      return;
    }
  } catch (e) {
    const err = $('login-error');
    if (err) {
      err.textContent = (e && e.message) || '无法连接本机控制台服务';
      err.hidden = false;
    }
  }
  $('login-view').hidden = false;
}

boot();
