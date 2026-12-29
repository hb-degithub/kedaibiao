/* 统一后端 API 客户端（完整对接 src/kedaibiao/api/server.py 全部 /api/* 路由）
 * - 支持超管 owner_id 数据归属筛选
 * - 统一 AbortController 与超时控制（防请求悬死）
 * - 内存缓存课程 / 作业 / 动作清单，切页不丢状态
 */

const OWNER_SCOPED = new Set([
  '/api/overview', '/api/runs', '/api/submissions', '/api/bank',
  '/api/statistics', '/api/jobs', '/api/events', '/api/accounts',
]);

export class ConsoleClient {
  constructor() {
    this.ownerId = null;
    this.isSuper = false;
    this.cache = {
      courses: new Map(),
      assignments: new Map(),
      actions: new Map(),
    };
    this.onUnauthorized = null;
  }

  setOwnerId(ownerId) {
    this.ownerId = ownerId === '' || ownerId === null || ownerId === undefined ? null : ownerId;
    this.clearCache();
  }

  clearCache(platform) {
    if (!platform) {
      this.cache.courses.clear();
      this.cache.assignments.clear();
      return;
    }
    this.cache.courses.delete(platform);
    for (const key of Array.from(this.cache.assignments.keys())) {
      if (key.startsWith(`${platform}|`)) { this.cache.assignments.delete(key); }
    }
  }

  _buildUrl(path, params) {
    const qs = [];
    if (params) {
      for (const [k, v] of Object.entries(params)) {
        if (v !== undefined && v !== null && v !== '') {
          qs.push(`${encodeURIComponent(k)}=${encodeURIComponent(v)}`);
        }
      }
    }
    if (OWNER_SCOPED.has(path) && this.isSuper && this.ownerId !== null) {
      qs.push(`owner_id=${encodeURIComponent(this.ownerId)}`);
    }
    return qs.length ? `${path}?${qs.join('&')}` : path;
  }

  async rawFetch(path, options = {}) {
    const timeoutMs = options.timeoutMs ?? (options.method === 'POST' ? 90000 : 25000);
    const controller = new AbortController();
    const externalSignal = options.signal;
    const onExternalAbort = () => controller.abort();
    if (externalSignal) {
      if (externalSignal.aborted) {
        const e = new Error('请求已取消');
        e.kind = 'aborted';
        e.status = 0;
        throw e;
      }
      externalSignal.addEventListener('abort', onExternalAbort, { once: true });
    }
    let timedOut = false;
    const timer = timeoutMs > 0
      ? setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs)
      : null;

    const init = {
      method: options.method || 'GET',
      credentials: 'same-origin',
      cache: 'no-store',
      headers: {},
      signal: controller.signal,
    };
    if (init.method === 'POST') {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(options.body || {});
    }

    let res;
    try {
      res = await fetch(path, init);
    } catch (err) {
      if (timer) { clearTimeout(timer); }
      if (externalSignal) { externalSignal.removeEventListener('abort', onExternalAbort); }
      if (timedOut) {
        const e = new Error(`请求超时（超过 ${Math.round(timeoutMs / 1000)} 秒），平台响应过慢，可尝试筛选单门课程或稍后重试`);
        e.kind = 'timeout';
        e.status = 0;
        throw e;
      }
      if (err && err.name === 'AbortError') {
        const e = new Error('请求已取消');
        e.kind = 'aborted';
        e.status = 0;
        throw e;
      }
      const e = new Error('无法连接本机控制台服务，请确认 kedaibiao web 正在运行');
      e.kind = 'network';
      e.status = 0;
      throw e;
    }
    if (timer) { clearTimeout(timer); }
    if (externalSignal) { externalSignal.removeEventListener('abort', onExternalAbort); }

