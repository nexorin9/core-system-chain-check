# 图标说明

界面图标统一用 **Lucide**（SVG，MIT 许可），**不引 CDN**——院内网出不去。

## 为什么内联成 symbol 而不是单独放 svg 文件

- `src/csqc/web/static/index.html` 顶部有一个隐藏的 `<svg class="icon-sprite">`，
  里面每个图标是一个 `<symbol id="i-xxx" viewBox="0 0 24 24">`；
- 页面里用 `<svg class="icon"><use href="#i-xxx"/></svg>` 引用；
- 这样图标能继承文字颜色（`currentColor`）、随字号缩放，且**不需要额外网络请求**——
  浏览器对外部 svg 的 `<use>` 引用支持不一致，内联 symbol 在任何浏览器都能用；
- 图标含义一律**与文字同时出现**（「时间倒挂」= 箭头图标 + 四个字），不靠图标单独表意。

## 本轮用到的图标

| id | 含义 | 用在哪 |
|----|------|--------|
| `i-shield-check` | 合规 / 制度 | 页头标识、空态图标 |
| `i-alert` | 断点 | 备用（断点徽标当前用倒挂箭头） |
| `i-help` | 待人工判定 | 拒判徽标 |
| `i-search` | 筛选 | 住院列表搜索框 |
| `i-x` | 关闭 | 证据抽屉关闭按钮 |
| `i-chevron-left` / `i-chevron-right` | 翻页 | 分页控件 |
| `i-chevron-down` | 下拉 | 原生 select 的语义补充 |
| `i-filter` | 筛选条件 | 工具条备用 |
| `i-refresh` | 重试 / 重置 | 错态重试、工具条重置 |
| `i-inbox` | 没有批次 | 空态 |
| `i-file-text` | 静态模式（数据只取一次） | 页头连接态状态标 |
| `i-plug-off` | 数据源不可用 | 错态与摘要条告警 |
| `i-clock` | 时间戳 | 采信文书 |
| `i-external-link` | 点回原文 | 证据抽屉 |
| `i-clipboard-check` | 条款依据 | 抽屉标题、数据源状态 |
| `i-users` | 住院列表 | 左栏标题 |
| `i-arrow-down-left` | 时序倒挂 | 判定徽标 |
| `i-check` | 已确认 | 状态徽标备用 |
| `i-circle-dot` | 中间态 | 状态徽标备用 |
| `i-user` | 角色 | 页头角色标签 |
| `i-list-checks` | 断点墙 | 主区标题 |
| `i-git-branch` | 制度执行链 | 链图浮层标题、断点墙「制度链图」入口 |
| `i-zoom-in` / `i-zoom-out` | 放大 / 缩小 | 链图浮层缩放按钮 |
| `i-maximize` | 适应窗口 | 链图浮层复位按钮 |
| `i-send` | 外发整改单 | 证据抽屉「开整改单」按钮 |
| `i-ban` | 剔除 / 驳回 | 证据抽屉「驳回」按钮、未采信文书标记 |

## 新增图标的规矩

1. 图形取自 Lucide 官方同名图标（24×24 视框、`stroke-width: 2`、圆角线帽）；
2. 复制它的 `<path>` / `<circle>` 到对应的 `<symbol>`，**不要**改成 emoji，也不要用 PNG；
3. 图标颜色一律继承 `currentColor`，**不**在 symbol 里写死颜色；
4. 尺寸只用 `--size-icon-sm / md / lg` 三档。
