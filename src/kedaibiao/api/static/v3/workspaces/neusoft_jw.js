/* 东软教务管理系统（teach.neusoft.edu.cn）前端工作区：企业微信扫码/账号密码登录 + 成绩/GPA/课表/考试 */

import {
  el, clear, append, btn, safeActionBtn, pill,
  card, emptyState, skeleton, field, renderTable, toast,
} from '../components.js?v=25';

let _activeQrTimer = null;
let _activeQrSid = '';

export function stopNeusoftJwQrPolling(client = null) {
  if (_activeQrTimer) {
    clearInterval(_activeQrTimer);
    _activeQrTimer = null;
  }
  if (_activeQrSid && client) {
    const sid = _activeQrSid;
    _activeQrSid = '';
    client.cancelNeusoftJwQr(sid).catch(() => {});
  } else {
    _activeQrSid = '';
  }
}

export async function renderNeusoftJwTab(host, { client, isCurrentSeq }) {
  stopNeusoftJwQrPolling(client);
  clear(host);
  host.appendChild(card('东软教务系统（teach.neusoft.edu.cn）', skeleton(5)));

  let activeTerm = '';
  let cachedOverview = null;

  const loadOverview = async (term = '') => {
    stopNeusoftJwQrPolling(client);
    clear(host);
    host.appendChild(card('正在连接东软教务系统…', skeleton(5)));
    try {
      const data = await client.getNeusoftJwOverview(term);
      if (!isCurrentSeq()) { return; }
      if (!data || !data.logged_in) {
        renderLoginPanel(data && data.expired ? '教务系统会话已过期，请重新登录。' : '');
        return;
      }
      cachedOverview = data;
      activeTerm = data.active_term || term || '';
      renderDashboard(data);
    } catch (e) {
      if (!isCurrentSeq()) { return; }
      clear(host);
      host.appendChild(card('加载失败', emptyState('!', (e && e.message) || '获取教务信息失败', '', [
        btn('重试', 'btn-primary btn-sm', () => loadOverview(term)),
      ])));
    }
  };

  const renderLoginPanel = (notice = '') => {
    stopNeusoftJwQrPolling(client);
    clear(host);

    const wrap = el('div', 'stack-md');
    if (notice) {
      wrap.appendChild(el('div', 'alert alert-warn', notice));
    }
    wrap.appendChild(el(
      'div',
      'alert small',
      '直连教务系统 teach.neusoft.edu.cn，获取全学期课程成绩、平时/期末分明细、加权 GPA、已修学分、课表与考试安排。支持「企业微信扫码」或「教务学号密码」登录（仅保存本地会话 Cookie，不落盘密码）。',
    ));

    let loginMode = 'qr'; // 默认突出企业微信扫码，也可一键切账号密码
    const modeBar = el('div', 'row');
    const panelHost = el('div', 'stack-md');

    const renderMode = () => {
      stopNeusoftJwQrPolling(client);
      clear(modeBar);
      clear(panelHost);

      [
        { id: 'qr', label: '企业微信扫码登录' },
        { id: 'password', label: '账号密码登录' },
      ].forEach((m) => {
        modeBar.appendChild(btn(m.label, loginMode === m.id ? 'btn-primary btn-sm' : 'btn-soft btn-sm', () => {
          loginMode = m.id;
          renderMode();
        }));
      });

      if (loginMode === 'qr') {
        const qrBox = el('div', 'kb-qr-box');
        const statusLine = el('div', 'small', '正在获取企业微信登录二维码…');
        const imgWrap = el('div', 'kb-qr-frame');
        const qrImg = el('img', 'kb-qr-img');
        qrImg.alt = '企业微信登录二维码';
        qrImg.hidden = true;
        imgWrap.appendChild(qrImg);

        const refreshQrBtn = btn('刷新二维码', 'btn-soft btn-sm', () => startQr());
        append(qrBox, imgWrap, statusLine, refreshQrBtn);
        panelHost.appendChild(qrBox);

        const startQr = async () => {
          stopNeusoftJwQrPolling(client);
          qrImg.hidden = true;
          statusLine.textContent = '正在请求企业微信登录二维码…';
          refreshQrBtn.disabled = true;
          try {
            const snap = await client.startNeusoftJwQr();
            if (!isCurrentSeq()) { return; }
            _activeQrSid = snap.sid;
            qrImg.src = snap.qr_image;
            qrImg.hidden = false;
            statusLine.textContent = `${snap.corp_name || '东软教务'} · ${snap.message || '请使用企业微信扫码登录'}`;
            refreshQrBtn.disabled = false;

            _activeQrTimer = setInterval(async () => {
              if (!isCurrentSeq() || !_activeQrSid) {
                stopNeusoftJwQrPolling(client);
                return;
              }
              try {
                const st = await client.getNeusoftJwQrStatus(_activeQrSid);
                if (!isCurrentSeq()) {
                  stopNeusoftJwQrPolling(client);
                  return;
                }
                statusLine.textContent = st.message || st.status;
                if (st.status === 'succeeded') {
                  stopNeusoftJwQrPolling(null);
                  toast('企业微信扫码登录教务成功', 'ok');
                  loadOverview('');
                } else if (st.status === 'expired' || st.status === 'error' || st.status === 'canceled') {
                  stopNeusoftJwQrPolling(null);
                }
              } catch {
                // 临时网络抖动忽略，下轮继续
              }
            }, 1500);
          } catch (e) {
            if (!isCurrentSeq()) { return; }
            statusLine.textContent = `获取二维码失败：${(e && e.message) || '未知错误'}`;
            refreshQrBtn.disabled = false;
          }
        };

        startQr();
      } else {
        const userInp = el('input', 'input mono');
        userInp.placeholder = '例如 20250000001';
        userInp.autocomplete = 'username';

        const pwdInp = el('input', 'input mono');
        pwdInp.type = 'password';
        pwdInp.placeholder = '教务系统密码（仅本地 RSA 加密提交，不落盘）';
        pwdInp.autocomplete = 'current-password';

        const captchaWrap = el('div', 'stack-sm');
        captchaWrap.hidden = true;
        const captchaImg = el('img', 'kb-captcha-img');
        captchaImg.alt = '验证码';
        const captchaInp = el('input', 'input mono');
        captchaInp.placeholder = '输入图形验证码';
        append(captchaWrap, captchaImg, field('验证码', captchaInp));

        const errBox = el('div', 'alert alert-danger');
        errBox.hidden = true;

        const submitBtn = btn('登录教务系统', 'btn-primary', async () => {
          const username = userInp.value.trim();
          const password = pwdInp.value;
          if (!username || !password) {
            toast('请输入学号和密码', 'warn');
            return;
          }
          errBox.hidden = true;
          submitBtn.disabled = true; submitBtn.textContent = '登录中…';
          try {
            const res = await client.loginNeusoftJw({
              username,
              password,
              verify_code: captchaInp.value.trim(),
            });
            if (!isCurrentSeq()) { return; }
            if (!res.ok) {
              errBox.textContent = res.error || '登录失败';
              errBox.hidden = false;
              if (res.needs_captcha && res.captcha_image) {
                captchaImg.src = res.captcha_image;
                captchaWrap.hidden = false;
              }
              submitBtn.disabled = false; submitBtn.textContent = '登录教务系统';
              return;
            }
            toast(`已登录教务系统：${res.profile?.name || username}`, 'ok');
            if (res.overview && res.overview.logged_in && res.overview.stats) {
              cachedOverview = res.overview;
              activeTerm = res.overview.active_term || '';
              renderDashboard(res.overview);
            } else {
              loadOverview('');
            }
          } catch (e) {
            if (!isCurrentSeq()) { return; }
            errBox.textContent = (e && e.message) || '登录失败';
            errBox.hidden = false;
            submitBtn.disabled = false; submitBtn.textContent = '登录教务系统';
          }
        });

        pwdInp.addEventListener('keydown', (ev) => {
          if (ev.key === 'Enter') { submitBtn.click(); }
        });

        const actRow = el('div', 'row');
        actRow.appendChild(submitBtn);
        append(
          panelHost,
          field('学号', userInp),
          field('密码', pwdInp),
          captchaWrap,
          errBox,
          actRow,
        );
      }
    };

    append(wrap, modeBar, panelHost);
    renderMode();
    host.appendChild(card('登录东软教务系统（teach.neusoft.edu.cn）', wrap));
  };

  const renderDashboard = (data) => {
    clear(host);
    const prof = data.profile || {};
    const stats = data.stats || {};
    const grades = data.grades || [];
    const courses = data.courses || [];
    const exams = data.exams || [];
    const terms = data.terms || [];

    // 1. 顶部身份与操作条
    const topBar = el('div', 'alert row-between');
    const infoText = [
      `${prof.name || '—'}（${prof.user_id || '—'}）`,
      prof.current_term_name || prof.current_term || '',
      prof.current_week ? `第 ${prof.current_week} 周` : '',
      prof.role || '',
    ].filter(Boolean).join(' · ');
    topBar.appendChild(el('span', 'small', `已连接教务系统：${infoText}`));
    const topActs = el('div', 'row');
    topActs.appendChild(btn('刷新成绩与课表', 'btn-soft btn-sm', () => loadOverview(activeTerm)));
    topActs.appendChild(safeActionBtn('退出教务登录', '确认退出', 'btn-ghost btn-sm', async () => {
      await client.logoutNeusoftJw();
      toast('已退出东软教务会话');
      renderLoginPanel();
    }));
    topBar.appendChild(topActs);
    host.appendChild(topBar);

    // 2. 学业 KPI 卡片
    const kpiGrid = el('div', 'kpi-grid');
    [
      {
        label: '加权平均绩点 (GPA)',
        val: stats.weighted_gpa != null ? Number(stats.weighted_gpa).toFixed(3) : '—',
        sub: '按有效成绩学分加权计算',
      },
      {
        label: '加权平均分',
        val: stats.weighted_avg != null ? `${Number(stats.weighted_avg).toFixed(2)}` : '—',
        sub: '百分制学分加权均分',
      },
      {
        label: '已获得学分',
        val: `${stats.earned_credits ?? 0}`,
        sub: `统计覆盖 ${stats.terms?.length || 0} 个学期`,
      },
      {
        label: '通过课程 / 总计',
        val: `${stats.passed_courses ?? 0} / ${stats.total_courses ?? 0}`,
        sub: stats.failed_courses ? `有 ${stats.failed_courses} 门未通过` : '当前有效成绩全部通过',
      },
    ].forEach((k) => {
      const c = el('div', 'kpi-card');
      append(c, el('span', 'kpi-label', k.label), el('span', 'kpi-value mono', String(k.val)), el('span', 'kpi-sub', k.sub));
      kpiGrid.appendChild(c);
    });
    host.appendChild(kpiGrid);

    // 3. 分学期汇总卡片
    if (Array.isArray(stats.terms) && stats.terms.length) {
      host.appendChild(card('分学期学分与绩点汇总', renderTable([
        { key: 'term_name', label: '学期' },
        { key: 'course_count', label: '课程数', mono: true },
        { key: 'passed_count', label: '通过', mono: true },
        { key: 'earned_credits', label: '获得学分', mono: true },
        { key: 'weighted_gpa', label: '学期 GPA', mono: true },
        { key: 'weighted_avg', label: '学期均分', mono: true },
      ], stats.terms.map((t) => ({
        ...t,
        weighted_gpa: t.weighted_gpa != null ? Number(t.weighted_gpa).toFixed(3) : '—',
        weighted_avg: t.weighted_avg != null ? Number(t.weighted_avg).toFixed(2) : '—',
      })))));
    }

    // 4. 明细子视图（成绩明细 / 学期课程 / 考试安排）
    let subTab = 'grades';
    let gradeTermFilter = '';
    let gradeSearch = '';
    let onlyValid = true;

    const subBar = el('div', 'row-between');
    const subBtns = el('div', 'row');
    const termSel = el('select', 'select select-sm');
    for (const t of terms) {
      const opt = el('option', '', `课表/考试学期：${t.name}`);
      opt.value = t.code;
      if (t.code === activeTerm) { opt.selected = true; }
      termSel.appendChild(opt);
    }
    termSel.addEventListener('change', () => {
      if (termSel.value && termSel.value !== activeTerm) {
        loadOverview(termSel.value);
      }
    });
    append(subBar, subBtns, termSel);

    const subHost = el('div', 'stack-md');
    const detailWrap = el('div', 'stack-md');
    append(detailWrap, subBar, subHost);

    const renderSub = () => {
      clear(subBtns);
      clear(subHost);
      [
        { id: 'grades', label: `课程成绩 (${grades.length})` },
        { id: 'courses', label: `学期课程 (${courses.length})` },
        { id: 'exams', label: `考试安排 (${exams.length})` },
      ].forEach((t) => {
        subBtns.appendChild(btn(t.label, subTab === t.id ? 'btn-primary btn-sm' : 'btn-ghost btn-sm', () => {
          subTab = t.id;
          renderSub();
        }));
      });

      if (subTab === 'grades') {
        const filterRow = el('div', 'row');
        const gTermSel = el('select', 'select select-sm');
        gTermSel.appendChild(el('option', '', '全部学期'));
        const seenTerms = Array.from(new Set(grades.map((g) => g.term).filter(Boolean))).sort().reverse();
        for (const tc of seenTerms) {
          const opt = el('option', '', tc);
          opt.value = tc;
          if (tc === gradeTermFilter) { opt.selected = true; }
          gTermSel.appendChild(opt);
        }
        gTermSel.addEventListener('change', () => { gradeTermFilter = gTermSel.value; renderGradeTable(); });

        const searchInp = el('input', 'input mono');
        searchInp.placeholder = '按课程名 / 课程号筛选…';
        searchInp.value = gradeSearch;
        searchInp.addEventListener('input', () => { gradeSearch = searchInp.value.trim().toLowerCase(); renderGradeTable(); });

        const validBtn = btn(onlyValid ? '仅看有效成绩' : '含重修/无效记录', 'btn-soft btn-sm', () => {
          onlyValid = !onlyValid;
          validBtn.textContent = onlyValid ? '仅看有效成绩' : '含重修/无效记录';
          renderGradeTable();
        });
        append(filterRow, gTermSel, searchInp, validBtn);

        const gTableHost = el('div', '');
        append(subHost, filterRow, gTableHost);

        const renderGradeTable = () => {
          clear(gTableHost);
          const filtered = grades.filter((g) => {
            if (onlyValid && !g.valid) { return false; }
            if (gradeTermFilter && g.term !== gradeTermFilter) { return false; }
            if (gradeSearch) {
              const hay = `${g.course_name} ${g.course_no} ${g.department}`.toLowerCase();
              if (!hay.includes(gradeSearch)) { return false; }
            }
            return true;
          });
          if (!filtered.length) {
            gTableHost.appendChild(emptyState('📊', '暂无匹配成绩', '可切换学期或取消筛选条件查看。'));
            return;
          }
          gTableHost.appendChild(renderTable([
            { key: 'term', label: '学期', mono: true },
            { key: 'course_name', label: '课程' },
            { key: 'score', label: '总评', mono: true },
            { key: 'gpa', label: '绩点', mono: true },
            { key: 'credit', label: '学分', mono: true },
            { key: 'detail_text', label: '平时 / 期末明细', mono: true },
            { key: 'course_nature', label: '性质' },
            { key: 'study_mode', label: '修读' },
            { key: 'exam_date', label: '考试日期', mono: true },
          ], filtered.map((g) => ({
            ...g,
            gpa: g.gpa != null ? String(g.gpa) : '—',
            credit: g.credit != null ? String(g.credit) : '—',
            study_mode: g.valid ? (g.study_mode || '有效') : `${g.study_mode || '记录'}（无效）`,
          }))));
        };
        renderGradeTable();
      } else if (subTab === 'courses') {
        if (!courses.length) {
          subHost.appendChild(emptyState('📅', '该学期暂无课程表数据', '可切换右上角学期下拉框查看其他学期。'));
          return;
        }
        renderCoursesScheduleView(subHost, courses, {
          currentWeek: Number(prof.current_week) || 0,
          isCurrentTerm: activeTerm && activeTerm === prof.current_term,
        });
      } else if (subTab === 'exams') {
        if (!exams.length) {
          subHost.appendChild(emptyState('📝', '该学期暂无考试安排', '可切换右上角学期下拉框查看其他学期。'));
          return;
        }
        subHost.appendChild(renderTable([
          { key: 'course_name', label: '考试课程' },
          { key: 'exam_type', label: '类型' },
          { key: 'week', label: '周次', mono: true },
          { key: 'time', label: '考试时间', mono: true },
          { key: 'place', label: '考场地点' },
          { key: 'seat_no', label: '座位号', mono: true },
        ], exams.map((e) => ({
          ...e,
          week: e.week ? `第 ${e.week} 周` : '—',
          seat_no: e.seat_no || '—',
        }))));
      }
    };

    renderSub();
    host.appendChild(card('教务明细（成绩 / 课表 / 考试）', detailWrap));
  };

  loadOverview('');
}

