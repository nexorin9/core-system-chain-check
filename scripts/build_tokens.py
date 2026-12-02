#!/usr/bin/env python3
"""设计令牌的渲染与体检。

单一事实来源是 ``design-system/default/tokens.json``（W3C Design Tokens 格式）；
``design-system/default/tokens.css`` 是它的 CSS 投影，由本脚本渲染，**不要手改**。
两份文件由同一份数据生成，因此不可能漂移。

用法::

    python scripts/build_tokens.py           # 渲染并写回 tokens.css
    python scripts/build_tokens.py --check   # 体检（不改文件）：
                                             #   1. tokens.css 与 tokens.json 是否一致
                                             #   2. CSS 变量名集合与 JSON 令牌路径集合是否相等
                                             #   3. design-system/ 之外是否散写了色值 / px 字号

约定：CSS 变量名 = ``--`` + 令牌路径，路径分隔符换成连字符（``text.2xs`` → ``--text-2xs``）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOKENS_JSON = PROJECT_ROOT / "design-system" / "default" / "tokens.json"
TOKENS_CSS = PROJECT_ROOT / "design-system" / "default" / "tokens.css"

# 与 cf_ui_ref.py 的机检口径保持一致：只扫代码文件，跳过依赖目录与令牌目录
CODE_EXTS = {
    ".css", ".scss", ".sass", ".less", ".html", ".htm", ".js", ".jsx", ".ts",
    ".tsx", ".vue", ".svelte", ".py", ".qss", ".xml", ".kt", ".dart",
}
SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "dist", "build", "out", "target",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "uis",
    "githubs", "domain", ".next", ".nuxt", "coverage", "site-packages", "logs",
}
TOKEN_FILE_NAMES = {"tokens.css", "tokens.json", "theme.qss", "theme.py", "MASTER.md", "DESIGN.md"}

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
PX_FONT_RE = re.compile(r"font-size\s*:\s*\d+px", re.I)

GROUP_TITLES = {
    "color": "色板 · 主色 / 语义四色 / 中性色（颜色不单独承载含义，必须配图标与文字）",
    "font": "字体族与字重（中文系统栈，不联网加载字体）",
    "text": "字号阶梯与行高（界面基数 14，正文不小于 12）",
    "space": "间距栅格（4 为基数，8 为主格）",
    "radius": "圆角三级（卡片 / 浮层 / 模态）",
    "shadow": "阴影三级（禁止超过三级）",
    "dur": "动效时长四档",
    "ease": "缓动曲线",
    "size": "尺寸 · 表格行高 / 侧栏 / 控件 / 图标",
    "layer": "层级 · 叠放次序（粘性表头 / 浮层）",
}


# --------------------------------------------------------------------------- 令牌读取与渲染

def load_tokens(path: Path) -> Dict:
    """读取 tokens.json，返回按插入顺序排列的令牌树。"""
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path} 顶层必须是对象")
    return data


def is_token_node(node: object) -> bool:
    """一个令牌节点是带 ``$value`` 的字典；分组节点是普通字典。"""
    return isinstance(node, dict) and "$value" in node


def flatten(tokens: Dict, prefix: str = "") -> List[Tuple[str, str]]:
    """把令牌树压成 ``[(令牌路径, 取值), ...]``，保持文件里的书写顺序。"""
    out: List[Tuple[str, str]] = []
    for key, node in tokens.items():
        if key.startswith("$"):
            continue
        path = f"{prefix}{key}"
        if is_token_node(node):
            out.append((path, str(node["$value"])))
        elif isinstance(node, dict):
            out.extend(flatten(node, f"{path}."))
    return out


def css_var_name(path: str) -> str:
    """``text.2xs`` → ``--text-2xs``。"""
    return "--" + path.replace(".", "-")


def render_css(tokens: Dict) -> str:
    """把令牌树渲染成 tokens.css（单块 :root，按分组加注释）。"""
    lines = [
        "/* ============================================================",
        " * 核心制度执行链核查系统 · 设计令牌（浅色一套）",
        " * 本文件由 design-system/default/tokens.json 渲染生成，请勿手改。",
        " * 改色 / 改字号 / 改间距：请改 tokens.json，然后跑",
        " *     python scripts/build_tokens.py",
        " * 硬约束：uis/UI_BASELINE.md（令牌先行 / 一屏一个主角 / 七态齐备）",
        " * ============================================================ */",
        "",
        ":root {",
    ]
    for group, node in tokens.items():
        if group.startswith("$") or not isinstance(node, dict):
            continue
        title = GROUP_TITLES.get(group, group)
        lines.append(f"  /* === {group} · {title} === */")
        for path, value in flatten({group: node}):
            lines.append(f"  {css_var_name(path)}: {value};")
        lines.append("")
    if lines[-1] == "":
        lines.pop()
    lines.append("}")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- 体检

def iter_code_files(root: Path):
    """遍历项目内的代码文件（跳过依赖目录、缓存目录与令牌目录）。"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            p = Path(dirpath) / fn
            if p.suffix.lower() in CODE_EXTS:
                yield p


