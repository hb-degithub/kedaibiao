/* 设置 → 模块热插拔管理面板 */

import {
  el, clear, append, btn, pill, statusDot, card, emptyState, kvList, toast,
} from './components.js?v=25';
import { syncModuleMeta } from './workspaces/registry.js?v=27';

const STATE_META = {
  active: { label: '运行中', tone: 'ok' },
  reloading: { label: '重载中', tone: 'warn' },
  draining: { label: '排水中', tone: 'warn' },
  disabled: { label: '已禁用', tone: '' },
  error: { label: '加载失败', tone: 'danger' },
  unloaded: { label: '未加载', tone: '' },
};

const KIND_LABELS = {
  platform: '平台适配器',
  answerer: '答题器',
  notifier: '通知渠道',
  scheduler: '定时调度',
};

export async function renderModulesPanel({ host, client, isSuper, onRefresh }) {
  const data = await client.getModules();
  clear(host);

  const modules = (data && data.modules) || [];
  syncModuleMeta(modules);
  const watcher = (data && data.watcher) || {};
  const hotplug = (data && data.hotplug) || {};
  const runningWorkers = Number((data && data.running_worker_count) || 0);

  // 顶部运行概览与自动监听开关
  const summaryGrid = kvList([
    ['Worker 隔离模式', hotplug.worker_mode === 'subprocess' ? '独立子进程 (subprocess)' : '进程内兼容 (in_process)'],
    ['主控退出保留任务', hotplug.detach_jobs_on_exit !== false ? '是（重启自动重连）' : '否（退出时停止）'],
    ['运行中隔离 Worker', `${runningWorkers} 个`],
    ['文件自动监听', watcher.running ? `运行中（${watcher.watched_files || 0} 文件 · 防抖 ${watcher.debounce_ms || 400}ms）` : '已关闭'],
  ]);

  const topWrap = el('div', 'stack-md');
  topWrap.appendChild(summaryGrid);

  const topActs = el('div', 'row');
  if (isSuper) {
    const watchOn = !!watcher.enabled;
    topActs.appendChild(btn(
      watchOn ? '关闭自动监听热重载' : '开启自动监听热重载',
      watchOn ? 'btn-soft btn-sm' : 'btn-primary btn-sm',
      async () => {
        try {
          await client.setModuleWatcher({ enabled: !watchOn });
          toast(!watchOn ? '已开启文件变更自动热重载' : '已关闭文件自动监听', 'ok');
          if (onRefresh) { onRefresh(); }
        } catch (e) {
          toast((e && e.message) || '切换监听失败', 'danger');
        }
      },
    ));
  } else {
    topActs.appendChild(el('span', 'small muted', '当前为只读视图；热重载、禁用与启用操作需超级管理员权限。'));
  }
  topActs.appendChild(btn('刷新状态', 'btn-ghost btn-sm', () => {
    if (onRefresh) { onRefresh(); }
  }));
  topWrap.appendChild(topActs);

  host.appendChild(card('热插拔引擎与隔离状态', topWrap, {
    aside: pill(`${modules.length} 个模块`, 'accent'),
  }));

  const groups = [
    ['平台模块', modules.filter((m) => m.kind === 'platform')],
    ['核心通用能力模块（答题器 / 通知 / 调度）', modules.filter((m) => m.kind !== 'platform')],
  ];

  for (const [title, items] of groups) {
    const list = el('div', 'list');
    if (!items.length) {
      list.appendChild(emptyState('🧩', '暂无模块', '没有发现属于该分组的模块。'));
      host.appendChild(card(title, list, { flush: true }));
      continue;
    }

    for (const m of items) {
      const meta = STATE_META[m.state] || { label: m.state || '未知', tone: '' };
      const row = el('div', 'list-row');
      row.appendChild(statusDot(meta.tone));

      const main = el('div', 'list-main');
      const tl = el('div', 'list-title-line');
      tl.appendChild(el('span', 'list-title', m.display_name || m.id));
      tl.appendChild(el('span', 'small muted mono', m.id));
      tl.appendChild(pill(KIND_LABELS[m.kind] || m.kind));
      tl.appendChild(pill(meta.label, meta.tone));
      if (m.generation > 0) {
        tl.appendChild(pill(`v${m.generation} · ${m.version_hash || '—'}`, 'mono'));
      }
      if (m.ui_version && m.ui_version !== 'missing') {
        tl.appendChild(pill(`UI ${m.ui_version}`, 'mono'));
      }
      main.appendChild(tl);

      const info = el('div', 'list-meta');
      info.appendChild(el('span', '', `同步在途: ${m.in_flight_sync || 0}`));
      info.appendChild(el('span', '', `后台任务: ${m.active_job_count || 0}`));
      const genJobs = m.active_jobs || {};
      const genSummary = Object.entries(genJobs)
        .map(([g, cnt]) => `v${g}×${cnt}`)
        .join(' / ');
      if (genSummary) {
        info.appendChild(el('span', 'mono', `代次分布: ${genSummary}`));
      }
      if (m.loaded_at) {
        info.appendChild(el('span', '', `加载时间: ${m.loaded_at}`));
      }
      main.appendChild(info);

      if (m.last_error) {
        const errBox = el('details', 'details-box');
        errBox.appendChild(el('summary', '', '最近一次重载失败（已保留旧代次继续服务）'));
        const pre = el('pre', 'small mono', m.last_error);
        errBox.appendChild(pre);
        main.appendChild(errBox);
      }

      const side = el('div', 'list-side');
      if (isSuper) {
        side.appendChild(btn('热重载', 'btn-soft btn-sm', async () => {
          try {
            const res = await client.reloadModule(m.id);
            if (res && res.ok) {
              toast(`${m.display_name || m.id} 已热重载至 v${res.generation}`, 'ok');
            } else {
              toast(`${m.display_name || m.id} 重载失败，已回滚至旧代次`, 'danger');
            }
            if (onRefresh) { onRefresh(); }
          } catch (e) {
            toast((e && e.message) || '热重载失败', 'danger');
          }
        }));
        if (m.state === 'disabled' || m.state === 'draining' || m.state === 'error') {
          side.appendChild(btn('启用', 'btn-primary btn-sm', async () => {
            try {
              await client.enableModule(m.id);
              toast(`已启用 ${m.display_name || m.id}`, 'ok');
              if (onRefresh) { onRefresh(); }
            } catch (e) {
              toast((e && e.message) || '启用失败', 'danger');
            }
          }));
        } else {
          side.appendChild(btn('禁用(排水)', 'btn-danger-ghost btn-sm', async () => {
            try {
              const res = await client.disableModule(m.id);
              const nextState = res && res.module && res.module.state;
              toast(
                nextState === 'draining'
                  ? `${m.display_name || m.id} 已进入排水中，旧任务完成后自动停用`
                  : `已禁用 ${m.display_name || m.id}`,
                'ok',
              );
              if (onRefresh) { onRefresh(); }
            } catch (e) {
              toast((e && e.message) || '禁用失败', 'danger');
            }
          }));
        }
      }

      append(row, main, side);
      list.appendChild(row);
    }

    host.appendChild(card(`${title} (${items.length})`, list, { flush: true }));
  }
}
