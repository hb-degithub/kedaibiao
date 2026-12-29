/* 问卷星（wjx）独立工作区：读取题目结构 → AI 多题型作答 → 人工补答与接管 → 干跑/提交 */

import {
  el, clear, append, btn, safeActionBtn, pill, card, emptyState, field,
  logView, renderLogsInto, toast,
} from '../components.js?v=25';

const wjxState = {
  url: '',
  mode: 'survey',
  instruction: '',
  cookie: '',
  preferBrowser: false,
  survey: null,
  plan: null,
  answers: {},      // qid -> typed answer
  otherTexts: {},   // qid -> other text
  filterHumanOnly: false,
  jobId: '',
};

let wjxPollTimer = null;

function stopWjxPoll() {
  if (wjxPollTimer) {
    clearInterval(wjxPollTimer);
    wjxPollTimer = null;
  }
}

function summarizeLocalState() {
  const qs = (wjxState.survey && wjxState.survey.questions) || [];
  const planMap = {};
  for (const it of ((wjxState.plan && wjxState.plan.items) || [])) {
    planMap[it.qid] = it;
  }
  let answered = 0;
  let needFill = 0;
  let pageManual = 0;
  for (const q of qs) {
    if (q.page_manual) {
      pageManual += 1;
      continue;
    }
    const v = wjxState.answers[q.qid];
    const hasVal = !(v === undefined || v === null || v === '' || (Array.isArray(v) && !v.length) || (typeof v === 'object' && !Array.isArray(v) && !Object.keys(v).length));
    const pItem = planMap[q.qid];
    if (hasVal && !(pItem && pItem.needs_human && pItem.source !== 'human')) {
      answered += 1;
    } else if (q.required || (pItem && pItem.needs_human)) {
      needFill += 1;
    }
  }
  return { total: qs.length, answered, needFill, pageManual, planMap };
}

