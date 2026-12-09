/* 可复用 UI 组件（严格零内联 style，全部使用 textContent 防 XSS）
 * 包含：基础元件、通用信封渲染器、可编辑提交计划、抽屉生命周期管理、智能登录向导（密码 / 会话粘贴 / 滑块与验证码）
 */

export function $(id) { return document.getElementById(id); }

export function el(tag, cls = '', text) {
  const node = document.createElement(tag);
  if (cls) { node.className = cls; }
  if (text !== undefined && text !== null) { node.textContent = String(text); }
  return node;
}

export function clear(node) {
  if (node) { node.textContent = ''; }
  return node;
}

export function append(parent, ...children) {
  for (const child of children) {
    if (!child) { continue; }
    if (Array.isArray(child)) {
      append(parent, ...child);
    } else if (typeof child === 'string' || typeof child === 'number') {
      parent.appendChild(document.createTextNode(String(child)));
    } else {
      parent.appendChild(child);
    }
  }
  return parent;
}

export function btn(label, cls = '', onClick) {
  const b = el('button', cls ? `btn ${cls}` : 'btn', label);
  b.type = 'button';
  if (onClick) { b.addEventListener('click', onClick); }
  return b;
}

export function safeActionBtn(label, confirmLabel, cls, onConfirm) {
  let armed = false;
  let timer = null;
  const b = btn(label, cls, async () => {
    if (!armed) {
      armed = true;
      b.textContent = `${confirmLabel}（再点确认）`;
      b.classList.add('btn-danger');
      clearTimeout(timer);
      timer = setTimeout(() => {
        armed = false;
        b.textContent = label;
        if (!cls.includes('btn-danger')) { b.classList.remove('btn-danger'); }
      }, 5000);
      return;
    }
    clearTimeout(timer);
    armed = false;
    b.disabled = true;
    b.textContent = '执行中…';
    try {
      await onConfirm();
    } catch (e) {
      toast((e && e.message) || '操作失败', 'danger');
    } finally {
      b.disabled = false;
      b.textContent = label;
      if (!cls.includes('btn-danger')) { b.classList.remove('btn-danger'); }
    }
  });
  return b;
}

export function pill(text, tone = '') {
  return el('span', tone ? `pill pill-${tone}` : 'pill', text);
}

export function statusDot(tone = '') {
  return el('span', tone ? `status-dot ${tone}` : 'status-dot');
}

export function widthClass(percent) {
  const n = Math.max(0, Math.min(100, Number(percent) || 0));
  const snapped = Math.round(n / 5) * 5;
  return `w-${snapped}`;
}

export function progressBar(percent, { label = '', caption = '' } = {}) {
  const wrap = el('div', 'progress-wrap');
  if (label || caption) {
    const head = el('div', 'progress-head');
    append(head, el('span', '', label), el('span', 'mono', caption));
    wrap.appendChild(head);
  }
  const track = el('div', 'progress-track');
  const tone = percent >= 80 ? 'ok' : (percent >= 40 ? 'warn' : '');
  const fill = el('div', `progress-fill ${widthClass(percent)} ${tone}`.trim());
  track.appendChild(fill);
  wrap.appendChild(track);
  return wrap;
}

export function renderBars(entries) {
  const list = el('div', 'bar-list');
  const total = entries.reduce((sum, e) => sum + (Number(e.value) || 0), 0) || 1;
  for (const e of entries) {
    const pct = Math.round(((Number(e.value) || 0) / total) * 100);
    const item = el('div', 'bar-item');
    const head = el('div', 'bar-head');
    append(head, el('span', '', e.label), el('span', 'mono muted', `${e.value} (${pct}%)`));
    const track = el('div', 'progress-track compact');
    track.appendChild(el('div', `progress-fill ${widthClass(pct)}`));
    append(item, head, track);
    list.appendChild(item);
  }
  return list;
}

export function card(title, body, { aside = null, flush = false } = {}) {
  const box = el('section', 'card');
  if (title || aside) {
    const head = el('div', 'card-head');
    head.appendChild(el('h3', 'card-title', title || ''));
    if (aside) { head.appendChild(aside); }
    box.appendChild(head);
  }
  const inner = el('div', flush ? 'card-body flush' : 'card-body');
  if (body) { append(inner, body); }
  box.appendChild(inner);
  return box;
}

export function emptyState(icon, title, desc, actions = []) {
  const box = el('div', 'empty-state');
  box.appendChild(el('div', 'empty-icon', icon || '·'));
  box.appendChild(el('div', 'empty-title', title));
  if (desc) { box.appendChild(el('div', 'empty-desc', desc)); }
  if (actions.length) {
    const row = el('div', 'row');
    append(row, ...actions);
    box.appendChild(row);
  }
  return box;
}

export function skeleton(lines = 3) {
  const box = el('div', 'skel');
  for (let i = 0; i < lines; i++) {
    box.appendChild(el('div', i === lines - 1 ? 'skel-line short' : 'skel-line'));
  }
  return box;
}

export function field(label, inputNode, hint = '', extraCls = '') {
  const wrap = el('label', `field ${extraCls}`.trim());
  if (label) { wrap.appendChild(el('span', 'field-label', label)); }
  wrap.appendChild(inputNode);
  if (hint) { wrap.appendChild(el('span', 'field-hint', hint)); }
  return wrap;
}

export function kvList(pairs) {
  const box = el('div', 'kv-list');
  for (const [k, v] of pairs) {
    const row = el('div', 'kv-row');
    row.appendChild(el('span', 'kv-k', k));
    row.appendChild(el('span', 'kv-v mono', v === undefined || v === null || v === '' ? '—' : String(v)));
    box.appendChild(row);
  }
  return box;
}

export function renderTable(columns, rows) {
  const wrap = el('div', 'tbl-wrap');
  const tbl = el('table', 'tbl');
  const thead = el('thead');
  const htr = el('tr');
  for (const col of columns) {
    htr.appendChild(el('th', '', col.label || col.key));
  }
  thead.appendChild(htr);
  tbl.appendChild(thead);

  const tbody = el('tbody');
  for (const r of rows) {
    const tr = el('tr');
    for (const col of columns) {
      const val = r[col.key];
      const text = val === undefined || val === null || val === '' ? '—' : String(val);
      tr.appendChild(el('td', col.mono ? 'mono' : '', text));
    }
    tbody.appendChild(tr);
  }
  tbl.appendChild(tbody);
  wrap.appendChild(tbl);
  return wrap;
}