    const ct = res.headers.get('content-type') || '';
    const body = ct.includes('json') ? await res.json().catch(() => null) : null;
    if (!res.ok) {
      const e = new Error((body && body.error) || `请求失败（HTTP ${res.status}）`);
      e.kind = (body && body.kind) || `http_${res.status}`;
      e.status = res.status;
      e.detail = (body && body.detail) || '';
      const isUpstreamSession = e.kind === 'session_expired'
        || path.startsWith('/api/neusoft/xk/')
        || path.startsWith('/api/neusoft/jw/');
      if (res.status === 401 && !path.startsWith('/api/auth/') && !isUpstreamSession && this.onUnauthorized) {
        this.onUnauthorized();
      }
      throw e;
    }
    return body;
  }

  get(path, params, opts = {}) { return this.rawFetch(this._buildUrl(path, params), opts); }
  post(path, body = {}, opts = {}) { return this.rawFetch(path, { ...opts, method: 'POST', body }); }

  /* ---------------- 认证与用户 ---------------- */

  async me() {
    const r = await this.rawFetch('/api/auth/me');
    this.isSuper = !!(r && r.is_superadmin);
    return r;
  }

  login(username, password) { return this.post('/api/auth/login', { username, password }); }
  logout() { return this.post('/api/auth/logout', {}); }

  getUsers() { return this.get('/api/users'); }
  createUser(payload) { return this.post('/api/users', payload); }
  updateUser(id, payload) { return this.post(`/api/users/${id}/update`, payload); }
  deleteUser(id) { return this.post(`/api/users/${id}/delete`, {}); }

  /* ---------------- 全局状态 ---------------- */

  async loadBootstrap() {
    const [platRes, acctRes, jobRes, ovRes, usersRes] = await Promise.all([
      this.get('/api/platforms'),
      this.get('/api/accounts'),
      this.get('/api/jobs'),
      this.get('/api/overview'),
      this.isSuper ? this.get('/api/users').catch(() => ({ users: [] })) : Promise.resolve({ users: [] }),
    ]);
    return {
      platforms: (platRes && platRes.platforms) || [],
      accounts: (acctRes && acctRes.accounts) || [],
      jobs: (jobRes && jobRes.jobs) || [],
      overview: ovRes || {},
      users: (usersRes && usersRes.users) || [],
    };
  }

  async getPlatformActions(platform) {
    if (this.cache.actions.has(platform)) {
      return this.cache.actions.get(platform);
    }
    try {
      const res = await this.get(`/api/platforms/${encodeURIComponent(platform)}/actions`);
      const specs = (res && res.actions) || [];
      this.cache.actions.set(platform, specs);
      return specs;
    } catch {
      return [];
    }
  }

  runAction(platform, action, params = {}, opts = {}) {
    return this.post(
      `/api/platforms/${encodeURIComponent(platform)}/actions/${encodeURIComponent(action)}`,
      params,
      opts,
    );
  }

  getPlatformLogs(platform, limit = 200) {
    return this.get(`/api/platforms/${encodeURIComponent(platform)}/logs`, { limit });
  }

  /* ---------------- 课程与作业 ---------------- */

  async getCourses(platform, { force = false, signal = undefined } = {}) {
    if (!force && this.cache.courses.has(platform)) {
      return this.cache.courses.get(platform);
    }
    const env = await this.post(`/api/platforms/${encodeURIComponent(platform)}/actions/courses`, {}, { signal });
    const rows = normalizeCourses(env);
    this.cache.courses.set(platform, rows);
    return rows;
  }

  async getAssignments(platform, { course = '', withState = false, force = false, signal = undefined } = {}) {
    const cacheKey = `${platform}|${course}|${withState ? 1 : 0}`;
    if (!force && this.cache.assignments.has(cacheKey)) {
      return this.cache.assignments.get(cacheKey);
    }
    const payload = {};
    if (course) { payload.course = course; }
    if (withState) { payload.with_state = 1; }
    const env = await this.post(`/api/platforms/${encodeURIComponent(platform)}/actions/assignments`, payload, { signal });
    const rows = normalizeAssignments(env);
    this.cache.assignments.set(cacheKey, rows);
    return rows;
  }

  getAssignmentDetail(platform, assignmentId) {
    return this.post('/api/assignments/detail', { platform, assignment_id: assignmentId });
  }

  submitAssignment(platform, assignmentId, { confirm = false, answers = undefined } = {}) {
    const body = { platform, assignment_id: assignmentId, confirm: !!confirm };
    if (answers !== undefined) { body.answers = answers; }
    return this.post('/api/assignments/submit', body);
  }

  /* ---------------- 平台专属接口 ---------------- */

  getCourseTree(platform, courseId, stateScope = 'required', opts = {}) {
    const defaultTimeout = stateScope === 'all' ? 90000 : 60000;
    return this.get(`/api/platforms/${encodeURIComponent(platform)}/course-tree`, {
      course: courseId,
      with_state: stateScope === 'none' ? '0' : '1',
      state: stateScope,
    }, { timeoutMs: defaultTimeout, ...opts });
  }

  startBrush(platform, payload) {
    return this.post(`/api/platforms/${encodeURIComponent(platform)}/brush`, payload);
  }

  getPendingSummary(platform, { accountId = null, includeEnded = false } = {}, opts = {}) {
    const q = {};
    if (accountId != null) { q.account_id = String(accountId); }
    if (includeEnded) { q.include_ended = '1'; }
    return this.get(`/api/platforms/${encodeURIComponent(platform)}/pending-summary`, q, {
      timeoutMs: 45000, ...opts,
    });
  }

  startAutoCompleteAll(platform, payload) {
    return this.post(`/api/platforms/${encodeURIComponent(platform)}/auto-complete-all`, payload);
  }

  startBatchSubmit(platform, payload) {
    return this.post(`/api/platforms/${encodeURIComponent(platform)}/batch-submit`, payload);
  }

  runStudyAction(platform, payload) {
    return this.post(`/api/platforms/${encodeURIComponent(platform)}/actions/study`, payload);
  }

  chaoxingMeta(payload) { return this.post('/api/platforms/chaoxing/meta', payload); }
  chaoxingStartJob(payload) { return this.post('/api/platforms/chaoxing/jobs', payload); }
  chaoxingCaptcha(jobId) { return this.get('/api/platforms/chaoxing/captcha', { job: jobId }); }
  chaoxingPointer(payload) { return this.post('/api/platforms/chaoxing/pointer', payload); }
  markJobHuman(jobId) { return this.post(`/api/jobs/${encodeURIComponent(jobId)}/human`, {}); }

  wjxInspect(payload) { return this.post('/api/wjx/inspect', payload); }
  wjxPlan(payload) { return this.post('/api/wjx/plan', payload); }
  wjxStartJob(payload) { return this.post('/api/wjx/jobs', payload); }
  wjxPointer(payload) { return this.post('/api/wjx/pointer', payload); }

  startItestAuto(examId, accountId = null) {
    const body = { exam_id: examId };
    if (accountId != null) { body.account_id = accountId; }
    return this.post('/api/platforms/itest/auto', body);
  }
  saveItestManual(examId, answers) { return this.post('/api/platforms/itest/manual', { exam_id: examId, answers }); }

  async lookupPigaiEssay(rid, accountId = null) {
    const raw = String(rid || '').trim();
    const urlHit = raw.match(/[?&]rid=(\d+)/i);
    const cleanRid = urlHit ? urlHit[1] : raw.replace(/^(?:rid\s*[:=]\s*|#)/i, '').trim();
    const body = { platform: 'pigai', rid: cleanRid };
    if (accountId != null) { body.account_id = accountId; }
    try {
      return await this.post('/api/essays/lookup', body);
    } catch (e) {
      // 若线上服务因后台任务在跑尚未重启、暂未挂载 /api/essays/lookup，
      // 自动回退到已有动作 /api/platforms/pigai/actions/lookup，无需重启即可立即使用。
      if (e && e.status === 404 && String(e.message || '').includes('没有这个路由')) {
        const env = await this.runAction('pigai', 'lookup', { rid: cleanRid });
        const fMap = {};
        for (const f of (env && env.fields) || []) { fMap[f.label] = f.value; }
        const sMap = {};
        for (const s of (env && env.sections) || []) { sMap[s.title] = s.text || ''; }
        const val = (k) => {
          const v = fMap[k];
          return (v == null || v === '—') ? '' : String(v);
        };
        const resolvedRid = val('作文号') || cleanRid;
        const eid = val('稿件号');
        const fullMarksRaw = val('满分');
        return {
          platform: 'pigai',
          rid: resolvedRid,
          id: resolvedRid,
          eid,
          title: val('标题') || `作文 ${resolvedRid}`,
          requirement: sMap['题目要求'] || '',
          word_range: val('字数要求'),
          full_marks: fullMarksRaw ? Number(fullMarksRaw) : null,
          deadline: val('截止时间'),
          server_time: val('服务器时间'),
          essay_text: sMap['已有正文'] || '',
          has_draft: Boolean(eid || (sMap['已有正文'] || '').trim()),
          in_list: eid ? 'finished' : 'unadded',
          done: Boolean(eid),
        };
      }
      throw e;
    }
  }
  startPigaiLoop(payload) { return this.post('/api/essays/grade-loop', payload); }
  getEssayJob(jobId) { return this.get(`/api/essays/jobs/${encodeURIComponent(jobId)}`); }
  fetchEssayGrade(payload) { return this.post('/api/essays/fetch', payload); }
  waitEssayGrade(payload) { return this.post('/api/essays/wait', payload); }
  getEssayHistory(rid) { return this.post('/api/essays/history', { platform: 'pigai', assignment_id: rid }); }

  pincoPlan(course = '') { return this.post('/api/platforms/pinco/plan', course ? { course } : {}); }
  pincoSubmitReviewed(assignmentId, digest, course = '') {
    return this.post('/api/platforms/pinco/submit-reviewed', { assignment_id: assignmentId, digest, course });
  }

  /* ---------------- 后台任务 & 考勤 ---------------- */

  getJob(jobId) { return this.get(`/api/jobs/${encodeURIComponent(jobId)}`); }
  cancelJob(jobId) { return this.post(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, {}); }

  async getAttendance(platform, { signal = undefined } = {}) {
    const env = await this.post(`/api/platforms/${encodeURIComponent(platform)}/actions/attendance`, {}, { signal });
    return ((env && env.rows) || []).map(normalizeAttendanceRow);
  }

  signAttendance(platform, payload) {
    const action = platform === 'pinco' ? 'signin' : 'sign';
    return this.post(`/api/platforms/${encodeURIComponent(platform)}/actions/${action}`, payload);
  }

  /* ---------------- 题库 / 记录 / 统计 / 设置 ---------------- */

  getBank(platform) { return this.get('/api/bank', platform ? { platform } : null); }
  getRuns() { return this.get('/api/runs', { limit: 50 }); }
  getSubmissions() { return this.get('/api/submissions', { limit: 50 }); }
  getStatistics() { return this.get('/api/statistics'); }

  async getSettings() {
    const [settings, llm, schedule] = await Promise.all([
      this.get('/api/settings'),
      this.get('/api/settings/llm'),
      this.get('/api/schedule').catch(() => ({ enabled: false, jobs: [] })),
    ]);
    return { settings: settings || {}, llm: llm || {}, schedule: schedule || {} };
  }

  saveLlm(payload) { return this.post('/api/settings/llm', payload); }
  testLlm() { return this.post('/api/settings/llm/test', {}); }

  /* ---------------- 智能提醒轮询与飞书远程控制 ---------------- */

  getMonitorStatus() { return this.get('/api/monitor/status'); }
  saveMonitorConfig(payload) { return this.post('/api/monitor/config', payload); }
  runMonitorScan(payload = {}) { return this.post('/api/monitor/run', payload, { timeoutMs: 90000 }); }
  testFeishuMonitor() { return this.post('/api/monitor/test-feishu', {}); }
  getFeishuChats() { return this.get('/api/monitor/feishu/chats'); }
  autodiscoverFeishu(payload = {}) {
    return this.post('/api/monitor/feishu/autodiscover', payload, { timeoutMs: 30000 });
  }
  runMonitorCommand(command, { pushFeishu = false } = {}) {
    return this.post('/api/monitor/command', { command, push_feishu: !!pushFeishu }, { timeoutMs: 90000 });
  }

  /* ---------------- 东软教务系统（teach.neusoft.edu.cn） ---------------- */

  getNeusoftJwOverview(term = '') {
    return this.get('/api/neusoft/jw/overview', term ? { term } : {}, { timeoutMs: 30000 });
  }
  loginNeusoftJw(payload) {
    return this.post('/api/neusoft/jw/login', payload, { timeoutMs: 30000 });
  }
  startNeusoftJwQr() {
    return this.post('/api/neusoft/jw/qr/start', {}, { timeoutMs: 20000 });
  }
  getNeusoftJwQrStatus(sid) {
    return this.get(`/api/neusoft/jw/qr/${encodeURIComponent(sid)}`);
  }
  cancelNeusoftJwQr(sid) {
    return this.post(`/api/neusoft/jw/qr/${encodeURIComponent(sid)}/cancel`, {});
  }
  logoutNeusoftJw() {
    return this.post('/api/neusoft/jw/logout', {});
  }

  /* ---------------- 东软选课助手（xk.neusoft.edu.cn） ---------------- */

  getNeusoftXkStatus() {
    return this.get('/api/neusoft/xk/status');
  }
  fetchNeusoftXkCaptcha() {
    return this.post('/api/neusoft/xk/captcha', {}, { timeoutMs: 20000 });
  }
  loginNeusoftXk(payload) {
    return this.post('/api/neusoft/xk/login', payload, { timeoutMs: 25000 });
  }
  logoutNeusoftXk() {
    return this.post('/api/neusoft/xk/logout', {});
  }
  selectNeusoftXkBatch(batchId) {
    return this.post('/api/neusoft/xk/batch', { batch_id: batchId }, { timeoutMs: 25000 });
  }
  fetchNeusoftXkCourses(payload) {
    return this.post('/api/neusoft/xk/courses', payload, { timeoutMs: 90000 });
  }
  fetchNeusoftXkEnrolled({ batchId = '', allBatches = true } = {}) {
    return this.post(
      '/api/neusoft/xk/enrolled',
      { batch_id: batchId, all_batches: !!allBatches },
      { timeoutMs: 45000 },
    );
  }
  fetchNeusoftXkBatchCourses(payload) {
    return this.post('/api/neusoft/xk/batch-courses', payload, { timeoutMs: 90000 });
  }
  selectNeusoftXkCourse(payload) {
    return this.post('/api/neusoft/xk/select', payload, { timeoutMs: 20000 });
  }
  dropNeusoftXkCourse(payload) {
    return this.post('/api/neusoft/xk/drop', payload, { timeoutMs: 20000 });
  }
  saveNeusoftXkPlan(payload) {
    return this.post('/api/neusoft/xk/plan', payload, { timeoutMs: 15000 });
  }
  controlNeusoftXkTask(op, payload = {}) {
    return this.post(`/api/neusoft/xk/task/${encodeURIComponent(op)}`, payload, { timeoutMs: 20000 });
  }

  /* ---------------- 模块热插拔管理 ---------------- */

  getModules() { return this.get('/api/modules'); }
  reloadModule(id) { return this.post(`/api/modules/${encodeURIComponent(id)}/reload`, {}); }
  enableModule(id) { return this.post(`/api/modules/${encodeURIComponent(id)}/enable`, {}); }
  disableModule(id) { return this.post(`/api/modules/${encodeURIComponent(id)}/disable`, {}); }
  setModuleWatcher(payload) { return this.post('/api/modules/watcher', payload); }

  /* ---------------- 平台账号与登录向导 ---------------- */

  sessionLoginInfo(platform) {
    return this.get(`/api/platforms/${encodeURIComponent(platform)}/session/login-info`).catch(() => null);
  }

  activateAccount(id) { return this.post(`/api/accounts/${id}/activate`, {}); }
  updateAccount(id, payload) { return this.post(`/api/accounts/${id}/update`, payload); }
  setAutoLogin(id, payload) { return this.post(`/api/accounts/${id}/auto-login`, payload); }
  deleteAccount(id) { return this.post(`/api/accounts/${id}/delete`, {}); }
  syncAccountProgress(id, opts = {}) {
    return this.post(`/api/accounts/${id}/progress`, {}, { timeoutMs: 90000, ...opts });
  }
  createAccountStub({ platform, label = '', username }) {
    return this.post('/api/accounts', { platform, label, username, password: '', login: false });
  }

  async addAccount({ platform, label = '', username = '', password = '', cookieText = '', method, remember }) {
    if (method === 'cookie') {
      const cleanUser = String(username || '').trim();
      if (cleanUser) {
        const created = await this.createAccountStub({ platform, label, username: cleanUser });
        const newId = created && created.id;
        try {
          return await this.post(`/api/accounts/${newId}/session`, { platform, cookie: cookieText });
        } catch (err) {
          if (newId && !created.last_login_at) {
            await this.deleteAccount(newId).catch(() => {});
          }
          throw err;
        }
      }
      return this.post(`/api/platforms/${encodeURIComponent(platform)}/session`, { cookie: cookieText });
    }
    const created = await this.post('/api/accounts', {
      platform, label, username, password, login: true,
    });
    const newId = created && (created.id || (created.account && created.account.id));
    if (remember && newId) {
      await this.post(`/api/accounts/${newId}/auto-login`, { enabled: true, password }).catch(() => {});
    }
    return created;
  }

  async reloginAccount(account, { password, remember, cookieText, method }) {
    if (method === 'cookie') {
      return this.post(`/api/accounts/${account.id}/session`, {
        platform: account.platform,
        cookie: cookieText,
      });
    }
    await this.post(`/api/accounts/${account.id}/login`, { password });
    if (remember !== undefined) {
      await this.post(`/api/accounts/${account.id}/auto-login`,
        remember ? { enabled: true, password } : { enabled: false }).catch(() => {});
    }
    return { ok: true };
  }

  getLoginPlatforms() {
    return this.get('/api/accounts/login/platforms').catch(() => null);
  }
  startAutoLogin(platform, username, password, label = '') {
    return this.post('/api/accounts/auto-login/start', { platform, username, password, label });
  }
  pollAutoLogin(sid) { return this.get(`/api/accounts/auto-login/${encodeURIComponent(sid)}`); }
  startCaptchaLogin(platform, username, password, mode = 'password') {
    return this.post('/api/accounts/login/start', { platform, username, password, mode });
  }
  startSmsLogin(platform, phone) {
    return this.post('/api/accounts/login/start', { platform, username: phone, password: '', mode: 'sms' });
  }
  pollCaptchaLogin(sid, { refresh = false } = {}) {
    return this.get(`/api/accounts/login/${encodeURIComponent(sid)}`, refresh ? { refresh: 1 } : null);
  }
  loginFrameUrl(sid) {
    return `/api/accounts/login/${encodeURIComponent(sid)}/frame?t=${Date.now()}`;
  }
  sendLoginPointer(sid, payload) {
    return this.post(`/api/accounts/login/${encodeURIComponent(sid)}/pointer`, payload);
  }
  submitCaptchaCode(sid, code) { return this.post(`/api/accounts/login/${encodeURIComponent(sid)}/code`, { code }); }
  submitCaptchaSms(sid, payload) { return this.post(`/api/accounts/login/${encodeURIComponent(sid)}/sms`, payload); }
  finishCaptchaLogin(sid, accountOrOpts) {
    let body = {};
    if (accountOrOpts && typeof accountOrOpts === 'object') {
      if (accountOrOpts.accountId) { body.account_id = accountOrOpts.accountId; }
      if (accountOrOpts.label) { body.label = accountOrOpts.label; }
      if (accountOrOpts.username) { body.username = accountOrOpts.username; }
    } else if (accountOrOpts) {
      body.account_id = accountOrOpts;
    }
    return this.post(`/api/accounts/login/${encodeURIComponent(sid)}/finish`, body);
  }
  cancelCaptchaLogin(sid) { return this.post(`/api/accounts/login/${encodeURIComponent(sid)}/cancel`, {}); }
}

/* ---------------- 数据标准化 ---------------- */

function cleanDash(v) {
  const s = String(v ?? '').trim();
  return (!s || s === '—' || s === '-' || s === 'None') ? '' : s;
}

function normalizeCourses(env) {
  const rows = (env && env.rows) || [];
  return rows.map((r) => {
    let progress = null;
    let donePoints = null;
    let totalPoints = null;
    const progressText = cleanDash(r.progress);

    if (typeof r.progress_pct === 'number' && Number.isFinite(r.progress_pct)) {
      progress = Math.max(0, Math.min(100, Math.round(r.progress_pct * 100)));
    } else if (typeof r.progress === 'number' && Number.isFinite(r.progress)) {
      progress = r.progress <= 1 ? Math.round(r.progress * 100) : Math.round(r.progress);
    }

    const m = progressText.match(/^(\d+)\s*\/\s*(\d+)$/);
    if (m) {
      donePoints = Number(m[1]);
      totalPoints = Number(m[2]);
      if (progress === null && totalPoints > 0) {
        progress = Math.max(0, Math.min(100, Math.round((donePoints / totalPoints) * 100)));
      }
    }

    return {
      id: String(r.id || r.course_id || r.remote_id || ''),
      name: String(r.name || r.title || r.course || r.id || '未命名课程'),
      teacher: cleanDash(r.teacher || r.teacher_name),
      term: cleanDash(r.term || r.semester),
      progress,
      progress_text: progressText,
      done_points: donePoints,
      total_points: totalPoints,
      activated: cleanDash(r.activated),
      activated_raw: r.activated_raw,
      raw: r,
    };
  });
}

function normalizeAssignments(env) {
  const rows = (env && env.rows) || [];
  return rows.map((r) => ({
    id: String(r.assignment_id || r.assignmentId || r.id || r.rid || r.task_id || r.taskId || ''),
    course_id: String(r.course_id || r.courseId || ''),
    course: String(r.course || r.course_name || r.courseName || ''),
    title: String(r.title || r.name || r.assignment_id || r.id || '未命名任务'),
    kind: String(r.kind || r.type || '作业'),
    deadline: String(r.deadline || r.end_time || r.end_text || '—'),
    state: String(r.state || r.status || '—'),
    score: r.score !== undefined && r.score !== null && r.score !== '' ? String(r.score) : '—',
    retake: !!r.retake,
    retake_exam_id: String(r.retake_exam_id || ''),
    answer_id: String(r.answer_id || r.retake_relation_id || ''),
    raw: r,
  }));
}

function normalizeAttendanceRow(r) {
  const attendanceId = String(r.attendance_id || r.id || '');
  const loc = String(r.location || '');
  return {
    attendance_id: attendanceId,
    id: attendanceId,
    course: String(r.course || r.course_name || '—'),
    title: String(r.title || r.type || r.course || '课堂考勤'),
    time: String(r.time || ''),
    status: String(r.status || '—'),
    type: String(r.type || ''),
    need_location: r.need_location === true || loc.includes('需定位'),
    raw: r,
  };
}