function renderQuestionInput(q, onChange) {
  const wrap = el('div', 'stack-xs');
  const cur = wjxState.answers[q.qid];

  if (q.page_manual) {
    wrap.appendChild(el(
      'div',
      'alert alert-warn',
      `⚠ ${q.human_reason || '该题型需由用户亲自在页面完成'}。填表时会自动跳过并在实时画面中暂停交给你手动处理。`,
    ));
    return wrap;
  }

  if (q.kind === 'single' || q.kind === 'scale' || q.kind === 'select') {
    const sel = el('select', 'select select-sm');
    sel.appendChild(el('option', '', '— 请选择 —')).value = '';
    for (const o of (q.options || [])) {
      const opt = el('option', '', `${o.index}. ${o.label}`);
      opt.value = String(o.index);
      if (Number(cur) === Number(o.index)) { opt.selected = true; }
      sel.appendChild(opt);
    }
    sel.addEventListener('change', () => {
      wjxState.answers[q.qid] = sel.value ? Number(sel.value) : null;
      onChange();
    });
    if (q.kind === 'scale' && (q.scale_min_label || q.scale_max_label)) {
      wrap.appendChild(el('div', 'small muted', `量表范围：${q.scale_min_label || '低'} ↔ ${q.scale_max_label || '高'}`));
    }
    wrap.appendChild(sel);

    if ((q.options || []).some((o) => o.has_other_input)) {
      const otherInp = el('input', 'input');
      otherInp.placeholder = '若选择了「其他」项，可在此填写补充说明';
      otherInp.value = wjxState.otherTexts[q.qid] || '';
      otherInp.addEventListener('input', () => { wjxState.otherTexts[q.qid] = otherInp.value; });
      wrap.appendChild(otherInp);
    }
    return wrap;
  }

  if (q.kind === 'multiple') {
    const chosen = new Set(Array.isArray(cur) ? cur.map(Number) : []);
    const hints = [];
    if (q.min_choices != null) { hints.push(`至少选 ${q.min_choices} 项`); }
    if (q.max_choices != null) { hints.push(`最多选 ${q.max_choices} 项`); }
    if (hints.length) { wrap.appendChild(el('div', 'small muted', hints.join(' · '))); }
    const grid = el('div', 'stack-xs');
    for (const o of (q.options || [])) {
      const row = el('label', 'row');
      const cb = el('input', '');
      cb.type = 'checkbox';
      cb.checked = chosen.has(Number(o.index));
      cb.addEventListener('change', () => {
        if (cb.checked) { chosen.add(Number(o.index)); } else { chosen.delete(Number(o.index)); }
        wjxState.answers[q.qid] = Array.from(chosen).sort((a, b) => a - b);
        onChange();
      });
      append(row, cb, el('span', '', `${o.index}. ${o.label}`));
      grid.appendChild(row);
    }
    wrap.appendChild(grid);
    if ((q.options || []).some((o) => o.has_other_input)) {
      const otherInp = el('input', 'input');
      otherInp.placeholder = '若勾选了「其他」项，可在此填写补充说明';
      otherInp.value = wjxState.otherTexts[q.qid] || '';
      otherInp.addEventListener('input', () => { wjxState.otherTexts[q.qid] = otherInp.value; });
      wrap.appendChild(otherInp);
    }
    return wrap;
  }

  if (q.kind === 'text' || q.kind === 'textarea') {
    const isArea = q.kind === 'textarea';
    const inp = el(isArea ? 'textarea' : 'input', isArea ? 'textarea' : 'input');
    inp.placeholder = q.needs_human ? '请由用户本人填写此项' : '输入填空 / 简答内容';
    inp.value = cur != null ? String(cur) : '';
    inp.addEventListener('input', () => {
      wjxState.answers[q.qid] = inp.value;
      onChange();
    });
    wrap.appendChild(inp);
    return wrap;
  }

  if (q.kind === 'multi_fill') {
    const blanks = q.blanks && q.blanks.length ? q.blanks : ['第 1 空'];
    const vals = Array.isArray(cur) ? [...cur] : blanks.map(() => '');
    blanks.forEach((lbl, idx) => {
      const inp = el('input', 'input');
      inp.placeholder = lbl;
      inp.value = vals[idx] != null ? String(vals[idx]) : '';
      inp.addEventListener('input', () => {
        vals[idx] = inp.value;
        wjxState.answers[q.qid] = [...vals];
        onChange();
      });
      wrap.appendChild(field(lbl, inp));
    });
    return wrap;
  }

  if (q.kind === 'matrix_single' || q.kind === 'matrix_multi') {
    const isMulti = q.kind === 'matrix_multi';
    const mapVal = (cur && typeof cur === 'object' && !Array.isArray(cur)) ? { ...cur } : {};
    for (const r of (q.matrix_rows || [])) {
      const rowKey = String(r.index);
      if (!isMulti) {
        const sel = el('select', 'select select-sm');
        sel.appendChild(el('option', '', '— 请选择 —')).value = '';
        for (const o of (q.options || [])) {
          const opt = el('option', '', `${o.index}. ${o.label}`);
          opt.value = String(o.index);
          if (Number(mapVal[rowKey]) === Number(o.index)) { opt.selected = true; }
          sel.appendChild(opt);
        }
        sel.addEventListener('change', () => {
          if (sel.value) { mapVal[rowKey] = Number(sel.value); } else { delete mapVal[rowKey]; }
          wjxState.answers[q.qid] = { ...mapVal };
          onChange();
        });
        wrap.appendChild(field(`${r.index}. ${r.label}`, sel));
      } else {
        const rowChosen = new Set(Array.isArray(mapVal[rowKey]) ? mapVal[rowKey].map(Number) : []);
        const rowBox = el('div', 'row');
        for (const o of (q.options || [])) {
          const lb = el('label', 'row');
          const cb = el('input', '');
          cb.type = 'checkbox';
          cb.checked = rowChosen.has(Number(o.index));
          cb.addEventListener('change', () => {
            if (cb.checked) { rowChosen.add(Number(o.index)); } else { rowChosen.delete(Number(o.index)); }
            mapVal[rowKey] = Array.from(rowChosen).sort((a, b) => a - b);
            wjxState.answers[q.qid] = { ...mapVal };
            onChange();
          });
          append(lb, cb, el('span', 'small', `${o.index}. ${o.label}`));
          rowBox.appendChild(lb);
        }
        wrap.appendChild(field(`${r.index}. ${r.label}`, rowBox));
      }
    }
    return wrap;
  }

  if (q.kind === 'slider') {
    const lo = q.min_value != null ? q.min_value : 0;
    const hi = q.max_value != null ? q.max_value : 100;
    const step = q.step || 1;
    const valNode = el('span', 'mono small', cur != null ? String(cur) : '未设置');
    const rng = el('input', 'input');
    rng.type = 'range';
    rng.min = String(lo);
    rng.max = String(hi);
    rng.step = String(step);
    rng.value = cur != null ? String(cur) : String(Math.round((lo + hi) / 2));
    rng.addEventListener('input', () => {
      wjxState.answers[q.qid] = Number(rng.value);
      valNode.textContent = rng.value;
      onChange();
    });
    append(wrap, el('div', 'row-between', ''), rng);
    const header = wrap.firstChild;
    append(header, el('span', 'small muted', `范围 ${lo} ~ ${hi}`), valNode);
    return wrap;
  }

  if (q.kind === 'sort') {
    const hints = (q.options || []).map((o) => `${o.index}.${o.label}`).join(' / ');
    wrap.appendChild(el('div', 'small muted', `可排序项：${hints}`));
    const inp = el('input', 'input mono');
    inp.placeholder = `按优先级顺序输入序号，如 ${(q.options || []).map((o) => o.index).join(',')}`;
    inp.value = Array.isArray(cur) ? cur.join(',') : '';
    inp.addEventListener('input', () => {
      const nums = inp.value.split(/[,，、\s]+/).map((s) => Number(s.trim())).filter((n) => Number.isInteger(n) && n > 0);
      wjxState.answers[q.qid] = nums;
      onChange();
    });
    wrap.appendChild(inp);
    return wrap;
  }

  return wrap;
}