/** 统一信封渲染器（兼容后端所有 action 返回的 table / detail / message） */
export function renderEnvelope(env) {
  const box = el('div', 'stack-md');
  if (!env || typeof env !== 'object') {
    box.appendChild(el('div', 'small muted', '无返回内容'));
    return box;
  }
  if (env.message) {
    box.appendChild(el('div', 'alert', String(env.message)));
  }
  if (Array.isArray(env.fields) && env.fields.length) {
    box.appendChild(kvList(env.fields.map((f) => [f.label || f.key || '', f.value])));
  }
  if (Array.isArray(env.rows) && env.rows.length) {
    const cols = Array.isArray(env.columns) && env.columns.length
      ? env.columns
      : Object.keys(env.rows[0]).slice(0, 6).map((k) => ({ key: k, label: k }));
    box.appendChild(renderTable(cols, env.rows));
  }
  if (Array.isArray(env.sections) && env.sections.length) {
    for (const sec of env.sections) {
      if (!sec) { continue; }
      if (sec.kind === 'table' && Array.isArray(sec.rows)) {
        box.appendChild(card(sec.label || '', renderTable(sec.columns || [], sec.rows), { flush: true }));
      } else if (sec.text) {
        box.appendChild(card(sec.label || '', el('pre', 'code-block', sec.text)));
      }
    }
  }
  if (env.note) {
    box.appendChild(el('div', 'small muted', String(env.note)));
  }
  if (!box.childNodes.length) {
    box.appendChild(el('pre', 'code-block', JSON.stringify(env, null, 2)));
  }
  return box;
}

export function logView(logs = []) {
  const pre = el('div', 'log-box');
  renderLogsInto(pre, logs);
  return pre;
}

export function renderLogsInto(container, logs = []) {
  clear(container);
  if (!logs.length) {
    container.appendChild(el('div', 'faint', '等待任务输出日志…'));
    return;
  }
  for (const line of logs) {
    const row = el('div', '');
    const t = String(line.at || '').slice(-8);
    if (t) { row.appendChild(el('span', 'log-line-time', t)); }
    const lvl = line.level === 'ok' ? 'log-line-ok' : (line.level === 'warn' ? 'log-line-warn' : (line.level === 'error' ? 'log-line-err' : ''));
    row.appendChild(el('span', lvl, line.text || ''));
    container.appendChild(row);
  }
  container.scrollTop = container.scrollHeight;
}

export function toast(message, tone = '') {
  const stack = $('toast-stack');
  if (!stack) { return; }
  const item = el('div', tone ? `toast-item ${tone}` : 'toast-item', message);
  stack.appendChild(item);
  setTimeout(() => { item.remove(); }, 3800);
}

/* ---------------- 抽屉控制器（带关闭清理回调，避免轮询泄漏） ---------------- */

let activeKeyHandler = null;
let activeCloseHandler = null;

export function openDrawer({ eyebrow = '', title = '', sub = '', body, foot = null, onKey = null, onClose = null }) {
  if (activeCloseHandler) {
    const prev = activeCloseHandler;
    activeCloseHandler = null;
    try { prev(); } catch { /* ignore */ }
  }
  const layer = $('drawer');
  $('drawer-eyebrow').textContent = eyebrow;
  $('drawer-title').textContent = title;
  $('drawer-sub').textContent = sub;

  const bodyEl = $('drawer-body');
  clear(bodyEl);
  if (body) { append(bodyEl, body); }

  const footEl = $('drawer-foot');
  clear(footEl);
  if (foot) {
    append(footEl, foot);
    footEl.hidden = false;
  } else {
    footEl.hidden = true;
  }

  activeKeyHandler = onKey;
  activeCloseHandler = onClose;
  layer.hidden = false;
}

export function closeDrawer() {
  if (activeCloseHandler) {
    const prev = activeCloseHandler;
    activeCloseHandler = null;
    try { prev(); } catch { /* ignore */ }
  }
  const layer = $('drawer');
  if (layer) { layer.hidden = true; }
  activeKeyHandler = null;
}

export function initDrawerEvents() {
  $('drawer-close')?.addEventListener('click', closeDrawer);
  $('drawer-backdrop')?.addEventListener('click', closeDrawer);
  document.addEventListener('keydown', (e) => {
    const layer = $('drawer');
    if (!layer || layer.hidden) { return; }
    if (e.key === 'Escape') {
      closeDrawer();
      return;
    }
    if (activeKeyHandler && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName)) {
      activeKeyHandler(e);
    }
  });
}

/* ---------------- 可编辑提交计划（支持改题 + 低置信度人工确认） ---------------- */

const TYPE_LABEL = {
  single: '单选', multiple: '多选', judge: '判断', blank: '填空', short: '简答', essay: '作文',
};

function letterOf(idx) {
  return String.fromCharCode(65 + idx);
}

function parseLetters(str) {
  const out = [];
  for (const ch of String(str || '').toUpperCase().replace(/[^A-Z]/g, '')) {
    const idx = ch.charCodeAt(0) - 65;
    if (idx >= 0 && !out.includes(idx)) { out.push(idx); }
  }
  return out.sort((a, b) => a - b);
}

function sameChoices(a, b) {
  if (a.length !== b.length) { return false; }
  const sa = [...a].sort((x, y) => x - y);
  const sb = [...b].sort((x, y) => x - y);
  return sa.every((v, i) => v === sb[i]);
}

