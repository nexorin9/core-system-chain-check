# Design System Master File

> **LOGIC:** 本文件是**令牌速查表**，不是施工图。施工图看 `docs/DESIGN.md`（哪组令牌用在哪、
> 为什么这么定）。页面级覆盖写在 `design-system/pages/<page-name>.md`，其规则覆盖本文件。
>
> **令牌真源是 `design-system/default/tokens.json`**；`tokens.css` 由
> `python scripts/build_tokens.py` 渲染生成，禁止手改。
> 硬约束：`uis/UI_BASELINE.md`。

---

**Project:** 核心制度执行链核查系统
**Stack:** web（FastAPI + 原生 HTML/CSS/JS，不引 UI 框架、不引图表库）
**Modes:** 仅浅色一套（院内工位机白天长时使用，深色不是本产品优势点，理由见 `docs/ui-stack.md`）
**Token files:** `tokens.json`（W3C Design Tokens Community Group JSON）· `tokens.css`（`:root` 自定义属性）
**Token count:** 86
**Design Dials:** 动效克制（只有三处）· 信息密度高（核查类表格）· 变化度低（稳定、可预期）

---

## 色板

### 中性

| 角色 | 令牌 | 值 | 用法 |
|------|------|-----|------|
| 页面背景 | `--color-bg-page` | `#F7F8FA` | 页面底色 |
| 卡片背景 | `--color-bg-surface` | `#FFFFFF` | 卡片、表格、抽屉 |
| 次级底色 | `--color-bg-subtle` | `#F1F4F6` | 表头底、斑马纹 |
| 分隔线 | `--color-border` | `#E3E7EA` | 1px hairline |
| 强分隔线 | `--color-border-strong` | `#CBD3D9` | 输入框边框、选中行左线 |
| 主文字 | `--color-text` | `#1A1F24` | 正文、标题 |
| 次要文字 | `--color-text-secondary` | `#5B6670` | 说明、时间、依据 |
| 占位文字 | `--color-text-placeholder` | `#98A2AC` | placeholder、禁用态 |
| 反白文字 | `--color-text-inverse` | `#FFFFFF` | 深底文字 |

### 主色（唯一）

| 角色 | 令牌 | 值 |
|------|------|-----|
| 主色 | `--color-primary` | `#1F6FEB` |
| 悬停 | `--color-primary-hover` | `#1A5FCB` |
| 按下 | `--color-primary-active` | `#164FA8` |
| 浅底 | `--color-primary-soft` | `#EAF1FD` |
| 主色上文字 | `--color-on-primary` | `#FFFFFF` |
| 焦点环 | `--color-ring` | `#0B4BC4` |

### 语义四色

| 语义 | 令牌 | 值 | 浅底 | 本产品对应状态 |
|------|------|-----|------|----------------|
| 成功 | `--color-success` | `#067647` | `#E7F5EE` | 合规、已闭环 |
| 危险 | `--color-danger` | `#B42318` | `#FCEBE9` | 断点、时序倒挂、判定异常 |
| 警告 | `--color-warning` | `#B54708` | `#FDF1E3` | 待判定、待确认、数据源降级 |
| 信息 | `--color-info` | `#175CD3` | `#EAF1FD` | 提示与说明、条款依据链接 |
| 判不了 | `--color-undecided` | `#5B6670` | `#F1F4F6` | 拒判 / 缺字段 / 不适用（中性灰，非语义色） |

颜色**不单独承载含义**：每个状态同时配图标与文字。

### 制度链图

| 令牌 | 值 | 用法 |
|------|-----|------|
| `--color-chain-edge` | `#C6D0D8` | 依赖边 |
| `--color-chain-node` | `#FFFFFF` | 制度节点底 |
| `--color-chain-missing` | `#B7C0C8` | 缺环虚线占位 |
| `--color-chart-grid` | `#EDF0F2` | 时间轴网格线 |

---

## 字体

| 令牌 | 值 | 说明 |
|------|-----|------|
| `--font-sans` | `-apple-system, BlinkMacSystemFont, "PingFang SC", "HarmonyOS Sans SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif` | 中文系统栈，不联网加载 |
| `--font-mono` | `ui-monospace, "SF Mono", Menlo, Consolas, "Liberation Mono", monospace` | 文书号、条款号、时间戳 |

字号阶梯（声明处用 rem）：`--text-2xs 11px` · `--text-xs 12px` · `--text-sm 13px` ·
`--text-base 14px` · `--text-lg 16px` · `--text-xl 20px` · `--text-2xl 26px` · `--text-3xl 32px`。
行高：`--text-line-tight 1.25` / `--text-line-normal 1.5` / `--text-line-table 1.35` / `--text-line-number 1.1`。
字重：`--font-weight-regular 400` / `--font-weight-medium 500` / `--font-weight-semibold 600`（不用 700）。