/* ================================================================ 课表解析与网格/卡片视图 */

const DAY_NAMES = ['', '周一', '周二', '周三', '周四', '周五', '周六', '周日'];
const DAY_MAP = {
  星期一: 1, 周一: 1,
  星期二: 2, 周二: 2,
  星期三: 3, 周三: 3,
  星期四: 4, 周四: 4,
  星期五: 5, 周五: 5,
  星期六: 6, 周六: 6,
  星期日: 7, 星期天: 7, 周日: 7, 周天: 7,
};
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

function cleanTeacher(raw) {
  // "[fanche]范澈[主讲]" -> "范澈"
  const s = String(raw || '').replace(/\[[^\]]*\]/g, ' ').replace(/\s+/g, ' ').trim();
  return s || '—';
}

function parseCourseSchedule(scheduleStr) {
  const raw = String(scheduleStr || '').trim();
  if (!raw) { return []; }
  const out = [];
  // 东软教务用中文全角逗号「，」分隔不同上课时段，英文逗号「,」用于同一时段内的多周次（如 1-5周,7-13周）
  for (const seg of raw.split('，')) {
    const piece = seg.trim();
    if (!piece) { continue; }
    const parts = piece.split('/').map((x) => x.trim());
    if (parts.length < 3) {
      out.push({
        raw: piece,
        weeksText: piece,
        weeks: new Set(),
        day: 0,
        startSec: 0,
        endSec: 0,
        teacher: '',
        location: '',
        kind: '',
      });
      continue;
    }
    const weeksPart = parts[0] || '';
    const kindMatch = weeksPart.match(/\[([^\]]+)\]/);
    const kind = kindMatch ? kindMatch[1] : '';
    const weeksText = weeksPart.replace(/\[[^\]]*\]/g, '').trim();
    const weeks = parseWeeksSet(weeksText);
    const day = DAY_MAP[parts[1]] || 0;
    const secPart = parts[2] || '';
    const mSec = secPart.match(/(\d+)[^\d]+(\d+)/) || secPart.match(/(\d+)/);
    const startSec = mSec ? Number(mSec[1]) : 0;
    const endSec = mSec ? Number(mSec[2] || mSec[1]) : 0;
    const teacher = cleanTeacher(parts[3] || '');
    const location = (parts.slice(4).join('/') || '').trim();
    out.push({
      raw: piece,
      weeksText,
      weeks,
      day,
      startSec,
      endSec,
      teacher,
      location,
      kind,
    });
  }
  return out;
}