export function createPlanEditor(env) {
  if (!env || env.editable !== true || !Array.isArray(env.answers) || !env.answers.length) {
    return null;
  }
  const wrap = el('div', 'stack-sm');
  const entries = [];
  let onChange = null;

  const summaryBar = el('div', 'row');
  const dirtyBadge = pill('未修改');
  const pendingBadge = pill('', 'warn');
  const humanTotal = env.answers.filter((a) => a && a.needs_human).length;

  summaryBar.appendChild(pill(`共 ${env.answers.length} 题`));
  if (env.answered !== undefined) { summaryBar.appendChild(pill(`已答 ${env.answered}`, 'ok')); }
  if (humanTotal) { summaryBar.appendChild(pendingBadge); }
  summaryBar.appendChild(dirtyBadge);
  wrap.appendChild(summaryBar);

  if (humanTotal) {
    wrap.appendChild(el('div', 'alert alert-warn', '标有「需人工确认」的题目置信度较低：请修改答案或勾选确认，全部处理完才能正式提交。'));
  }

  function isResolved(entry) {
    if (!entry.needsHuman) { return true; }
    const val = entry.read();
    const filled = (val.choices && val.choices.length > 0) || String(val.text || '').trim() !== '';
    return filled && (entry.ack || entry.changed());
  }

  function pendingCount() {
    return entries.filter((e) => !isResolved(e)).length;
  }

  function refresh() {
    const changed = entries.filter((e) => e.ack || e.changed()).length;
    dirtyBadge.textContent = changed ? `已确认/修改 ${changed} 题` : '未修改';
    const left = pendingCount();
    if (humanTotal) {
      pendingBadge.textContent = left ? `待人工确认 ${left} 题` : '人工项已全部确认';
      pendingBadge.className = left ? 'pill pill-warn' : 'pill pill-ok';
    }
    if (onChange) { onChange(left); }
  }

  env.answers.forEach((q, qi) => {
    const index = q.index || (qi + 1);
    const qtype = String(q.type || 'unknown');
    const options = Array.isArray(q.options) ? q.options.slice() : [];
    if (!options.length && qtype === 'judge') { options.push('对', '错'); }
    const origChoices = Array.isArray(q.choices) ? q.choices.slice() : [];
    const origText = String(q.text || '');
    const unanswered = !origChoices.length && !origText.trim();

    const entry = { index, ack: false, needsHuman: q.needs_human === true };
    const box = el('div', `plan-card ${unanswered || q.needs_human ? 'todo' : ''}`.trim());

    const head = el('div', 'row-between');
    const leftH = el('div', 'row');
    leftH.appendChild(el('strong', 'mono', `第 ${index} 题`));
    if (TYPE_LABEL[qtype]) { leftH.appendChild(pill(TYPE_LABEL[qtype])); }
    if (unanswered) { leftH.appendChild(pill('未作答', 'danger')); }
    if (q.needs_human) { leftH.appendChild(pill('需人工确认', 'warn')); }
    const rightH = el('span', 'small muted mono',
      typeof q.confidence === 'number' ? `置信度 ${Math.round(q.confidence * 100)}% · ${q.source || ''}` : (q.source || ''));
    append(head, leftH, rightH);
    box.appendChild(head);
    box.appendChild(el('div', 'q-stem', q.stem || '（平台未提供题干）'));

    const isChoice = qtype === 'single' || qtype === 'multiple' || qtype === 'judge';
    if (!options.length && isChoice) {
      const inp = el('input', 'input mono');
      inp.value = origChoices.map(letterOf).join(',');
      inp.placeholder = '按字母填写，如 A 或 A,C';
      inp.addEventListener('input', refresh);
      box.appendChild(inp);
      entry.read = () => ({ choices: parseLetters(inp.value), text: '' });
      entry.changed = () => !sameChoices(entry.read().choices, origChoices);
    } else if (!options.length) {
      const area = el('textarea', 'textarea');
      area.value = origText;
      area.placeholder = '填写答案文本…';
      area.addEventListener('input', refresh);
      box.appendChild(area);
      entry.read = () => ({ choices: [], text: area.value.trim() });
      entry.changed = () => entry.read().text !== origText.trim();
    } else {
      const grp = el('div', 'plan-options');
      const boxes = [];
      options.forEach((optText, oi) => {
        const lbl = el('label', 'plan-opt');
        const inp = el('input');
        inp.type = qtype === 'multiple' ? 'checkbox' : 'radio';
        inp.name = `v3-plan-q-${index}`;
        inp.value = String(oi);
        inp.checked = origChoices.includes(oi);
        inp.addEventListener('change', refresh);
        append(lbl, inp, el('span', '', `${letterOf(oi)}. ${optText || '（空选项）'}`));
        boxes.push(inp);
        grp.appendChild(lbl);
      });
      box.appendChild(grp);
      entry.read = () => ({
        choices: boxes.filter((b) => b.checked).map((b) => Number(b.value)),
        text: '',
      });
      entry.changed = () => !sameChoices(entry.read().choices, origChoices);
    }

    if (q.needs_human) {
      const ackLbl = el('label', 'plan-ack');
      const ackCb = el('input');
      ackCb.type = 'checkbox';
      ackCb.addEventListener('change', () => { entry.ack = ackCb.checked; refresh(); });
      append(ackLbl, ackCb, el('span', '', '我已人工核对本题答案'));
      box.appendChild(ackLbl);
    }

    entries.push(entry);
    wrap.appendChild(box);
  });

  refresh();
  return {
    node: wrap,
    pending: pendingCount,
    setOnChange(cb) { onChange = cb; refresh(); },
    collect() {
      return entries
        .filter((e) => e.ack || e.changed())
        .map((e) => {
          const v = e.read();
          return { index: e.index, choices: v.choices, text: v.text };
        });
    },
  };
}

/* ---------------- 平台智能登录向导（密码 / 短信验证码 / 粘贴会话 / 验证码与滑块） ---------------- */

const PLATFORM_LOGIN_META = {
  unipus: {
    recommended: 'password',
    hasAutoCaptcha: true,
    hasSms: true,
    smsNote: 'U校园 AI 版支持手机短信验证码登录（免密码）；若发送短信前弹出极验滑块，可直接在下方实时画面中手动拖动完成。',
    tip: 'U校园支持账号密码、手机短信验证码登录；若遇极验风控，也可切到「滑块自动登录」。',
  },
  neusoft: {
    recommended: 'password',
    hasAutoCaptcha: false,
    hasSms: false,
    smsNote: '东软智慧教育登录页仅提供学校 + 学号/职工号 + 密码登录，官方无短信验证码入口。',
    tip: '东软走 App 接口登录，免图形验证码，建议勾选“自动续期”。',
  },
  itest: {
    recommended: 'password',
    hasAutoCaptcha: true,
    hasSms: true,
    smsNote: 'iTEST 与外研社 SSO 通用，支持手机短信验证码登录（免密码）；如弹出极验滑块，可直接在下方实时画面中手动拖动完成。',
    tip: 'iTEST 支持账号密码、手机短信验证码登录；如触发极验也可切换到「滑块自动登录」。',
  },
  pigai: {
    recommended: 'password',
    hasAutoCaptcha: false,
    hasSms: false,
    smsNote: '批改网仅提供账号密码与第三方合作登录，官方无短信验证码入口。',
    tip: '批改网支持账号密码 RSA 登录，密码不落盘。',
  },
  pinco: {
    recommended: 'cookie',
    hasAutoCaptcha: false,
    hasSms: false,
    smsNote: '希沃品课网页端仅提供扫码 / 希沃账号密码登录，官方无短信验证码登录入口。',
    tip: '希沃品课业务接口需要完整浏览器 Cookie，推荐直接粘贴浏览器会话。',
  },
  chaoxing: {
    recommended: 'sms',
    hasAutoCaptcha: true,
    hasSms: true,
    smsNote: '使用学习通绑定手机号接收短信验证码登录（免密码）；若弹出安全验证可在下方实时画面中手动完成。',
    tip: '超星支持「短信验证码」（免密码）与「粘贴浏览器会话」，也可用「图片验证码」走密码登录。',
  },
};

