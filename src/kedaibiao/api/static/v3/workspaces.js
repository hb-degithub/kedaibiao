/* 通用工作区抽屉聚合与兼容重导出
 *
 * 6 大平台专属交互面板已全部拆分至 workspaces/<platform>.js 按需动态加载：
 *   - U校园（workspaces/unipus.js）
 *   - 批改网（workspaces/pigai.js）
 *   - 超星学习通（workspaces/chaoxing.js）
 *   - iTEST（workspaces/itest.js）
 *   - 东软智慧教育（workspaces/neusoft.js）
 *   - 希沃品课（workspaces/pinco.js）
 * 本文件仅保留跨平台通用抽屉与兼容导出。
 */

import {
  el, clear, append, btn, safeActionBtn,
  skeleton, field, renderEnvelope,
  logView, toast, openDrawer, closeDrawer, createPlanEditor,
} from './components.js?v=25';

export { openUnipusBrushDrawer, openUnipusAccountPendingDrawer } from './workspaces/unipus.js?v=27';
export { openPigaiDrawer, openPigaiLookupDrawer } from './workspaces/pigai.js?v=27';
export { openChaoxingDrawer } from './workspaces/chaoxing.js?v=29';
export { openItestAutoDrawer } from './workspaces/itest.js?v=28';
export { openNeusoftStudyDrawer } from './workspaces/neusoft.js?v=29';
export { openPincoPlanDrawer } from './workspaces/pinco.js?v=29';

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
