"""问卷星页面加载、自动填表与人工接管执行器。

纪律：
- 读取结构优先走纯 HTTP GET，遇 JS 动态页才回退 Playwright；
- 填表默认干跑（``confirm=False``），只填不交；
- 遇到无法自动完成的题目（文件上传 / 手写签名 / 定位 / 未知题型）或安全验证/滑块，
  **绝不绕过验证码、绝不盲目交卷**，而是暂停并通过 ``human_gate`` + 实时画面交给用户手动完成。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from kedaibiao.browser.capture import parse_cookie_header
from kedaibiao.platforms.wjx.parser import (
    EXTRACT_SURVEY_JS,
    WjxMatrixRow,
    WjxOption,
    WjxQuestion,
    WjxSurvey,
    _detect_blocked,
    apply_human_policy,
    parse_survey_html,
    validate_wjx_url,
)
from kedaibiao.platforms.wjx.solver import WjxAnswerItem, WjxPlan

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

#: 问卷星提交成功特征文案
_SUBMIT_OK_MARKERS: tuple[str, ...] = (
    "您的答卷已经提交",
    "答卷已经提交",
    "提交成功",
    "感谢您的参与",
    "谢谢参与",
    "已提交",
)

#: 问卷星智能验证 / 验证码特征（发现后交人工，不绕过）
_CAPTCHA_JS = """(() => {
  const selectors = ['#SM_BTN_1', '#rectMask', '.nc_iconfont', '.geetest_widget', '#aliyunCaptcha-window-popup', '.sm-btn-wrapper', '#captcha'];
  for (const sel of selectors) {
    const el = document.querySelector(sel);
    if (!el) continue;
    const st = window.getComputedStyle(el);
    if (st.display !== 'none' && st.visibility !== 'hidden' && (el.offsetWidth || el.offsetHeight)) {
      return true;
    }
  }
  const body = (document.body ? document.body.innerText : '') || '';
  return body.includes('点击按钮开始智能验证') || body.includes('请按住滑块') || body.includes('安全验证');
})()"""

_SCORE_RE = re.compile(r"(?:得分|总分|成绩)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*分?")


def _http_fetch_html(url: str, *, cookie_header: str = "", timeout: float = 20.0) -> tuple[int, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "https://www.wjx.cn/",
    }
    if cookie_header.strip():
        headers["Cookie"] = cookie_header.strip()
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - URL 已由 validate_wjx_url 校验
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            return resp.status, raw.decode(charset, "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, f"{type(exc).__name__}: {exc}"


def _storage_state_for_url(url: str, cookie_header: str) -> dict[str, Any] | None:
    if not cookie_header.strip():
        return None
    pairs = parse_cookie_header(cookie_header)
    if not pairs:
        return None
    host = (urlparse(url).hostname or "www.wjx.cn").lower()
    parts = host.split(".")
    domain = "." + ".".join(parts[-2:]) if len(parts) >= 2 else host
    return {
        "cookies": [
            {
                "name": k,
                "value": v,
                "domain": domain,
                "path": "/",
                "expires": -1,
                "httpOnly": False,
                "secure": True,
                "sameSite": "Lax",
            }
            for k, v in pairs.items()
        ],
        "origins": [],
    }


def _survey_from_extracted(url: str, data: dict[str, Any]) -> WjxSurvey:
    questions: list[WjxQuestion] = []
    for raw in data.get("questions") or []:
        q = WjxQuestion(
            qid=str(raw.get("qid") or ""),
            topic=int(raw.get("topic") or (len(questions) + 1)),
            kind=str(raw.get("kind") or "unknown"),
            title=str(raw.get("title") or ""),
            required=bool(raw.get("required")),
            raw_type=str(raw.get("raw_type") or ""),
            options=[WjxOption.from_dict(o) for o in (raw.get("options") or [])],
            matrix_rows=[WjxMatrixRow.from_dict(r) for r in (raw.get("matrix_rows") or [])],
            blanks=[str(b) for b in (raw.get("blanks") or [])],
            min_choices=raw.get("min_choices"),
            max_choices=raw.get("max_choices"),
            min_value=raw.get("min_value"),
            max_value=raw.get("max_value"),
            step=raw.get("step"),
            scale_min_label=str(raw.get("scale_min_label") or ""),
            scale_max_label=str(raw.get("scale_max_label") or ""),
            images=[str(i) for i in (raw.get("images") or [])],
            page=int(raw.get("page") or 1),
        )
        questions.append(apply_human_policy(q))
    blocked = ""
    if not questions:
        blocked = _detect_blocked(str(data.get("body_text") or ""))
    return WjxSurvey(
        url=url,
        title=str(data.get("title") or ""),
        description=str(data.get("description") or ""),
        questions=questions,
        page_count=int(data.get("page_count") or 1),
        blocked_reason=blocked,
        source="browser",
    )


async def load_survey(
    url: str, *, cookie_header: str = "", prefer_browser: bool = False
) -> WjxSurvey:
    """读取问卷星题目结构（HTTP 优先，解析不到题目时自动回退 Playwright）。"""
    clean_url = validate_wjx_url(url)
    if not prefer_browser:
        status, html = await asyncio.to_thread(
            _http_fetch_html, clean_url, cookie_header=cookie_header
        )
        if status == 200 and html:
            survey = parse_survey_html(html, url=clean_url)
            if survey.questions or survey.blocked_reason:
                return survey

    # 回退 Playwright 动态渲染提取
    from kedaibiao.browser.pw import PwBrowser, PwConfig  # noqa: PLC0415

    cfg = PwConfig(
        headless=True,
        storage_state=_storage_state_for_url(clean_url, cookie_header),
    )
    async with PwBrowser(cfg) as browser:
        page = await browser.new_page()
        await page.goto(clean_url, timeout=60000)
        await asyncio.sleep(2.0)
        data = await page.eval(EXTRACT_SURVEY_JS)
        if isinstance(data, dict):
            return _survey_from_extracted(clean_url, data)
        return parse_survey_html(await page.html(), url=clean_url)


# ---------------------------------------------------------------------------
# 纯函数：生成逐题填表 JS（可离线单测）
# ---------------------------------------------------------------------------


def build_fill_js(item: WjxAnswerItem, question: WjxQuestion) -> str:
    """生成填单道问卷星题目的 IIFE JS，返回 ``{ok, detail, error?}``。"""
    spec = {
        "qid": item.qid,
        "topic": item.topic,
        "kind": item.kind,
        "answer": item.answer,
        "other_text": item.other_text,
        "option_values": [o.value for o in question.options],
    }
    return f"""((spec) => {{
  const block = document.getElementById(spec.qid)
    || document.querySelector('div.field[topic="' + spec.topic + '"]')
    || document.querySelector('div.div_question[topic="' + spec.topic + '"]');
  if (!block) return {{ ok: false, error: '页面上未找到题块 ' + spec.qid }};
  try {{ block.scrollIntoView({{ block: 'center' }}); }} catch (e) {{}}

  const fire = (el) => {{
    if (!el) return;
    try {{ el.dispatchEvent(new Event('input', {{ bubbles: true }})); }} catch (e) {{}}
    try {{ el.dispatchEvent(new Event('change', {{ bubbles: true }})); }} catch (e) {{}}
  }};

  const fillOther = (container) => {{
    if (!spec.other_text || !container) return;
    const inp = container.querySelector('input[type=text], input:not([type])');
    if (inp) {{ inp.value = spec.other_text; fire(inp); }}
  }};

  const kind = spec.kind;
  const ans = spec.answer;

  if (kind === 'single') {{
    const idx = Number(ans) - 1;
    const wraps = Array.from(block.querySelectorAll('.ui-radio'));
    if (wraps.length && wraps[idx]) {{
      const lbl = wraps[idx].querySelector('.label, label, a.jqradio') || wraps[idx];
      lbl.click();
      const inp = wraps[idx].querySelector('input[type=radio]');
      if (inp && !inp.checked) {{ inp.checked = true; fire(inp); }}
      fillOther(wraps[idx]);
      return {{ ok: true, detail: 'single:' + ans }};
    }}
    const radios = Array.from(block.querySelectorAll('input[type=radio]'));
    if (radios[idx]) {{
      const li = radios[idx].closest('li') || radios[idx].parentElement;
      const lbl = (radios[idx].id && block.querySelector('label[for="' + radios[idx].id + '"]')) || (li && li.querySelector('label, a.jqradio'));
      if (lbl) lbl.click(); else radios[idx].click();
      if (!radios[idx].checked) {{ radios[idx].checked = true; fire(radios[idx]); }}
      fillOther(li);
      return {{ ok: true, detail: 'single:' + ans }};
    }}
    return {{ ok: false, error: '找不到单选题第 ' + ans + ' 项' }};
  }}

  if (kind === 'multiple') {{
    const wanted = new Set((Array.isArray(ans) ? ans : []).map(x => Number(x) - 1));
    const wraps = Array.from(block.querySelectorAll('.ui-checkbox'));
    if (wraps.length) {{
      wraps.forEach((w, i) => {{
        const inp = w.querySelector('input[type=checkbox]');
        const isChecked = !!(inp && inp.checked) || w.classList.contains('checked') || !!w.querySelector('.jqchecked');
        const want = wanted.has(i);
        if (want !== isChecked) {{
          const lbl = w.querySelector('.label, label, a.jqcheck') || w;
          lbl.click();
          if (inp && inp.checked !== want) {{ inp.checked = want; fire(inp); }}
        }}
        if (want) fillOther(w);
      }});
      return {{ ok: true, detail: 'multiple:' + Array.from(wanted).map(x => x + 1).join(',') }};
    }}
    const cbs = Array.from(block.querySelectorAll('input[type=checkbox]'));
    if (cbs.length) {{
      cbs.forEach((cb, i) => {{
        const want = wanted.has(i);
        if (cb.checked !== want) {{
          const li = cb.closest('li') || cb.parentElement;
          const lbl = (cb.id && block.querySelector('label[for="' + cb.id + '"]')) || (li && li.querySelector('label, a.jqcheck'));
          if (lbl) lbl.click(); else cb.click();
          if (cb.checked !== want) {{ cb.checked = want; fire(cb); }}
        }}
      }});
      return {{ ok: true, detail: 'multiple:' + Array.from(wanted).map(x => x + 1).join(',') }};
    }}
    return {{ ok: false, error: '找不到多选题选项控件' }};
  }}

  if (kind === 'scale') {{
    const idx = Number(ans) - 1;
    const links = Array.from(block.querySelectorAll('.scale-rating a, .scale-div a, a.rate-off'));
    if (links[idx]) {{
      links[idx].click();
      return {{ ok: true, detail: 'scale:' + ans }};
    }}
    const radios = Array.from(block.querySelectorAll('input[type=radio]'));
    if (radios[idx]) {{
      radios[idx].click();
      if (!radios[idx].checked) {{ radios[idx].checked = true; fire(radios[idx]); }}
      return {{ ok: true, detail: 'scale:' + ans }};
    }}
    return {{ ok: false, error: '找不到量表第 ' + ans + ' 项' }};
  }}

  if (kind === 'select') {{
    const sel = block.querySelector('select');
    if (!sel) return {{ ok: false, error: '找不到下拉框 <select>' }};
    const idx = Number(ans) - 1;
    const targetVal = (spec.option_values && spec.option_values[idx]) || '';
    const opts = Array.from(sel.querySelectorAll('option')).filter(o => o.value && o.value !== '-1' && o.value !== '-2');
    const chosen = (targetVal && opts.find(o => o.value === targetVal)) || opts[idx];
    if (!chosen) return {{ ok: false, error: '下拉框中找不到第 ' + ans + ' 项' }};
    sel.value = chosen.value;
    fire(sel);
    return {{ ok: true, detail: 'select:' + chosen.value }};
  }}

  if (kind === 'text' || kind === 'textarea') {{
    const inp = block.querySelector('textarea, input[type=text], input[type=number], input[type=tel], input[type=email], input:not([type])');
    if (!inp) return {{ ok: false, error: '找不到填空输入框' }};
    inp.value = String(ans);
    fire(inp);
    try {{ inp.dispatchEvent(new Event('blur', {{ bubbles: true }})); }} catch (e) {{}}
    return {{ ok: true, detail: 'text' }};
  }}

  if (kind === 'multi_fill') {{
    const vals = Array.isArray(ans) ? ans : [String(ans)];
    const inputs = Array.from(block.querySelectorAll('textarea, input[type=text], input[type=number], input[type=tel], input[type=email], input:not([type])'));
    if (inputs.length < vals.length) return {{ ok: false, error: '多项填空输入框数量不足' }};
    vals.forEach((v, i) => {{
      inputs[i].value = String(v);
      fire(inputs[i]);
    }});
    return {{ ok: true, detail: 'multi_fill:' + vals.length }};
  }}

  if (kind === 'matrix_single' || kind === 'matrix_multi') {{
    const tbl = block.querySelector('table');
    if (!tbl) return {{ ok: false, error: '找不到矩阵表格' }};
    const trs = Array.from(tbl.querySelectorAll('tr')).filter(tr => tr.querySelector('input[type=radio], input[type=checkbox], a.rate-off'));
    if (!trs.length) return {{ ok: false, error: '矩阵表格中无数据行' }};
    let filledRows = 0;
    trs.forEach((tr, rIdx) => {{
      const rowKey = String(rIdx + 1);
      const val = ans && ans[rowKey];
      if (val == null) return;
      const ctrls = Array.from(tr.querySelectorAll('input[type=radio], input[type=checkbox], a.rate-off'));
      const picks = Array.isArray(val) ? val : [val];
      picks.forEach((cNum) => {{
        const c = ctrls[Number(cNum) - 1];
        if (c) {{
          c.click();
          if (c.tagName === 'INPUT' && !c.checked) {{ c.checked = true; fire(c); }}
        }}
      }});
      filledRows += 1;
    }});
    return filledRows > 0 ? {{ ok: true, detail: 'matrix:' + filledRows }} : {{ ok: false, error: '矩阵未命中任何行' }};
  }}

  if (kind === 'slider') {{
    const rng = block.querySelector('input[type=range], input[type=text], input[type=number]');
    if (!rng) return {{ ok: false, error: '找不到滑块控件' }};
    rng.value = String(ans);
    fire(rng);
    return {{ ok: true, detail: 'slider:' + ans }};
  }}

  if (kind === 'sort') {{
    const order = Array.isArray(ans) ? ans : [];
    const lis = Array.from(block.querySelectorAll('.sort-list li, ul.ui-listview li, ul li'));
    if (lis.length) {{
      for (const idx of order) {{
        const li = lis[Number(idx) - 1];
        if (li) li.click();
      }}
      const hidden = block.querySelector('input[type=hidden]');
      if (hidden && !hidden.value) {{
        hidden.value = order.join(',');
        fire(hidden);
      }}
      return {{ ok: true, detail: 'sort:' + order.join(',') }};
    }}
    return {{ ok: false, error: '找不到排序列表' }};
  }}

  return {{ ok: false, error: '题型 ' + kind + ' 需用户手动完成' }};
}})({json.dumps(spec, ensure_ascii=False)})"""


# ---------------------------------------------------------------------------
# 浏览器填表与人工接管会话
# ---------------------------------------------------------------------------


async def run_fill_session(
    survey: WjxSurvey,
    plan: WjxPlan,
    *,
    confirm: bool = False,
    cookie_header: str = "",
    emit: Callable[[str, str], None] | None = None,
    human_gate: Callable[[str, str], Any] | None = None,
    on_page: Callable[[Any], None] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """打开真实问卷星页面并逐题填写；遇到人工题或智能验证交由用户接管。"""
    from kedaibiao.browser.pw import PwBrowser, PwConfig, PwError  # noqa: PLC0415

    clean_url = validate_wjx_url(survey.url)
    log_fn = emit or (lambda level, msg: log.info("[wjx] %s %s", level, msg))
    q_by_id = {q.qid: q for q in survey.questions}

    async def _wait_human(kind: str, message: str) -> bool:
        if human_gate is None:
            return False
        log_fn("warn", message)
        res = human_gate(kind, message)
        if asyncio.iscoroutine(res):
            res = await res
        return bool(res)

    filled_qids: list[str] = []
    failed_items: list[dict[str, Any]] = []
    manual_items: list[dict[str, Any]] = []

    cfg = PwConfig(
        headless=True,
        storage_state=_storage_state_for_url(clean_url, cookie_header),
    )
    async with PwBrowser(cfg) as browser:
        page = await browser.new_page()
        if on_page is not None:
            on_page(page)
        log_fn("info", f"正在打开问卷：{clean_url}")
        await page.goto(clean_url, timeout=60000)
        await asyncio.sleep(2.0)

        current_page_num = 1
        for item in plan.items:
            if cancel is not None and cancel():
                log_fn("warn", "收到停止请求，已中止填表")
                return {
                    "ok": False,
                    "submitted": False,
                    "filled": len(filled_qids),
                    "manual": manual_items,
                    "failed": failed_items,
                    "summary": "已中止",
                }
            q = q_by_id.get(item.qid)
            if q is None:
                continue

            # 多页问卷翻页
            while q.page > current_page_num:
                clicked_next = await _click_next_page(page)
                if not clicked_next:
                    break
                current_page_num += 1
                log_fn("info", f"已翻至第 {current_page_num} 页")
                await asyncio.sleep(1.0)

            if item.page_manual or item.needs_human or item.answer is None:
                if item.required or item.page_manual:
                    manual_items.append(
                        {
                            "qid": item.qid,
                            "topic": item.topic,
                            "title": item.title,
                            "kind_label": item.kind_label,
                            "reason": item.reason or "需用户手动完成",
                        }
                    )
                    log_fn(
                        "warn",
                        f"第 {item.topic} 题（{item.kind_label}）交给用户处理：{item.reason or '需手动完成'}",
                    )
                continue

            try:
                res = await page.eval(build_fill_js(item, q))
            except PwError as exc:
                res = {"ok": False, "error": str(exc)}

            if isinstance(res, dict) and res.get("ok"):
                filled_qids.append(item.qid)
                log_fn("ok", f"已填第 {item.topic} 题（{item.kind_label}）→ {item.display_answer[:50]}")
            else:
                err = str((res or {}).get("error") if isinstance(res, dict) else "填表异常")
                failed_items.append(
                    {"qid": item.qid, "topic": item.topic, "title": item.title, "error": err}
                )
                log_fn("warn", f"第 {item.topic} 题自动填写失败，交给用户：{err}")

        if not confirm:
            summary = (
                f"干跑完成：已自动填写 {len(filled_qids)} 题"
                + (f"，需用户手动处理 {len(manual_items)} 题" if manual_items else "")
                + (f"，填写失败 {len(failed_items)} 题" if failed_items else "")
                + "（未提交）"
            )
            log_fn("info", summary)
            return {
                "ok": True,
                "submitted": False,
                "filled": len(filled_qids),
                "manual": manual_items,
                "failed": failed_items,
                "summary": summary,
            }

        # 有需要页面手动完成的题或填写失败题时，先暂停交给用户在实时画面里完成
        if manual_items or failed_items:
            topics = "、".join(
                f"第{x['topic']}题" for x in (manual_items + failed_items)[:8]
            )
            handled = await _wait_human(
                "manual",
                f"以下题目需你在实时画面中手动完成（{topics}），完成后点「我已完成，继续」再提交",
            )
            if not handled:
                return {
                    "ok": False,
                    "submitted": False,
                    "filled": len(filled_qids),
                    "manual": manual_items,
                    "failed": failed_items,
                    "summary": f"存在需用户手动完成的题目（{topics}），已暂停未提交",
                }

        # 点击提交按钮
        submit_res = await _click_submit(page)
        if not submit_res.get("ok"):
            err = str(submit_res.get("error") or "找不到提交按钮")
            log_fn("error", err)
            return {
                "ok": False,
                "submitted": False,
                "filled": len(filled_qids),
                "manual": manual_items,
                "failed": failed_items,
                "summary": err,
            }
        log_fn("info", f"已点击「{submit_res.get('text', '提交')}」，等待页面回执…")

        # 轮询提交结果；遇到智能验证/滑块一律交给用户，绝不绕过
        for _ in range(15):
            await asyncio.sleep(1.0)
            if cancel is not None and cancel():
                break
            has_captcha = False
            with contextlib.suppress(PwError):
                has_captcha = bool(await page.eval(_CAPTCHA_JS))
            if has_captcha:
                handled = await _wait_human(
                    "captcha",
                    "检测到问卷星智能验证 / 滑块，请在实时画面中手动完成验证后点「我已完成，继续」",
                )
                if not handled:
                    return {
                        "ok": False,
                        "submitted": False,
                        "filled": len(filled_qids),
                        "manual": manual_items,
                        "failed": failed_items,
                        "summary": "遇到智能验证/滑块，等待人工完成已取消",
                    }
                continue

            text = ""
            with contextlib.suppress(PwError):
                text = str(await page.text("body") or "")
            cur_url = str(getattr(page, "url", "") or "").lower()
            if (
                any(m in text for m in _SUBMIT_OK_MARKERS)
                or "complete" in cur_url
            ):
                score_match = _SCORE_RE.search(text)
                score_text = score_match.group(0).strip() if score_match else ""
                summary = f"提交成功（已填 {len(filled_qids)} 题" + (f"，{score_text}" if score_text else "") + "）"
                log_fn("ok", summary)
                return {
                    "ok": True,
                    "submitted": True,
                    "filled": len(filled_qids),
                    "score_text": score_text,
                    "manual": manual_items,
                    "failed": failed_items,
                    "summary": summary,
                }

            # 检查是否有前端必填校验错误提示
            val_err = ""
            with contextlib.suppress(PwError):
                val_err = str(
                    await page.eval(
                        "(() => { const e = Array.from(document.querySelectorAll('.errorMessage, .ui-popup-active'))"
                        ".find(n => (n.innerText || '').trim() && (n.offsetWidth || n.offsetHeight));"
                        " return e ? e.innerText.trim().slice(0, 120) : ''; })()"
                    )
                    or ""
                )
            if val_err:
                log_fn("warn", f"页面校验提示：{val_err}")
                handled = await _wait_human(
                    "manual",
                    f"页面提示未完成项：{val_err}。请在实时画面补齐并提交，或完成后点「我已完成，继续」",
                )
                if not handled:
                    return {
                        "ok": False,
                        "submitted": False,
                        "filled": len(filled_qids),
                        "manual": manual_items,
                        "failed": failed_items,
                        "summary": f"页面校验未通过：{val_err}",
                    }

        return {
            "ok": False,
            "submitted": False,
            "filled": len(filled_qids),
            "manual": manual_items,
            "failed": failed_items,
            "summary": "已点击提交，但 15 秒内未检测到明确提交成功回执，请人工确认",
        }


async def _click_next_page(page: Any) -> bool:
    script = """(() => {
      const sels = ['#divNext a', '#divNext', '.next', 'a.next'];
      for (const s of sels) {
        const el = document.querySelector(s);
        if (el && (el.offsetWidth || el.offsetHeight)) { el.click(); return true; }
      }
      const btn = Array.from(document.querySelectorAll('a, button, input[type=button]'))
        .find(n => ['下一页', '下一题'].includes((n.innerText || n.value || '').trim()) && (n.offsetWidth || n.offsetHeight));
      if (btn) { btn.click(); return true; }
      return false;
    })()"""
    try:
        return bool(await page.eval(script))
    except Exception:  # noqa: BLE001
        return False


async def _click_submit(page: Any) -> dict[str, Any]:
    script = """(() => {
      const sels = ['#ctlNext', '#submit_button', '.submitbtn', 'a.submitbtn', 'input[type=submit]'];
      for (const s of sels) {
        const el = document.querySelector(s);
        if (el && (el.offsetWidth || el.offsetHeight)) {
          const text = (el.innerText || el.value || '提交').trim();
          el.click();
          return { ok: true, text };
        }
      }
      const hit = Array.from(document.querySelectorAll('a, button, input[type=button], input[type=submit]'))
        .find(n => ['提交', '交卷', '完成并提交'].includes((n.innerText || n.value || '').trim()) && (n.offsetWidth || n.offsetHeight));
      if (hit) {
        const text = (hit.innerText || hit.value || '提交').trim();
        hit.click();
        return { ok: true, text };
      }
      return { ok: false, error: '页面上未找到提交按钮（#ctlNext / #submit_button）' };
    })()"""
    try:
        res = await page.eval(script)
        return res if isinstance(res, dict) else {"ok": False, "error": "提交按钮脚本返回异常"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"点击提交失败：{exc}"}
