/* 超星学习通（chaoxing）动态前端工作区模块：实时画面答题窗口 + 滑块人工/自动过验 */

import {
  el, clear, append, btn, safeActionBtn, card, skeleton, field, kvList, renderTable,
  logView, renderLogsInto, toast, openDrawer, closeDrawer,
} from '../components.js?v=25';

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
    const rem = m.attempts_unlimited ? '不限' : (m.attempts_remaining != null ? `剩 ${m.attempts_remaining} 次` : (m.attempts_note || m.attempts_text || '—'));
    const scoreVal = m.score_text || m.score_note || item.score || '';
    const rows = [
      ['开始时间', m.start_text || '—'],
      ['截止时间', m.end_text || item.deadline || '—'],
      ['考试时长', m.duration_text || '—'],
      ['剩余次数', rem],
    ];
    if (scoreVal) { rows.push(['当前成绩', scoreVal]); }
    if (m.submit_time) { rows.push(['最近提交', m.submit_time]); }
    metaHost.appendChild(kvList(rows));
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

export default { openChaoxingDrawer };