数值列：`font-variant-numeric: tabular-nums` + 右对齐。

---

## 间距 · 圆角 · 阴影 · 尺寸

| 组 | 令牌 |
|----|------|
| 间距 | `--space-1 4px` · `2 8px` · `3 12px` · `4 16px` · `5 20px` · `6 24px` · `8 32px` · `10 40px` |
| 圆角 | `--radius-sm 4px` · `--radius-md 6px` · `--radius-lg 10px` · `--radius-pill 999px` |
| 阴影 | `--shadow-1` 卡片轻抬 · `--shadow-2` 浮层抽屉 · `--shadow-3` 模态 toast（不超过三级） |
| 行高 | `--size-row 36px` · `--size-row-compact 32px` · `--size-row-active 44px` · `--size-header 40px` |
| 布局 | `--size-sidebar 240px` · `--size-content-max 1280px` |
| 控件 | `--size-control-sm 32px` · `--size-control-md 36px` · `--size-control-lg 44px` |
| 图标 | `--size-icon-sm 14px` · `--size-icon-md 16px` · `--size-icon-lg 20px` |

---

## 动效

| 令牌 | 值 | 用途 |
|------|-----|------|
| `--dur-1` | 120ms | 按钮按下（`translateY(1px)` + 阴影收紧）、勾选 |
| `--dur-2` | 180ms | 悬停、展开、tooltip |
| `--dur-3` | 240ms | 面板、抽屉、弹窗进出 |
| `--dur-4` | 320ms | 批次切换 / 路由过渡（优先 CSS View Transitions） |

缓动：`--ease-in` `cubic-bezier(.2,.8,.2,1)` · `--ease-out` `cubic-bezier(.4,0,1,1)` · `--ease-inout` `ease-in-out`。

**全产品只用这三处**：按钮按下 120ms · 抽屉进出 240ms · 批次切换 320ms。其余静态。
降级：`@media (prefers-reduced-motion: reduce)` 内四档时长归 0、位移取消、View Transitions 关闭。

---

## 组件速查

```css
/* 主按钮：每屏只允许一个 */
.btn-primary {
  height: var(--size-control-md);
  padding: 0 var(--space-4);
  border-radius: var(--radius-md);
  background: var(--color-primary);
  color: var(--color-on-primary);
  font-size: calc(var(--text-base) / 16 * 1rem);
  transition: background var(--dur-1) var(--ease-inout),
              transform var(--dur-1) var(--ease-inout);
}
.btn-primary:hover  { background: var(--color-primary-hover); }
.btn-primary:active { background: var(--color-primary-active);
                      transform: translateY(1px); }
.btn-primary:disabled { background: var(--color-bg-subtle);
                        color: var(--color-text-placeholder); cursor: not-allowed; }

/* 焦点：所有可交互元素统一 */
:focus-visible { outline: 2px solid var(--color-ring); outline-offset: 2px; }

/* 表格数值列 */
.num { font-variant-numeric: tabular-nums; text-align: right; }

/* 状态徽标：颜色 + 文字同时出现 */
.badge--break    { color: var(--color-danger);  background: var(--color-danger-soft); }
.badge--pending  { color: var(--color-warning); background: var(--color-warning-soft); }
.badge--pass     { color: var(--color-success); background: var(--color-success-soft); }
.badge--unknown  { color: var(--color-undecided); background: var(--color-undecided-soft); }
```

---

## 反模式（不要做）

- ❌ 浏览器默认样式裸奔（默认按钮、默认表格、衬线正文）
- ❌ **emoji 当图标**（用 Lucide SVG）
- ❌ `outline: none` 了事
- ❌ 同屏两个同权重主按钮
- ❌ 语义色当装饰色
- ❌ 只靠颜色表达状态（必须配图标与文字）
- ❌ 把「系统没判」显示成绿色「合规」
- ❌ 深色模式（本轮只做浅色一套）
- ❌ 装饰性循环动画、动 `width/height/top/left`
- ❌ 网页端 `font-size: 14px`（用 rem）

---

## 依据

`uis/UI_BASELINE.md`（第一 / 二 / 三 / 四 / 五 / 六 / 七 / 九 节）· `docs/ui-stack.md`（六项选型决策）·
`uis/oil-ui/references/design-direction.md`（先删减、锁定主角与主动作）·
`uis/modern-web-guidance/`（表格、对话框、焦点陷阱）· `uis/ant-design/`（中后台表格惯例，仅参照不搬代码）