def check_same_name_set(tokens: Dict, css_text: str) -> Tuple[bool, str]:
    """CSS 变量名集合必须与 JSON 令牌路径集合完全相等。"""
    json_paths = {css_var_name(path) for path, _ in flatten(tokens)}
    css_vars = set(re.findall(r"(--[a-z0-9-]+)\s*:", css_text))
    only_json = sorted(json_paths - css_vars)
    only_css = sorted(css_vars - json_paths)
    if only_json or only_css:
        msg = []
        if only_json:
            msg.append(f"只在 JSON 里有：{only_json}")
        if only_css:
            msg.append(f"只在 CSS 里有：{only_css}")
        return False, "；".join(msg)
    return True, f"变量名集合相等（{len(json_paths)} 个）"


def check_no_bare_values(root: Path) -> Tuple[bool, str]:
    """design-system/ 之外不得散写色值；不得出现 px 字号。"""
    hits: List[str] = []
    px_hits: List[str] = []
    for p in iter_code_files(root):
        rel = p.relative_to(root).as_posix()
        if "design-system" in rel or p.name in TOKEN_FILE_NAMES or "tokens" in p.name:
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        n_hex = len(HEX_RE.findall(text))
        if n_hex:
            hits.append(f"{rel}（{n_hex} 处色值）")
        n_px = len(PX_FONT_RE.findall(text))
        if n_px:
            px_hits.append(f"{rel}（{n_px} 处 px 字号）")
    if hits or px_hits:
        parts = []
        if hits:
            parts.append("散写色值：" + "、".join(hits))
        if px_hits:
            parts.append("px 字号：" + "、".join(px_hits))
        return False, "；".join(parts)
    return True, "design-system/ 之外 0 处散写色值、0 处 px 字号"


def check_css_up_to_date(tokens: Dict, css_text: str) -> Tuple[bool, str]:
    """tokens.css 必须与当前 tokens.json 的渲染结果一致。"""
    expected = render_css(tokens)
    if expected != css_text:
        return False, "tokens.css 与 tokens.json 不一致，请跑 python scripts/build_tokens.py"
    return True, "tokens.css 与 tokens.json 一致"


def run_check(root: Path) -> int:
    tokens = load_tokens(TOKENS_JSON)
    css_text = TOKENS_CSS.read_text(encoding="utf-8") if TOKENS_CSS.exists() else ""
    if not css_text:
        print(f"FAIL  找不到 {TOKENS_CSS}")
        return 1
    results = [
        check_css_up_to_date(tokens, css_text),
        check_same_name_set(tokens, css_text),
        check_no_bare_values(root),
    ]
    failed = False
    for ok, msg in results:
        print(f"{'PASS' if ok else 'FAIL'}  {msg}")
        failed = failed or not ok
    total = len(flatten(tokens))
    print(f"令牌总数：{total}")
    return 1 if failed else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="渲染与体检设计令牌")
    ap.add_argument("--check", action="store_true", help="只体检，不写文件")
    ap.add_argument("--root", default=str(PROJECT_ROOT), help="项目根目录（体检用）")
    args = ap.parse_args(argv)

    if args.check:
        return run_check(Path(args.root).resolve())

    tokens = load_tokens(TOKENS_JSON)
    TOKENS_CSS.parent.mkdir(parents=True, exist_ok=True)
    TOKENS_CSS.write_text(render_css(tokens), encoding="utf-8")
    print(f"已写入 {TOKENS_CSS.relative_to(PROJECT_ROOT)}（{len(flatten(tokens))} 个令牌）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