function renderCoursesScheduleView(container, courses, { currentWeek = 0, isCurrentTerm = false } = {}) {
  const parsedCourses = courses.map((c) => ({
    ...c,
    colorIdx: colorIndexFor(c.course_name || c.course_no),
    slots: parseCourseSchedule(c.schedule),
  }));

  // 统计全学期最大周次，以及本周是否有课
  let maxWeek = 18;
  let currentWeekHasClass = false;
  for (const c of parsedCourses) {
    for (const s of c.slots) {
      for (const w of s.weeks) {
        if (w > maxWeek) { maxWeek = w; }
        if (currentWeek && w === currentWeek) { currentWeekHasClass = true; }
      }
    }
  }

  let viewMode = 'grid'; // grid | list
  // 若本周有课则默认展示本周，否则（如第18周已结课）默认展示全部周次免得空屏
  let selectedWeek = (isCurrentTerm && currentWeekHasClass) ? currentWeek : 0;

  const toolbar = el('div', 'kb-toolbar');
  const bodyHost = el('div', 'stack-md');
  append(container, toolbar, bodyHost);

  const todayJs = new Date().getDay();
  const todayCol = todayJs === 0 ? 7 : todayJs;

  const paint = () => {
    clear(toolbar);
    clear(bodyHost);

    const left = el('div', 'row');
    left.appendChild(btn('周课表视图', viewMode === 'grid' ? 'btn-primary btn-sm' : 'btn-soft btn-sm', () => {
      viewMode = 'grid'; paint();
    }));
    left.appendChild(btn('课程卡片清单', viewMode === 'list' ? 'btn-primary btn-sm' : 'btn-soft btn-sm', () => {
      viewMode = 'list'; paint();
    }));

    const right = el('div', 'row');
    if (viewMode === 'grid') {
      const weekSel = el('select', 'select select-sm');
      weekSel.appendChild(el('option', '', '全部周次（全学期汇总）'));
      weekSel.firstChild.value = '0';
      for (let w = 1; w <= maxWeek; w += 1) {
        const suffix = (isCurrentTerm && w === currentWeek) ? '（本周）' : '';
        const opt = el('option', '', `第 ${w} 周${suffix}`);
        opt.value = String(w);
        if (w === selectedWeek) { opt.selected = true; }
        weekSel.appendChild(opt);
      }
      if (selectedWeek === 0) { weekSel.value = '0'; }
      weekSel.addEventListener('change', () => {
        selectedWeek = Number(weekSel.value) || 0;
        paint();
      });

      const prevBtn = btn('上一周', 'btn-ghost btn-sm', () => {
        if (selectedWeek === 0) { selectedWeek = currentWeek || 1; }
        else if (selectedWeek > 1) { selectedWeek -= 1; }
        paint();
      });
      const nextBtn = btn('下一周', 'btn-ghost btn-sm', () => {
        if (selectedWeek === 0) { selectedWeek = currentWeek || 1; }
        else if (selectedWeek < maxWeek) { selectedWeek += 1; }
        paint();
      });
      const allBtn = btn('全学期', selectedWeek === 0 ? 'btn-soft btn-sm' : 'btn-ghost btn-sm', () => {
        selectedWeek = 0; paint();
      });
      append(right, prevBtn, weekSel, nextBtn, allBtn);
    }
    append(toolbar, left, right);

    if (viewMode === 'grid') {
      if (isCurrentTerm && currentWeek && !currentWeekHasClass && selectedWeek === 0) {
        bodyHost.appendChild(el(
          'div',
          'small muted',
          `当前为第 ${currentWeek} 周（已进入期末/结课周，本周无常规排课），已自动展示全学期完整课表；可随时切换上方周次查看任意一周。`,
        ));
      }

      // 构建 [bandIndex][day(1..7)] -> items
      const matrix = PERIOD_BANDS.map(() => Array.from({ length: 8 }, () => []));
      const unplaced = [];
      for (const c of parsedCourses) {
        if (!c.slots.length) {
          unplaced.push(c);
          continue;
        }
        for (const s of c.slots) {
          if (selectedWeek > 0 && s.weeks.size > 0 && !s.weeks.has(selectedWeek)) {
            continue;
          }
          if (!s.day || !s.startSec) {
            unplaced.push({ ...c, _rawSlot: s.raw });
            continue;
          }
          for (const band of PERIOD_BANDS) {
            if (s.startSec <= band.end && s.endSec >= band.start) {
              matrix[band.id][s.day].push({ course: c, slot: s });
            }
          }
        }
      }

      // 合并同一格子里同一门课不同周次（例如 1-11周 范澈 + 14-16周 王庆全）仍清晰保留，按起始周排序
      for (const row of matrix) {
        for (let d = 1; d <= 7; d += 1) {
          row[d].sort((a, b) => {
            const wa = a.slot.weeks.size ? Math.min(...a.slot.weeks) : 99;
            const wb = b.slot.weeks.size ? Math.min(...b.slot.weeks) : 99;
            return wa - wb;
          });
        }
      }

      const wrap = el('div', 'kb-wrap');
      const table = el('table', 'kb-table');
      const thead = el('thead', '');
      const hr = el('tr', '');
      hr.appendChild(el('th', 'kb-th-slot', '节次'));
      for (let d = 1; d <= 7; d += 1) {
        const cls = (isCurrentTerm && d === todayCol) ? 'kb-th-today' : '';
        hr.appendChild(el('th', cls, `${DAY_NAMES[d]}${(isCurrentTerm && d === todayCol) ? ' · 今天' : ''}`));
      }
      thead.appendChild(hr);
      table.appendChild(thead);

      const tbody = el('tbody', '');
      for (const band of PERIOD_BANDS) {
        const tr = el('tr', '');
        const slotTd = el('td', 'kb-slot-cell');
        append(
          slotTd,
          el('div', 'kb-slot-name', band.label),
          el('div', 'small muted', band.sub),
        );
        tr.appendChild(slotTd);

        for (let d = 1; d <= 7; d += 1) {
          const td = el('td', 'kb-day-cell');
          const entries = matrix[band.id][d];
          for (const { course, slot } of entries) {
            const blk = el('div', `kb-block kb-c-${course.colorIdx}`);
            const secBadge = (slot.endSec - slot.startSec >= 2) ? ` (${slot.startSec}-${slot.endSec}节)` : '';
            blk.appendChild(el('div', 'kb-block-title', `${course.course_name}${secBadge}`));
            if (slot.location) {
              blk.appendChild(el('div', 'kb-block-room', `@ ${slot.location}`));
            }
            const metaParts = [];
            if (slot.teacher && slot.teacher !== '—') { metaParts.push(slot.teacher); }
            if (slot.weeksText) { metaParts.push(slot.weeksText); }
            if (metaParts.length) {
              blk.appendChild(el('div', 'kb-block-meta', metaParts.join(' · ')));
            }
            td.appendChild(blk);
          }
          tr.appendChild(td);
        }
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      wrap.appendChild(table);
      bodyHost.appendChild(wrap);

      if (unplaced.length) {
        const names = Array.from(new Set(unplaced.map((x) => x.course_name).filter(Boolean)));
        if (names.length) {
          bodyHost.appendChild(el('div', 'small muted', `无固定周次/节次排课（如实践/线上课）：${names.join('、')}`));
        }
      }
      return;
    }

    // 课程卡片清单视图（整洁分组，告别斜杠拼接长串）
    const grid = el('div', 'kb-list-grid');
    for (const c of parsedCourses) {
      const box = el('div', `kb-course-card kb-c-${c.colorIdx}`);
      const head = el('div', 'kb-course-head');
      const titleBox = el('div', '');
      append(
        titleBox,
        el('div', 'kb-course-title', c.course_name || c.course_no),
        el('div', 'small muted mono', c.course_no || ''),
      );
      const pills = el('div', 'row');
      if (c.credit != null) { pills.appendChild(pill(`${c.credit} 学分`, 'accent')); }
      if (c.hours) { pills.appendChild(pill(`${c.hours} 学时`)); }
      append(head, titleBox, pills);
      box.appendChild(head);

      const slotList = el('div', 'kb-slot-list');
      if (!c.slots.length) {
        slotList.appendChild(el('div', 'small muted', '暂无固定上课时间安排'));
      } else {
        for (const s of c.slots) {
          const row = el('div', 'kb-slot-item');
          if (s.day && s.startSec) {
            row.appendChild(el('span', 'kb-slot-day mono', `${DAY_NAMES[s.day]} 第${s.startSec}-${s.endSec}节`));
          }
          if (s.weeksText) { row.appendChild(pill(s.weeksText)); }
          if (s.location) { row.appendChild(el('span', '', `@ ${s.location}`)); }
          if (s.teacher && s.teacher !== '—') { row.appendChild(el('span', 'muted', `· ${s.teacher}`)); }
          if (!s.day && !s.location) { row.appendChild(el('span', '', s.raw)); }
          slotList.appendChild(row);
        }
      }
      box.appendChild(slotList);

      if (c.exam_date || c.exam_place) {
        box.appendChild(el('div', 'kb-course-exam', `📝 考试：${[c.exam_date, c.exam_place].filter(Boolean).join(' · ')}`));
      }
      grid.appendChild(box);
    }
    bodyHost.appendChild(grid);
  };

  paint();
}

export default { renderNeusoftJwTab, stopNeusoftJwQrPolling };
