"""界面四：三态 / 反馈 / 焦点与动效 / 响应式两档 的回归测试。

界面四（task 38）的验收口径：

* **三态**：加载态带进度提示（不是白板）；空态分「本批没断点」与「筛选没结果」
  两句话，各给下一步动作；错态给可读原因 + 重试按钮；
* **反馈**：toast 四种语气（成功 / 失败 / 待重发 / 幂等命中）；破坏性操作
  （批量确认 / 批量驳回 / 批量开整改单）一律先过二次确认；批量驳回理由必填；
* **焦点与动效**：所有可交互元素有 :focus-visible；动效只留三处
  （按钮按下 1px 位移 / 面板 240ms / 视图切换 320ms），不动 top/left/width/height；
  ``prefers-reduced-motion`` 下全部关闭；
* **响应式两档**：1440（90rem）与 768（48rem），768 下断点墙降为单列、
  链图等比缩放不塌。

这些是**结构断言**（不依赖浏览器）；真实 DOM 行为另由
``scripts/verify_ui_states.cjs``（jsdom，可选开发检查）核验。
"""

from __future__ import annotations

import re
import threading
import urllib.request

import pytest

from csqc.web.serve import STATIC_DIR, build_server

INDEX_HTML = STATIC_DIR / "index.html"
STYLES_CSS = STATIC_DIR / "styles.css"
APP_JS = STATIC_DIR / "app.js"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
PX_FONT_RE = re.compile(r"font-size\s*:\s*\d+px", re.I)
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]"
)
TRANSITION_RE = re.compile(r"transition[^;]*;", re.I)
FORBIDDEN_MOVE_RE = re.compile(r"\b(top|left|right|bottom|width|height)\b", re.I)


