/* 希沃品课（pinco）动态前端工作区模块：计划 → 复核 → 提交 */

import {
  el, clear, append, btn, safeActionBtn, pill, statusDot,
  card, emptyState, skeleton, toast, openDrawer, closeDrawer,
} from '../components.js?v=25';

export function openPincoPlanDrawer({ client, course = '', onRefresh }) {
  const body = el('div', 'stack-md');
  const host = el('div', 'stack-sm');
  body.appendChild(host);

  async function loadPlan() {
    clear(host);
    host.appendChild(skeleton(4));
    try {
      const env = await client.pincoPlan(course);
      clear(host);
      const counts = env.counts || {};
      const digest = String(env.digest || '');

      const pills = el('div', 'row');
      pills.appendChild(pill(`共 ${counts.total ?? (env.rows || []).length} 项`));
      pills.appendChild(pill(`可提交 ${counts.planned || 0}`, 'ok'));
      if (counts.needs_human) { pills.appendChild(pill(`需人工 ${counts.needs_human}`, 'warn')); }
      if (digest) { pills.appendChild(pill(`摘要 ${digest.slice(0, 14)}…`)); }
      host.appendChild(pills);

      if (env.human_reasons && env.human_reasons.length) {
        const ul = el('ul', 'bullet-list');
        env.human_reasons.forEach((r) => ul.appendChild(el('li', '', String(r))));
        host.appendChild(card('需人工介入原因', ul));
      }

      const list = el('div', 'list');
      const rows = env.rows || [];
      if (!rows.length) {
        list.appendChild(emptyState('✓', '计划里没有待提交作业', '指定课程下没有符合条件的作业。'));
      } else {
        for (const r of rows) {
          const item = el('div', 'list-row');
          const ok = r.state === 'planned';
          item.appendChild(statusDot(ok ? 'ok' : (r.state === 'needs_human' ? 'warn' : 'danger')));
          const main = el('div', 'list-main');
          const tl = el('div', 'list-title-line');
          tl.appendChild(el('span', 'list-title', r.title || r.assignment_id));
          tl.appendChild(pill(r.state_label || r.state, ok ? 'ok' : 'warn'));
          const meta = el('div', 'list-meta');
          if (r.course) { meta.appendChild(el('span', '', r.course)); }
          meta.appendChild(el('span', '', `${r.question_count || 0} 题`));
          if (r.reason) { meta.appendChild(el('span', '', r.reason)); }
          append(main, tl, meta);

          const side = el('div', 'list-side');
          if (ok && digest) {
            side.appendChild(safeActionBtn('复核并提交', '确认提交', 'btn-primary btn-sm', async () => {
              const res = await client.pincoSubmitReviewed(r.assignment_id, digest, course);
              toast(res.submitted ? '品课提交并回读校验完成' : '已返回提交结果', res.submitted ? 'ok' : '');
              if (onRefresh) { onRefresh(); }
              loadPlan();
            }));
          } else {
            side.appendChild(el('span', 'small muted', r.state === 'needs_human' ? '需人工处理' : '不可提交'));
          }
          append(item, main, side);
          list.appendChild(item);
        }
      }
      host.appendChild(card('逐项复核（提交会校验摘要一致性）', list, { flush: true }));
    } catch (e) {
      clear(host);
      host.appendChild(el('div', 'alert alert-danger', e.message || '生成计划失败'));
    }
  }

  const foot = el('div', 'row-between btn-block');
  foot.appendChild(btn('重新生成计划', 'btn-soft btn-sm', loadPlan));
  foot.appendChild(btn('关闭', 'btn-sm', closeDrawer));

  openDrawer({
    eyebrow: '希沃品课 · 计划复核提交',
    title: '提交计划（人工复核）',
    sub: course ? `课程筛选：${course}` : '全部课程',
    body,
    foot,
  });
  loadPlan();
}

export default { openPincoPlanDrawer };
