/* 作业/课程智能提醒轮询与飞书远程控制设置工作区 */

import {
  el, clear, append, btn, safeActionBtn, pill, statusDot,
  card, emptyState, skeleton, field, renderTable, toast,
} from '../components.js?v=25';

const ALL_PLATFORMS = [
  { id: 'unipus', label: 'U校园' },
  { id: 'neusoft', label: '东软智慧教育' },
  { id: 'chaoxing', label: '学习通' },
  { id: 'itest', label: 'iTEST' },
  { id: 'pigai', label: '批改网' },
  { id: 'pinco', label: '希沃品课' },
];

function makeCheckboxRow(labelText, checked, hint = '', disabled = false) {
  const wrap = el('label', 'row');
  const cb = el('input', '');
  cb.type = 'checkbox';
  cb.checked = !!checked;
  cb.disabled = !!disabled;
  wrap.appendChild(cb);
  wrap.appendChild(el('span', 'small', labelText));
  if (hint) { wrap.appendChild(el('span', 'small muted', `· ${hint}`)); }
  return { wrap, cb };
}

export async function renderMonitorSettingsTab(host, { client, isSuper, seq, isCurrentSeq }) {
  clear(host);
  host.appendChild(card('智能提醒与飞书远程控制', skeleton(6)));

  let data;
  try {
    data = await client.getMonitorStatus();
  } catch (e) {
    if (!isCurrentSeq()) { return; }
    clear(host);
    host.appendChild(card('加载失败', emptyState('!', (e && e.message) || '获取智能提醒状态失败')));
    return;
  }
  if (!isCurrentSeq()) { return; }
  clear(host);

  const cfg = data.config || {};
  const fcfg = cfg.feishu || {};
  const rt = data.runtime || {};
  const assignments = data.assignments || [];
  const courses = data.courses || [];
  const events = data.events || [];
  const readonly = !isSuper;

  const reload = () => renderMonitorSettingsTab(host, { client, isSuper, seq, isCurrentSeq });

  // 1. 顶部实时运行状态与快捷操作
  const kpiGrid = el('div', 'kpi-grid');
  [
    {
      label: '定时智能巡检',
      val: rt.scan_thread_running ? '运行中' : (cfg.enabled ? '待启动' : '已关闭'),
      sub: `间隔 ${cfg.interval_minutes || 30} 分钟 · ${cfg.quiet_hours ? `免打扰 ${cfg.quiet_hours}` : '全天提醒'}`,
    },
    {
      label: '飞书远程指令通道',
      val: rt.ws_thread_running
        ? '官方长连接中'
        : (rt.cmd_poll_thread_running ? '群消息轮询中' : (fcfg.remote_control_enabled ? '仅HTTP回调' : '未开启')),
      sub: rt.last_ws_error
        ? `长连接异常：${rt.last_ws_error.slice(0, 42)}`
        : (rt.ws_thread_running
          ? '已直连飞书长连接（免公网域名，实时接收消息与卡片按钮）'
          : (rt.last_cmd_poll_at ? `最近群轮询 ${rt.last_cmd_poll_at.slice(11)}` : '支持官方长连接 / 免事件群轮询 / HTTP回调')),
    },
    {
      label: '上次巡检',
      val: rt.last_scan_at ? rt.last_scan_at.slice(5, 16).replace('T', ' ') : '尚未巡检',
      sub: rt.last_scan_error
        ? `异常：${rt.last_scan_error.slice(0, 40)}`
        : (rt.last_scan_summary ? rt.last_scan_summary.replace(/\*\*/g, '').slice(0, 48) : '点击下方按钮立即巡检'),
    },
    {
      label: '当前可控制待办',
      val: `${assignments.length} 作业 / ${courses.length} 课`,
      sub: fcfg.allow_remote_submit ? '远程控制：允许真提交' : '远程控制：干跑保护中',
    },
  ].forEach((k) => {
    const c = el('div', 'kpi-card');
    append(c, el('span', 'kpi-label', k.label), el('span', 'kpi-value mono', k.val), el('span', 'kpi-sub', k.sub));
    kpiGrid.appendChild(c);
  });

  const quickBar = el('div', 'row wrap');
  const needAutoDiscover = !fcfg.has_sender;
  const quickAutoDiscoverBtn = btn(
    needAutoDiscover ? '✨ 一键自动识别飞书配置' : '重新识别飞书目标',
    needAutoDiscover ? 'btn-primary btn-sm' : 'btn-soft btn-sm',
    () => {
      const target = host.querySelector('#feishu-autodiscover-btn');
      if (target) {
        target.scrollIntoView({ behavior: 'smooth', block: 'center' });
        if (fcfg.app_id && fcfg.app_secret_configured) {
          target.click();
        } else {
          const aid = host.querySelector('#feishu-app-id-input');
          if (aid) { aid.focus(); }
          toast('请先在下方填入 App ID 与 App Secret，再点「一键自动识别配置」', '');
        }
      }
    },
  );
  quickAutoDiscoverBtn.disabled = readonly;
  const scanPushBtn = btn(
    '立即巡检并推送飞书',
    needAutoDiscover ? 'btn-soft btn-sm' : 'btn-primary btn-sm',
    async () => {
    scanPushBtn.disabled = true; scanPushBtn.textContent = '巡检中…';
    try {
      const r = await client.runMonitorScan({ force_notify: true });
      if (r.busy) {
        toast(r.error || '正在巡检中', 'warn');
      } else {
        toast(
          r.pushed
            ? `巡检完成并已推送飞书（${r.assignments_total} 作业 / ${r.courses_total} 课程）`
            : `巡检完成（${r.assignments_total} 作业 / ${r.courses_total} 课程）${r.feishu?.error ? `，飞书：${r.feishu.error}` : ''}`,
          r.pushed ? 'ok' : '',
        );
      }
      reload();
    } catch (e) {
      toast((e && e.message) || '巡检失败', 'danger');
      scanPushBtn.disabled = false; scanPushBtn.textContent = '立即巡检并推送飞书';
    }
  });
  const scanOnlyBtn = btn('仅巡检（按冷却规则提醒）', 'btn-soft btn-sm', async () => {
    scanOnlyBtn.disabled = true; scanOnlyBtn.textContent = '巡检中…';
    try {
      const r = await client.runMonitorScan({ force_notify: false });
      toast(`巡检完成：${r.assignments_total} 项作业 / ${r.courses_total} 门课程`, 'ok');
      reload();
    } catch (e) {
      toast((e && e.message) || '巡检失败', 'danger');
      scanOnlyBtn.disabled = false; scanOnlyBtn.textContent = '仅巡检（按冷却规则提醒）';
    }
  });
  const testFeishuBtn = btn('发送飞书测试卡片', 'btn-soft btn-sm', async () => {
    testFeishuBtn.disabled = true; testFeishuBtn.textContent = '发送中…';
    try {
      const r = await client.testFeishuMonitor();
      toast(`飞书测试卡片发送成功（通道：${(r.channels || []).join(', ')}）`, 'ok');
      reload();
    } catch (e) {
      toast((e && e.message) || '发送失败', 'danger');
      testFeishuBtn.disabled = false; testFeishuBtn.textContent = '发送飞书测试卡片';
    }
  });
  const refreshBtn = btn('刷新状态', 'btn-ghost btn-sm', reload);
  append(quickBar, quickAutoDiscoverBtn, scanPushBtn, scanOnlyBtn, testFeishuBtn, refreshBtn);

  const statusWrap = el('div', 'stack-md');
  append(statusWrap, kpiGrid, quickBar);
  host.appendChild(card('运行状态与快捷操作', statusWrap, {
    aside: pill(fcfg.has_sender ? '飞书渠道已配置' : '未配置飞书', fcfg.has_sender ? 'ok' : 'warn'),
  }));

  // 2. 配置表单：把「飞书推送与一键自动识别」放到最前面，首屏即可看到
  const formWrap = el('div', 'stack-md');
  if (readonly) {
    formWrap.appendChild(el('div', 'alert', '当前账号为只读视图，仅超级管理员可修改智能提醒与飞书配置。'));
  }

  // 2a. 轮询策略控件（稍后挂到第二段）
  const pollEnabled = makeCheckboxRow('开启作业/课程定时智能轮询', cfg.enabled, '保存后立即热生效，无需重启服务', readonly);
  const remindAssign = makeCheckboxRow('检测待办作业 / 考试（新发现 + 临近/紧急截止预警）', cfg.remind_assignments !== false, '', readonly);
  const remindCourse = makeCheckboxRow('检测未完成课程进度（U校园任务点、东软视频/文档资源等）', cfg.remind_courses !== false, '', readonly);

  const selectedPlats = new Set(cfg.platforms || ALL_PLATFORMS.map((p) => p.id));
  const platChecks = el('div', 'row wrap');
  const platInputs = [];
  for (const p of ALL_PLATFORMS) {
    const item = makeCheckboxRow(p.label, selectedPlats.has(p.id), '', readonly);
    platInputs.push({ id: p.id, cb: item.cb });
    platChecks.appendChild(item.wrap);
  }

  const intervalInp = el('input', 'input mono');
  intervalInp.type = 'number'; intervalInp.min = '5'; intervalInp.max = '1440';
  intervalInp.value = String(cfg.interval_minutes ?? 30); intervalInp.disabled = readonly;

  const soonInp = el('input', 'input mono');
  soonInp.type = 'number'; soonInp.min = '1'; soonInp.max = '720';
  soonInp.value = String(cfg.deadline_soon_hours ?? 24); soonInp.disabled = readonly;

  const urgentInp = el('input', 'input mono');
  urgentInp.type = 'number'; urgentInp.min = '0.5'; urgentInp.max = '168'; urgentInp.step = '0.5';
  urgentInp.value = String(cfg.deadline_urgent_hours ?? 6); urgentInp.disabled = readonly;

  const cooldownInp = el('input', 'input mono');
  cooldownInp.type = 'number'; cooldownInp.min = '0.5'; cooldownInp.max = '168'; cooldownInp.step = '0.5';
  cooldownInp.value = String(cfg.cooldown_hours ?? 12); cooldownInp.disabled = readonly;

  const quietInp = el('input', 'input mono');
  quietInp.placeholder = '例如 23:00-07:30（留空关闭；紧急截止仍穿透提醒）';
  quietInp.value = cfg.quiet_hours || ''; quietInp.disabled = readonly;

  const row1 = el('div', 'form-grid');
  append(
    row1,
    field('轮询间隔（分钟）', intervalInp, '建议 15~60 分钟'),
    field('临近截止预警（小时）', soonInp, '剩余小于此值升级提醒'),
    field('紧急截止预警（小时）', urgentInp, '红色告警，穿透安静时段'),
    field('同条目提醒冷却（小时）', cooldownInp, '防止重复刷屏'),
  );

  // 2b. 飞书推送与远程控制（置顶，首屏直接操作）
  formWrap.appendChild(el('div', 'section-title', '一、飞书极简配置与一键自动识别（免手查 ID）'));
  formWrap.appendChild(el(
    'div',
    'alert small',
    '零手动查 ID 极简配置：\n'
    + '• 只需填好「App ID」和「App Secret」，点下方【一键自动识别配置】即可自动校验凭据、开启官方长连接，并自动识别机器人所在群（chat_id）与成员 open_id。\n'
    + '• 如果只打算私聊机器人（还没建群）：点完一键识别后，在飞书里直接给机器人发任意一句（如「你好」或「绑定」），后台会立刻自动识别并保存你的 open_id，无需手动去飞书后台查任何 ID！',
  ));

  const webhookUrlInp = el('input', 'input mono');
  webhookUrlInp.placeholder = 'https://open.feishu.cn/open-apis/bot/v2/hook/...';
  webhookUrlInp.value = fcfg.webhook_url || ''; webhookUrlInp.disabled = readonly;

  const webhookSecretInp = el('input', 'input mono');
  webhookSecretInp.type = 'password';
  webhookSecretInp.placeholder = fcfg.webhook_secret_configured
    ? `已配置（${fcfg.webhook_secret_preview}），留空保留原值`
    : '可选：飞书自定义机器人签名密钥';
  webhookSecretInp.disabled = readonly;

  const appIdInp = el('input', 'input mono');
  appIdInp.id = 'feishu-app-id-input';
  appIdInp.placeholder = 'cli_xxxxxxxxxxxxxxxx';
  appIdInp.value = fcfg.app_id || ''; appIdInp.disabled = readonly;

  const appSecretInp = el('input', 'input mono');
  appSecretInp.type = 'password';
  appSecretInp.placeholder = fcfg.app_secret_configured
    ? `已配置（${fcfg.app_secret_preview}），留空保留原值`
    : '飞书自建应用 App Secret';
  appSecretInp.disabled = readonly;

  const receiveTypeSel = el('select', 'select');
  receiveTypeSel.disabled = readonly;
  [
    ['chat_id', '群聊 chat_id（推荐，支持免公网指令轮询）'],
    ['open_id', '私聊 open_id'],
  ].forEach(([val, lbl]) => {
    const opt = el('option', '', lbl);
    opt.value = val;
    if ((fcfg.receive_id_type || 'chat_id') === val) { opt.selected = true; }
    receiveTypeSel.appendChild(opt);
  });

  const receiveIdInp = el('input', 'input mono');
  receiveIdInp.placeholder = 'oc_xxxxxxxxxxxxxxxx 或 ou_xxxxxxxxxxxxxxxx';
  receiveIdInp.value = fcfg.receive_id || ''; receiveIdInp.disabled = readonly;

  const chatPickHost = el('div', 'row');
  const fetchChatsBtn = btn('拉取机器人所在群', 'btn-soft btn-sm', async () => {
    fetchChatsBtn.disabled = true; fetchChatsBtn.textContent = '拉取中…';
    try {
      const r = await client.getFeishuChats();
      const chats = r.chats || [];
      clear(chatPickHost);
      if (!chats.length) {
        toast('未查到机器人所在群，请先在飞书把机器人拉进群并保存 App ID/Secret', 'warn');
      } else {
        const sel = el('select', 'select');
        sel.appendChild(el('option', '', `选择群聊（共 ${chats.length} 个）…`));
        for (const ch of chats) {
          const opt = el('option', '', `${ch.name} (${ch.chat_id})`);
          opt.value = ch.chat_id;
          sel.appendChild(opt);
        }
        sel.addEventListener('change', () => {
          if (sel.value) {
            receiveTypeSel.value = 'chat_id';
            receiveIdInp.value = sel.value;
            toast(`已填入群 chat_id: ${sel.value}`, 'ok');
          }
        });
        chatPickHost.appendChild(sel);
        toast(`已获取 ${chats.length} 个群聊`, 'ok');
      }
    } catch (e) {
      toast((e && e.message) || '拉取群列表失败（请先保存 App ID 与 App Secret）', 'danger');
    } finally {
      fetchChatsBtn.disabled = false; fetchChatsBtn.textContent = '拉取机器人所在群';
    }
  });
  fetchChatsBtn.disabled = readonly;

  const verifyTokenInp = el('input', 'input mono');
  verifyTokenInp.type = 'password';
  verifyTokenInp.placeholder = fcfg.verification_token_configured
    ? `已配置（${fcfg.verification_token_preview}），留空保留原值`
    : '可选：仅使用公网 HTTP 回调时填写 Verification Token';
  verifyTokenInp.disabled = readonly;

  const consoleUrlInp = el('input', 'input mono');
  consoleUrlInp.placeholder = `${window.location.origin}`;
  consoleUrlInp.value = fcfg.console_base_url || window.location.origin;
  consoleUrlInp.disabled = readonly;

  const allowedIdsInp = el('input', 'input mono');
  allowedIdsInp.placeholder = 'ou_xxx,ou_yyy（留空允许目标群内所有成员发指令）';
  allowedIdsInp.value = (fcfg.allowed_open_ids || []).join(', ');
  allowedIdsInp.disabled = readonly;

  const cmdIntervalInp = el('input', 'input mono');
  cmdIntervalInp.type = 'number'; cmdIntervalInp.min = '3'; cmdIntervalInp.max = '60';
  cmdIntervalInp.value = String(fcfg.command_poll_interval ?? 6);
  cmdIntervalInp.disabled = readonly;

  const remoteCtrlCb = makeCheckboxRow(
    '开启飞书远程控制（允许通过飞书回复指令或点卡片按钮触发任务）',
    fcfg.remote_control_enabled,
    '',
    readonly,
  );
  const longConnCb = makeCheckboxRow(
    '开启飞书官方长连接（WebSocket，推荐）',
    fcfg.long_connection_enabled !== false,
    fcfg.lark_oapi_available
      ? '已就绪（lark-oapi 已安装）：保存后去飞书后台「事件配置/回调配置」选长连接即可通过验证'
      : '当前 Python 环境未安装 lark-oapi，可改用下方「群消息轮询」免配置事件',
    readonly || !fcfg.lark_oapi_available,
  );
  const pollCmdsCb = makeCheckboxRow(
    '开启免事件配置群消息轮询（兜底方案：飞书后台不用配事件订阅）',
    fcfg.poll_commands_enabled !== false,
    '需自建应用赋予 im:message.group_msg 权限并填好群 chat_id',
    readonly,
  );
  const allowSubmitCb = makeCheckboxRow(
    '允许飞书远程触发真提交 / 真刷课（高权限开关）',
    fcfg.allow_remote_submit,
    '关闭时远程「完成」仅做干跑预览，不会写入平台',
    readonly,
  );

  const rowHook = el('div', 'form-grid');
  append(
    rowHook,
    field('群自定义机器人 Webhook URL', webhookUrlInp),
    field('Webhook 签名密钥（可选）', webhookSecretInp),
  );
  const rowApp = el('div', 'form-grid');
  append(
    rowApp,
    field('飞书自建应用 App ID', appIdInp),
    field('飞书自建应用 App Secret', appSecretInp),
  );

  // 一键自动识别配置面板（免手动查 chat_id / open_id）
  const contactLookupInp = el('input', 'input mono');
  contactLookupInp.placeholder = '可选：填手机号或邮箱直接查 open_id（留空则自动识别群与成员）';
  contactLookupInp.disabled = readonly;
  const discoverResultHost = el('div', 'stack-sm');
  const lastSeen = rt.last_seen_sender || {};
  if (fcfg.app_id && !fcfg.receive_id && rt.ws_thread_running) {
    discoverResultHost.appendChild(el(
      'div',
      'alert small',
      '官方长连接已运行：现在打开飞书给机器人发任意一句消息（例如「你好」或「绑定」），这里会自动识别并填好你的 open_id / chat_id，然后点右上角「刷新状态」即可看到。',
    ));
  } else if (lastSeen.open_id || lastSeen.chat_id) {
    discoverResultHost.appendChild(el(
      'div',
      'small muted mono',
      `最近收到的飞书会话：open_id=${lastSeen.open_id || '—'} ｜ chat_id=${lastSeen.chat_id || '—'}（${lastSeen.chat_type || '未知'}）`,
    ));
  }

  const autoDiscoverBtn = btn('一键自动识别配置（免手查 ID）', 'btn-primary btn-sm', async () => {
    autoDiscoverBtn.disabled = true;
    autoDiscoverBtn.textContent = '自动识别中…';
    clear(discoverResultHost);
    try {
      const r = await client.autodiscoverFeishu({
        app_id: appIdInp.value.trim(),
        app_secret: appSecretInp.value.trim(),
        console_base_url: consoleUrlInp.value.trim(),
        contact: contactLookupInp.value.trim(),
        auto_enable: true,
        auto_apply: true,
      });
      const botName = r.bot?.app_name ? `机器人「${r.bot.app_name}」` : '自建应用';
      const appliedKeys = Object.keys(r.applied || {});
      const summaryLine = appliedKeys.length
        ? `${botName} 凭据验证通过！已自动填入：${appliedKeys.map((k) => `${k}=${r.applied[k]}`).join('，')}`
        : `${botName} 凭据验证通过，已自动开启长连接。${!(r.chats || []).length && !(r.lookup_users || []).length ? '现在去飞书给机器人发一句「你好」或「绑定」，就会自动绑定你的 open_id！' : ''}`;
      discoverResultHost.appendChild(el('div', 'alert alert-ok small', summaryLine));

      if (r.applied?.receive_id) {
        receiveIdInp.value = r.applied.receive_id;
        if (r.applied.receive_id_type) { receiveTypeSel.value = r.applied.receive_id_type; }
      }
      if (r.applied?.allowed_open_ids) {
        allowedIdsInp.value = r.applied.allowed_open_ids;
      }
      remoteCtrlCb.cb.checked = true;
      if (fcfg.lark_oapi_available) { longConnCb.cb.checked = true; }

      const chats = r.chats || [];
      if (chats.length) {
        const grpRow = el('div', 'row wrap');
        grpRow.appendChild(el('span', 'small muted', '识别到群聊（点击设为推送群）：'));
        for (const ch of chats) {
          grpRow.appendChild(btn(`${ch.name} (${ch.chat_id.slice(0, 10)}…)`, 'btn-soft btn-sm', () => {
            receiveTypeSel.value = 'chat_id';
            receiveIdInp.value = ch.chat_id;
            toast(`已选择群聊：${ch.name}`, 'ok');
          }));
        }
        discoverResultHost.appendChild(grpRow);
      }

      const users = [
        ...(r.lookup_users || []).map((u) => ({ open_id: u.open_id, label: `${u.contact} (${u.open_id.slice(0, 10)}…)` })),
        ...(r.members || []).map((m) => ({ open_id: m.open_id, label: `${m.name} (${m.open_id.slice(0, 10)}…)` })),
      ];
      if (users.length) {
        const userRow = el('div', 'row wrap');
        userRow.appendChild(el('span', 'small muted', '识别到用户 open_id（点击设为私聊目标并加入白名单）：'));
        for (const u of users) {
          userRow.appendChild(btn(u.label, 'btn-soft btn-sm', () => {
            receiveTypeSel.value = 'open_id';
            receiveIdInp.value = u.open_id;
            if (!allowedIdsInp.value.includes(u.open_id)) {
              allowedIdsInp.value = allowedIdsInp.value.trim()
                ? `${allowedIdsInp.value.trim()}, ${u.open_id}`
                : u.open_id;
            }
            toast(`已填入 open_id：${u.open_id}`, 'ok');
          }));
        }
        discoverResultHost.appendChild(userRow);
      }

      if ((r.warnings || []).length) {
        discoverResultHost.appendChild(el('div', 'small muted', `提示：${r.warnings.join('；')}`));
      }
      toast(appliedKeys.length ? '已自动识别并填好飞书配置' : '凭据验证通过，已开启自动绑定', 'ok');
    } catch (e) {
      discoverResultHost.appendChild(el('div', 'alert alert-danger small', (e && e.message) || '自动识别失败'));
      toast((e && e.message) || '自动识别失败', 'danger');
    } finally {
      autoDiscoverBtn.disabled = false;
      autoDiscoverBtn.textContent = '一键自动识别配置（免手查 ID）';
    }
  });
  autoDiscoverBtn.id = 'feishu-autodiscover-btn';
  autoDiscoverBtn.disabled = readonly;

  const autoDiscoverBar = el('div', 'row wrap');
  append(autoDiscoverBar, contactLookupInp, autoDiscoverBtn);
  const autoDiscoverBox = el('div', 'stack-sm');
  append(autoDiscoverBox, field('自动识别机器人 / 群 / 你的 open_id', autoDiscoverBar), discoverResultHost);
  const rowTarget = el('div', 'form-grid');
  const receiveBox = el('div', 'stack-sm');
  const receiveRow = el('div', 'row');
  append(receiveRow, receiveIdInp, fetchChatsBtn);
  append(receiveBox, receiveRow, chatPickHost);
  append(
    rowTarget,
    field('接收目标类型', receiveTypeSel),
    field('接收目标 ID（chat_id / open_id）', receiveBox),
  );
  const rowExtra = el('div', 'form-grid');
  append(
    rowExtra,
    field('控制台跳转基址（显示在飞书卡片）', consoleUrlInp),
    field('群消息指令轮询间隔（秒）', cmdIntervalInp, '3~60 秒，默认 6 秒'),
    field('授权用户 open_id 白名单（可选）', allowedIdsInp),
    field('HTTP 回调 Verification Token（可选）', verifyTokenInp),
  );

  const origin = window.location.origin;
  const cbHint = el(
    'div',
    'small muted mono',
    `公网回调地址（可选）：事件订阅 ${origin}/api/feishu/events ｜ 卡片回调 ${origin}/api/feishu/card`,
  );

  append(
    formWrap,
    rowApp,
    autoDiscoverBox,
    rowTarget,
    remoteCtrlCb.wrap,
    longConnCb.wrap,
    pollCmdsCb.wrap,
    allowSubmitCb.wrap,
    rowHook,
    rowExtra,
    cbHint,
    el('div', 'section-title', '二、作业与课程智能轮询策略'),
    pollEnabled.wrap,
    remindAssign.wrap,
    remindCourse.wrap,
    field('监控平台', platChecks),
    row1,
    field('免打扰时段（可选）', quietInp),
  );

  if (!readonly) {
    const actRow = el('div', 'row');
    const saveBtn = btn('保存全部提醒与飞书配置', 'btn-primary', async () => {
      saveBtn.disabled = true; saveBtn.textContent = '保存中…';
      const feishuPayload = {
        webhook_url: webhookUrlInp.value.trim(),
        webhook_secret: webhookSecretInp.value.trim(),
        app_id: appIdInp.value.trim(),
        app_secret: appSecretInp.value.trim(),
        receive_id_type: receiveTypeSel.value,
        verification_token: verifyTokenInp.value.trim(),
        remote_control_enabled: remoteCtrlCb.cb.checked,
        long_connection_enabled: longConnCb.cb.checked,
        poll_commands_enabled: pollCmdsCb.cb.checked,
        command_poll_interval: Number(cmdIntervalInp.value) || 6,
        allow_remote_submit: allowSubmitCb.cb.checked,
        console_base_url: consoleUrlInp.value.trim(),
      };
      // 防止未刷新页面时的空输入框覆盖后台刚自动绑定的 receive_id / allowed_open_ids
      const ridVal = receiveIdInp.value.trim();
      if (ridVal || fcfg.receive_id) {
        feishuPayload.receive_id = ridVal;
      }
      const allowVal = allowedIdsInp.value.trim();
      if (allowVal || (fcfg.allowed_open_ids || []).length) {
        feishuPayload.allowed_open_ids = allowVal;
      }
      try {
        const plats = platInputs.filter((p) => p.cb.checked).map((p) => p.id);
        await client.saveMonitorConfig({
          enabled: pollEnabled.cb.checked,
          interval_minutes: Number(intervalInp.value) || 30,
          platforms: plats,
          remind_assignments: remindAssign.cb.checked,
          remind_courses: remindCourse.cb.checked,
          deadline_soon_hours: Number(soonInp.value) || 24,
          deadline_urgent_hours: Number(urgentInp.value) || 6,
          cooldown_hours: Number(cooldownInp.value) || 12,
          quiet_hours: quietInp.value.trim(),
          feishu: feishuPayload,
        });
        toast('已保存并热生效', 'ok');
        reload();
      } catch (e) {
        toast((e && e.message) || '保存失败', 'danger');
        saveBtn.disabled = false; saveBtn.textContent = '保存全部提醒与飞书配置';
      }
    });
    actRow.appendChild(saveBtn);
    if (fcfg.app_secret_configured) {
      actRow.appendChild(safeActionBtn('清除 App Secret', '确认清除', 'btn-ghost btn-sm', async () => {
        await client.saveMonitorConfig({ feishu: { clear_app_secret: true } });
        toast('已清除 App Secret');
        reload();
      }));
    }
    if (fcfg.webhook_secret_configured) {
      actRow.appendChild(safeActionBtn('清除 Webhook 签名密钥', '确认清除', 'btn-ghost btn-sm', async () => {
        await client.saveMonitorConfig({ feishu: { clear_webhook_secret: true } });
        toast('已清除 Webhook 签名密钥');
        reload();
      }));
    }
    formWrap.appendChild(actRow);
  }

  host.appendChild(card('智能提醒与飞书配置', formWrap));

  // 3. 当前待办编号清单 + 远程指令调试台
  const cmdWrap = el('div', 'stack-md');
  const combinedRows = [
    ...assignments.map((a) => ({
      code: a.code,
      kind: '作业/考试',
      platform: a.platform_label || a.platform,
      title: a.course_name ? `[${a.course_name}] ${a.title}` : a.title,
      detail: a.deadline ? `截止 ${a.deadline}` : '无截止时间',
      stage: a.stage === 'urgent' ? '紧急' : (a.stage === 'soon' ? '临近' : '待办'),
    })),
    ...courses.map((c) => ({
      code: c.code,
      kind: '课程学习',
      platform: c.platform_label || c.platform,
      title: c.title,
      detail: `${c.progress_text}（待刷 ${c.pending} 项）`,
      stage: '未完成',
    })),
  ];
  if (combinedRows.length) {
    cmdWrap.appendChild(renderTable([
      { key: 'code', label: '指令编号', mono: true },
      { key: 'kind', label: '类型' },
      { key: 'platform', label: '平台' },
      { key: 'title', label: '名称' },
      { key: 'detail', label: '截止 / 进度', mono: true },
      { key: 'stage', label: '状态' },
    ], combinedRows));
  } else {
    cmdWrap.appendChild(emptyState('📋', '暂无缓存待办编号', '点击上方「立即巡检」后，所有待办作业（A1/A2...）与未完成课程（C1/C2...）会出现在这里。'));
  }

  const cmdInp = el('input', 'input mono');
  cmdInp.placeholder = '输入飞书远程指令，如：帮助 / 待办 / 状态 / 干跑 A1 / 完成 A1 / 刷课 C1 / 刷课 东软';
  const cmdResultHost = el('div', 'stack-sm');
  const cmdBar = el('div', 'row');
  const runCmd = async (pushFeishu) => {
    const text = cmdInp.value.trim();
    if (!text) { toast('请输入指令', 'warn'); return; }
    clear(cmdResultHost);
    cmdResultHost.appendChild(skeleton(2));
    try {
      const r = await client.runMonitorCommand(text, { pushFeishu });
      clear(cmdResultHost);
      const box = el('div', `alert ${r.ok ? 'alert-ok' : 'alert-danger'}`);
      append(box, el('div', 'strong', r.title || '执行结果'), el('pre', 'small mono', r.body || ''));
      cmdResultHost.appendChild(box);
      toast(r.title || '指令已执行', r.ok ? 'ok' : 'warn');
    } catch (e) {
      clear(cmdResultHost);
      cmdResultHost.appendChild(el('div', 'alert alert-danger', (e && e.message) || '执行失败'));
    }
  };
  append(
    cmdBar,
    cmdInp,
    btn('本机执行', 'btn-soft btn-sm', () => runCmd(false)),
    btn('执行并推飞书', 'btn-primary btn-sm', () => runCmd(true)),
  );
  append(cmdWrap, cmdBar, cmdResultHost);
  host.appendChild(card('待办编号与飞书远程指令控制台', cmdWrap));

  // 4. 最近巡检、提醒与远程控制日志
  const evList = el('div', 'list');
  if (!events.length) {
    evList.appendChild(emptyState('📜', '暂无提醒与远程控制记录', '执行巡检、测试推送或收到飞书指令后，这里会记录全过程。'));
  } else {
    for (const ev of events) {
      const row = el('div', 'list-row');
      row.appendChild(statusDot(ev.ok ? 'ok' : 'danger'));
      const main = el('div', 'list-main');
      main.appendChild(el('div', 'list-title', ev.title));
      if (ev.detail) { main.appendChild(el('div', 'list-meta', ev.detail)); }
      const side = el('div', 'list-side');
      append(side, pill(ev.kind, ev.ok ? '' : 'danger'), el('span', 'small muted mono', (ev.created_at || '').slice(5, 19).replace('T', ' ')));
      append(row, main, side);
      evList.appendChild(row);
    }
  }
  host.appendChild(card('最近提醒与远程控制日志', evList, { flush: true }));
}

export default { renderMonitorSettingsTab };