export function openAccountWizard({ client, platforms, defaultPlatform = '', reloginAccount = null, onSuccess }) {
  const isRelogin = !!reloginAccount;
  let currentPlat = reloginAccount ? reloginAccount.platform : (defaultPlatform || (platforms[0]?.name || 'unipus'));
  let method = (PLATFORM_LOGIN_META[currentPlat]?.recommended) || 'password';
  let pollTimer = null;
  let frameTimer = null;
  let cooldownTimer = null;
  let activeLoginSid = '';
  const dynamicSmsMap = new Map();

  function stopTimers() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    if (frameTimer) { clearInterval(frameTimer); frameTimer = null; }
    if (cooldownTimer) { clearInterval(cooldownTimer); cooldownTimer = null; }
  }

  function releaseLoginSession() {
    stopTimers();
    if (activeLoginSid) {
      const sid = activeLoginSid;
      activeLoginSid = '';
      client.cancelCaptchaLogin(sid).catch(() => {});
    }
  }

  function getMeta(plat) {
    const base = PLATFORM_LOGIN_META[plat] || {
      recommended: 'password',
      hasAutoCaptcha: false,
      hasSms: false,
      smsNote: '',
      tip: '输入账号信息完成登录。',
    };
    const dyn = dynamicSmsMap.get(plat);
    if (!dyn) { return base; }
    return {
      ...base,
      hasSms: !!dyn.supported,
      smsNote: dyn.note || base.smsNote,
    };
  }

  // 启动后异步核对服务端返回的短信支持清单（确保前后端一致）
  client.getLoginPlatforms().then((res) => {
    const smsList = res && Array.isArray(res.sms_platforms) ? res.sms_platforms : [];
    if (!smsList.length) { return; }
    let changed = false;
    for (const item of smsList) {
      if (!item || !item.platform) { continue; }
      const prev = getMeta(item.platform);
      dynamicSmsMap.set(item.platform, item);
      if (item.platform === currentPlat && prev.hasSms !== !!item.supported) {
        changed = true;
      }
    }
    if (changed && !activeLoginSid) {
      if (method === 'sms' && !getMeta(currentPlat).hasSms) {
        method = getMeta(currentPlat).recommended || 'password';
      }
      renderForm();
    }
  });

  const container = el('div', 'stack-md');
  const formHost = el('div', 'stack-md');

  function renderForm() {
    releaseLoginSession();
    clear(formHost);
    const meta = getMeta(currentPlat);
    if (method === 'sms' && !meta.hasSms) {
      method = meta.recommended === 'sms' ? 'password' : (meta.recommended || 'password');
    }
    if (method === 'captcha' && !meta.hasAutoCaptcha) {
      method = meta.recommended || 'password';
    }

    if (!isRelogin) {
      const platSel = el('select', 'select');
      for (const p of platforms) {
        const pMeta = getMeta(p.name);
        const suffix = pMeta.hasSms ? ' · 支持短信' : '';
        const opt = el('option', '', `${p.display_name || p.name} (${p.name}${suffix})`);
        opt.value = p.name;
        if (p.name === currentPlat) { opt.selected = true; }
        platSel.appendChild(opt);
      }
      platSel.addEventListener('change', () => {
        currentPlat = platSel.value;
        method = getMeta(currentPlat).recommended || 'password';
        renderForm();
      });
      formHost.appendChild(field('选择平台', platSel));
    }

    formHost.appendChild(el('div', 'alert', meta.tip));

    // 多态切换：账号密码 / 短信验证码（支持平台）/ 粘贴会话 / 滑块与图片验证码
    const seg = el('div', 'segmented');
    const modes = [
      ['password', '账号密码'],
    ];
    if (meta.hasSms) {
      modes.push(['sms', '短信验证码']);
    }
    modes.push(['cookie', '粘贴会话']);
    if (meta.hasAutoCaptcha) {
      modes.push(['captcha', currentPlat === 'chaoxing' ? '图片验证码' : '滑块自动登录']);
    }
    for (const [id, lbl] of modes) {
      const b = el('button', `seg-btn ${method === id ? 'active' : ''}`, lbl);
      b.type = 'button';
      b.addEventListener('click', () => { method = id; renderForm(); });
      seg.appendChild(b);
    }
    formHost.appendChild(seg);

    const errBox = el('div', 'alert alert-danger');
    errBox.hidden = true;

    const labelInput = el('input', 'input');
    labelInput.placeholder = '例如：主力号（可留空）';
    labelInput.value = reloginAccount?.label || '';

    const userInput = el('input', 'input mono');
    userInput.placeholder = method === 'sms' ? '请输入 11 位绑定手机号' : '手机号 / 学号 / 用户名';
    if (method === 'sms') {
      userInput.type = 'tel';
      userInput.inputMode = 'numeric';
      userInput.autocomplete = 'tel';
    }
    userInput.value = reloginAccount?.username || '';
    if (isRelogin) { userInput.disabled = true; }

    const passInput = el('input', 'input mono');
    passInput.type = 'password';
    passInput.placeholder = '平台密码（只用于换取会话）';

    const rememberCb = el('input');
    rememberCb.type = 'checkbox';
    rememberCb.checked = reloginAccount ? !!reloginAccount.auto_login : true;
    const rememberChip = el('label', `toggle-chip ${rememberCb.checked ? 'active' : ''}`);
    append(rememberChip, rememberCb, el('span', '', '会话过期自动重登（本机加密）'));
    rememberCb.addEventListener('change', () => rememberChip.classList.toggle('active', rememberCb.checked));

    if (method === 'password') {
      if (!isRelogin) { formHost.appendChild(field('账号备注', labelInput)); }
      formHost.appendChild(field('平台用户名', userInput));
      formHost.appendChild(field('平台密码', passInput, '不会明文展示或回传'));
      formHost.appendChild(rememberChip);
      formHost.appendChild(errBox);

      const submitBtn = btn(isRelogin ? '立即重新登录' : '绑定并登录', 'btn-primary btn-block', async () => {
        errBox.hidden = true;
        if (!userInput.value.trim() || !passInput.value) {
          errBox.textContent = '请填写平台用户名和密码。';
          errBox.hidden = false;
          return;
        }
        submitBtn.disabled = true;
        submitBtn.textContent = '正在登录验证…';
        try {
          if (isRelogin) {
            await client.reloginAccount(reloginAccount, {
              method: 'password', password: passInput.value, remember: rememberCb.checked,
            });
            toast('重新登录成功，会话已更新', 'ok');
          } else {
            await client.addAccount({
              platform: currentPlat, method: 'password',
              label: labelInput.value.trim(), username: userInput.value.trim(),
              password: passInput.value, remember: rememberCb.checked,
            });
            toast('账号已绑定并登录成功', 'ok');
          }
          closeDrawer();
          if (onSuccess) { onSuccess(currentPlat); }
        } catch (e) {
          errBox.textContent = e.message || '登录失败';
          errBox.hidden = false;
        } finally {
          submitBtn.disabled = false;
          submitBtn.textContent = isRelogin ? '立即重新登录' : '绑定并登录';
        }
      });
      formHost.appendChild(submitBtn);
      return;
    }

    if (method === 'sms') {
      if (meta.smsNote) {
        formHost.appendChild(el('div', 'small muted sms-hint', meta.smsNote));
      }
      if (!isRelogin) {
        formHost.appendChild(field('账号备注', labelInput, '例如：主力号 / 小号（可留空）'));
      }
      formHost.appendChild(field('绑定手机号', userInput, '无需密码，登录态仅保存在本机账号会话文件中'));
      formHost.appendChild(errBox);

      const smsSessionHost = el('div', 'stack-sm');
      let cooldownLeft = 0;
      let savingDone = false;
      let lastSmsSig = '';
      let draftSmsCode = '';
      let draftCapCode = '';

      const sendBtn = btn('获取短信验证码', 'btn-primary btn-block', null);

      function updateSendBtn() {
        if (cooldownLeft > 0) {
          sendBtn.disabled = true;
          sendBtn.textContent = `重新获取 (${cooldownLeft}s)`;
        } else if (activeLoginSid) {
          sendBtn.disabled = false;
          sendBtn.textContent = '重新获取短信验证码';
        } else {
          sendBtn.disabled = false;
          sendBtn.textContent = '获取短信验证码';
        }
      }

      function startCooldown(sec = 60) {
        if (cooldownTimer) { clearInterval(cooldownTimer); cooldownTimer = null; }
        cooldownLeft = sec;
        updateSendBtn();
        cooldownTimer = setInterval(() => {
          cooldownLeft -= 1;
          if (cooldownLeft <= 0) {
            cooldownLeft = 0;
            clearInterval(cooldownTimer);
            cooldownTimer = null;
          }
          updateSendBtn();
        }, 1000);
      }

      async function saveCompletedSms(sid) {
        if (savingDone) { return; }
        savingDone = true;
        errBox.hidden = true;
        clear(smsSessionHost);
        smsSessionHost.appendChild(el('div', 'alert alert-ok', '短信验证通过，正在保存登录态到账号…'));
        try {
          await client.finishCaptchaLogin(sid, {
            accountId: reloginAccount?.id,
            label: labelInput.value.trim(),
            username: userInput.value.trim(),
          });
          activeLoginSid = '';
          stopTimers();
          toast('短信验证码登录成功，会话已保存', 'ok');
          closeDrawer();
          if (onSuccess) { onSuccess(currentPlat); }
        } catch (e) {
          savingDone = false;
          errBox.textContent = e.message || '保存登录态失败';
          errBox.hidden = false;
          clear(smsSessionHost);
          smsSessionHost.appendChild(el('div', 'alert alert-warn', '登录已成功，但保存会话时出错，可点下方重试。'));
          smsSessionHost.appendChild(btn('重试保存登录态', 'btn-primary btn-block', () => saveCompletedSms(sid)));
        }
      }

      function stopFrameRefresh() {
        if (frameTimer) { clearInterval(frameTimer); frameTimer = null; }
      }

      function renderSmsState(s) {
        if (!s) { return; }
        if (s.session_id) { activeLoginSid = s.session_id; }
        const sid = activeLoginSid;
        const st = s.state || '';
        const sig = `${st}|${s.message || ''}|${s.sms_sent ? 1 : 0}|${s.needs_verify ? 1 : 0}|${(s.image_b64 || '').length}`;
        if (sig === lastSmsSig) { return; }
        lastSmsSig = sig;
        stopFrameRefresh();

        if (st === 'done') {
          stopTimers();
          saveCompletedSms(sid);
          return;
        }
        if (st === 'failed' || st === 'cancelled') {
          stopTimers();
          activeLoginSid = '';
          clear(smsSessionHost);
          smsSessionHost.appendChild(el('div', 'alert alert-danger', s.message || '短信登录会话已结束'));
          updateSendBtn();
          return;
        }

        if (s.sms_sent && cooldownLeft <= 0 && st === 'manual_sms') {
          startCooldown(60);
        } else {
          updateSendBtn();
        }

        clear(smsSessionHost);
        const toneCls = st === 'manual_verify' ? 'alert-warn' : (st === 'manual_captcha' ? 'alert-warn' : '');
        smsSessionHost.appendChild(el('div', `alert ${toneCls}`.trim(), s.message || '请在下方继续完成短信验证码登录'));

        // 1) 人机验证实时交互画面（后端 1:1 裁剪放大 + 前端 60fps 本地绘制与单次轨迹提交，无公网逐帧卡顿）
        if (st === 'manual_verify') {
          const stage = el('div', 'sms-live-stage stack-sm');
          const stageHint = el(
            'div',
            'small muted',
            '已自动 1:1 放大验证区：按住滑块顺畅拖到目标位置后松手，轨迹会一次性同步（也支持直接点击）',
          );
          stage.appendChild(stageHint);

          const canvas = el('canvas', 'sms-live-canvas');
          canvas.width = 480;
          canvas.height = 300;
          canvas.setAttribute('aria-label', '实时登录验证画面');
          const ctx2d = canvas.getContext('2d');

          let lastImg = null;
          let dragging = false;
          let sending = false;
          let dragStartMs = 0;
          let lastSampleMs = 0;
          let recorded = [];

          const drawCanvas = () => {
            if (!ctx2d) { return; }
            const cw = canvas.width;
            const ch = canvas.height;
            ctx2d.clearRect(0, 0, cw, ch);
            if (lastImg) {
              ctx2d.drawImage(lastImg, 0, 0, cw, ch);
            } else {
              ctx2d.fillStyle = '#0b0e14';
              ctx2d.fillRect(0, 0, cw, ch);
              ctx2d.fillStyle = '#94a3b8';
              ctx2d.font = '14px sans-serif';
              ctx2d.fillText('正在加载放大后的验证画面…', 16, 32);
            }
            if (recorded.length >= 1 && (dragging || sending)) {
              const p0 = recorded[0];
              const pN = recorded[recorded.length - 1];
              const x0 = p0.nx * cw;
              const y0 = p0.ny * ch;
              const x1 = pN.nx * cw;
              const y1 = pN.ny * ch;

              // 竖向对齐辅助线（方便横向拖动时精确对准位置）
              ctx2d.save();
              ctx2d.strokeStyle = 'rgba(96, 165, 250, 0.72)';
              ctx2d.lineWidth = 1.5;
              ctx2d.setLineDash([4, 4]);
              ctx2d.beginPath();
              ctx2d.moveTo(x1, 0);
              ctx2d.lineTo(x1, ch);
              ctx2d.stroke();

              // 起点到终点的实线轨迹
              ctx2d.setLineDash([]);
              ctx2d.strokeStyle = '#3b82f6';
              ctx2d.lineWidth = 2.5;
              ctx2d.beginPath();
              ctx2d.moveTo(x0, y0);
              for (let i = 1; i < recorded.length; i += 1) {
                ctx2d.lineTo(recorded[i].nx * cw, recorded[i].ny * ch);
              }
              ctx2d.stroke();

              // 起点圆环 & 当前光标点
              ctx2d.fillStyle = 'rgba(59, 130, 246, 0.25)';
              ctx2d.beginPath();
              ctx2d.arc(x0, y0, 7, 0, Math.PI * 2);
              ctx2d.fill();
              ctx2d.strokeStyle = '#60a5fa';
              ctx2d.lineWidth = 2;
              ctx2d.stroke();

              ctx2d.fillStyle = '#22c55e';
              ctx2d.beginPath();
              ctx2d.arc(x1, y1, 5.5, 0, Math.PI * 2);
              ctx2d.fill();
              ctx2d.restore();
            }
          };

          const loadFrame = () => {
            if (dragging || sending || activeLoginSid !== sid) { return; }
            const img = new Image();
            img.onload = () => {
              if (activeLoginSid !== sid) { return; }
              if (img.naturalWidth > 0 && img.naturalHeight > 0) {
                if (canvas.width !== img.naturalWidth || canvas.height !== img.naturalHeight) {
                  canvas.width = img.naturalWidth;
                  canvas.height = img.naturalHeight;
                }
                lastImg = img;
                canvas.dataset.loaded = '1';
                drawCanvas();
              }
            };
            img.src = client.loginFrameUrl(sid);
          };

          const normPoint = (ev) => {
            const rect = canvas.getBoundingClientRect();
            const nx = rect.width > 0 ? Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width)) : 0;
            const ny = rect.height > 0 ? Math.max(0, Math.min(1, (ev.clientY - rect.top) / rect.height)) : 0;
            return { nx, ny };
          };

          canvas.addEventListener('pointerdown', (ev) => {
            if (sending) { return; }
            ev.preventDefault();
            dragging = true;
            dragStartMs = performance.now();
            lastSampleMs = dragStartMs;
            if (canvas.setPointerCapture) {
              try { canvas.setPointerCapture(ev.pointerId); } catch { /* ignore */ }
            }
            const pt = normPoint(ev);
            recorded = [{ nx: pt.nx, ny: pt.ny, t: 0 }];
            stageHint.textContent = '拖动中：按住拖到目标位置后松手（本地 60fps 零卡顿录制）…';
            drawCanvas();
          });

          canvas.addEventListener('pointermove', (ev) => {
            if (!dragging) { return; }
            const now = performance.now();
            if (now - lastSampleMs < 14 && recorded.length > 1) { return; }
            lastSampleMs = now;
            const pt = normPoint(ev);
            if (recorded.length < 220) {
              recorded.push({ nx: pt.nx, ny: pt.ny, t: Math.round(now - dragStartMs) });
            } else {
              recorded[recorded.length - 1] = { nx: pt.nx, ny: pt.ny, t: Math.round(now - dragStartMs) };
            }
            const dxPx = Math.round((pt.nx - recorded[0].nx) * canvas.width);
            stageHint.textContent = `拖动中：水平位移 ${dxPx >= 0 ? '+' : ''}${dxPx} px — 松手后一次性同步`;
            drawCanvas();
          });

          const endDrag = async (ev) => {
            if (!dragging) { return; }
            dragging = false;
            const now = performance.now();
            const pt = normPoint(ev);
            if (!recorded.length || recorded[recorded.length - 1].nx !== pt.nx || recorded[recorded.length - 1].ny !== pt.ny) {
              recorded.push({ nx: pt.nx, ny: pt.ny, t: Math.round(now - dragStartMs) });
            }
            const p0 = recorded[0];
            const distPx = Math.hypot((pt.nx - p0.nx) * canvas.width, (pt.ny - p0.ny) * canvas.height);
            sending = true;
            canvas.classList.add('busy');
            stageHint.textContent = distPx < 4 ? '正在同步点击…' : `正在按你的轨迹一次性同步（${recorded.length} 个采样点）…`;
            drawCanvas();
            try {
              const payload = distPx < 4
                ? { type: 'click', nx: pt.nx, ny: pt.ny }
                : { type: 'drag', points: recorded };
              const res = await client.sendLoginPointer(sid, payload);
              sending = false;
              canvas.classList.remove('busy');
              recorded = [];
              if (res && res.session && res.session.state !== 'manual_verify') {
                renderSmsState(res.session);
                return;
              }
              stageHint.textContent = '已同步完成；若未通过画面已自动刷新，可重新拖动或点「刷新画面」';
              loadFrame();
            } catch (e) {
              sending = false;
              canvas.classList.remove('busy');
              recorded = [];
              stageHint.textContent = (e && e.message) || '同步操作失败，请重试';
              loadFrame();
            }
          };

          canvas.addEventListener('pointerup', endDrag);
          canvas.addEventListener('pointercancel', endDrag);

          drawCanvas();
          loadFrame();
          frameTimer = setInterval(loadFrame, 1600);

          stage.appendChild(canvas);
          const verifyBar = el('div', 'row');
          verifyBar.appendChild(btn('刷新画面', 'btn-sm', () => loadFrame()));
          verifyBar.appendChild(btn('我已完成验证', 'btn-primary btn-sm', () => {
            client.pollCaptchaLogin(sid, { refresh: true }).then(renderSmsState).catch((e) => {
              errBox.textContent = e.message || '刷新状态失败';
              errBox.hidden = false;
            });
          }));
          verifyBar.appendChild(btn('改用粘贴会话', 'btn-ghost btn-sm', () => {
            method = 'cookie';
            renderForm();
          }));
          stage.appendChild(verifyBar);
          smsSessionHost.appendChild(stage);
        }

        // 2) 图形验证码（部分平台发短信前要求输入图片字符）
        if (st === 'manual_captcha') {
          if (s.image_b64) {
            const img = el('img', 'captcha-img');
            img.src = `data:image/png;base64,${s.image_b64}`;
            img.alt = '图形验证码';
            smsSessionHost.appendChild(img);
          }
          const capInp = el('input', 'input mono');
          capInp.placeholder = '输入图中字符验证码';
          capInp.value = draftCapCode;
          capInp.addEventListener('input', () => { draftCapCode = capInp.value; });
          const capBtn = btn('提交图形码并发送短信', 'btn-primary btn-sm', async () => {
            errBox.hidden = true;
            if (!capInp.value.trim()) {
              errBox.textContent = '请输入图形验证码。';
              errBox.hidden = false;
              return;
            }
            capBtn.disabled = true;
            try {
              const next = await client.submitCaptchaCode(sid, capInp.value.trim());
              draftCapCode = '';
              renderSmsState(next);
            } catch (e) {
              errBox.textContent = e.message || '提交图形码失败';
              errBox.hidden = false;
            } finally {
              capBtn.disabled = false;
            }
          });
          const capRow = el('div', 'sms-code-row');
          append(capRow, capInp, capBtn);
          smsSessionHost.appendChild(capRow);
        }

        // 3) 短信验证码输入与提交（manual_sms 或验证通过后随时可填）
        if (st === 'manual_sms' || st === 'manual_verify') {
          const smsInp = el('input', 'input mono');
          smsInp.placeholder = '输入手机收到的短信验证码';
          smsInp.inputMode = 'numeric';
          smsInp.autocomplete = 'one-time-code';
          smsInp.value = draftSmsCode;
          smsInp.addEventListener('input', () => { draftSmsCode = smsInp.value; });

          const submitSmsBtn = btn('验证并登录', 'btn-primary btn-block', async () => {
            errBox.hidden = true;
            const code = smsInp.value.trim();
            if (!code) {
              errBox.textContent = '请填写手机收到的短信验证码。';
              errBox.hidden = false;
              return;
            }
            submitSmsBtn.disabled = true;
            submitSmsBtn.textContent = '正在验证登录…';
            try {
              const next = await client.submitCaptchaSms(sid, { action: 'code', code });
              renderSmsState(next);
            } catch (e) {
              errBox.textContent = e.message || '短信验证码提交失败';
              errBox.hidden = false;
            } finally {
              submitSmsBtn.disabled = false;
              submitSmsBtn.textContent = '验证并登录';
            }
          });
          smsInp.addEventListener('keydown', (ev) => {
            if (ev.key === 'Enter') { ev.preventDefault(); submitSmsBtn.click(); }
          });

          smsSessionHost.appendChild(field('短信验证码', smsInp));
          smsSessionHost.appendChild(submitSmsBtn);
        }

        const cancelRow = el('div', 'row');
        cancelRow.appendChild(btn('取消本次登录', 'btn-ghost btn-sm', () => {
          releaseLoginSession();
          clear(smsSessionHost);
          draftSmsCode = '';
          draftCapCode = '';
          lastSmsSig = '';
          cooldownLeft = 0;
          updateSendBtn();
        }));
        smsSessionHost.appendChild(cancelRow);
      }

      sendBtn.addEventListener('click', async () => {
        errBox.hidden = true;
        const phone = userInput.value.trim();
        if (!phone) {
          errBox.textContent = '请填写绑定手机号。';
          errBox.hidden = false;
          return;
        }
        sendBtn.disabled = true;
        sendBtn.textContent = activeLoginSid ? '正在重新发送短信…' : '正在打开登录页并请求短信…';
        if (!activeLoginSid) {
          clear(smsSessionHost);
          smsSessionHost.appendChild(el('div', 'alert', '正在打开平台短信登录页并触发发送（约 5~15 秒）…'));
        }
        try {
          let snap;
          if (activeLoginSid) {
            snap = await client.submitCaptchaSms(activeLoginSid, { action: 'send' });
          } else {
            snap = await client.startSmsLogin(currentPlat, phone);
            activeLoginSid = snap.session_id || '';
          }
          lastSmsSig = '';
          renderSmsState(snap);
          if (activeLoginSid && !pollTimer && snap.state !== 'done' && snap.state !== 'failed') {
            pollTimer = setInterval(() => {
              if (!activeLoginSid) { stopTimers(); return; }
              client.pollCaptchaLogin(activeLoginSid, { refresh: true })
                .then(renderSmsState)
                .catch(() => {});
            }, 2500);
          }
        } catch (e) {
          if (!activeLoginSid) { clear(smsSessionHost); }
          errBox.textContent = e.message || '请求发送短信验证码失败';
          errBox.hidden = false;
          updateSendBtn();
        }
      });

      formHost.appendChild(sendBtn);
      formHost.appendChild(smsSessionHost);
      return;
    }

    if (method === 'cookie') {
      const infoHost = el('div', 'small muted');
      client.sessionLoginInfo(currentPlat).then((info) => {
        if (!info) { return; }
        clear(infoHost);
        if (info.login_url) {
          const link = el('a', 'text-link', `打开 ${info.login_url} 登录`);
          link.href = info.login_url;
          link.target = '_blank';
          link.rel = 'noreferrer';
          append(infoHost, link, info.hint ? ` · ${info.hint}` : '');
        } else if (info.hint) {
          infoHost.textContent = info.hint;
        }
      });
      formHost.appendChild(infoHost);

      if (!isRelogin) {
        formHost.appendChild(field('账号备注', labelInput, '例如：张三 / 小号（方便多账号区分）'));
        formHost.appendChild(field('平台用户名 / 标识', userInput, '用于区分同一平台下的不同账号（填手机号或学号）'));
      }

      const cookieInput = el('textarea', 'textarea mono');
      cookieInput.placeholder = '粘贴浏览器 DevTools → Network 中任意请求的 Cookie 整行（或整条 curl）…';
      formHost.appendChild(field('浏览器 Cookie', cookieInput));
      formHost.appendChild(errBox);

      const submitBtn = btn('导入会话并保存', 'btn-primary btn-block', async () => {
        errBox.hidden = true;
        if (!isRelogin && !userInput.value.trim()) {
          errBox.textContent = '请填写平台用户名或标识（用于与已有账号隔离保存）。';
          errBox.hidden = false;
          return;
        }
        if (!cookieInput.value.trim()) {
          errBox.textContent = '请粘贴浏览器 Cookie 内容。';
          errBox.hidden = false;
          return;
        }
        submitBtn.disabled = true;
        submitBtn.textContent = '验证会话中…';
        try {
          if (isRelogin) {
            await client.reloginAccount(reloginAccount, { method: 'cookie', cookieText: cookieInput.value.trim() });
          } else {
            await client.addAccount({
              platform: currentPlat,
              method: 'cookie',
              label: labelInput.value.trim(),
              username: userInput.value.trim(),
              cookieText: cookieInput.value.trim(),
            });
          }
          toast('会话导入成功', 'ok');
          closeDrawer();
          if (onSuccess) { onSuccess(currentPlat); }
        } catch (e) {
          errBox.textContent = e.message || '会话导入失败';
          errBox.hidden = false;
        } finally {
          submitBtn.disabled = false;
          submitBtn.textContent = '导入会话并保存';
        }
      });
      formHost.appendChild(submitBtn);
      return;
    }

    // 滑块 / 验证码交互登录
    if (!isRelogin) { formHost.appendChild(field('账号备注', labelInput, '例如：张三 / 小号（可留空）')); }
    formHost.appendChild(field('平台用户名', userInput));
    formHost.appendChild(field('平台密码', passInput));
    formHost.appendChild(errBox);

    const sessionHost = el('div', 'stack-sm');
    const isSlider = currentPlat === 'unipus' || currentPlat === 'itest';

    const startBtn = btn(isSlider ? '启动极验滑块自动登录' : '启动验证码登录', 'btn-primary btn-block', async () => {
      errBox.hidden = true;
      if (!userInput.value.trim() || !passInput.value) {
        errBox.textContent = '请填写用户名和密码。';
        errBox.hidden = false;
        return;
      }
      startBtn.disabled = true;
      clear(sessionHost);
      sessionHost.appendChild(el('div', 'alert', isSlider ? '正在自动求解极验滑块（约 10~30 秒）…' : '正在打开登录页并尝试自动识别图片验证码…'));
      try {
        if (isSlider) {
          const snap = await client.startAutoLogin(currentPlat, userInput.value.trim(), passInput.value, labelInput.value.trim());
          const sid = snap.session_id;
          const renderAuto = (s) => {
            clear(sessionHost);
            sessionHost.appendChild(el('div', `alert ${s.state === 'done' ? 'alert-ok' : (s.state === 'failed' ? 'alert-danger' : '')}`,
              `[${s.state}] ${s.message || ''}`));
            if (s.state === 'done') {
              stopTimers();
              toast('滑块自动登录成功', 'ok');
              closeDrawer();
              if (onSuccess) { onSuccess(currentPlat); }
            } else if (s.state === 'failed') {
              stopTimers();
              startBtn.disabled = false;
            }
          };
          renderAuto(snap);
          if (snap.state !== 'done' && snap.state !== 'failed') {
            pollTimer = setInterval(() => {
              client.pollAutoLogin(sid).then(renderAuto).catch(() => { stopTimers(); startBtn.disabled = false; });
            }, 1500);
          }
        } else {
          const snap = await client.startCaptchaLogin(currentPlat, userInput.value.trim(), passInput.value);
          let sid = snap.session_id;
          activeLoginSid = sid;
          let lastCapSig = '';
          const renderCap = (s) => {
            if (!s) { return; }
            sid = s.session_id || sid;
            activeLoginSid = sid;
            const sig = `${s.state || ''}|${s.message || ''}|${s.image_b64 || ''}`;
            if (sig === lastCapSig) { return; }
            lastCapSig = sig;
            clear(sessionHost);
            sessionHost.appendChild(el('div', `alert ${s.state === 'done' ? 'alert-ok' : (s.state === 'failed' ? 'alert-danger' : '')}`,
              `[${s.state}] ${s.message || ''}`));
            if (s.state === 'done') {
              stopTimers();
              sessionHost.appendChild(btn('保存登录态到账号', 'btn-primary btn-block', async () => {
                await client.finishCaptchaLogin(sid, {
                  accountId: reloginAccount?.id,
                  label: labelInput.value.trim(),
                  username: userInput.value.trim(),
                });
                activeLoginSid = '';
                toast('登录态已保存', 'ok');
                closeDrawer();
                if (onSuccess) { onSuccess(currentPlat); }
              }));
              return;
            }
            if (s.state === 'failed' || s.state === 'cancelled') {
              stopTimers();
              activeLoginSid = '';
              startBtn.disabled = false;
              return;
            }
            if (s.image_b64) {
              const img = el('img', 'captcha-img');
              img.src = `data:image/png;base64,${s.image_b64}`;
              img.alt = '验证码';
              sessionHost.appendChild(img);
            }
            const codeInp = el('input', 'input mono');
            codeInp.placeholder = '输入图片验证码';
            const smsInp = el('input', 'input mono');
            smsInp.placeholder = '短信验证码（如需）';
            sessionHost.appendChild(codeInp);
            sessionHost.appendChild(smsInp);
            const row = el('div', 'row');
            row.appendChild(btn('提交验证码', 'btn-primary btn-sm', () => client.submitCaptchaCode(sid, codeInp.value).then(renderCap)));
            row.appendChild(btn('发短信码', 'btn-sm', () => client.submitCaptchaSms(sid, { action: 'send' }).then(renderCap)));
            row.appendChild(btn('提交短信', 'btn-sm', () => client.submitCaptchaSms(sid, { action: 'code', code: smsInp.value }).then(renderCap)));
            row.appendChild(btn('取消', 'btn-ghost btn-sm', () => { releaseLoginSession(); clear(sessionHost); startBtn.disabled = false; }));
            sessionHost.appendChild(row);
          };
          renderCap(snap);
          if (snap.state !== 'done' && snap.state !== 'failed') {
            pollTimer = setInterval(() => {
              client.pollCaptchaLogin(sid).then(renderCap).catch(() => stopTimers());
            }, 1500);
          }
        }
      } catch (e) {
        clear(sessionHost);
        errBox.textContent = e.message || '启动失败';
        errBox.hidden = false;
        startBtn.disabled = false;
      }
    });
    formHost.appendChild(startBtn);
    formHost.appendChild(sessionHost);
  }

  renderForm();
  container.appendChild(formHost);

  openDrawer({
    eyebrow: '智能登录向导',
    title: isRelogin ? '重新登录账号' : '绑定平台账号',
    sub: isRelogin ? `${reloginAccount.platform} · ${reloginAccount.username}` : '自动按平台匹配密码、短信验证码或会话登录',
    body: container,
    onClose: releaseLoginSession,
  });
}
