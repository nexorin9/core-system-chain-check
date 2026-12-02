"""主屏视觉骨架的回归测试。

界面骨架阶段的验收口径（task 3）：

* 静态资源齐备（页面 / 样式 / 脚本），且页面引用设计令牌而不是自带色值；
* 七态齐备：默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载 / 空与错；
* 表格要素齐备：粘性表头、行悬停、数值列 tabular-nums + 右对齐、空态给下一步动作；
* 有 ``prefers-reduced-motion`` 降级块；
* 不散写色值、不用 emoji 当图标；
* 静态服务真能起：``/`` 返回 200 并渲染骨架，``/tokens.css`` 回源到设计令牌。
"""

from __future__ import annotations

import re
import threading
import urllib.request

import pytest

from csqc.web.serve import STATIC_DIR, TOKENS_CSS, build_server

INDEX_HTML = STATIC_DIR / "index.html"
STYLES_CSS = STATIC_DIR / "styles.css"
APP_JS = STATIC_DIR / "app.js"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
PX_FONT_RE = re.compile(r"font-size\s*:\s*\d+px", re.I)
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]"
)


@pytest.fixture(scope="module")
def skeleton_server():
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


def test_static_assets_exist():
    """页面、样式、脚本、令牌四件套齐备。"""
    for path in (INDEX_HTML, STYLES_CSS, APP_JS, TOKENS_CSS):
        assert path.is_file(), f"缺少文件：{path}"
    assert TOKENS_CSS.name == "tokens.css"
    assert TOKENS_CSS.parent.parent.name == "design-system"


def test_page_references_tokens_and_has_no_bare_values():
    """页面只引用令牌，不自带色值、不用 emoji 当图标。"""
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert 'href="tokens.css"' in html
    assert 'href="styles.css"' in html
    assert 'src="app.js"' in html
    assert not HEX_RE.search(html), "页面里出现了裸色值"
    assert not EMOJI_RE.search(html), "页面里出现了 emoji"


def test_seven_states_present():
    """七态齐备：默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载 / 空与错。"""
    html = INDEX_HTML.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    # 默认 / 悬停 / 按下 / 焦点可见 / 禁用
    assert ":hover" in css
    assert ":active" in css
    assert ":focus-visible" in css
    assert "[disabled]" in css
    # 加载 / 空 / 错三个数据态容器
    for state in ("loading", "ready", "empty", "error"):
        assert f'data-state="{state}"' in html or f'body[data-state="{state}"]' in css
    assert "region--loading" in html
    assert "region--empty" in html
    assert "region--error" in html
    # 空态必须给下一步动作，不能只是一张空白页
    assert "state__desc" in html
    assert html.count("下一步") >= 1 or html.count("重试") >= 1


def test_table_has_sticky_header_hover_and_tabular_numbers():
    """核查类主界面：粘性表头、行悬停、数值列等宽右对齐。"""
    css = STYLES_CSS.read_text(encoding="utf-8")
    assert "position: sticky" in css
    assert "tbody tr:hover" in css
    assert "font-variant-numeric: tabular-nums" in css
    assert "text-align: right" in css
    assert "max-height" in css and "overflow: auto" in css, "长表需要滚动容器"


def test_reduced_motion_fallback_exists():
    """必须有 prefers-reduced-motion 降级块。"""
    css = STYLES_CSS.read_text(encoding="utf-8")
    assert "prefers-reduced-motion" in css
    assert "transition-duration: 0ms" in css


def test_stylesheet_has_no_bare_values():
    """样式表里除令牌外不散写色值与 px 字号。"""
    css = STYLES_CSS.read_text(encoding="utf-8")
    assert not HEX_RE.search(css), "样式表里出现了裸色值"
    assert not PX_FONT_RE.search(css), "样式表里出现了 px 字号"
    # 字号必须由令牌派生
    assert "calc(var(--text-" in css


def test_only_one_primary_button_per_screen():
    """一屏一个主角：主屏只有一个主按钮，二次确认弹层是另一个表面。

    主屏（证据抽屉里的「确认并生成整改单」）只留一个主按钮；
    批量确认的二次确认是**覆盖式浮层**，它自己的「确认」是弹层的主角，
    浮层打开时主屏那个按钮点不到——所以两处主按钮不构成「两个同权重主角」。
    """
    html = INDEX_HTML.read_text(encoding="utf-8")
    modal_at = html.index('data-role="modal"')
    main_screen = html[:modal_at]
    overlay = html[modal_at:]

    assert main_screen.count("btn--primary") == 1, "主屏只能有一个主按钮"
    assert overlay.count("btn--primary") == 1, "弹层里只留一个主按钮（确认）"

    # 弹层必须是覆盖式浮层（position: fixed + 铺满），否则它就不是独立表面。
    css = STYLES_CSS.read_text(encoding="utf-8")
    modal_css = css[css.index(".modal {"):css.index(".modal[hidden]")]
    assert "position: fixed" in modal_css
    assert "inset: 0" in modal_css


def test_static_server_serves_page_and_tokens(skeleton_server):
    """真起服：/ 返回 200 且渲染骨架；/tokens.css 回源到设计令牌。"""
    with urllib.request.urlopen(f"{skeleton_server}/", timeout=10) as response:
        assert response.status == 200
        body = response.read().decode("utf-8")
    assert "断点墙" in body
    assert "region--loading" in body
    assert "证据与依据" in body

    with urllib.request.urlopen(f"{skeleton_server}/tokens.css", timeout=10) as response:
        assert response.status == 200
        css = response.read().decode("utf-8")
    assert "--color-primary" in css
    assert css == TOKENS_CSS.read_text(encoding="utf-8"), "令牌必须回源，不能是副本"


def test_static_server_serves_assets(skeleton_server):
    """样式与脚本同样可取，避免 404 的静态页。"""
    for path, needle in (("/styles.css", ".panel--drawer"), ("/app.js", "applyState")):
        with urllib.request.urlopen(f"{skeleton_server}{path}", timeout=10) as response:
            assert response.status == 200
            assert needle in response.read().decode("utf-8")
