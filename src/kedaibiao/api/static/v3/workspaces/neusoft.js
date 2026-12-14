/* 东软智慧教育（neusoft）动态前端工作区模块：课程资源刷进度 */

import {
  el, clear, btn, safeActionBtn, skeleton, field, renderEnvelope,
  toast, openDrawer, closeDrawer,
} from '../components.js?v=25';

export function openNeusoftStudyDrawer({ client, platLabel, course }) {
  const limitInp = el('input', 'input mono'); limitInp.type = 'number'; limitInp.value = '5'; limitInp.min = '0';
  const resultHost = el('div', 'stack-sm');
  const body = el('div', 'stack-md');
  body.appendChild(el('div', 'alert', '调用东软 study 动作刷视频/文档资源，完成后回读 studyStatus 确认。'));
  body.appendChild(field('本次最多刷几个资源（0 = 不限）', limitInp, '建议先 3~5 个试水'));
  body.appendChild(resultHost);

  const foot = el('div', 'row-between btn-block');
  foot.appendChild(btn('关闭', 'btn-sm', closeDrawer));
  foot.appendChild(safeActionBtn('开始刷资源', '确认开始', 'btn-primary btn-sm', async () => {
    clear(resultHost);
    resultHost.appendChild(skeleton(3));
    try {
      const env = await client.runStudyAction('neusoft', {
        course: course.id || course.name,
        limit: Number(limitInp.value) || 0,
      });
      clear(resultHost);
      resultHost.appendChild(el('div', 'alert alert-ok', '刷课执行完成'));
      resultHost.appendChild(renderEnvelope(env));
      toast('东软刷资源完成', 'ok');
    } catch (e) {
      clear(resultHost);
      resultHost.appendChild(el('div', 'alert alert-danger', e.message || '执行失败'));
    }
  }));

  openDrawer({
    eyebrow: `${platLabel} · 刷课程资源`,
    title: course.name,
    sub: `课程号：${course.id || course.name}`,
    body,
    foot,
  });
}

export default { openNeusoftStudyDrawer };