export function renderWjxView(root, { client, trackJob }) {
  stopWjxPoll();
  clear(root);

  const page = el('div', 'stack-lg');
  const head = el('div', 'page-head');
  const headLeft = el('div', '');
  append(
    headLeft,
    el('h1', 'page-title', '问卷星助手'),
    el('p', 'page-sub', '读取问卷题目结构 → 按题型智能作答 → 隐私题 / 上传 / 签名 / 低置信度题自动交给用户手动完成，默认干跑不提交。'),
  );
  head.appendChild(headLeft);
  page.appendChild(head);

  // 1) 输入卡片
  const formWrap = el('div', 'stack-md');
  const urlInp = el('input', 'input mono');
  urlInp.type = 'url';
  urlInp.placeholder = '粘贴问卷星链接，如 https://www.wjx.cn/vm/xxxx.aspx 或 https://ks.wjx.top/vj/xxxx.aspx';
  urlInp.value = wjxState.url;
  urlInp.addEventListener('input', () => { wjxState.url = urlInp.value; });

  const modeSel = el('select', 'select select-sm');
  modeSel.appendChild(el('option', '', '普通调查问卷（自然合理作答）')).value = 'survey';
  const examOpt = el('option', '', '考试 / 知识测验（严谨推理，低置信度交人工）');
  examOpt.value = 'exam';
  modeSel.appendChild(examOpt);
  modeSel.value = wjxState.mode;
  modeSel.addEventListener('change', () => { wjxState.mode = modeSel.value; });

  const prefInp = el('input', 'input');
  prefInp.placeholder = '可选：作答人设或偏好（如「大二工科学生、偏正向客观评价」）';
  prefInp.value = wjxState.instruction;
  prefInp.addEventListener('input', () => { wjxState.instruction = prefInp.value; });

  const cookieInp = el('input', 'input mono');
  cookieInp.placeholder = '可选：若问卷需要登录态或密码会话，可粘贴浏览器 Cookie';
  cookieInp.value = wjxState.cookie;
  cookieInp.addEventListener('input', () => { wjxState.cookie = cookieInp.value; });

  const browserCb = el('input', '');
  browserCb.type = 'checkbox';
  browserCb.checked = !!wjxState.preferBrowser;
  browserCb.addEventListener('change', () => { wjxState.preferBrowser = browserCb.checked; });
  const browserOpt = el('label', 'row small muted');
  append(browserOpt, browserCb, el('span', '', '强制用浏览器渲染读取（动态/加密问卷可勾选）'));

  const inspectBtn = btn('读取题目结构', 'btn-primary btn-sm', doInspect);
  const planBtn = btn('AI 智能作答', 'btn-soft btn-sm', doPlan);
  planBtn.disabled = !wjxState.survey || !(wjxState.survey.questions || []).length;

  const topActions = el('div', 'row-between');
  append(topActions, browserOpt, append(el('div', 'row'), inspectBtn, planBtn));

  append(
    formWrap,
    field('问卷星链接', urlInp),
    field('作答模式', modeSel),
    field('作答偏好（可选）', prefInp),
    field('会话 Cookie（可选）', cookieInp),
    topActions,
  );
  page.appendChild(card('第一步：读取问卷结构', formWrap));

  // 2) 题目与作答区
  const kpiHost = el('div', '');
  const listHost = el('div', 'stack-md');
  const jobHost = el('div', 'stack-md');
  append(page, kpiHost, listHost, jobHost);
  root.appendChild(page);

  function markManualSource(qid) {
    if (wjxState.plan && Array.isArray(wjxState.plan.items)) {
      const hit = wjxState.plan.items.find((x) => x.qid === qid);
      if (hit) {
        hit.source = 'human';
        hit.needs_human = false;
        hit.reason = '';
      }
    }
    paintSummaryBar();
  }

  function paintSummaryBar() {
    clear(kpiHost);
    if (!wjxState.survey) { return; }
    const s = summarizeLocalState();
    const grid = el('div', 'kpi-grid');
    [
      { label: '识别题目', value: String(s.total), sub: `${wjxState.survey.page_count || 1} 页 · ${wjxState.survey.source === 'browser' ? '浏览器读取' : 'HTTP 读取'}` },
      { label: '已作答', value: String(s.answered), sub: wjxState.plan?.model ? `模型 ${wjxState.plan.model}` : '含人工填写' },
      { label: '待用户填写', value: String(s.needFill), sub: '隐私 / 低置信度 / 未填必填项' },
      { label: '需页面手动完成', value: String(s.pageManual), sub: '上传 / 签名 / 定位等（画面接管）' },
    ].forEach((m) => {
      const c = el('div', 'kpi-card');
      append(c, el('div', 'kpi-label', m.label), el('div', 'kpi-value', m.value), el('div', 'kpi-sub', m.sub));
      grid.appendChild(c);
    });
    kpiHost.appendChild(grid);
  }

  function paintQuestions() {
    clear(listHost);
    paintSummaryBar();

    if (!wjxState.survey) {
      listHost.appendChild(emptyState('✎', '尚未读取问卷', '在上方粘贴问卷星链接并点击「读取题目结构」，支持单选、多选、量表、下拉、填空、矩阵、滑块、排序等题型。'));
      return;
    }

    if (wjxState.survey.blocked_reason) {
      listHost.appendChild(el('div', 'alert alert-danger', `无法读取问卷：${wjxState.survey.blocked_reason}`));
    }

    const qs = wjxState.survey.questions || [];
    if (!qs.length) {
      listHost.appendChild(emptyState('∅', '未解析到题目', '请勾选「强制用浏览器渲染读取」后重试，或确认问卷链接仍处于开放收集状态。'));
      return;
    }

    const { planMap } = summarizeLocalState();
    const toolbar = el('div', 'row-between');
    const filterRow = el('div', 'row');
    const allBtn = btn(`全部题目 (${qs.length})`, wjxState.filterHumanOnly ? 'btn-ghost btn-sm' : 'btn-soft btn-sm', () => {
      wjxState.filterHumanOnly = false;
      paintQuestions();
    });
    const humanQs = qs.filter((q) => {
      const p = planMap[q.qid];
      return q.page_manual || q.needs_human || (p && p.needs_human);
    });
    const humanBtn = btn(`仅看需用户处理 (${humanQs.length})`, wjxState.filterHumanOnly ? 'btn-primary btn-sm' : 'btn-ghost btn-sm', () => {
      wjxState.filterHumanOnly = true;
      paintQuestions();
    });
    append(filterRow, allBtn, humanBtn);

    const runActs = el('div', 'row');
    const dryBtn = btn('干跑填表（不提交）', 'btn-soft btn-sm', () => startFillJob(false));
    const submitBtn = safeActionBtn('填表并提交', '确认提交答卷', 'btn-primary btn-sm', () => startFillJob(true));
    append(runActs, dryBtn, submitBtn);
    append(toolbar, filterRow, runActs);

    const body = el('div', 'stack-sm');
    if (wjxState.survey.description) {
      body.appendChild(el('div', 'small muted', wjxState.survey.description));
    }
    if (wjxState.plan && wjxState.plan.note) {
      body.appendChild(el('div', 'alert alert-ok', wjxState.plan.note));
    }
    body.appendChild(toolbar);

    const visible = wjxState.filterHumanOnly ? humanQs : qs;
    for (const q of visible) {
      const pItem = planMap[q.qid];
      const needsUser = q.page_manual || (pItem ? pItem.needs_human : q.needs_human);
      const box = el('div', `plan-card ${needsUser ? 'todo' : 'done'}`);
      const header = el('div', 'row-between');
      const leftTags = el('div', 'row');
      append(
        leftTags,
        el('strong', 'mono', `Q${q.topic}`),
        pill(q.kind_label || q.kind),
        q.required ? pill('必填', 'danger') : pill('选填'),
      );
      if (q.page > 1) { leftTags.appendChild(pill(`第 ${q.page} 页`)); }
      const rightTags = el('div', 'row');
      if (q.page_manual) {
        rightTags.appendChild(pill('需页面手动完成', 'warn'));
      } else if (needsUser) {
        rightTags.appendChild(pill('交给用户填写', 'warn'));
      } else if (pItem && pItem.source === 'llm') {
        rightTags.appendChild(pill(`AI 已答 ${Math.round((pItem.confidence || 0) * 100)}%`, 'ok'));
      } else if (wjxState.answers[q.qid] != null && wjxState.answers[q.qid] !== '') {
        rightTags.appendChild(pill('用户已填', 'ok'));
      }
      append(header, leftTags, rightTags);
      box.appendChild(header);
      box.appendChild(el('div', 'q-stem', q.title));

      // 展示题干/选项配图（通过本地安全代理 /api/wjx/image 加载，遵循严格 CSP）
      const qImgs = Array.isArray(q.images) ? q.images : [];
      if (qImgs.length) {
        const imgRow = el('div', 'row');
        for (const u of qImgs.slice(0, 6)) {
          const im = el('img', 'captcha-img');
          im.src = `/api/wjx/image?url=${encodeURIComponent(u)}`;
          im.alt = `第 ${q.topic} 题配图`;
          imgRow.appendChild(im);
        }
        box.appendChild(imgRow);
      }

      const reasonText = (pItem && pItem.reason) || q.human_reason || '';
      if (reasonText && !q.page_manual && needsUser) {
        box.appendChild(el('div', 'small muted', `提示：${reasonText}`));
      }

      box.appendChild(renderQuestionInput(q, () => markManualSource(q.qid)));
      body.appendChild(box);
    }

    listHost.appendChild(card(`第二步：审阅题目与作答 · ${wjxState.survey.title || '问卷'}`, body));
  }

  async function doInspect() {
    const url = (urlInp.value || '').trim();
    if (!url) { toast('请先输入问卷星链接', 'danger'); return; }
    inspectBtn.disabled = true;
    inspectBtn.textContent = '读取中…';
    try {
      const survey = await client.wjxInspect({
        url,
        cookie: wjxState.cookie,
        prefer_browser: wjxState.preferBrowser,
      });
      wjxState.url = survey.url || url;
      urlInp.value = wjxState.url;
      wjxState.survey = survey;
      wjxState.plan = null;
      wjxState.answers = {};
      wjxState.otherTexts = {};
      planBtn.disabled = !(survey.questions && survey.questions.length);
      toast(`已读取「${survey.title || '问卷'}」，共 ${(survey.questions || []).length} 题`, 'ok');
      paintQuestions();
    } catch (e) {
      toast((e && e.message) || '读取失败', 'danger');
    } finally {
      inspectBtn.disabled = false;
      inspectBtn.textContent = '读取题目结构';
    }
  }

  async function doPlan() {
    if (!wjxState.survey) { toast('请先读取题目结构', 'danger'); return; }
    planBtn.disabled = true;
    planBtn.textContent = 'AI 作答中…';
    try {
      const plan = await client.wjxPlan({
        survey: wjxState.survey,
        mode: wjxState.mode,
        instruction: wjxState.instruction,
      });
      wjxState.plan = plan;
      for (const it of (plan.items || [])) {
        if (!it.page_manual && it.answer !== null && it.answer !== undefined) {
          wjxState.answers[it.qid] = it.answer;
        }
        if (it.other_text) {
          wjxState.otherTexts[it.qid] = it.other_text;
        }
      }
      toast(plan.note || '已生成作答计划', 'ok');
      paintQuestions();
    } catch (e) {
      toast((e && e.message) || 'AI 作答失败', 'danger');
    } finally {
      planBtn.disabled = false;
      planBtn.textContent = 'AI 智能作答';
    }
  }

  async function startFillJob(confirm) {
    if (!wjxState.survey) { toast('请先读取问卷结构', 'danger'); return; }
    stopWjxPoll();
    try {
      const job = await client.wjxStartJob({
        url: wjxState.url,
        survey: wjxState.survey,
        answers: wjxState.answers,
        other_texts: wjxState.otherTexts,
        confirm: !!confirm,
        cookie: wjxState.cookie,
      });
      wjxState.jobId = job.job_id;
      if (trackJob) { trackJob(job); }
      renderJobPanel(job);
    } catch (e) {
      toast((e && e.message) || '启动填表任务失败', 'danger');
    }
  }

  function renderJobPanel(initialJob) {
    clear(jobHost);
    const panelBody = el('div', 'stack-md');
    const statusBanner = el('div', 'alert', initialJob.summary || '任务运行中…');
    const humanBox = el('div', 'stack-sm');
    humanBox.hidden = true;

    const liveWrap = el('div', 'stack-xs');
    liveWrap.hidden = true;
    const liveFrame = el('div', 'live-frame');
    const liveImg = el('img', 'live-img');
    liveImg.alt = '问卷星实时画面';
    liveImg.draggable = false;
    liveFrame.appendChild(liveImg);
    append(liveWrap, liveFrame, el('div', 'small muted', '可在画面上直接点击或拖动完成需要人工处理的题目 / 智能验证，完成后点下方「我已完成，继续」。'));

    let ptrChain = Promise.resolve();
    const refreshLiveSoon = () => {
      if (!wjxState.jobId || liveWrap.hidden) { return; }
      setTimeout(() => {
        if (wjxState.jobId && !liveWrap.hidden) {
          liveImg.src = `/api/wjx/live?job=${encodeURIComponent(wjxState.jobId)}&t=${Date.now()}`;
        }
      }, 280);
    };
    const sendPtr = (type, nx, ny) => {
      if (!wjxState.jobId) { return; }
      // 串行发送指针事件，防止 down/up 并发乱序导致点击失效
      ptrChain = ptrChain.then(() =>
        client.wjxPointer({ job: wjxState.jobId, type, nx, ny }).catch(() => {}),
      );
      if (type === 'up' || type === 'click') {
        ptrChain.then(refreshLiveSoon);
      }
    };
    let dragging = false;
    let lastMove = 0;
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
      const c = ptrCoords(ev);
      sendPtr('up', c ? c.nx : 0.5, c ? c.ny : 0.5);
    });

    const logBox = logView(initialJob.logs || []);
    const stopBtn = btn('停止任务', 'btn-danger-ghost btn-sm', async () => {
      if (!wjxState.jobId) { return; }
      await client.cancelJob(wjxState.jobId).catch((e) => toast((e && e.message) || '停止失败', 'danger'));
      toast('已发送停止请求');
    });

    append(panelBody, statusBanner, humanBox, liveWrap, logBox);
    jobHost.appendChild(card('第三步：填表执行与人工接管', panelBody, { aside: stopBtn }));

    const paintSnap = (snap) => {
      statusBanner.textContent = snap.summary || snap.status || '';
      statusBanner.className = `alert ${snap.status === 'succeeded' ? 'alert-ok' : (snap.status === 'failed' ? 'alert-danger' : 'alert-warn')}`;
      renderLogsInto(logBox, snap.logs || []);
      if (snap.has_live) {
        liveWrap.hidden = false;
        liveImg.src = `/api/wjx/live?job=${encodeURIComponent(wjxState.jobId)}&t=${Date.now()}`;
      } else {
        liveWrap.hidden = true;
      }
      if (snap.human) {
        if (humanBox.hidden) {
          clear(humanBox);
          humanBox.hidden = false;
          humanBox.appendChild(el('div', 'alert alert-warn', `⏸ ${snap.human}`));
          const contBtn = btn('我已完成，继续', 'btn-primary btn-sm', async () => {
            contBtn.disabled = true;
            try {
              await client.markJobHuman(wjxState.jobId);
              humanBox.hidden = true;
            } catch (e) {
              toast((e && e.message) || '继续失败', 'danger');
              contBtn.disabled = false;
            }
          });
          humanBox.appendChild(contBtn);
        }
      } else {
        humanBox.hidden = true;
      }
      if (snap.status !== 'running') {
        stopWjxPoll();
        stopBtn.hidden = true;
        liveWrap.hidden = true;
        humanBox.hidden = true;
      }
    };

    paintSnap(initialJob);
    if (initialJob.status === 'running') {
      wjxPollTimer = setInterval(async () => {
        try {
          const snap = await client.getJob(wjxState.jobId);
          paintSnap(snap);
        } catch { /* ignore transient */ }
      }, 1100);
    }
  }

  paintQuestions();
}

export default { renderWjxView };
