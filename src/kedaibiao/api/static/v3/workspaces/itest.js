/* iTEST（itest）动态前端工作区模块：一键自动化 + 人工补答 + 确认交卷 */

import {
  el, clear, append, btn, safeActionBtn, pill, card, field, renderTable,
  logView, renderLogsInto, toast, openDrawer, closeDrawer,
} from '../components.js?v=25';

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

export default { openItestAutoDrawer };