@pytest.fixture(scope="module")
def static_server():
    """起一个静态服务（随机端口），供真起服断言用。"""
    server = build_server("127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _html() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


def _css() -> str:
    return STYLES_CSS.read_text(encoding="utf-8")


def _js() -> str:
    return APP_JS.read_text(encoding="utf-8")


# ---------- 三态 ----------


def test_every_panel_has_loading_empty_and_error_regions():
    """四个面板（住院列表 / 断点墙 / 证据抽屉 / 制度链）各自带三态容器。"""
    html = _html()
    for panel in (
        'class="panel panel--visits"',
        'class="panel panel--wall"',
        'class="panel panel--drawer"',
        'class="panel panel--chain"',
    ):
        assert panel in html, f"缺面板：{panel}"
    assert html.count("region region--loading") >= 4
    assert html.count("region region--empty") >= 4
    assert html.count("region region--error") >= 4


def test_loading_states_carry_progress_hint():
    """加载态带进度提示：一行字说明在忙到哪儿了，不是白板。"""
    html = _html()
    js = _js()
    assert 'data-role="wall-loading-hint"' in html
    assert 'data-role="visits-loading-hint"' in html
    # 提示由脚本更新，不是写死在页面里
    assert "function loadingHint(" in js
    assert re.search(r'loadingHint\(\s*"wall-loading-hint"', js) is not None
    assert re.search(r'loadingHint\(\s*"visits-loading-hint"', js) is not None
    # 加载态把这一块标成 busy，读屏软件知道它在忙
    assert 'setAttribute("aria-busy"' in js


def test_empty_states_give_next_action():
    """空态各给下一步动作：没有批次、没有断点都有去处。"""
    html = _html()
    assert 'data-role="visits-retry"' in html, "没批次时没给出重读动作"
    assert 'data-role="wall-empty-clear"' in html, "筛选没结果时没给出清除筛选"
    assert 'data-role="wall-empty-next"' in html, "本批没断点时没给出看下一批"
    # 空态与错态的按钮都不是摆设：脚本里真的接了线
    js = _js()
    assert 'function wireRetryButtons()' in js
    assert 'function renderEmptyWall()' in js


def test_empty_state_distinguishes_filtered_from_batch():
    """「筛选没结果」与「本批没断点」说两句话，不混成一句。"""
    js = _js()
    assert "function hasActiveFilters()" in js
    body = js[js.index("function renderEmptyWall()") :]
    body = body[: body.index("\n  }\n")]
    assert "当前筛选下没有断点" in body
    assert "本批没有发现断点" in body


def test_error_states_give_reason_and_retry():
    """错态给可读原因 + 重试按钮（错态不是死路）。"""
    html = _html()
    js = _js()
    for role in ("wall-retry", "visits-retry", "drawer-retry", "chain-retry"):
        assert f'data-role="{role}"' in html, f"错态缺少重试按钮：{role}"
    assert 'data-role="wall-error-desc"' in html
    assert 'data-role="drawer-error-desc"' in html
    # 错态文案由脚本写进去（带真实原因，不是模板话）
    assert 'wall-error-desc' in js
    assert 'drawer-error-desc' in js
    assert "断点清单取不到" in js


def test_region_state_switches_aria_busy():
    """三态切换同时维护 aria-busy。"""
    js = _js()
    body = js[js.index("function setRegionState(") :]
    body = body[: body.index("\n  }\n")]
    assert "aria-busy" in body
    assert 'name === "loading"' in body


# ---------- 反馈 ----------


def test_toast_supports_four_tones():
    """反馈分四种语气：成功 / 失败 / 待重发 / 幂等命中。"""
    js = _js()
    css = _css()
    body = js[js.index("function toast(") :]
    body = body[: body.index("\n  }\n")]
    for tone in ("ok", "error", "warn", "info"):
        assert f'"{tone}"' in body, f"toast 少了 {tone} 语气"
    assert ".toast--warn" in css
    assert ".toast--info" in css
    # 待重发用警告色，失败用危险色，别混
    assert ".toast--error" in css


def test_destructive_actions_require_second_confirmation():
    """破坏性操作一律先弹二次确认：批量确认 / 批量驳回 / 批量开整改单。"""
    js = _js()
    for func in ("wireBulkConfirm", "wireBulkReject", "wireBulkIssue"):
        body = js[js.index(f"function {func}(") :]
        body = body[: body.index("\n  }\n")]
        assert "askConfirm(" in body, f"{func} 没有二次确认"
    # 逐条确认 / 驳回 / 开单也各自有弹层
    for func in ("confirmCurrent", "rejectCurrent", "issueCurrent"):
        body = js[js.index(f"function {func}(") :]
        body = body[: body.index("\n  }\n")]
        assert "askConfirm(" in body, f"{func} 没有二次确认"


def test_bulk_reject_requires_reason():
    """批量驳回理由必填：理由为空时「确认」点不动。"""
    html = _html()
    js = _js()
    assert 'data-role="modal-reason"' in html
    assert 'data-role="modal-reason-input"' in html
    assert 'data-role="modal-reason-error"' in html
    body = js[js.index("function askConfirm(") :]
    body = body[: body.index("\n  }\n")]
    assert "opts.reason" in body
    assert "reasonInput.value.trim()" in body
    assert "ok.disabled = true" in body


def test_bulk_issue_reports_pending_resend():
    """出站失败进「待重发」要摆出来，不能让人以为单开成了。"""
    js = _js()
    body = js[js.index("function submitBulkAction(") :]
    body = body[: body.index("\n  }\n")]
    assert "payload.retryable" in body
    assert "待重发" in body
    assert "payload.idempotent_hit" in body
    # 单条动作同样区分「开成了」与「进了待重发队列」
    action = js[js.index("function postAction(") :]
    action = action[: action.index("\n  }\n")]
    assert "payload.ok === false" in action
    assert "待重发" in action


def test_modal_traps_focus_and_restores_it():
    """弹层：焦点圈在里面，Esc 能退，焦点还给原处。"""
    js = _js()
    body = js[js.index("function askConfirm(") :]
    body = body[: body.index("\n  }\n")]
    assert 'event.key === "Escape"' in body
    assert 'event.key !== "Tab"' in body
    assert "previousFocus" in body
    assert "previousFocus.focus()" in body
    # 藏在 [hidden] 容器里的控件不进 Tab 序列
    assert 'closest("[hidden]")' in body


# ---------- 焦点与动效 ----------


def test_all_interactive_elements_have_focus_visible():
    """可交互元素都有 :focus-visible（键盘用户看得见自己在哪儿）。"""
    css = _css()
    block = css[css.index("a:focus-visible,") :]
    block = block[: block.index("}")]
    for selector in ("a", "button", "input", "select", "textarea", "[tabindex]"):
        assert f"{selector}:focus-visible" in block, f"缺焦点态：{selector}"


def test_motion_is_limited_to_three_places():
    """动效只留三处：按钮按下 1px / 面板 240ms / 视图切换 320ms。"""
    css = _css()
    # 1. 按钮按下 1px 位移
    assert ".btn:active:not([disabled])" in css
    assert "translateY(1px)" in css
    # 2. 面板进出 240ms
    assert "transform var(--dur-3)" in css
    # 3. 视图切换 320ms
    assert "::view-transition-old(root)" in css
    assert "animation-duration: var(--dur-4)" in css
    # 动效说明写在样式表里，别让人猜
    assert "动效三处" in css


def test_motion_does_not_animate_layout_properties():
    """动效不动 top/left/width/height（uis/UI_BASELINE.md 明确禁止）。"""
    css = _css()
    offenders = []
    for declaration in TRANSITION_RE.findall(css):
        if FORBIDDEN_MOVE_RE.search(declaration):
            offenders.append(declaration.strip())
    assert not offenders, "transition 动了布局属性：" + " / ".join(offenders)


def test_reduced_motion_turns_everything_off():
    """prefers-reduced-motion 下动效、过渡、视图过渡全部关闭。"""
    css = _css()
    block = css[css.index("@media (prefers-reduced-motion: reduce)") :]
    assert "transition-duration: 0ms !important" in block
    assert "animation-duration: 0ms !important" in block
    assert "::view-transition-group(*)" in block


def test_no_emoji_icons_and_no_bare_values():
    """不用 emoji 当图标；颜色与字号一律走令牌。"""
    html = _html()
    css = _css()
    assert not EMOJI_RE.search(html)
    assert not EMOJI_RE.search(css)
    assert not HEX_RE.search(css)
    assert not PX_FONT_RE.search(css)


# ---------- 响应式两档 ----------


def test_two_responsive_tiers_1440_and_768():
    """响应式两档：1440（90rem）与 768（48rem）。"""
    css = _css()
    assert "@media (max-width: 90rem)" in css, "缺 1440 档"
    assert "@media (max-width: 48rem)" in css, "缺 768 档"
    # 中间宽度不再单独设档
    assert "@media (max-width: 75rem)" not in css
    assert "@media (max-width: 56rem)" not in css


def test_narrow_viewport_collapses_to_single_column():
    """768 下断点墙降为单列，工具栏换行，宽表横向滚动。"""
    css = _css()
    narrow = css[css.index("@media (max-width: 48rem)") :]
    narrow = narrow[: narrow.index("\n}\n") + 3]
    assert "grid-template-columns: minmax(0, 1fr)" in narrow
    assert ".toolbar" in narrow
    assert "overflow-x: auto" in narrow


def test_chain_scales_instead_of_breaking_at_narrow_width():
    """链图在窄屏下等比缩放，不横向溢出。"""
    css = _css()
    block = css[css.index(".chain__svg {") :]
    block = block[: block.index("}")]
    assert "max-width: 100%" in block
    assert "height: auto" in block


def test_topbar_and_summary_wrap_instead_of_scrolling_horizontally():
    """页头与摘要条的数字组必须能折行。

    抓实测截图时真起服量过：1024 屏下文档宽 1206px、768 屏下同样 1206px，
    整页横向滚动——页头那一排（品牌 + 批次 + 运行状态 + 角色）与摘要条的
    数字组都是「不换行的一排」，父级换行也带不动它们。折行是唯一不靠
    横向滚动看内容的办法，所以这两组各自都要能换行。
    """
    css = _css()
    for selector in (".topbar {", ".summary__metrics {"):
        block = css[css.index(selector) :]
        block = block[: block.index("}")]
        assert "flex-wrap: wrap" in block, f"{selector} 没有换行，窄屏会横向滚动"


# ---------- 真起服 ----------


def test_static_server_serves_states_and_feedback(static_server):
    """真起服：页面 200，且三态 / 反馈 / 批量操作的结构都在。"""
    with urllib.request.urlopen(f"{static_server}/", timeout=10) as response:
        assert response.status == 200
        body = response.read().decode("utf-8")
    for needle in (
        "断点墙",
        "region--loading",
        "region--empty",
        "region--error",
        'data-role="wall-retry"',
        'data-role="bulk-bar"',
        'data-role="bulk-issue"',
        'data-role="bulk-reject"',
        'data-role="modal-reason"',
        'data-role="toast-stack"',
    ):
        assert needle in body, f"页面里缺：{needle}"

    with urllib.request.urlopen(f"{static_server}/app.js", timeout=10) as response:
        assert response.status == 200
        js = response.read().decode("utf-8")
    assert "wireRetryButtons" in js
    assert "withViewTransition" in js
