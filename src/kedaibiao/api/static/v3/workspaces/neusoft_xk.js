/* 东软选课助手（xk.neusoft.edu.cn）前端工作区：
 * 人工验证码登录 + 已选课程专属周课表 + 余量查询 + 抢课/任意未满/A→B换课/跨轮次自动接力
 */

import {
  el, clear, append, btn, safeActionBtn, pill, statusDot,
  card, emptyState, skeleton, field, toast,
} from '../components.js?v=25';

let _xkTaskTimer = null;

export function stopNeusoftXkPolling() {
  if (_xkTaskTimer) {
    clearInterval(_xkTaskTimer);
    _xkTaskTimer = null;
  }
}

const DAY_NAMES = ['', '周一', '周二', '周三', '周四', '周五', '周六', '周日'];
const PERIOD_BANDS = [
  { id: 0, label: '第 1-2 节', sub: '上午', start: 1, end: 2 },
  { id: 1, label: '第 3-4 节', sub: '上午', start: 3, end: 4 },
  { id: 2, label: '第 5-6 节', sub: '下午', start: 5, end: 6 },
  { id: 3, label: '第 7-8 节', sub: '下午', start: 7, end: 8 },
  { id: 4, label: '第 9-10 节', sub: '晚上', start: 9, end: 10 },
  { id: 5, label: '第 11-12 节', sub: '晚上', start: 11, end: 12 },
];

function colorIndexFor(name) {
  let h = 0;
  const s = String(name || '');
  for (let i = 0; i < s.length; i += 1) {
    h = ((h << 5) - h + s.charCodeAt(i)) | 0;
  }
  return Math.abs(h) % 8;
}

function parseWeeksSet(rawWeeks) {
  const weeks = new Set();
  const clean = String(rawWeeks || '').replace(/\[[^\]]*\]/g, '').trim();
  for (const seg of clean.split(/[,，、]/)) {
    const part = seg.trim();
    if (!part) { continue; }
    const oddOnly = part.includes('单');
    const evenOnly = part.includes('双');
    const mRange = part.match(/(\d+)\s*-\s*(\d+)/);
    if (mRange) {
      const a = Number(mRange[1]);
      const b = Number(mRange[2]);
      for (let w = a; w <= b; w += 1) {
        if (oddOnly && w % 2 === 0) { continue; }
        if (evenOnly && w % 2 === 1) { continue; }
        weeks.add(w);
      }
    } else {
      const mOne = part.match(/(\d+)/);
      if (mOne) { weeks.add(Number(mOne[1])); }
    }
  }
  return weeks;
}

const _WEEKDAY_CN = ['日', '一', '二', '三', '四', '五', '六'];

function _pad2(n) { return String(n).padStart(2, '0'); }

function _formatDtStr(d) {
  return `${d.getFullYear()}-${_pad2(d.getMonth() + 1)}-${_pad2(d.getDate())} ${_pad2(d.getHours())}:${_pad2(d.getMinutes())}:${_pad2(d.getSeconds())}`;
}

function _parseDtStr(raw) {
  const s = String(raw || '').trim();
  const m = s.match(/^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?$/);
  if (!m) { return null; }
  return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), Number(m[4] || 0), Number(m[5] || 0), Number(m[6] || 0));
}

function openDateTimeWheelModal({ title = '选择时间', value = '', extraPresets = [], onConfirm }) {
  const now = new Date();
  const initDt = _parseDtStr(value) || new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 7, 55, 0);

  // 构建日期列表（含已选日期 + 今天起未来 14 天）
  const dateKeys = new Map();
  const addDateOpt = (dt) => {
    const k = `${dt.getFullYear()}-${_pad2(dt.getMonth() + 1)}-${_pad2(dt.getDate())}`;
    if (!dateKeys.has(k)) {
      const todayKey = `${now.getFullYear()}-${_pad2(now.getMonth() + 1)}-${_pad2(now.getDate())}`;
      const tmr = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
      const tmrKey = `${tmr.getFullYear()}-${_pad2(tmr.getMonth() + 1)}-${_pad2(tmr.getDate())}`;
      const tag = k === todayKey ? '今天' : (k === tmrKey ? '明天' : `周${_WEEKDAY_CN[dt.getDay()]}`);
      dateKeys.set(k, `${_pad2(dt.getMonth() + 1)}-${_pad2(dt.getDate())} (${tag})`);
    }
  };
  addDateOpt(initDt);
  for (let i = 0; i < 15; i += 1) {
    addDateOpt(new Date(now.getFullYear(), now.getMonth(), now.getDate() + i));
  }
  const sortedDates = Array.from(dateKeys.entries()).sort((a, b) => a[0].localeCompare(b[0]));

  let selDate = `${initDt.getFullYear()}-${_pad2(initDt.getMonth() + 1)}-${_pad2(initDt.getDate())}`;
  let selHour = initDt.getHours();
  let selMin = initDt.getMinutes();
  let selSec = initDt.getSeconds();

  const backdrop = el('div', 'dt-wheel-backdrop');
  const dialog = el('div', 'dt-wheel-dialog');
  backdrop.appendChild(dialog);

  const close = () => { backdrop.remove(); };
  backdrop.addEventListener('click', (ev) => {
    if (ev.target === backdrop) { close(); }
  });

  const head = el('div', 'row-between');
  append(head, el('div', 'strong', `🕒 ${title}`), btn('×', 'btn-ghost btn-sm', close));
  const preview = el('div', 'dt-wheel-preview');
  const colsHost = el('div', 'dt-wheel-cols');

  const getCurrentStr = () => `${selDate} ${_pad2(selHour)}:${_pad2(selMin)}:${_pad2(selSec)}`;

  const renderCols = () => {
    preview.textContent = getCurrentStr();
    clear(colsHost);

    const buildCol = (label, items, activeVal, onPick) => {
      const col = el('div', 'dt-wheel-col');
      col.appendChild(el('div', 'dt-wheel-col-title', label));
      const list = el('div', 'dt-wheel-list');
      let activeBtn = null;
      for (const [val, txt] of items) {
        const b = el('button', `dt-wheel-opt${val === activeVal ? ' active' : ''}`, txt);
        b.type = 'button';
        b.addEventListener('click', () => { onPick(val); renderCols(); });
        if (val === activeVal) { activeBtn = b; }
        list.appendChild(b);
      }
      // 滚轮滚动时顺滑步进上下项
      list.addEventListener('wheel', (ev) => {
        ev.preventDefault();
        const curIdx = items.findIndex(([v]) => v === activeVal);
        const step = ev.deltaY > 0 ? 1 : -1;
        const nextIdx = Math.max(0, Math.min(items.length - 1, curIdx + step));
        if (nextIdx !== curIdx) {
          onPick(items[nextIdx][0]);
          renderCols();
        }
      }, { passive: false });
      col.appendChild(list);
      colsHost.appendChild(col);
      if (activeBtn) {
        requestAnimationFrame(() => activeBtn.scrollIntoView({ block: 'center' }));
      }
    };

    const sortedNow = Array.from(dateKeys.entries()).sort((a, b) => a[0].localeCompare(b[0]));
    buildCol('日期', sortedNow, selDate, (v) => { selDate = v; });
    buildCol('时', Array.from({ length: 24 }, (_, i) => [i, `${_pad2(i)} 时`]), selHour, (v) => { selHour = v; });
    buildCol('分', Array.from({ length: 60 }, (_, i) => [i, `${_pad2(i)} 分`]), selMin, (v) => { selMin = v; });
    buildCol('秒', Array.from({ length: 60 }, (_, i) => [i, `${_pad2(i)} 秒`]), selSec, (v) => { selSec = v; });
  };

  // 快捷预设按钮
  const presetRow = el('div', 'row wrap');
  const tmr = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
  const tmrDate = `${tmr.getFullYear()}-${_pad2(tmr.getMonth() + 1)}-${_pad2(tmr.getDate())}`;
  const applyDateObj = (d) => {
    addDateOpt(d);
    selDate = `${d.getFullYear()}-${_pad2(d.getMonth() + 1)}-${_pad2(d.getDate())}`;
    selHour = d.getHours();
    selMin = d.getMinutes();
    selSec = d.getSeconds();
    renderCols();
  };
  const presets = [
    ...extraPresets,
    { label: '明天 07:55', val: `${tmrDate} 07:55:00` },
    { label: '明天 08:00', val: `${tmrDate} 08:00:00` },
    { label: '明天 12:25', val: `${tmrDate} 12:25:00` },
    { label: '明天 12:30', val: `${tmrDate} 12:30:00` },
    { label: '5 分钟后', val: _formatDtStr(new Date(now.getTime() + 5 * 60 * 1000)) },
  ];
  for (const p of presets) {
    presetRow.appendChild(btn(p.label, 'btn-soft btn-sm', () => {
      const parsed = _parseDtStr(p.val);
      if (parsed) { applyDateObj(parsed); }
    }));
  }

  const footer = el('div', 'row-between');
  const leftFoot = el('div', 'row');
  leftFoot.appendChild(btn('清空（不设时间）', 'btn-ghost btn-sm', () => {
    if (onConfirm) { onConfirm(''); }
    close();
  }));
  const rightFoot = el('div', 'row');
  rightFoot.appendChild(btn('取消', 'btn-ghost btn-sm', close));
  rightFoot.appendChild(btn('确定使用该时间', 'btn-primary btn-sm', () => {
    if (onConfirm) { onConfirm(getCurrentStr()); }
    close();
  }));
  append(footer, leftFoot, rightFoot);

  append(dialog, head, preview, presetRow, colsHost, footer);
  document.body.appendChild(backdrop);
  renderCols();
}

function makeDateTimeWheelPicker({ title = '选择时间', value = '', placeholder = '点击时间轮盘选择…', extraPresets = [], onChange }) {
  let current = String(value || '').trim();
  const wrap = el('div', 'dt-trigger-wrap');
  const trig = el('button', 'dt-trigger-btn');
  trig.type = 'button';
  const clrBtn = btn('×', 'btn-ghost btn-sm', () => {
    api.setValue('');
    if (onChange) { onChange(''); }
  });
  const syncView = () => {
    clear(trig);
    trig.classList.toggle('is-empty', !current);
    append(trig, el('span', '', current || placeholder), el('span', 'small', '🕒 轮盘'));
    clrBtn.hidden = !current;
  };
  trig.addEventListener('click', () => {
    openDateTimeWheelModal({
      title,
      value: current,
      extraPresets,
      onConfirm: (nextVal) => {
        current = String(nextVal || '').trim();
        syncView();
        if (onChange) { onChange(current); }
      },
    });
  });
  append(wrap, trig, clrBtn);
  const api = {
    el: wrap,
    get value() { return current; },
    set value(v) { api.setValue(v); },
    setValue(v) {
      current = String(v || '').trim();
      syncView();
    },
  };
  syncView();
  return api;
}

export async function renderNeusoftXkTab(host, { client, isCurrentSeq }) {
  stopNeusoftXkPolling();
  clear(host);
  host.appendChild(card('东软选课助手（xk.neusoft.edu.cn）', skeleton(5)));

  let xkState = null;
  let courses = [];
  let enrolledCourses = [];
  let xkSubTab = 'enrolled'; // 'enrolled'（独立全部已选课表） | 'select'（选课/抢课/接力）
  let enrolledBatchFilter = ''; // '' = 全部轮次汇总
  let enrolledViewMode = 'grid'; // grid | list
  let enrolledSelectedWeek = 0; // 0 = 全学期
  let activeMenu = '';
  let onlySelectable = true;
  let onlyAvailable = false;
  let searchQuery = '';
  const selectedIds = new Map(); // clazz_id -> course
  let swapFrom = null;
  let swapTo = null;
  let taskMode = 'targeted'; // targeted | any_available | swap | chain
  let chainStages = []; // 跨轮次接力阶段队列
  let planRestoredOnce = false;
  let savedPlanMeta = null;
  // 提升到 renderWorkspace() 外部的持久化表单状态，切换子标签/切轮次/切分类绝不重置或误覆盖磁盘方案！
  const planForm = {
    chainStrategy: 'interleave', // 'interleave'（同开快速轮切） | 'serial'（顺序接力）
    targetedQuota: 0, // 0=勾选的全抢，>0=备选志愿抢够 N 门即停
    scheduled_start: '',
    early_lead_minutes: 10,
    rate_switch_at: '',
    rate_before_seconds: 30,
    rate_after_seconds: 1,
    feishu_report_enabled: true,
    feishu_report_at_switch: true,
    feishu_report_before_minutes: 30,
    feishu_report_after_minutes: 5,
    poll_interval_ms: 2000,
    click_interval_ms: 500,
    until_success: true,
    max_rounds: 50,
    keep_alive: true,
    keyword: '',
  };
  // 跨 renderWorkspace 保留已加载的轮次课程缓存，无需重复拉取
  const batchCoursesCache = new Map();
  // 本页面内存内临时记住学号与密码（密码绝不写入 localStorage/磁盘，刷新或关闭页面即清，方便中途掉线 1 秒重输验证码续抢）
  let memLoginUser = '';
  let memLoginPwd = '';
  let rememberMemPwd = true;

  const loadStatus = async () => {
    stopNeusoftXkPolling();
    clear(host);
    host.appendChild(card('正在读取选课系统状态…', skeleton(4)));
    try {
      const st = await client.getNeusoftXkStatus();
      if (!isCurrentSeq()) { return; }
      xkState = st;
      enrolledCourses = Array.isArray(st?.enrolled) ? st.enrolled : [];
      if (!st || !st.logged_in) {
        renderLoginCard();
        return;
      }
      if (!activeMenu && Array.isArray(st.menus) && st.menus.length) {
        const firstNonSelected = st.menus.find((m) => m.type !== 'YXKC') || st.menus[0];
        activeMenu = firstNonSelected.type;
      }
      // 若当前有运行中/暂停/等待重登的任务，或已保存抢课方案，直接定位到选课抢课页方便查看进度
      if (st.task && ['running', 'paused', 'need_relogin'].includes(st.task.status)) {
        xkSubTab = 'select';
      }
      renderWorkspace();
    } catch (e) {
      if (!isCurrentSeq()) { return; }
      clear(host);
      host.appendChild(card('加载失败', emptyState('!', (e && e.message) || '获取选课状态失败', '', [
        btn('重试', 'btn-primary btn-sm', loadStatus),
      ])));
    }
  };

  const renderLoginCard = (notice = '') => {
    stopNeusoftXkPolling();
    clear(host);
    const wrap = el('div', 'stack-md');
    if (notice) {
      wrap.appendChild(el('div', 'alert alert-warn', notice));
    }
    wrap.appendChild(el(
      'div',
      'alert small',
      '直连东软选课系统 xk.neusoft.edu.cn。密码仅在本地 AES-128-ECB 加密提交，不落盘；图形验证码请由本人肉眼识别输入（点击验证码图片可刷新）。',
    ));

    let captchaUuid = '';
    let lastSavedUser = '';
    try { lastSavedUser = localStorage.getItem('kedaibiao_xk_last_user') || ''; } catch { /* ignore */ }
    const userInp = el('input', 'input mono');
    userInp.placeholder = '输入学号（如 20250000001）';
    userInp.autocomplete = 'username';
    userInp.value = memLoginUser || xkState?.username || lastSavedUser || '';

    const pwdInp = el('input', 'input mono');
    pwdInp.type = 'password';
    pwdInp.placeholder = '选课系统密码';
    pwdInp.autocomplete = 'current-password';
    if (rememberMemPwd && memLoginPwd) {
      pwdInp.value = memLoginPwd;
    }

    const memPwdCb = el('input', '');
    memPwdCb.type = 'checkbox';
    memPwdCb.checked = rememberMemPwd;
    memPwdCb.addEventListener('change', () => {
      rememberMemPwd = memPwdCb.checked;
      if (!rememberMemPwd) { memLoginPwd = ''; }
    });
    const memPwdLbl = el('label', 'row small');
    append(memPwdLbl, memPwdCb, el('span', '', '本次页面内临时记住密码（仅存浏览器内存，刷新即清，中途掉线可直接输验证码秒登）'));

    const capInp = el('input', 'input mono');
    capInp.placeholder = '输入右侧图形验证码';
    capInp.autocomplete = 'off';

    const capImg = el('img', 'kb-captcha-img');
    capImg.alt = '选课验证码';
    capImg.title = '点击刷新验证码';
    capImg.hidden = true;

    const capStatus = el('span', 'small muted', '正在加载验证码…');
    const refreshCapBtn = btn('换一张', 'btn-soft btn-sm', () => loadCaptcha());

    const loadCaptcha = async () => {
      capStatus.textContent = '加载中…';
      refreshCapBtn.disabled = true;
      try {
        const res = await client.fetchNeusoftXkCaptcha();
        if (!isCurrentSeq()) { return; }
        captchaUuid = res.uuid || '';
        capImg.src = res.captcha_image || '';
        capImg.hidden = !res.captcha_image;
        capStatus.textContent = '看不清可点图片换一张';
        capInp.value = '';
        if (userInp.value && pwdInp.value) {
          capInp.focus();
        }
      } catch (e) {
        if (!isCurrentSeq()) { return; }
        capImg.hidden = true;
        capStatus.textContent = `加载验证码失败：${(e && e.message) || '请确认已连接校园网/VPN'}`;
      } finally {
        refreshCapBtn.disabled = false;
      }
    };
    capImg.addEventListener('click', loadCaptcha);

    const capRow = el('div', 'row');
    append(capRow, capInp, capImg, refreshCapBtn);

    const errBox = el('div', 'alert alert-danger');
    errBox.hidden = true;

    const submitBtn = btn('登录选课系统', 'btn-primary', async () => {
      const username = userInp.value.trim();
      const password = pwdInp.value;
      const captcha = capInp.value.trim();
      if (!username || !password) { toast('请填写学号和密码', 'warn'); return; }
      if (!captcha || !captchaUuid) { toast('请先填写图形验证码', 'warn'); return; }
      memLoginUser = username;
      memLoginPwd = rememberMemPwd ? password : '';
      try { localStorage.setItem('kedaibiao_xk_last_user', username); } catch { /* ignore */ }
      errBox.hidden = true;
      submitBtn.disabled = true; submitBtn.textContent = '登录中…';
      try {
        const st = await client.loginNeusoftXk({ username, password, captcha, uuid: captchaUuid });
        if (!isCurrentSeq()) { return; }
        xkState = st;
        enrolledCourses = Array.isArray(st?.enrolled) ? st.enrolled : [];
        if (Array.isArray(st.menus) && st.menus.length) {
          activeMenu = (st.menus.find((m) => m.type !== 'YXKC') || st.menus[0]).type;
        }
        toast(`已登录选课系统：${st.student_name || username}`, 'ok');
        renderWorkspace();
      } catch (e) {
        if (!isCurrentSeq()) { return; }
        errBox.textContent = (e && e.message) || '登录失败';
        errBox.hidden = false;
        submitBtn.disabled = false; submitBtn.textContent = '登录选课系统';
        loadCaptcha();
      }
    });
    capInp.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') { submitBtn.click(); }
    });

    const actRow = el('div', 'row');
    actRow.appendChild(submitBtn);
    append(
      wrap,
      field('学号', userInp),
      field('密码', pwdInp),
      memPwdLbl,
      field('图形验证码（人工识别）', capRow, ''),
      capStatus,
      errBox,
      actRow,
    );
    host.appendChild(card('登录东软选课系统（xk.neusoft.edu.cn）', wrap));
    loadCaptcha();
  };

  const renderWorkspace = () => {
    stopNeusoftXkPolling();
    clear(host);

    const batches = xkState.batches || [];
    const menus = xkState.menus || [];

    // 顶部登录身份条 + 独立分区切换（「全部已选课程与课表」独立于「选课与抢课」）
    const infoRow = el('div', 'alert row-between');
    infoRow.appendChild(el(
      'span',
      'small',
      `已登录选课系统：${xkState.student_name || xkState.username || '—'}（${xkState.username || ''}） · 校区 ${xkState.campus || '1'} · 共 ${batches.length} 个选课轮次`,
    ));
    const infoActs = el('div', 'row');
    infoActs.appendChild(safeActionBtn('退出选课登录', '确认退出', 'btn-ghost btn-sm', async () => {
      await client.logoutNeusoftXk();
      courses = [];
      enrolledCourses = [];
      selectedIds.clear();
      swapFrom = null;
      swapTo = null;
      chainStages = [];
      toast('已退出选课系统');
      renderLoginCard();
    }));
    infoRow.appendChild(infoActs);
    host.appendChild(infoRow);

    const xkTabBar = el('div', 'tabs');
    const tabEnrolledBtn = el('button', `tab-btn ${xkSubTab === 'enrolled' ? 'active' : ''}`, `全部已选课程与课表 (${enrolledCourses.length})`);
    tabEnrolledBtn.type = 'button';
    tabEnrolledBtn.addEventListener('click', () => { xkSubTab = 'enrolled'; renderWorkspace(); });
    const tabSelectBtn = el('button', `tab-btn ${xkSubTab === 'select' ? 'active' : ''}`, '选课 / 抢课 / 跨轮次接力');
    tabSelectBtn.type = 'button';
    tabSelectBtn.addEventListener('click', () => { xkSubTab = 'select'; renderWorkspace(); });
    append(xkTabBar, tabEnrolledBtn, tabSelectBtn);
    host.appendChild(xkTabBar);

    const refreshEnrolled = async ({ silent = false } = {}) => {
      try {
        const r = await client.fetchNeusoftXkEnrolled({ allBatches: true });
        if (!isCurrentSeq()) { return; }
        enrolledCourses = r.enrolled || [];
        tabEnrolledBtn.textContent = `全部已选课程与课表 (${enrolledCourses.length})`;
        if (xkSubTab === 'enrolled') { paintEnrolledPanel(); }
        if (!silent) { toast(`已汇总刷新全部轮次已选课程：共 ${enrolledCourses.length} 门`, 'ok'); }
      } catch (e) {
        if (!isCurrentSeq()) { return; }
        if (e && e.status === 401) { renderLoginCard(e.message); return; }
        if (!silent) { toast((e && e.message) || '刷新已选课程失败', 'danger'); }
      }
    };

    // ==================== 独立视图 A：全部已选课程与专属周课表 ====================
    const enrolledWrap = el('div', 'stack-md');
    const enrolledToolbar = el('div', 'kb-toolbar');
    const enrolledBodyHost = el('div', 'stack-md');
    append(enrolledWrap, enrolledToolbar, enrolledBodyHost);

    const paintEnrolledPanel = () => {
      clear(enrolledToolbar);
      clear(enrolledBodyHost);

      const shownEnrolled = enrolledBatchFilter
        ? enrolledCourses.filter((c) => c.batch_id === enrolledBatchFilter)
        : enrolledCourses;

      const totalCredits = shownEnrolled.reduce((sum, c) => {
        const cr = Number(c.credit);
        return sum + (Number.isFinite(cr) ? cr : 0);
      }, 0);

      let maxWeek = 18;
      for (const c of shownEnrolled) {
        for (const s of (c.slots || [])) {
          for (const w of parseWeeksSet(s.weeks)) {
            if (w > maxWeek) { maxWeek = w; }
          }
        }
      }

      const left = el('div', 'row');
      left.appendChild(pill(`已选 ${shownEnrolled.length} 门`, shownEnrolled.length ? 'ok' : ''));
      if (totalCredits > 0) { left.appendChild(pill(`共 ${totalCredits.toFixed(1).replace(/\.0$/, '')} 学分`, 'accent')); }
      left.appendChild(btn('已选周课表', enrolledViewMode === 'grid' ? 'btn-primary btn-sm' : 'btn-soft btn-sm', () => {
        enrolledViewMode = 'grid'; paintEnrolledPanel();
      }));
      left.appendChild(btn('已选课程清单', enrolledViewMode === 'list' ? 'btn-primary btn-sm' : 'btn-soft btn-sm', () => {
        enrolledViewMode = 'list'; paintEnrolledPanel();
      }));

      const right = el('div', 'row');
      // 独立按轮次筛选（默认「全部轮次汇总」）
      const batchFilterSel = el('select', 'select select-sm');
      const allBatchOpt = el('option', '', `全部轮次汇总 (${enrolledCourses.length})`);
      allBatchOpt.value = '';
      batchFilterSel.appendChild(allBatchOpt);
      const seenBatchMap = new Map();
      for (const c of enrolledCourses) {
        if (c.batch_id && !seenBatchMap.has(c.batch_id)) {
          seenBatchMap.set(c.batch_id, c.batch_name || c.batch_id);
        }
      }
      for (const [bid, bname] of seenBatchMap.entries()) {
        const cnt = enrolledCourses.filter((x) => x.batch_id === bid).length;
        const opt = el('option', '', `${bname} (${cnt})`);
        opt.value = bid;
        if (bid === enrolledBatchFilter) { opt.selected = true; }
        batchFilterSel.appendChild(opt);
      }
      batchFilterSel.value = enrolledBatchFilter;
      batchFilterSel.addEventListener('change', () => {
        enrolledBatchFilter = batchFilterSel.value;
        paintEnrolledPanel();
      });
      right.appendChild(batchFilterSel);

      if (enrolledViewMode === 'grid' && shownEnrolled.length) {
        const wSel = el('select', 'select select-sm');
        const allOpt = el('option', '', '全部周次');
        allOpt.value = '0';
        wSel.appendChild(allOpt);
        for (let w = 1; w <= maxWeek; w += 1) {
          const opt = el('option', '', `第 ${w} 周`);
          opt.value = String(w);
          if (w === enrolledSelectedWeek) { opt.selected = true; }
          wSel.appendChild(opt);
        }
        wSel.value = String(enrolledSelectedWeek);
        wSel.addEventListener('change', () => {
          enrolledSelectedWeek = Number(wSel.value) || 0;
          paintEnrolledPanel();
        });
        right.appendChild(wSel);
      }
      right.appendChild(btn('刷新全部已选', 'btn-primary btn-sm', () => refreshEnrolled()));
      append(enrolledToolbar, left, right);

      if (!shownEnrolled.length) {
        enrolledBodyHost.appendChild(emptyState(
          '📅',
          '暂无已选课程记录',
          '点击右上角「刷新全部已选」将自动汇总当前账号下所有选课轮次的已选课程并生成专属周课表。',
          [btn('立即拉取全部已选课程', 'btn-primary btn-sm', () => refreshEnrolled())],
        ));
        return;
      }

      if (enrolledViewMode === 'grid') {
        const matrix = PERIOD_BANDS.map(() => Array.from({ length: 8 }, () => []));
        const unplaced = [];
        for (const c of shownEnrolled) {
          const cIdx = colorIndexFor(c.course_name || c.course_no);
          const slots = Array.isArray(c.slots) ? c.slots : [];
          if (!slots.length) {
            unplaced.push(c);
            continue;
          }
          for (const s of slots) {
            const wset = parseWeeksSet(s.weeks);
            if (enrolledSelectedWeek > 0 && wset.size > 0 && !wset.has(enrolledSelectedWeek)) {
              continue;
            }
            if (!s.day || !s.start_sec) { continue; }
            for (const band of PERIOD_BANDS) {
              if (s.start_sec <= band.end && (s.end_sec || s.start_sec) >= band.start) {
                matrix[band.id][s.day].push({ course: c, slot: s, colorIdx: cIdx });
              }
            }
          }
        }

        const wrap = el('div', 'kb-wrap');
        const table = el('table', 'kb-table');
        const thead = el('thead', '');
        const hr = el('tr', '');
        hr.appendChild(el('th', 'kb-th-slot', '节次'));
        for (let d = 1; d <= 7; d += 1) { hr.appendChild(el('th', '', DAY_NAMES[d])); }
        thead.appendChild(hr);
        table.appendChild(thead);

        const tbody = el('tbody', '');
        for (const band of PERIOD_BANDS) {
          const tr = el('tr', '');
          const slotTd = el('td', 'kb-slot-cell');
          append(slotTd, el('div', 'kb-slot-name', band.label), el('div', 'small muted', band.sub));
          tr.appendChild(slotTd);
          for (let d = 1; d <= 7; d += 1) {
            const td = el('td', 'kb-day-cell');
            for (const { course, slot, colorIdx } of matrix[band.id][d]) {
              const blk = el('div', `kb-block kb-c-${colorIdx}`);
              const secNote = (slot.end_sec - slot.start_sec >= 2) ? ` (${slot.start_sec}-${slot.end_sec}节)` : '';
              blk.appendChild(el('div', 'kb-block-title', `${course.course_name}${secNote}`));
              if (slot.location || course.location) {
                blk.appendChild(el('div', 'kb-block-room', `@ ${slot.location || course.location}`));
              }
              const meta = [
                course.teacher && course.teacher !== '—' ? course.teacher : '',
                slot.weeks || '',
                course.batch_name || '',
              ].filter(Boolean);
              if (meta.length) { blk.appendChild(el('div', 'kb-block-meta', meta.join(' · '))); }
              td.appendChild(blk);
            }
            tr.appendChild(td);
          }
          tbody.appendChild(tr);
        }
        table.appendChild(tbody);
        wrap.appendChild(table);
        enrolledBodyHost.appendChild(wrap);
        if (unplaced.length) {
          enrolledBodyHost.appendChild(el(
            'div',
            'small muted',
            `无固定时间排课的已选课程：${unplaced.map((x) => x.course_name).join('、')}`,
          ));
        }
        return;
      }

      const grid = el('div', 'kb-list-grid');
      for (const c of shownEnrolled) {
        const cIdx = colorIndexFor(c.course_name || c.course_no);
        const box = el('div', `kb-course-card kb-c-${cIdx}`);
        const head = el('div', 'kb-course-head');
        const titleBox = el('div', '');
        append(
          titleBox,
          el('div', 'kb-course-title', c.course_name || c.clazz_id),
          el('div', 'small muted mono', `${c.course_no || ''}${c.class_no ? ` · ${c.class_no}班` : ''} · ${c.teacher || '—'}`),
        );
        const badgeRow = el('div', 'row');
        if (c.batch_name) { badgeRow.appendChild(pill(c.batch_name)); }
        if (c.credit) { badgeRow.appendChild(pill(`${c.credit} 学分`, 'accent')); }
        badgeRow.appendChild(pill('已选', 'ok'));
        append(head, titleBox, badgeRow);
        box.appendChild(head);

        const slotList = el('div', 'kb-slot-list');
        if (Array.isArray(c.slots) && c.slots.length) {
          for (const s of c.slots) {
            const row = el('div', 'kb-slot-item');
            row.appendChild(el('span', 'kb-slot-day mono', `${DAY_NAMES[s.day] || ''} 第${s.start_sec}-${s.end_sec}节`));
            if (s.weeks) { row.appendChild(pill(s.weeks)); }
            if (s.location) { row.appendChild(el('span', '', `@ ${s.location}`)); }
            slotList.appendChild(row);
          }
        } else {
          slotList.appendChild(el('div', 'small muted', c.class_time || '暂无固定上课时间'));
        }
        box.appendChild(slotList);

        const acts = el('div', 'row');
        acts.appendChild(btn('设为换课原课 A', 'btn-soft btn-sm', () => {
          swapFrom = c; taskMode = 'swap'; xkSubTab = 'select';
          toast(`已设为换课原课 A：${c.course_name}，已切换到选课页`);
          renderWorkspace();
        }));
        acts.appendChild(safeActionBtn('退课', '确认退课', 'btn-ghost btn-sm', async () => {
          try {
            const r = await client.dropNeusoftXkCourse({
              batch_id: c.batch_id || xkState.active_batch_id,
              teaching_class_type: 'YXKC',
              clazz_id: c.clazz_id,
              secret_val: c.secret_val,
            });
            toast(r.msg || (r.ok ? '退课成功' : '退课失败'), r.ok ? 'ok' : 'danger');
            if (r.ok) { refreshEnrolled({ silent: true }); }
          } catch (e) {
            toast((e && e.message) || '退课失败', 'danger');
          }
        }));
        box.appendChild(acts);
        grid.appendChild(box);
      }
      enrolledBodyHost.appendChild(grid);
    };

    if (xkSubTab === 'enrolled') {
      paintEnrolledPanel();
      host.appendChild(card('全部已选课程与专属周课表（独立汇总全部轮次）', enrolledWrap));
      return;
    }

    // ==================== 独立视图 B：选课 / 抢课 / 跨轮次接力 ====================
    const topWrap = el('div', 'stack-md');
    const batchBar = el('div', 'row');
    const batchSel = el('select', 'select');
    // 把可选轮次排在最前面，不可选（不在名单内）的排在后面
    const orderedBatches = [...batches].sort((a, b) => {
      const aDis = a.can_select === '0' ? 1 : 0;
      const bDis = b.can_select === '0' ? 1 : 0;
      return aDis - bDis;
    });
    if (!orderedBatches.length) {
      batchSel.appendChild(el('option', '', '当前账号暂无可选轮次'));
    } else {
      for (const b of orderedBatches) {
        const flag = b.can_select === '0' ? ` · ⚠️${b.no_select_reason || '暂不可选'}` : ' · ✅可选';
        const lbl = `[${b.group}] ${b.name} (${b.term || b.code})${b.begin_time ? ` · ${b.begin_time} ~ ${b.end_time}` : ''}${flag}`;
        const opt = el('option', '', lbl);
        opt.value = b.code;
        if (b.code === xkState.active_batch_id) { opt.selected = true; }
        batchSel.appendChild(opt);
      }
    }
    const enterBatchBtn = btn('进入选课轮次', 'btn-primary btn-sm', async () => {
      const bid = batchSel.value;
      if (!bid) { toast('没有可进入的轮次', 'warn'); return; }
      enterBatchBtn.disabled = true; enterBatchBtn.textContent = '进入中…';
      try {
        const st = await client.selectNeusoftXkBatch(bid);
        if (!isCurrentSeq()) { return; }
        xkState = st;
        if (Array.isArray(st?.enrolled) && st.enrolled.length) { enrolledCourses = st.enrolled; }
        courses = [];
        selectedIds.clear();
        activeMenu = (st.menus?.find((m) => m.type !== 'YXKC') || st.menus?.[0])?.type || '';
        toast(`已进入轮次并识别 ${st.menus?.length || 0} 个课程分类`, 'ok');
        renderWorkspace();
      } catch (e) {
        if (e && e.status === 401) { renderLoginCard(e.message); return; }
        const errMsg = (e && e.message) || '进入轮次失败';
        pushLog('error', errMsg);
        toast(errMsg, 'danger');
        enterBatchBtn.disabled = false; enterBatchBtn.textContent = '进入选课轮次';
      }
    });
    append(batchBar, batchSel, enterBatchBtn);
    topWrap.appendChild(field('选择选课轮次（普通轮次 / 实验课轮次）', batchBar));

    const menuRow = el('div', 'row');
    if (menus.length) {
      for (const m of menus) {
        menuRow.appendChild(btn(
          `${m.name} (${m.type})`,
          activeMenu === m.type ? 'btn-primary btn-sm' : 'btn-soft btn-sm',
          () => {
            activeMenu = m.type;
            renderWorkspace();
            fetchCourseList();
          },
        ));
      }
      topWrap.appendChild(field('课程分类菜单（从轮次页动态识别）', menuRow));
    } else if (batches.length) {
      topWrap.appendChild(el('div', 'small muted', '请先点击「进入选课轮次」以动态加载该轮次的课程分类菜单。'));
    }
    host.appendChild(card('一、轮次与课程分类', topWrap));

    // 3. 课程筛选与余量列表区
    const courseWrap = el('div', 'stack-md');
    const filterBar = el('div', 'row');
    const searchInp = el('input', 'input mono');
    searchInp.placeholder = '按课程名 / 课号 / 教师 / 上课时间地点筛选…';
    searchInp.value = searchQuery;

    const selLbl = el('label', 'row small');
    const selCb = el('input', ''); selCb.type = 'checkbox'; selCb.checked = onlySelectable;
    append(selLbl, selCb, el('span', '', '仅显示可选（无冲突）'));

    const availLbl = el('label', 'row small');
    const availCb = el('input', ''); availCb.type = 'checkbox'; availCb.checked = onlyAvailable;
    append(availLbl, availCb, el('span', '', '仅查未满课程（SFYM=0）'));

    const fetchBtn = btn('抓取课程列表', 'btn-primary btn-sm', () => fetchCourseList());
    append(filterBar, searchInp, selLbl, availLbl, fetchBtn);

    const courseTableHost = el('div', 'stack-sm');
    append(courseWrap, filterBar, courseTableHost);
    host.appendChild(card('二、可选课程筛选与实时余量', courseWrap));

    // 首次进入工作区时，优先从服务端保存的方案恢复（跨设备/刷新/重登均不丢），其次回退 localStorage
    const XK_PLAN_STORAGE_KEY = 'kedaibiao_xk_plan_v2';
    if (!planRestoredOnce) {
      planRestoredOnce = true;
      let restored = (xkState?.plan && Object.keys(xkState.plan).length) ? xkState.plan : null;
      if (!restored) {
        try {
          const raw = localStorage.getItem(XK_PLAN_STORAGE_KEY) || localStorage.getItem('kedaibiao_xk_plan_v1');
          if (raw) { restored = JSON.parse(raw); }
        } catch { /* ignore */ }
      }
      if (restored && typeof restored === 'object') {
        savedPlanMeta = restored;
        if (['targeted', 'any_available', 'swap', 'chain'].includes(restored.mode)) {
          taskMode = restored.mode;
        }
        if (restored.chain_strategy || restored.strategy) {
          planForm.chainStrategy = restored.chain_strategy || restored.strategy;
        }
        if (Array.isArray(restored.stages) && restored.stages.length) {
          chainStages = restored.stages.map((s) => ({ ...s, _search: '' }));
        }
        if (Array.isArray(restored.targets) && restored.targets.length && !selectedIds.size) {
          for (const t of restored.targets) {
            if (t && t.clazz_id) { selectedIds.set(t.clazz_id, t); }
          }
        }
        if (restored.target_count != null) { planForm.targetedQuota = Math.max(0, Number(restored.target_count) || 0); }
        if (restored.swap_from && !swapFrom) { swapFrom = restored.swap_from; }
        if (restored.swap_to && !swapTo) { swapTo = restored.swap_to; }
        if (restored.scheduled_start != null) { planForm.scheduled_start = String(restored.scheduled_start || ''); }
        if (restored.early_lead_minutes != null) { planForm.early_lead_minutes = Math.max(0, Number(restored.early_lead_minutes) || 0); }
        if (restored.rate_switch_at != null) { planForm.rate_switch_at = String(restored.rate_switch_at || ''); }
        if (restored.rate_before_seconds != null) { planForm.rate_before_seconds = Math.max(0.3, Number(restored.rate_before_seconds) || 30); }
        if (restored.rate_after_seconds != null) { planForm.rate_after_seconds = Math.max(0.25, Number(restored.rate_after_seconds) || 1); }
        if (restored.feishu_report_enabled !== undefined) { planForm.feishu_report_enabled = !!restored.feishu_report_enabled; }
        if (restored.feishu_report_at_switch !== undefined) { planForm.feishu_report_at_switch = !!restored.feishu_report_at_switch; }
        if (restored.feishu_report_before_minutes != null) { planForm.feishu_report_before_minutes = Math.max(0, Number(restored.feishu_report_before_minutes) || 0); }
        if (restored.feishu_report_after_minutes != null) { planForm.feishu_report_after_minutes = Math.max(0, Number(restored.feishu_report_after_minutes) || 0); }
        if (restored.poll_interval_ms != null) { planForm.poll_interval_ms = Number(restored.poll_interval_ms) || 2000; }
        if (restored.click_interval_ms != null) { planForm.click_interval_ms = Number(restored.click_interval_ms) || 500; }
        if (restored.until_success !== undefined) { planForm.until_success = !!restored.until_success; }
        if (restored.max_rounds && Number(restored.max_rounds) > 0) { planForm.max_rounds = Number(restored.max_rounds); }
        if (restored.keep_alive !== undefined) { planForm.keep_alive = !!restored.keep_alive; }
        if (restored.keyword != null) { planForm.keyword = String(restored.keyword || ''); }
      }
    }

    // 4. 抢课 / 监控 / A→B 换课 / 跨轮次自动接力任务区
    const taskWrap = el('div', 'stack-md');
    const modeRow = el('div', 'row');
    const modeDetailHost = el('div', 'stack-sm');

    const schedInp = makeDateTimeWheelPicker({
      title: '单轮次定时开抢时间',
      value: planForm.scheduled_start,
      placeholder: '留空 = 立即开始（点击轮盘设定时）',
      onChange: (v) => { planForm.scheduled_start = v; if (typeof savePlanLocal === 'function') { savePlanLocal(); } },
    });
    const kwInp = el('input', 'input mono');
    kwInp.placeholder = '任意未满模式可选关键词过滤（如 篮球 / 艺术）';
    kwInp.value = planForm.keyword;
    const pollMsInp = el('input', 'input mono');
    pollMsInp.type = 'number'; pollMsInp.min = '1500'; pollMsInp.value = String(planForm.poll_interval_ms);
    const clickMsInp = el('input', 'input mono');
    clickMsInp.type = 'number'; clickMsInp.min = '250'; clickMsInp.value = String(planForm.click_interval_ms);
    const maxRoundsInp = el('input', 'input mono');
    maxRoundsInp.type = 'number'; maxRoundsInp.min = '0'; maxRoundsInp.max = '5000'; maxRoundsInp.value = String(planForm.max_rounds);
    const earlyLeadInp = el('input', 'input mono');
    earlyLeadInp.type = 'number'; earlyLeadInp.min = '0'; earlyLeadInp.max = '240'; earlyLeadInp.value = String(planForm.early_lead_minutes);
    const rateSwitchInp = makeDateTimeWheelPicker({
      title: '分时段变频时间点 X',
      value: planForm.rate_switch_at,
      placeholder: '留空 = 不变速（点击轮盘选时间点 X）',
      onChange: (v) => { planForm.rate_switch_at = v; if (typeof savePlanLocal === 'function') { savePlanLocal(); } },
    });
    const rateBeforeInp = el('input', 'input mono');
    rateBeforeInp.type = 'number'; rateBeforeInp.min = '0.5'; rateBeforeInp.max = '3600'; rateBeforeInp.step = '0.5'; rateBeforeInp.value = String(planForm.rate_before_seconds);
    const rateAfterInp = el('input', 'input mono');
    rateAfterInp.type = 'number'; rateAfterInp.min = '0.25'; rateAfterInp.max = '3600'; rateAfterInp.step = '0.25'; rateAfterInp.value = String(planForm.rate_after_seconds);

    const feishuReportCb = el('input', '');
    feishuReportCb.type = 'checkbox';
    feishuReportCb.checked = planForm.feishu_report_enabled;
    const feishuReportLbl = el('label', 'row small');
    append(
      feishuReportLbl,
      feishuReportCb,
      el('span', '', '开启飞书定时整体状态战报（任何报错/掉线永远实时告警，不受开关影响）'),
    );
    const feishuAtSwitchCb = el('input', '');
    feishuAtSwitchCb.type = 'checkbox';
    feishuAtSwitchCb.checked = planForm.feishu_report_at_switch;
    const feishuAtSwitchLbl = el('label', 'row small');
    append(
      feishuAtSwitchLbl,
      feishuAtSwitchCb,
      el('span', '', '到达分时段变速时间点 X 时自动推送一次整体状态总结（含尝试/成功/未成功/原因汇总）'),
    );
    const feishuReportBeforeInp = el('input', 'input mono');
    feishuReportBeforeInp.type = 'number'; feishuReportBeforeInp.min = '0'; feishuReportBeforeInp.max = '1440'; feishuReportBeforeInp.step = '1'; feishuReportBeforeInp.value = String(planForm.feishu_report_before_minutes);
    const feishuReportAfterInp = el('input', 'input mono');
    feishuReportAfterInp.type = 'number'; feishuReportAfterInp.min = '0'; feishuReportAfterInp.max = '1440'; feishuReportAfterInp.step = '0.5'; feishuReportAfterInp.value = String(planForm.feishu_report_after_minutes);

    const untilSuccessCb = el('input', '');
    untilSuccessCb.type = 'checkbox';
    untilSuccessCb.checked = planForm.until_success;
    const untilSuccessLbl = el('label', 'row small');
    append(untilSuccessLbl, untilSuccessCb, el('span', '', '关闭最大轮次限制（一直抢到成功为止，可随时点「停止任务」手动关闭）'));

    const schedField = field('定时开抢时间（留空=立即开始）', schedInp.el);
    const maxRoundsWrap = el('div', 'row');
    const disableMaxRoundsBtn = btn('关闭轮次限制', 'btn-ghost btn-sm', () => {
      untilSuccessCb.checked = true;
      planForm.until_success = true;
      syncParamVisibility();
      savePlanLocal();
    });
    append(maxRoundsWrap, maxRoundsInp, disableMaxRoundsBtn);
    const maxRoundsField = field('最大轮次上限（填 0 或点右侧按钮=不限轮次）', maxRoundsWrap);
    const syncParamVisibility = () => {
      maxRoundsField.hidden = untilSuccessCb.checked;
      maxRoundsInp.disabled = untilSuccessCb.checked;
      schedField.hidden = taskMode === 'chain';
    };
    untilSuccessCb.addEventListener('change', syncParamVisibility);

    const hbLbl = el('label', 'row small');
    const hbCb = el('input', ''); hbCb.type = 'checkbox'; hbCb.checked = planForm.keep_alive;
    append(hbLbl, hbCb, el('span', '', '开启双层自动保活（25 秒心跳 + 3 分钟会话续期；若仍掉线立刻推飞书告警，重登验证码后自动无缝续抢）'));

    // 双向持久化选课方案（后端服务端文件 + 浏览器 localStorage），刷新 / 重登 / 换手机电脑都不会清空
    const planSavedBadge = pill('', '');
    const updateSavedBadge = (iso) => {
      if (iso) {
        const t = String(iso).slice(11, 19) || String(iso);
        planSavedBadge.textContent = `方案已保存 (${t})`;
        planSavedBadge.className = 'pill pill-ok';
      } else {
        planSavedBadge.textContent = '方案未保存';
        planSavedBadge.className = 'pill';
      }
    };

    const syncPlanFormFromInputs = () => {
      planForm.scheduled_start = schedInp.value.trim();
      planForm.early_lead_minutes = Math.max(0, Number(earlyLeadInp.value) || 0);
      planForm.rate_switch_at = rateSwitchInp.value.trim();
      planForm.rate_before_seconds = Math.max(0.3, Number(rateBeforeInp.value) || 30);
      planForm.rate_after_seconds = Math.max(0.25, Number(rateAfterInp.value) || 1);
      planForm.feishu_report_enabled = feishuReportCb.checked;
      planForm.feishu_report_at_switch = feishuAtSwitchCb.checked;
      planForm.feishu_report_before_minutes = Math.max(0, Number(feishuReportBeforeInp.value) || 0);
      planForm.feishu_report_after_minutes = Math.max(0, Number(feishuReportAfterInp.value) || 0);
      planForm.poll_interval_ms = Number(pollMsInp.value) || 2000;
      planForm.click_interval_ms = Number(clickMsInp.value) || 500;
      planForm.until_success = untilSuccessCb.checked;
      planForm.max_rounds = Number(maxRoundsInp.value) || 50;
      planForm.keep_alive = hbCb.checked;
      planForm.keyword = kwInp.value.trim();
    };

    const collectPlanSnapshot = () => {
      syncPlanFormFromInputs();
      return {
        mode: taskMode,
        chain_strategy: planForm.chainStrategy,
        stages: chainStages.map((s) => ({
          batch_id: s.batch_id || '',
          batch_name: s.batch_name || '',
          teaching_class_type: s.teaching_class_type || '',
          mode: s.mode || 'targeted',
          targets: s.targets || [],
          target_count: Math.max(0, Number(s.target_count) || 0),
          target_keywords: s.target_keywords || '',
          keyword: s.keyword || s.target_keywords || '',
          scheduled_start: s.scheduled_start || '',
          end_time: s.end_time || '',
          wait_for_open: false,
          until_success: planForm.until_success,
          max_rounds: planForm.until_success ? 0 : planForm.max_rounds,
        })),
        targets: Array.from(selectedIds.values()),
        target_count: planForm.targetedQuota,
        swap_from: swapFrom,
        swap_to: swapTo,
        scheduled_start: planForm.scheduled_start,
        early_lead_minutes: planForm.early_lead_minutes,
        rate_switch_at: planForm.rate_switch_at,
        rate_before_seconds: planForm.rate_before_seconds,
        rate_after_seconds: planForm.rate_after_seconds,
        feishu_report_enabled: planForm.feishu_report_enabled,
        feishu_report_at_switch: planForm.feishu_report_at_switch,
        feishu_report_before_minutes: planForm.feishu_report_before_minutes,
        feishu_report_after_minutes: planForm.feishu_report_after_minutes,
        poll_interval_ms: planForm.poll_interval_ms,
        click_interval_ms: planForm.click_interval_ms,
        until_success: planForm.until_success,
        max_rounds: planForm.until_success ? 0 : planForm.max_rounds,
        keep_alive: planForm.keep_alive,
        keyword: planForm.keyword,
      };
    };

    let autoSaveTimer = null;
    const persistPlan = async ({ silent = true } = {}) => {
      const snap = collectPlanSnapshot();
      try { localStorage.setItem(XK_PLAN_STORAGE_KEY, JSON.stringify(snap)); } catch { /* ignore */ }
      try {
        const res = await client.saveNeusoftXkPlan({ ...snap, _silent: silent });
        savedPlanMeta = res?.plan || snap;
        if (xkState) { xkState.plan = savedPlanMeta; }
        updateSavedBadge(savedPlanMeta.saved_at || new Date().toISOString());
        if (!silent) {
          pushLog('ok', '选课方案已保存到服务端（刷新、重登或换设备都不会清空）');
          toast('选课方案已保存！刷新或重登都不会清空', 'ok');
        }
      } catch (e) {
        if (!silent) { toast((e && e.message) || '保存方案失败', 'danger'); }
      }
    };
    const savePlanLocal = () => {
      const snap = collectPlanSnapshot();
      try { localStorage.setItem(XK_PLAN_STORAGE_KEY, JSON.stringify(snap)); } catch { /* ignore */ }
      if (autoSaveTimer) { clearTimeout(autoSaveTimer); }
      autoSaveTimer = setTimeout(() => { persistPlan({ silent: true }); }, 600);
    };

    updateSavedBadge(savedPlanMeta?.saved_at || xkState?.plan?.saved_at || '');
    [earlyLeadInp, rateBeforeInp, rateAfterInp, feishuReportBeforeInp, feishuReportAfterInp, pollMsInp, clickMsInp, maxRoundsInp, kwInp].forEach((inp) => {
      inp.addEventListener('change', savePlanLocal);
    });
    [untilSuccessCb, hbCb, feishuReportCb, feishuAtSwitchCb].forEach((cb) => {
      cb.addEventListener('change', savePlanLocal);
    });
    const makeEmptyStage = (preferredBid = '') => {
      const pickBatch = orderedBatches.find((b) => b.code === preferredBid)
        || orderedBatches.find((b) => b.can_select !== '0' && !chainStages.some((s) => s.batch_id === b.code))
        || orderedBatches.find((b) => b.can_select !== '0')
        || orderedBatches[0]
        || {};
      const bid = pickBatch.code || '';
      const cached = batchCoursesCache.get(bid);
      return {
        batch_id: bid,
        batch_name: pickBatch.name || bid,
        teaching_class_type: (cached && cached.teaching_class_type) || (bid === xkState.active_batch_id ? activeMenu : ''),
        mode: 'targeted',
        targets: [], // 完全由用户自己点选，绝不默认塞课
        target_count: 0, // 默认 0 = 所勾选的课程全部都抢（后面自己再退），也可改为抢够 N 门即停
        target_keywords: '',
        keyword: '',
        scheduled_start: '', // 默认留空=立即开始；需要定时倒计时可点旁边「填轮次开抢时间」
        end_time: '',
        wait_for_open: false,
        until_success: true,
        max_rounds: 0,
        _search: '',
      };
    };

    const taskBtnBar = el('div', 'row');
    const taskStatusHost = el('div', 'stack-sm');
    const taskLogHost = el('div', 'log-box');
    const localLogs = Array.isArray(xkState?.activity_logs) ? [...xkState.activity_logs] : [];
    const pushLog = (level, text) => {
      const now = new Date();
      const hms = [now.getHours(), now.getMinutes(), now.getSeconds()]
        .map((n) => String(n).padStart(2, '0')).join(':');
      localLogs.push({ time: hms, level, text });
      if (localLogs.length > 300) { localLogs.splice(0, localLogs.length - 300); }
      renderLogsBox(xkState?.task);
    };
    let lastRenderedLogSig = '';
    const renderLogsBox = (t) => {
      // 优先使用服务端持续累积的 activity_logs（保留多次启停与操作历史，绝不覆盖旧日志）
      const serverAct = Array.isArray(xkState?.activity_logs) ? xkState.activity_logs : [];
      const taskLogs = (t && Array.isArray(t.logs)) ? t.logs : [];
      let merged = serverAct.length ? serverAct : (taskLogs.length ? taskLogs : localLogs);
      if (serverAct.length && localLogs.length) {
        // 把刚在前端本地写入且尚未随状态刷新拉回的几条日志追加在末尾
        const tailSigs = new Set(serverAct.slice(-20).map((x) => `${x.time}|${x.text}`));
        const extra = localLogs.slice(-10).filter((x) => !tailSigs.has(`${x.time}|${x.text}`));
        if (extra.length) { merged = [...serverAct, ...extra]; }
      }
      const headItem = merged[0] || {};
      const tailItem = merged[merged.length - 1] || {};
      const sig = `${merged.length}|${headItem.time || ''}|${tailItem.time || ''}|${tailItem.text || ''}`;
      if (sig === lastRenderedLogSig && taskLogHost.childElementCount > 0) {
        return;
      }
      const prevScrollTop = taskLogHost.scrollTop;
      const wasEmpty = taskLogHost.childElementCount === 0;
      const wasNearBottom = wasEmpty
        || (taskLogHost.scrollHeight - taskLogHost.scrollTop - taskLogHost.clientHeight) < 48;
      lastRenderedLogSig = sig;
      clear(taskLogHost);
      if (!merged.length) {
        taskLogHost.appendChild(el('div', 'muted', '暂无操作/任务日志。点击进入轮次、抓取课程、单选/退课或启动抢课任务后，每一步实时回执都会持续滚动追加在这里。'));
        return;
      }
      for (const entry of merged) {
        const line = el('div', '');
        const lvlCls = entry.level === 'error'
          ? 'log-line-err'
          : (entry.level === 'warn' ? 'log-line-warn' : (entry.level === 'ok' ? 'log-line-ok' : ''));
        const prefix = entry.level === 'error' ? '❌ ' : (entry.level === 'warn' ? '⚠️ ' : (entry.level === 'ok' ? '✅ ' : '• '));
        append(
          line,
          el('span', 'log-line-time', `[${entry.time || ''}]`),
          el('span', lvlCls, `${prefix}${entry.text || ''}`),
        );
        taskLogHost.appendChild(line);
      }
      if (wasNearBottom) {
        taskLogHost.scrollTop = taskLogHost.scrollHeight;
      } else {
        taskLogHost.scrollTop = prevScrollTop;
      }
    };

    const paintTaskMode = ({ save = true } = {}) => {
      clear(modeRow);
      clear(modeDetailHost);
      syncParamVisibility();
      if (save) { savePlanLocal(); }
      [
        { id: 'targeted', label: '单轮次多选 / 备选志愿抢课' },
        { id: 'any_available', label: '任意未满课程自动选' },
        { id: 'swap', label: 'A→B 安全有位换课' },
        { id: 'chain', label: '⚡ 多轮次同开快切 / 跨轮次接力' },
      ].forEach((m) => {
        modeRow.appendChild(btn(m.label, taskMode === m.id ? 'btn-primary btn-sm' : 'btn-soft btn-sm', () => {
          taskMode = m.id;
          paintTaskMode();
        }));
      });

      if (taskMode === 'targeted') {
        const list = Array.from(selectedIds.values());
        if (courses.length) {
          const quickRow = el('div', 'row');
          const addSel = el('select', 'select select-sm');
          addSel.appendChild(el('option', '', '直接从已抓取课程下拉添加…'));
          for (const c of courses) {
            if (c.enrolled || selectedIds.has(c.clazz_id)) { continue; }
            const opt = el('option', '', `${c.course_name} · ${c.teacher} (${c.class_time || '时间待定'})`);
            opt.value = c.clazz_id;
            addSel.appendChild(opt);
          }
          addSel.addEventListener('change', () => {
            const hit = courses.find((x) => x.clazz_id === addSel.value);
            if (hit) {
              selectedIds.set(hit.clazz_id, hit);
              paintCourseTable();
              paintTaskMode();
            }
          });
          quickRow.appendChild(addSel);
          modeDetailHost.appendChild(quickRow);
        }
        const quotaInp = el('input', 'input mono');
        quotaInp.type = 'number'; quotaInp.min = '0'; quotaInp.max = '20';
        quotaInp.value = String(planForm.targetedQuota);
        quotaInp.addEventListener('input', () => {
          planForm.targetedQuota = Math.max(0, Number(quotaInp.value) || 0);
          savePlanLocal();
        });
        modeDetailHost.appendChild(field(
          '目标抢课门数（0 = 全都要抢；填 1 或 2 = 备选志愿防崩盘，抢够即停）',
          quotaInp,
        ));
        if (list.length) {
          const chips = el('div', 'row wrap');
          list.forEach((c, i) => {
            chips.appendChild(btn(`志愿${i + 1} · ${c.course_name} (${c.teacher}) ×`, 'btn-soft btn-sm', () => {
              selectedIds.delete(c.clazz_id);
              paintCourseTable();
              paintTaskMode();
            }));
          });
          modeDetailHost.appendChild(chips);
        } else {
          modeDetailHost.appendChild(el('div', 'small muted', '请在上方可选课程表直接勾选多门备选课（按勾选顺序作为志愿优先级），或从上方下拉框直接选择。'));
        }
      } else if (taskMode === 'any_available') {
        modeDetailHost.appendChild(el(
          'div',
          'alert small',
          '持续按官方方式 POST /xsxk/elective/clazz/list（携带 SFYM="0"）监控未满课程，按顺序尝试第一门未满且无冲突课程，选中第一门后立刻停止，避免误选多门。',
        ));
        modeDetailHost.appendChild(field('课程关键词过滤（可选，留空不限）', kwInp));
      } else if (taskMode === 'swap') {
        const swapGrid = el('div', 'form-grid');
        const selA = el('select', 'select');
        selA.appendChild(el('option', '', '直接从已选课程中选择原课 A…'));
        const enrolledPool = enrolledCourses.length ? enrolledCourses : courses.filter((c) => c.enrolled);
        for (const c of enrolledPool) {
          const opt = el('option', '', `${c.course_name} · ${c.teacher} (${c.class_time || '—'})`);
          opt.value = c.clazz_id;
          if (swapFrom && swapFrom.clazz_id === c.clazz_id) { opt.selected = true; }
          selA.appendChild(opt);
        }
        selA.addEventListener('change', () => {
          swapFrom = enrolledPool.find((c) => c.clazz_id === selA.value) || null;
          paintTaskMode();
        });

        const selB = el('select', 'select');
        selB.appendChild(el('option', '', '直接从当前课程中选择目标课 B…'));
        const candPool = courses.filter((c) => !c.enrolled);
        for (const c of candPool) {
          const opt = el('option', '', `${c.course_name} · ${c.teacher} (${c.class_time || '—'})`);
          opt.value = c.clazz_id;
          if (swapTo && swapTo.clazz_id === c.clazz_id) { opt.selected = true; }
          selB.appendChild(opt);
        }
        selB.addEventListener('change', () => {
          swapTo = candPool.find((c) => c.clazz_id === selB.value) || null;
          paintTaskMode();
        });

        append(swapGrid, field('原课 A（确认 B 有位后退选）', selA), field('目标课 B（持续监控空位）', selB));
        modeDetailHost.appendChild(swapGrid);
        modeDetailHost.appendChild(el(
          'div',
          'small muted',
          '安全策略：持续监控确认 B 有空位后再退 A；退 A 一旦遇到超时或结果不确定立即停止且绝不重放。',
        ));
      } else if (taskMode === 'chain') {
        // 共享当前轮次已抓取的课程列表到缓存，但绝不自动勾选任何课
        if (xkState.active_batch_id && courses.length && !batchCoursesCache.has(xkState.active_batch_id)) {
          batchCoursesCache.set(xkState.active_batch_id, {
            teaching_class_type: activeMenu,
            menus: xkState.menus || [],
            courses,
          });
        }
        // 首次切入时自动放 1 张空白轮次卡片方便直接开始，后续可无限点「+ 添加新的一轮」
        if (!chainStages.length && orderedBatches.length) {
          chainStages.push(makeEmptyStage(xkState.active_batch_id));
        }

        // 检测同时间段开抢轮次提示
        const timeGroups = new Map();
        for (const b of orderedBatches) {
          if (b.can_select !== '0' && b.begin_time) {
            const arr = timeGroups.get(b.begin_time) || [];
            arr.push(b.name);
            timeGroups.set(b.begin_time, arr);
          }
        }
        const sameTimeHints = Array.from(timeGroups.entries())
          .filter(([, names]) => names.length >= 2)
          .map(([t, names]) => `${t} 同开：${names.join(' + ')}`);

        modeDetailHost.appendChild(el(
          'div',
          'alert small',
          '多轮次自由排课（想加几轮就加几轮，每轮由你自己勾选要抢的课，绝不默认乱塞）：\n'
          + '• 每一轮都是一张独立卡片：选轮次 → 点「加载本轮课程」→ 勾你自己要的课（可勾多门做志愿1/2/3）→ 设本轮要抢几门。\n'
          + '• 点底部「+ 添加新的一轮抢课」可自由添加第 2 轮、第 3 轮、第 N 轮！'
          + (sameTimeHints.length ? `\n• 检测到同点可选轮次：${sameTimeHints.join(' ｜ ')}` : ''),
        ));

        // 顶部策略切换 + 快捷批量添加按钮
        const topCtrlRow = el('div', 'row-between wrap');
        const stratRow = el('div', 'row wrap');
        [
          { id: 'interleave', label: '⚡ 同开自动快速轮切（多轮交替抢，防卡死）' },
          { id: 'serial', label: '➡️ 按顺序接力（第1轮 → 第2轮 → 第3轮…）' },
        ].forEach((s) => {
          stratRow.appendChild(btn(s.label, planForm.chainStrategy === s.id ? 'btn-primary btn-sm' : 'btn-soft btn-sm', () => {
            planForm.chainStrategy = s.id;
            paintTaskMode();
          }));
        });
        const topAddRow = el('div', 'row wrap');
        const eligibleBatches = orderedBatches.filter((b) => b.can_select !== '0');
        if (eligibleBatches.length >= 2) {
          topAddRow.appendChild(btn(`一键生成全部可选轮次 (${eligibleBatches.length} 轮)`, 'btn-soft btn-sm', () => {
            let added = 0;
            for (const b of eligibleBatches) {
              if (!chainStages.some((s) => s.batch_id === b.code)) {
                chainStages.push(makeEmptyStage(b.code));
                added += 1;
              }
            }
            toast(added ? `已新增 ${added} 轮卡片，请在每轮里勾选你自己要的课` : '全部可选轮次已在下方卡片中', 'ok');
            paintTaskMode();
          }));
        }
        topAddRow.appendChild(btn('+ 添加新的一轮抢课', 'btn-primary btn-sm', () => {
          chainStages.push(makeEmptyStage());
          paintTaskMode();
        }));
        append(topCtrlRow, stratRow, topAddRow);
        modeDetailHost.appendChild(topCtrlRow);

        // 动态渲染第 1 轮、第 2 轮、第 3 轮… 每一轮独立可编辑卡片
        const stagesHost = el('div', 'stack-md');
        chainStages.forEach((stItem, idx) => {
          const box = el('div', 'xk-stage-card');

          // 卡片头部：第 N 轮 + 上移 / 下移 / 复制 / 删除
          const head = el('div', 'xk-stage-head');
          const leftHead = el('div', 'row wrap');
          append(
            leftHead,
            pill(`第 ${idx + 1} 轮`, 'accent'),
            el('span', 'strong', stItem.batch_name || '请选择轮次'),
            pill(
              stItem.mode === 'any_available'
                ? '任意未满课'
                : `已自选 ${stItem.targets.length} 门 · ${stItem.target_count > 0 ? `抢够 ${stItem.target_count} 门即停` : '全部都抢'}`,
              stItem.targets.length || stItem.mode === 'any_available' ? 'ok' : 'warn',
            ),
          );
          const rightHead = el('div', 'row');
          if (idx > 0) {
            rightHead.appendChild(btn('↑ 上移', 'btn-ghost btn-sm', () => {
              [chainStages[idx - 1], chainStages[idx]] = [chainStages[idx], chainStages[idx - 1]];
              paintTaskMode();
            }));
          }
          if (idx < chainStages.length - 1) {
            rightHead.appendChild(btn('↓ 下移', 'btn-ghost btn-sm', () => {
              [chainStages[idx + 1], chainStages[idx]] = [chainStages[idx], chainStages[idx + 1]];
              paintTaskMode();
            }));
          }
          rightHead.appendChild(btn('删除本轮', 'btn-ghost btn-sm', () => {
            chainStages.splice(idx, 1);
            paintTaskMode();
          }));
          append(head, leftHead, rightHead);
          box.appendChild(head);

          // 轮次、模式、目标门数、时间
          const batchSelItem = el('select', 'select');
          for (const b of orderedBatches) {
            const flag = b.can_select === '0' ? ` · ⚠️${b.no_select_reason || '暂不可选'}` : ' · ✅可选';
            const opt = el('option', '', `[${b.group}] ${b.name}${b.begin_time ? ` (${b.begin_time})` : ''}${flag}`);
            opt.value = b.code;
            if (b.code === stItem.batch_id) { opt.selected = true; }
            batchSelItem.appendChild(opt);
          }
          batchSelItem.addEventListener('change', () => {
            const meta = orderedBatches.find((b) => b.code === batchSelItem.value) || {};
            const cached = batchCoursesCache.get(batchSelItem.value);
            stItem.batch_id = batchSelItem.value;
            stItem.batch_name = meta.name || batchSelItem.value;
            stItem.teaching_class_type = (cached && cached.teaching_class_type) || '';
            stItem.scheduled_start = '';
            stItem.wait_for_open = false;
            stItem.targets = []; // 切轮次清空旧课，不混选
            stItem._search = '';
            paintTaskMode();
          });

          const modeSelItem = el('select', 'select');
          [
            ['targeted', '自选目标课（推荐）'],
            ['any_available', '任意未满课自动选 (SFYM=0)'],
          ].forEach(([v, l]) => {
            const opt = el('option', '', l);
            opt.value = v;
            if (stItem.mode === v) { opt.selected = true; }
            modeSelItem.appendChild(opt);
          });
          modeSelItem.addEventListener('change', () => {
            stItem.mode = modeSelItem.value;
            paintTaskMode();
          });

          const tcSel = el('select', 'select');
          [
            [0, '全部都抢（推荐：选的都抢，后面自己再退）'],
            [1, '仅抢够 1 门即停'],
            [2, '仅抢够 2 门即停'],
            [3, '仅抢够 3 门即停'],
            [4, '仅抢够 4 门即停'],
            [5, '仅抢够 5 门即停'],
          ].forEach(([val, lbl]) => {
            const opt = el('option', '', lbl);
            opt.value = String(val);
            if (Number(stItem.target_count ?? 0) === val) { opt.selected = true; }
            tcSel.appendChild(opt);
          });
          tcSel.addEventListener('change', () => {
            stItem.target_count = Math.max(0, Number(tcSel.value) || 0);
            savePlanLocal();
            paintTaskMode();
          });

          const curBatchMeta = orderedBatches.find((b) => b.code === stItem.batch_id) || {};
          const startPicker = makeDateTimeWheelPicker({
            title: `第 ${idx + 1} 轮定时开抢时间`,
            value: stItem.scheduled_start || '',
            placeholder: '留空 = 立即开抢（点击轮盘设定时）',
            extraPresets: curBatchMeta.begin_time
              ? [{ label: `本轮官方时间 (${curBatchMeta.begin_time.slice(5, 16)})`, val: curBatchMeta.begin_time }]
              : [],
            onChange: (v) => {
              stItem.scheduled_start = v;
              stItem.wait_for_open = false;
              savePlanLocal();
            },
          });

          const endPicker = makeDateTimeWheelPicker({
            title: `第 ${idx + 1} 轮截止时间`,
            value: stItem.end_time || '',
            placeholder: '留空 = 不限截止（点击轮盘选）',
            extraPresets: curBatchMeta.end_time
              ? [{ label: `本轮官方截止 (${curBatchMeta.end_time.slice(5, 16)})`, val: curBatchMeta.end_time }]
              : [],
            onChange: (v) => {
              stItem.end_time = v;
              savePlanLocal();
            },
          });

          const grid = el('div', 'form-grid');
          append(
            grid,
            field('本轮选课轮次', batchSelItem),
            field('选课方式', modeSelItem),
            field('本轮抢课策略', tcSel),
            field('定时开抢（留空=立即开抢）', startPicker.el),
            field('截止时间（可选）', endPicker.el),
          );
          box.appendChild(grid);

          // 自选课程区（全量展示可滚动，绝不截断、绝不自动全选）
          const cached = batchCoursesCache.get(stItem.batch_id);
          const pickTools = el('div', 'row wrap');
          const loadCoursesBtn = btn(
            cached ? `刷新本轮课程 (${cached.courses.length} 门)` : '加载本轮可选课程（点此展开勾选）',
            cached ? 'btn-soft btn-sm' : 'btn-primary btn-sm',
            async () => {
              if (!stItem.batch_id) { return; }
              loadCoursesBtn.disabled = true; loadCoursesBtn.textContent = '加载中…';
              try {
                const res = await client.fetchNeusoftXkBatchCourses({
                  batch_id: stItem.batch_id,
                  teaching_class_type: stItem.teaching_class_type || '',
                });
                batchCoursesCache.set(stItem.batch_id, res);
                stItem.teaching_class_type = res.teaching_class_type || stItem.teaching_class_type;
                const msg = `第 ${idx + 1} 轮「${stItem.batch_name}」已加载 ${res.courses?.length || 0} 个教学班（请勾选你要的课）`;
                pushLog('ok', msg);
                toast(msg, 'ok');
                paintTaskMode();
              } catch (e) {
                const errMsg = (e && e.message) || '加载本轮课程失败';
                pushLog('warn', errMsg);
                toast(errMsg, 'warn');
                loadCoursesBtn.disabled = false;
                loadCoursesBtn.textContent = cached ? `刷新本轮课程 (${cached.courses.length} 门)` : '加载本轮可选课程（点此展开勾选）';
              }
            },
          );
          pickTools.appendChild(loadCoursesBtn);

          if (cached && Array.isArray(cached.menus) && cached.menus.length > 1) {
            const catSel = el('select', 'select select-sm');
            for (const m of cached.menus) {
              if (m.type === 'YXKC') { continue; }
              const opt = el('option', '', `分类：${m.name} (${m.type})`);
              opt.value = m.type;
              if (m.type === (stItem.teaching_class_type || cached.teaching_class_type)) { opt.selected = true; }
              catSel.appendChild(opt);
            }
            catSel.addEventListener('change', async () => {
              stItem.teaching_class_type = catSel.value;
              try {
                const res = await client.fetchNeusoftXkBatchCourses({
                  batch_id: stItem.batch_id,
                  teaching_class_type: catSel.value,
                });
                batchCoursesCache.set(stItem.batch_id, res);
                paintTaskMode();
              } catch (e) {
                toast((e && e.message) || '切换分类失败', 'danger');
              }
            });
            pickTools.appendChild(catSel);
          }

          if (stItem.mode === 'targeted') {
            if (cached && cached.courses && cached.courses.length) {
              const sInp = el('input', 'input mono');
              sInp.placeholder = '筛选课程名 / 老师 / 星期…';
              sInp.value = stItem._search || '';
              sInp.addEventListener('input', () => {
                stItem._search = sInp.value.trim().toLowerCase();
                paintItemCourseList();
              });
              pickTools.appendChild(sInp);
            }
            box.appendChild(pickTools);

            // 已自选志愿清单（支持排序和删单个）
            const pickedWrap = el('div', 'row wrap');
            if (!stItem.targets.length) {
              pickedWrap.appendChild(el('span', 'small muted', '当前未选任何课程：请先点上方「加载本轮可选课程」，再勾选你自己想抢的课（可多选作为备选志愿）。'));
            } else {
              stItem.targets.forEach((tc, ti) => {
                const chip = el('span', 'xk-picked-chip');
                chip.appendChild(el('span', '', `志愿${ti + 1}：${tc.course_name} · ${tc.teacher}`));
                if (ti > 0) {
                  chip.appendChild(btn('↑', 'btn-ghost btn-sm', () => {
                    [stItem.targets[ti - 1], stItem.targets[ti]] = [stItem.targets[ti], stItem.targets[ti - 1]];
                    paintTaskMode();
                  }));
                }
                if (ti < stItem.targets.length - 1) {
                  chip.appendChild(btn('↓', 'btn-ghost btn-sm', () => {
                    [stItem.targets[ti + 1], stItem.targets[ti]] = [stItem.targets[ti], stItem.targets[ti + 1]];
                    paintTaskMode();
                  }));
                }
                chip.appendChild(btn('×', 'btn-ghost btn-sm', () => {
                  stItem.targets.splice(ti, 1);
                  paintTaskMode();
                }));
                pickedWrap.appendChild(chip);
              });
            }
            box.appendChild(pickedWrap);

            // 可滚动完整课程勾选列表（展示全部教学班，不再截断前 30 条）
            const listScroll = el('div', 'xk-picker-scroll');
            const paintItemCourseList = () => {
              clear(listScroll);
              if (!cached || !cached.courses || !cached.courses.length) {
                listScroll.appendChild(el('div', 'small muted', '尚未加载本轮课程列表，点上方蓝色「加载本轮可选课程」即可浏览并勾选。'));
                return;
              }
              const q = stItem._search || '';
              const shown = cached.courses.filter((c) => {
                if (c.enrolled) { return false; }
                if (!q) { return true; }
                return `${c.course_name} ${c.course_no} ${c.teacher} ${c.class_time} ${c.location}`.toLowerCase().includes(q);
              });
              if (!shown.length) {
                listScroll.appendChild(el('div', 'small muted', '没有匹配的课程。'));
                return;
              }
              const pickedSet = new Set(stItem.targets.map((x) => x.clazz_id));
              for (const c of shown) {
                const row = el('label', 'list-row');
                const cb = el('input', '');
                cb.type = 'checkbox';
                cb.checked = pickedSet.has(c.clazz_id);
                cb.addEventListener('change', () => {
                  if (cb.checked) {
                    if (!stItem.targets.some((x) => x.clazz_id === c.clazz_id)) {
                      stItem.targets.push(c);
                    }
                  } else {
                    stItem.targets = stItem.targets.filter((x) => x.clazz_id !== c.clazz_id);
                  }
                  paintTaskMode();
                });
                const main = el('div', 'list-main');
                main.appendChild(el('div', 'list-title', `${c.course_name} · ${c.teacher}`));
                main.appendChild(el('div', 'list-meta', `${c.class_time || '—'}${c.location ? ` @ ${c.location}` : ''}`));
                const side = el('div', 'list-side');
                if (c.conflict) { side.appendChild(pill('冲突', 'danger')); }
                if (c.capacity != null && c.selected != null) {
                  const rem = Math.max(0, c.capacity - c.selected);
                  side.appendChild(pill(rem > 0 ? `剩 ${rem}` : '已满', rem > 0 ? 'ok' : ''));
                }
                append(row, cb, main, side);
                listScroll.appendChild(row);
              }
            };
            paintItemCourseList();
            box.appendChild(listScroll);
          }

          // 关键词输入框（任意未满模式过滤 / 未开放轮次兜底）
          const kwItemInp = el('input', 'input mono');
          kwItemInp.placeholder = stItem.mode === 'any_available'
            ? '关键词过滤（可选，例如：羽毛球、乒乓球）'
            : '兜底关键词（仅在无法提前加载列表时可选填写，平时留空即可）';
          kwItemInp.value = stItem.target_keywords || stItem.keyword || '';
          kwItemInp.addEventListener('input', () => {
            stItem.target_keywords = kwItemInp.value.trim();
            stItem.keyword = kwItemInp.value.trim();
            savePlanLocal();
          });
          box.appendChild(field(
            stItem.mode === 'any_available' ? '关键词过滤（可选）' : '未开放轮次兜底关键词（可选）',
            kwItemInp,
          ));

          stagesHost.appendChild(box);
        });
        modeDetailHost.appendChild(stagesHost);

        // 底部再放一个显眼的「+ 添加新的一轮抢课」按钮（第 2 轮、第 3 轮、第 N 轮）
        const bottomAddBar = el('div', 'row wrap');
        bottomAddBar.appendChild(btn(`+ 添加第 ${chainStages.length + 1} 轮抢课`, 'btn-soft btn-sm', () => {
          chainStages.push(makeEmptyStage());
          paintTaskMode();
        }));
        if (chainStages.length > 1) {
          bottomAddBar.appendChild(btn('清空全部轮次', 'btn-ghost btn-sm', () => {
            chainStages.length = 0;
            paintTaskMode();
          }));
        }
        modeDetailHost.appendChild(bottomAddBar);
      }
    };

    const paintTaskSnapshot = (t) => {
      clear(taskBtnBar);
      clear(taskStatusHost);
      const st = t || { status: 'idle', summary: '尚未启动任务', logs: [] };
      const running = st.status === 'running';
      const paused = st.status === 'paused';
      const needRelogin = st.status === 'need_relogin';

      if (needRelogin) {
        const alertBox = el('div', 'alert alert-danger stack-sm');
        alertBox.appendChild(el('div', 'strong', '🚨 选课登录会话已掉线！后台任务已自动挂起并保留全部轮次队列'));
        alertBox.appendChild(el('div', 'small', '点击下方按钮重新输入验证码登录后，系统会自动注入新会话并无缝恢复抢课，无需重新挑课！'));
        alertBox.appendChild(btn('立即输入验证码重登并自动续抢', 'btn-primary btn-sm', () => {
          renderLoginCard('检测到后台抢课中途掉线，重新输入验证码登录后将自动恢复刚才的抢课队列！');
        }));
        taskStatusHost.appendChild(alertBox);
      }

      const head = el('div', 'row-between');
      const left = el('div', 'row');
      append(
        left,
        statusDot(running ? 'pulse' : (st.status === 'succeeded' ? 'ok' : ((st.status === 'failed' || needRelogin) ? 'danger' : ''))),
        el('span', 'small', st.summary || '空闲'),
      );
      const right = el('div', 'row');
      if (st.mode === 'chain' && st.total_stages > 0) {
        right.appendChild(pill(`阶段 ${st.current_stage || 1}/${st.total_stages}${st.current_batch_name ? ` · ${st.current_batch_name}` : ''}`, 'accent'));
      }
      right.appendChild(pill(
        needRelogin ? '状态：等待重登续抢' : `状态：${st.status || 'idle'}`,
        st.status === 'succeeded' ? 'ok' : ((st.status === 'failed' || needRelogin) ? 'danger' : ''),
      ));
      if (st.attempts) { right.appendChild(pill(`已尝试 ${st.attempts} 次`)); }
      append(head, left, right);
      taskStatusHost.appendChild(head);

      if (!running && !paused && !needRelogin) {
        taskBtnBar.appendChild(btn('💾 保存选课方案', 'btn-soft btn-sm', () => {
          persistPlan({ silent: false });
        }));
        taskBtnBar.appendChild(btn(
          taskMode === 'chain'
            ? (planForm.chainStrategy === 'interleave' ? '⚡ 启动多轮次同开快速切换' : '启动跨轮次顺序接力')
            : '开始选课任务',
          'btn-primary btn-sm',
          async () => {
            if (taskMode === 'chain') {
              if (!chainStages.length) { toast('请先点击「+ 添加新的一轮抢课」', 'warn'); return; }
              for (let i = 0; i < chainStages.length; i += 1) {
                const s = chainStages[i];
                if (!s.batch_id) {
                  toast(`第 ${i + 1} 轮尚未选择选课轮次`, 'warn');
                  return;
                }
                if (s.mode === 'targeted' && !(s.targets || []).length && !(s.target_keywords || '').trim()) {
                  toast(`第 ${i + 1} 轮「${s.batch_name}」还没有勾选你自己要抢的课程！`, 'warn');
                  return;
                }
              }
            } else if (!xkState.active_batch_id || !activeMenu) {
              toast('请先选择选课轮次和课程分类', 'warn');
              return;
            }
            const payload = {
              ...collectPlanSnapshot(),
              batch_id: xkState.active_batch_id,
              teaching_class_type: activeMenu,
            };
            try {
              const snap = await client.controlNeusoftXkTask('start', payload);
              if (xkState && Array.isArray(snap?.logs)) {
                xkState.task = snap;
                if (!Array.isArray(xkState.activity_logs)) { xkState.activity_logs = []; }
                for (const l of snap.logs) { xkState.activity_logs.push(l); }
              }
              toast(taskMode === 'chain' ? '跨轮次自动接力已启动' : '选课任务已启动', 'ok');
              paintTaskSnapshot(snap);
              ensureTaskPolling();
            } catch (e) {
              toast((e && e.message) || '启动失败', 'danger');
            }
          },
        ));
      } else {
        if (running) {
          taskBtnBar.appendChild(btn('暂停', 'btn-soft btn-sm', async () => {
            const snap = await client.controlNeusoftXkTask('pause');
            paintTaskSnapshot(snap);
          }));
        } else if (paused) {
          taskBtnBar.appendChild(btn('继续', 'btn-primary btn-sm', async () => {
            const snap = await client.controlNeusoftXkTask('resume');
            paintTaskSnapshot(snap);
          }));
        }
        taskBtnBar.appendChild(btn('停止任务', 'btn-danger btn-sm', async () => {
          const snap = await client.controlNeusoftXkTask('stop');
          paintTaskSnapshot(snap);
          stopNeusoftXkPolling();
        }));
      }
      taskBtnBar.appendChild(planSavedBadge);

      renderLogsBox(st);
    };

    const ensureTaskPolling = () => {
      if (_xkTaskTimer) { return; }
      _xkTaskTimer = setInterval(async () => {
        if (!isCurrentSeq()) { stopNeusoftXkPolling(); return; }
        try {
          const st = await client.getNeusoftXkStatus();
          if (!isCurrentSeq()) { stopNeusoftXkPolling(); return; }
          const prevEnrolledLen = enrolledCourses.length;
          xkState = st;
          if (Array.isArray(st?.enrolled) && st.enrolled.length !== prevEnrolledLen) {
            enrolledCourses = st.enrolled;
            paintEnrolledPanel();
          }
          paintTaskSnapshot(st.task);
          if (!st.task || !['running', 'paused', 'need_relogin'].includes(st.task.status)) {
            stopNeusoftXkPolling();
            refreshEnrolled({ silent: true });
          }
        } catch {
          // 忽略偶发网络抖动
        }
      }, 1500);
    };

    const rateGrid = el('div', 'form-grid');
    append(
      rateGrid,
      field('分时段变速时间点 X（留空=不变速）', rateSwitchInp.el),
      field('时间点 X 之前轮询间隔（秒）', rateBeforeInp),
      field('时间点 X 之后轮询间隔（秒）', rateAfterInp),
    );
    const reportGrid = el('div', 'form-grid');
    append(
      reportGrid,
      field('X 之前飞书战报间隔（分钟，0=仅到X点推一次）', feishuReportBeforeInp),
      field('X 之后飞书战报间隔（分钟，0=关闭定时战报）', feishuReportAfterInp),
    );
    const syncReportVisibility = () => {
      feishuAtSwitchLbl.hidden = !feishuReportCb.checked;
      reportGrid.hidden = !feishuReportCb.checked;
    };
    feishuReportCb.addEventListener('change', syncReportVisibility);
    syncReportVisibility();
    const paramGrid = el('div', 'form-grid');
    append(
      paramGrid,
      schedField,
      field('提前抢跑探测（分钟，填了开抢时间时生效）', earlyLeadInp),
      field('未开放守候 / 余量查表间隔（ms）', pollMsInp),
      field('开抢后单课间隔（ms）', clickMsInp),
      maxRoundsField,
    );
    syncParamVisibility();
    append(taskWrap, modeRow, modeDetailHost, untilSuccessLbl, rateGrid, feishuReportLbl, feishuAtSwitchLbl, reportGrid, paramGrid, hbLbl, taskBtnBar, taskStatusHost, taskLogHost);
    paintTaskMode({ save: false });
    paintTaskSnapshot(xkState.task);
    if (xkState.task && ['running', 'paused', 'need_relogin'].includes(xkState.task.status)) {
      ensureTaskPolling();
    }
    host.appendChild(card('三、抢课 / 余量监控 / 换课 / 跨轮次自动接力', taskWrap));

    // 渲染可选课程列表
    const paintCourseTable = () => {
      clear(courseTableHost);
      const q = searchQuery.toLowerCase();
      const filtered = courses.filter((c) => {
        if (onlySelectable && !c.enrolled && !c.selectable) { return false; }
        if (onlyAvailable && !c.enrolled && c.has_seat === false) { return false; }
        if (q) {
          const hay = `${c.course_name} ${c.course_no} ${c.teacher} ${c.class_time} ${c.location} ${c.department}`.toLowerCase();
          if (!hay.includes(q)) { return false; }
        }
        return true;
      });
      if (!courses.length) {
        courseTableHost.appendChild(emptyState('📚', '尚未抓取课程', '请选择轮次和课程分类后点击「抓取课程列表」。'));
        return;
      }
      if (!filtered.length) {
        courseTableHost.appendChild(emptyState('🔍', '没有符合筛选条件的课程', '可取消「仅显示可选」或清空关键词。'));
        return;
      }

      const wrap = el('div', 'table-wrap');
      const table = el('table', 'table');
      const thead = el('thead', '');
      const hr = el('tr', '');
      ['选', '课程 / 课号', '教师', '学分', '上课时间与地点', '余量', '状态', '操作'].forEach((t) => {
        hr.appendChild(el('th', '', t));
      });
      thead.appendChild(hr);
      table.appendChild(thead);

      const tbody = el('tbody', '');
      for (const c of filtered) {
        const tr = el('tr', '');
        const tdChk = el('td', '');
        const cb = el('input', '');
        cb.type = 'checkbox';
        cb.checked = selectedIds.has(c.clazz_id);
        cb.addEventListener('change', () => {
          if (cb.checked) { selectedIds.set(c.clazz_id, c); }
          else { selectedIds.delete(c.clazz_id); }
          paintTaskMode();
        });
        tdChk.appendChild(cb);

        const tdName = el('td', '');
        append(
          tdName,
          el('div', 'strong', c.course_name || '—'),
          el('div', 'small muted mono', `${c.course_no || ''}${c.class_no ? ` · ${c.class_no}班` : ''}`),
        );

        const tdTeacher = el('td', 'small', c.teacher || '—');
        const tdCredit = el('td', 'mono small', c.credit || '—');
        const tdTime = el('td', 'small');
        append(
          tdTime,
          el('div', '', c.class_time || '—'),
          c.location ? el('div', 'muted', `@ ${c.location}`) : null,
        );

        const tdSeat = el('td', 'mono small');
        if (c.capacity != null && c.selected != null) {
          const rem = Math.max(0, c.capacity - c.selected);
          tdSeat.appendChild(pill(
            rem > 0 ? `剩 ${rem} / ${c.capacity}` : `已满 (${c.selected}/${c.capacity})`,
            rem > 0 ? 'ok' : '',
          ));
        } else {
          tdSeat.appendChild(el('span', 'muted', '—'));
        }

        const tdStatus = el('td', '');
        if (c.enrolled) {
          tdStatus.appendChild(pill('已选', 'ok'));
        } else if (c.conflict) {
          tdStatus.appendChild(pill('冲突', 'danger'));
        } else if (c.selectable) {
          tdStatus.appendChild(pill('可选', 'accent'));
        } else {
          tdStatus.appendChild(pill(c.can_select_reason || '不可选', 'warn'));
        }

        const tdAct = el('td', '');
        const actRow = el('div', 'row');
        if (c.enrolled) {
          actRow.appendChild(safeActionBtn('退课', '确认退课', 'btn-ghost btn-sm', async () => {
            try {
              const r = await client.dropNeusoftXkCourse({
                batch_id: xkState.active_batch_id,
                teaching_class_type: activeMenu,
                clazz_id: c.clazz_id,
                secret_val: c.secret_val,
              });
              toast(r.msg || (r.ok ? '退课成功' : '退课失败'), r.ok ? 'ok' : 'danger');
              if (r.ok) { fetchCourseList(); refreshEnrolled({ silent: true }); }
            } catch (e) {
              toast((e && e.message) || '退课失败', 'danger');
            }
          }));
          actRow.appendChild(btn('设A', 'btn-ghost btn-sm', () => {
            swapFrom = c; taskMode = 'swap'; paintTaskMode();
            toast(`已设为换课原课 A：${c.course_name}`);
          }));
        } else {
          actRow.appendChild(btn('选课', 'btn-soft btn-sm', async () => {
            try {
              const r = await client.selectNeusoftXkCourse({
                batch_id: xkState.active_batch_id,
                teaching_class_type: activeMenu,
                clazz_id: c.clazz_id,
                secret_val: c.secret_val,
              });
              toast(r.msg || (r.ok ? '选课成功' : '选课未成功'), r.ok ? 'ok' : 'warn');
              if (r.ok) { fetchCourseList(); refreshEnrolled({ silent: true }); }
            } catch (e) {
              toast((e && e.message) || '选课失败', 'danger');
            }
          }));
          actRow.appendChild(btn('设B', 'btn-ghost btn-sm', () => {
            swapTo = c; taskMode = 'swap'; paintTaskMode();
            toast(`已设为换课目标课 B：${c.course_name}`);
          }));
        }
        tdAct.appendChild(actRow);

        append(tr, tdChk, tdName, tdTeacher, tdCredit, tdTime, tdSeat, tdStatus, tdAct);
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      wrap.appendChild(table);
      courseTableHost.appendChild(el('div', 'small muted', `显示 ${filtered.length} / 共 ${courses.length} 个教学班`));
      courseTableHost.appendChild(wrap);
    };

    const fetchCourseList = async () => {
      if (!xkState.active_batch_id || !activeMenu) {
        toast('请先进入选课轮次并选择课程分类', 'warn');
        return;
      }
      fetchBtn.disabled = true; fetchBtn.textContent = '抓取中…';
      clear(courseTableHost);
      courseTableHost.appendChild(skeleton(4));
      try {
        const res = await client.fetchNeusoftXkCourses({
          batch_id: xkState.active_batch_id,
          teaching_class_type: activeMenu,
          only_available: onlyAvailable,
        });
        if (!isCurrentSeq()) { return; }
        courses = res.courses || [];
        pushLog('ok', `抓取课程成功（分类 ${activeMenu}）：共 ${courses.length} 个教学班`);
        toast(`已抓取 ${courses.length} 个教学班`, 'ok');
        paintCourseTable();
      } catch (e) {
        if (!isCurrentSeq()) { return; }
        if (e && e.status === 401) { renderLoginCard(e.message); return; }
        const errMsg = (e && e.message) || '抓取课程失败';
        pushLog('error', errMsg);
        clear(courseTableHost);
        courseTableHost.appendChild(el('div', 'alert alert-danger', errMsg));
      } finally {
        fetchBtn.disabled = false; fetchBtn.textContent = '抓取课程列表';
      }
    };

    searchInp.addEventListener('input', () => { searchQuery = searchInp.value.trim(); paintCourseTable(); });
    selCb.addEventListener('change', () => { onlySelectable = selCb.checked; paintCourseTable(); });
    availCb.addEventListener('change', () => { onlyAvailable = availCb.checked; paintCourseTable(); });
    paintCourseTable();
  };

  loadStatus();
}

export default { renderNeusoftXkTab, stopNeusoftXkPolling };
