# 核心制度执行链核查系统

> 质控科把每周一批住院病历清单投进 `inbox/batch/`，系统按条款表把每次住院的核心制度执行链拼起来，直接告诉质控员「哪一环断了、哪一步时间倒挂」；每条断点带文书 ID、时间戳与条款原文可点回核查表，质控员勾选确认后一键生成整改单推给医务科工单系统。

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|------|------------|----------|
| 质控科质控专员 | 每周一批住院病历抽查清单投进 `inbox/batch/` 之后 | 一份按住院排好的断点清单：哪条住院、哪条制度、哪个文书、哪个时间点不对、依据哪一条款，可点回原文行核对 |
| 医务科质量岗 | 新入院 / 新出院病例需要快速筛一遍核心制度执行情况 | 一份需要人工复核的清单，并把「系统没判」与「系统判为不违规」分开列，不让人误以为已经查过 |
| 临床科室主任 | 收到整改单之后 | 一条整改项到底牵连哪几份文书、缺的是哪一环、改完之后谁复核关闭 |
| 质控科质控专员 | 出等级评审与内部自查材料 | 《核心制度执行链核查表》与判定回放包，每条结论都能追到当时用的条款表版本 |

## 能力要点

- **一次投批看完一整批断点**：同一批 60 例，人工逐例拼时间线要 **11.8–16.2 小时**，本产品判定加出断点清单用 **0.28 秒**（口径与逐例数字见 `reports/benchmark.md`）
- **抓人工容易漏的那一类**：跨制度**时序倒挂**——术前讨论记录晚于手术医嘱开立，两条文书分开看都合规，串起来才看得出问题；60 例基线里人工逐环节推进时漏掉 **7 条**，本产品全部查出
- **每条断点都带依据**：条款号 + 原文摘录 + 文书 ID + 时间戳，能点回原文行，评审现场被追问「你凭什么说它违规」时答得上来
- **一次住院画成一张制度执行链**：横轴时间、纵轴制度链分层，倒挂那条边用告警色标出并把箭头指反；该发生没发生的环节用虚线占位标「未发生」
- **缺字段不猜**：缺急诊豁免标志、会诊紧急度、医师级别、手术分级等，一律进「待人工判定」并写明缺哪一项，**绝不静默当成合规**
- **条件成立才适用**：急会诊 10 分钟 / 普通会诊 24 小时、四级手术与床旁交班按声明的分支触发；住院压根没做过会诊，不会被推进待办队列
- **补记只标记不判违规**，**时间口径不可比就不硬比**：官方未规定补记违规性，产品只单列标记；条款要医嘱开立时间而来源给的是文书记录时间、或只写到日期分不出先后，一律转「待人工判定」并写明差在哪
- **整改单幂等**：同一住院同一条款重复确认只推一张单，带回执号；出站失败进待重发队列，不静默丢单；四角色权限在服务端校验，越权写入直接 403、状态不变并留审计
- **条款表改版不翻旧账**：按**记录发生的时间**选版本，历史住院仍按当时那版判；找不到适用版本时进「待人工判定」并写明版本原因
- **新数据到了只重判受影响的那次住院**：同一份数据重复送进来也不重判、不重复开单
- **通道断了不会「装作没事」**：视图列改名、主数据 401、批次列改名、出站 429 / 5xx 六类失败都可重复演练，一条命令跑完出带数字的报告

逐条口径、全部子命令与参数见 [`docs/cli.md`](docs/cli.md)；专项维护手册（归位、时间口径、条件触发、条款改版、增量判定、运维处置等）列在 `docs/` 目录。

## 快速开始

### 依赖

- Python ≥ 3.10；判定内核**不依赖**任何模型服务，断网可跑，只有取数与整改单写回需要院内网
- 院内网离线安装：`pip install -r requirements.txt` 的 wheel 先在有网机器上备好

### 安装

```bash
cd core-system-chain-check
python3 -m venv .venv && source .venv/bin/activate
pip install -e .                  # 离线环境先备 wheel：pip download -r requirements.txt -d wheels
pip install -r requirements-dev.txt   # 跑测试用
```

### 配置

凭据一律从环境变量读，代码与测试都不硬编码；缺哪一项，启动自检会明确报出来（完整变量表见 `.env.example` 与下方「关键配置项」）。

```bash
export HIS_DB_DSN='oracle+oracledb://user@host:1521/service'   # HIS/EMR 只读视图
export HIS_DB_USER='readonly_qc'; export HIS_DB_PASSWORD='...'
export MDM_BASE_URL='http://mdm.intra/api'; export MDM_TOKEN='...'   # 院内主数据
export QC_ISSUE_BASE_URL='http://qc-issue.intra'; export QC_ISSUE_TOKEN='...'  # 整改单系统
```

### 构建与验证

```bash
pytest tests/ -q                                    # 全部测试
python scripts/make_batch_sample.py --out tests/samples/batch_sample.xlsx   # 生成真实形态样例
python -m csqc.cli judge --batch tests/samples/batch_sample.xlsx --out out/breakpoints.csv   # 竖切：读表 → 带依据判定 → 落盘
```

### 一条命令验收

`scripts/verify.sh` 把下面这组命令依次执行一遍，每步打印结果，最后给一张「替身验证 / 正式对接」对照表。脚本可重复执行：每次运行先重置运行目录里的本地库、快照与已投递清单，上一轮的「整改单已开出」状态不会污染下一轮。

```bash
bash scripts/verify.sh          # 全量验收（约 2 分钟以上）
bash scripts/verify.sh --fast   # 两分钟快验：只跑竖切与常驻服务相关测试
```

脚本依次执行下面这组命令（与本节逐字一致，改一处要改两处；产物落 `out/verify/`，日志落 `data/verify/`）：

```bash
python3 -m venv .venv
pip install -e .
pip install -r requirements-dev.txt
pytest tests/ -q
python -m csqc.service --port 8765 --db data/verify/csqc.db --batch-dir data/verify/batch/
curl -sS http://127.0.0.1:8765/api/breaks
python -m csqc.cli weekly --db data/verify/csqc.db --out-dir out/verify/
```

### 主命令速查

```bash
python -m csqc.cli judge --batch inbox/batch/B2026-W48-01.xlsx --out out/breakpoints.csv  # 判定一批并出断点清单
python -m csqc.cli weekly --db data/csqc.db --out-dir out/                               # 出《核心制度执行链核查表》
python -m csqc.cli pack --db data/csqc.db --out-dir out/                                 # 出等级评审材料包（一个 zip）
python -m csqc.cli replay --visit 123456 --version 2026.12.01 --db data/csqc.db         # 按当时那版条款回放
python -m csqc.cli bench --out reports/gold-matrix.csv                                    # 金标准对拍：三个数 + 混淆矩阵
python -m csqc.service --port 8765                                                        # 常驻服务 + 浏览器实时页
```

全部子命令、参数与接口端点见 [`docs/cli.md`](docs/cli.md)。

## 命令 / API / 配置说明

### 关键配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `HIS_DB_DSN` / `HIS_DB_USER` / `HIS_DB_PASSWORD` | 无（缺失则启动自检报错） | HIS/EMR 只读视图连接串与只读账号；生产环境建议走院内密钥服务 |
| `MDM_BASE_URL` / `MDM_TOKEN` | 无 | 院内主数据 MDM 地址与访问令牌（Bearer） |
| `QC_ISSUE_BASE_URL` / `QC_ISSUE_TOKEN` | 无 | 医务科整改单系统地址与写入令牌（Bearer） |
| `CSQC_BATCH_DIR` / `CSQC_DB_PATH` / `CSQC_SNAPSHOT_DIR` | `inbox/batch/` / `data/csqc.db` / `data/snapshots` | 批次清单投递目录（服务监听此目录）；本地库路径（断点、状态、审计、待重发队列都落这里）；取数快照目录（取数失败时按这份快照降级显示） |
| `CSQC_LISTEN_HOST` / `CSQC_LISTEN_PORT` | `127.0.0.1` / `8765` | 常驻服务监听地址 |
| `CSQC_RULES_PATH` | 随包 `core_systems.yaml` | 条款表路径（默认是**版本索引**，按记录发生时间选版本） |
| `CSQC_PLACEMENT_MAP_PATH` | 随包 `placement_map.yaml` | 归位映射表路径（文书 → 制度环节，质控科维护） |
| `CSQC_LOG_PATH` / `CSQC_IDENTITY_USER_HEADER` / `_ROLES_` / `_NAME_` | `logs/csqc.log` / `X-Auth-User` / `X-Auth-Roles` / `X-Auth-Name` | 结构化日志落盘路径；院内 SSO 反代注入的身份头（头名不同院区可改） |

### CLI 子命令 / 接口端点

| 命令或路径 | 用途 | 关键参数 |
|------------|------|----------|
| `python -m csqc.cli judge` | 读批次清单、判定、导出断点清单 | `--batch`（可重复）、`--out`、`--rules` |
| `python -m csqc.cli weekly` | 导出《核心制度执行链核查表》（住院号已脱敏） | `--batch` 或 `--db`（二选一）、`--out-dir` |
| `python -m csqc.cli pack` | 导出等级评审材料包（核查表 + 断点清单 + 条款版本快照 + 判定回放 + 审计摘要） | `--batch` 或 `--db`、`--out-dir`、`--week` |
| `python -m csqc.cli cluster` | 按共因把断点归并成整改项 | `--batch`、`--out` |
| `python -m csqc.cli replay` | 按当时的条款表版本与当时的输入重跑，逐条比对历史结论 | `--visit`、`--version`、`--db` |
| `python -m csqc.cli bench` / `scale` / `baseline` / `rules` / `doctor` | 金标准对拍（三个数 + 混淆矩阵）/ 规模基线 / 人工基线对照 / 打印条款表与「判不了」清单 / 启动自检 | `--out`、`--rules`、`--db`、`--batch-dir` |
| `python -m csqc.service` | 常驻服务 + 浏览器实时页 | `--host`、`--port`、`--batch-dir`、`--db`、`--check` |
| `GET /api/breaks` / `/api/breaks/detail` | 断点清单查询（分页 / 筛选）/ 证据抽屉（条款快照、采信文书带原文行号、状态与回执） | `visit_no`、`rule_code`、`state`、`dept`、`limit` |
| `GET /api/visits` / `/api/batches` / `/api/chain/{visit_no}` / `/api/summary` / `/api/sources` / `/api/health` | 住院清单 / 已核查批次 / 制度执行链图 / 运行摘要 / 数据源健康 / 健康检查 | `batch_no`、`visit_no` |
| `GET /api/stream` | SSE 推送新断点与状态变更（`?cursor=` 断线补齐） | 事件名 `hello` / `breakpoints` / `summary` / `resync` |
| `POST /api/breaks/confirm` `/reject` `/issue` `/rectifying` `/close` | 人工动作：确认 / 驳回 / 开单 / 整改中 / 复核关闭 | `visit_no` / `rule_code` / `node_kind` / `doc_id`（驳回必带 `reason`） |
| `GET /api/audit?visit_no=…` | 判定与确认历史（审计事件 + 判定留痕 + 状态 + 回执） | `visit_no`、`rule_code`、`event_type` |

### 错误与降级

| 场景 | 表现 | 处理方式 |
|------|------|----------|
| HIS 只读视图连不上 | 保留上次成功快照并标 `stale_since` | 页面顶部提示「数据源 X 自 HH:MM 起不可用，已按最后快照显示」，并跟着失败原因 |
| 批次列被改名 | 报错「找不到表头行（需要 批次号 / 住院号 / 事件类型）」 | 错误信息指明缺哪几列，按导出模板核对后重投 |
| MDM 返回 401 / 超时 | 该源标陈旧（按最后一次成功快照显示），人员绑不上的判定转拒判进人工队列 | 不猜、不按姓名模糊匹配；换令牌后自动恢复并增量补齐 |
| 整改单系统 429 / 5xx / 幂等键命中 | 429 / 5xx 指数退避重试 3 次（1s / 2s / 4s），仍失败落待重发队列；幂等键命中返回既有回执号 | 页面显示「待重发」不静默丢单；幂等键 = 住院号 + 条款号 + 证据哈希，对端恢复后按同一把键重放 |
| 缺字段 / 口径不可比 / 出站请求体不合规 | 该住院转「待人工判定」并写明缺哪一项；不合规的请求体**一个字节都不发** | 绝不静默当成合规；状态停在「已确认」，按 `docs/qc-issue-api.md` 核对字段规范 |
| 越权推进断点状态 | 返回 **403**，响应体带所需角色与当前状态；既有状态不变 | 换有这一段角色的人来做；越权尝试已进审计 |
| 源恢复了 / 实时通道断开 | 陈旧起点自动清空；页头状态标转「已断开」并按 1s → 30s 指数退避重连 | 按增量水位补齐故障期间的数据，旧结论不改；断线补不全则整屏重取 |

完整错误与降级口径见 [`docs/cli.md`](docs/cli.md)；十类故障的现场处置见 [`docs/runbook.md`](docs/runbook.md)。

### 对接现有系统

| 对端 | 方向 | 协议 | 凭据来源 | 字段规范 |
|------|------|------|----------|----------|
| HIS / EMR 只读视图 | 读 | Oracle 只读 SQL（`v_ip_visit` / `v_ip_doc` / `v_ip_order` / `v_lab_critical_result`） | `$HIS_DB_DSN` / `$HIS_DB_USER` / `$HIS_DB_PASSWORD` | 视图列名与院内存量视图对齐 |
| 质控科批次清单 | 读 | xlsx 文件投递（`inbox/batch/*.xlsx`） | 无（院内共享盘） | 批次号 / 住院号 / 抽查科室 / 抽查日期 / 抽查备注 / 事件类型 / 文书时间 / 医嘱时间 / 事件ID / 记录性质 |
| 院内主数据 MDM | 读 | HTTP GET（`/api/v1/dept`、`/api/v1/staff`） | `$MDM_BASE_URL` / `$MDM_TOKEN` | 科室适用范围、`staff.level` 级别医师判定 |
| 医务科整改单系统 | **写** | HTTP POST（`/api/v1/qc-issues`） | `$QC_ISSUE_BASE_URL` / `$QC_ISSUE_TOKEN` | `visit_no` / `rule_code` / `rule_clause` / `evidence[]` / `suggest_owner_dept` / `idempotency_key` |

三条入站适配层产出同一套内部结构（住院号 / 文书号 / 制度节点 / 事件时间 / 工号 / 模板码 / 补记标记 / 来源指针），判定内核不关心事件从哪条路进来。本机替身（`scripts/stand_in_qc_issue.py` 等）**只作验证层**，正式对接把环境变量指过去即可，产品代码一行不改。

## 典型场景

### 场景 1：质控专员每周一批住院病历抽查

1. 质控科把导出表放进 `inbox/batch/`（列名按院内模板，脏行不用手工清）；
2. 服务读到新批次，补齐文书与医嘱事件后按条款表判定；质控员逐条看依据、逐条勾选确认，没把握的标黄进待判定。

```bash
cp 院内导出表.xlsx inbox/batch/B2026-W48-01.xlsx
python -m csqc.cli judge --batch inbox/batch/B2026-W48-01.xlsx --out out/breakpoints.csv
column -s, -t out/breakpoints.csv | less -S   # 快速看断点清单
```

### 场景 2：医务科质量岗每日新入链核查

1. 新入院病例的文书事件进到 HIS 只读视图，增量水位只取新增部分；
2. 判定 worker 只重判受影响的住院，不整批重算；数据源不可用时顶部提示条说明当前显示的是最后快照。

```bash
python -m csqc.service --port 8765
curl -sS "http://127.0.0.1:8765/api/audit?visit_no=123456" | python3 -m json.tool   # 判定与确认历史（含条款版本）
```

### 场景 3：质控专员出等级评审核查表

1. 一批断点跑完，导出《核心制度执行链核查表》生成 xlsx，表内注明所用条款表版本与统计口径；
2. 拒判与待人工判定条数单列，不混进「未发现违规」；住院号按院内脱敏规则掩码；材料含条款版本快照与判定回放，评审现场可逐条回放。

```bash
python -m csqc.cli weekly --db data/csqc.db --out-dir out/        # 从常驻库出（生产路径，含整改状态）
python -m csqc.cli pack --db data/csqc.db --out-dir out/          # 打包给评审：一个 zip
```

## 输出样例

下面这些是**真跑出来的**片段，不是示意。完整一轮验收的终端输出、断点清单 JSON、确认与开单的请求响应、核查表统计口径，逐段记在 [`docs/examples.md`](docs/examples.md)——那一份是 `scripts/verify.sh` 的实跑记录。

### 断点清单（`out/breakpoints.csv`）

列序固定为：住院号 / 条款号 / 条款位置 / 制度节点 / 文书 ID / 文书时间 / 期望时间口径 / 判定 / 依据原文。

```csv
visit_no,rule_code,rule_clause,node_kind,doc_id,doc_time,expected_time_field,verdict,basis_clause
123456,R1,八、术前讨论制度 · 第 3 条,preop_discussion,DOC-0001,2026-11-28 09:30:00,doc_time,倒挂,八、术前讨论制度 · 第 3 条：术前讨论完成后，方可开具手术医嘱，签署手术知情同意书。
567004,R1,八、术前讨论制度 · 第 3 条,preop_discussion,DOC-0005,2026-11-23 20:00:00,doc_time,倒挂,八、术前讨论制度 · 第 3 条：术前讨论完成后，方可开具手术医嘱，签署手术知情同意书。
```

### 终端运行输出

```text
条款表版本      2026.12.01
批次文件        1 个 / 有效事件 12 条 / 脏行 3 行 / 非制度事件 1 条 / 合并补齐 20 格 / 尾随空列剔除 2 列
判定结果        断点 2 条 / 合规 2 例 / 未判定 1 例 / 补记标记 1 例
  未判定：456003：R1 缺少 preop_discussion 记录，未判定
  补记：345002：R1 依赖边存在补记，只标记不判违规
  本批不覆盖：R3：本批无 informed_consent 记录，该条款在本批不判定
产物            out/breakpoints.csv（2 行断点）
```

### 截图说明

| 截图 | 画面里是什么 |
|------|--------------|
| `01-main.png` / `02-wall.png` | 主屏满数据（住院 60 例 / 断点 180 条）；断点墙整块面板，8 列清单全在画面内 |
| `03-chain.png` / `04-empty.png` / `05-error.png` | 制度链 SVG（红色倒挂箭头）；空态与错态（下一步动作 / 点名不可用的源） |
| `06/07/08-width-*.png` | 1440 / 1024 / 768 三档宽度，布局不塌、不横向滚动 |

完整实拍见「概念 / 实测对照 → 实测证据」。

## 概念 / 实测对照

### 视觉目标

- 起始态：这是「核查类」界面，主角是**断点墙**——一屏之内让人一眼看出「哪条住院、哪条制度、哪里不对」；空批次页中央一块说明区写「把批次清单放进 `inbox/batch/`」，下方给出一步操作指引，不出现空白表格
- 首个可用瞬间：批次刚落库，断点墙从上往下逐条浮现，每条右侧带条款号小标签，悬停露出依据原文摘录
- 成形态：左侧住院列表、中间断点墙、右侧证据抽屉三栏；断点按「缺环优先 / 倒挂优先」排序，断链处用箭头标出方向；确认走二次确认，成功后回填回执号
- 视觉语言与硬约束：主色冷蓝（合规）、琥珀（待判定）、砖红（断点）、灰（不可用）；字号四级；数字列等宽右对齐；8px 间距栅格；制度链图用浏览器原生 SVG 自绘（时间轴 + 依赖边 + 倒挂箭头），不引图表库；图标用 SVG 图标库，不用 emoji

结构化视觉目标卡见 `docs/concepts/visual-target.md`。

### 实测证据

下面八张**全部是真跑出来的画面**：真 uvicorn 常驻服务、真 SQLite、真批次清单投递、真 headless Chrome 渲染（headless Chrome + DevTools 协议，不装 Playwright，院内网离线也能重跑）。一条命令可复现：

```bash
.venv/bin/python scripts/capture_screenshots.py --out docs/screenshots
```

![主屏满数据（1440 宽）：页头批次下拉来自服务端，摘要条给出住院 60 例 / 断点 180 条 / 待人工判定 300 条，左侧住院列表带每例断点数，断点墙逐行列出制度节点、条款号、判定与证据文书](docs/screenshots/01-main.png)
![断点墙整块面板：筛选区 + 清单 8 列（住院号 / 抽查科室 / 制度节点 / 条款号 / 判定 / 证据文书 / 时间戳 / 状态）+ 分页，每条断点都带条款号链接与判定标签](docs/screenshots/02-wall.png)
![制度执行链：一次住院的 61 个制度节点按时间轴摊开，术前讨论记录（11-06 19:48）排在手术医嘱（11-06 17:48）之后，红色箭头标「倒挂」](docs/screenshots/03-chain.png)
![空态：住院列表写「还没有待核查批次，把批次清单放进 inbox/batch/」并给出「重新读一次批次」，断点墙写「本批没有发现断点」并给出两个下一步动作](docs/screenshots/04-empty.png)
![错态：顶部橙色提示条写「数据源 mdm_api 不可用：MDM 主数据接口未授权（HTTP 401）…请检查环境变量 MDM_TOKEN」，数据源行里主数据标红，住院列表与断点墙照常显示最后快照里的结果](docs/screenshots/05-error.png)
![1440 宽：两栏布局，住院列表在左、断点墙在右](docs/screenshots/06-width-1440.png)
![1024 宽：页头与摘要条折行成两排，主内容区不横向滚动](docs/screenshots/07-width-1024.png)
![768 宽：单列布局，住院列表退到上方，断点墙在下方，页头折成三排仍不横向滚动](docs/screenshots/08-width-768.png)

> **诚实标注**：上为视觉目标，下为真实运行截图。目标与实测在视觉上必然有差距——目标描述信息层级与视觉基调，实测截图反映当前实现程度；本产品不生成「事后效果图」抹平差距。差距有三处：**主屏**的「状态」列不在画面里（合成批次住院号占位 21 字符把该列推进表格横向滚动区，真实住院号是短编号）；**错态**提示条末尾带完整请求地址被省略号收尾，看全句要翻运行日志；**制度链**时间轴留白多，是合成数据集中在一天内，不是渲染丢数据。
>
> `docs/screenshots/` 里还有一组 `36-` / `38-` / `39-` 开头的截图，是界面骨架演示态（`?state=`）抓的——页头摆的是写死的示例批次，用来核对七态齐备，与上面这组真数据截图不是一回事。

## 架构与数据流

```text
   ┌─ 取数适配层：批次 xlsx 投递 · HIS/EMR 只读视图 · 院内主数据 MDM GET ─┐
   ┌─ 归位 + 依赖图（节点 / 边 / 时间口径）· 主数据绑定（科室 / 医师级别）─┐
                                  │
   ┌─ 判定内核（确定性算子）：偏序 / 缺环 / 时限 / 频次 / 双签 ───────────┐
   │ 缺字段 → 待人工判定；补记只标记不判违规                            │
   └───────────────────────────────┬──────────────────────────────────┘
                                   │
   ┌─ 断点清单 out/breakpoints.csv + 浏览器断点墙（文书 ID · 时间戳 · 条款号 · 依据原文）─┐
   └───────────────────────────────┬──────────────────────────────────────────────────┘
                                   │ 人工逐条确认（不自动开单）
                                   ▼
   ┌─ 医务科整改单系统 POST /api/v1/qc-issues ──────────────────────────┐
   │ 幂等键：住院号 + 条款号 + 证据哈希；回执号回填 → 科室整改 → 复核关闭 │
   └──────────────────────────────────────────────────────────────────┘
```

### 关键不变量

- **判定只走条款表**：阈值、时限、依赖关系都写在条款表里，代码不硬编码；条款表改版后旧结论仍按当时版本回放
- **缺字段不静默合规**：任何必要字段缺失，该子项进「待人工判定」并写明缺哪一项
- **补记不判违规**：依赖边任一侧是补记，只标记不产出断点；补记标记与拒判同列在待人工判定队列
- **不自动开单**：整改单必须经质控岗人工确认才外发；幂等键命中返回既有回执，不重复建单
- **失败不静默改数据**：取数失败保留上次快照并标 stale 时间；出站失败进 outbox 标「待重发」

## 安全与合规边界

- **只读不改**：对 HIS / EMR 只读四张视图、MDM 两个 GET，全程不写院内业务库
- **不落患者身份信息**：住院号按院内脱敏规则掩码，输出只带文书 ID、条款号与时间戳，不含患者姓名与身份证
- **不产出诊疗建议**：只做文书层面的时序与缺环核对，不给诊断、不给治疗建议；不自动签名、不代签
- **整改单须人工确认后外发**，确认动作与操作人进审计日志；四角色权限在服务端校验，越权写入直接 403、状态不变

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 全部测试全绿 | `pytest tests/ -q` | 全部通过（无 error / 无 failed） |
| 一条命令跑通竖切 | `python -m csqc.cli judge --batch tests/samples/batch_sample.xlsx --out out/breakpoints.csv` | 退出码 0，输出含「断点 2 条」；断点清单 9 列齐全 |
| 缺字段不判合规 / 补记不判违规 | `pytest tests/test_vertical_slice.py -q` | 通过：456003 落入未判定；345002 只标记不产出断点 |
| 一条命令出核查表 | `python -m csqc.cli weekly --batch tests/samples/batch_sample.xlsx --out-dir out/` | 退出码 0，产出 `out/weekly-check-table.xlsx`（4 张表）与 `out/breakpoints.csv`；「没判」与「不违规」各自单列成数，住院号已掩码 |
| 一条命令出等级评审材料包 | `python -m csqc.cli pack --batch tests/samples/batch_sample.xlsx --out-dir out/ --week 2026-W48` | 退出码 0，产出材料包 zip（核查表 / 断点清单 / 条款版本快照 / 判定回放 / 审计摘要） |
| 同源断点归成一条整改项 | `python -m csqc.cli cluster --batch tests/samples/cluster_batch.xlsx --out out/rectification-items.csv` | 退出码 0，输出「12 条断点归入 1 条整改项」；键缺一段时保持逐条 |
| 判定质量对得上金标准 | `python -m csqc.cli bench --out reports/gold-matrix.csv` | 退出码 0，输出 precision / recall / 拒判率三个数（门槛 0.90 / 0.85 / 0.10） |
| 口径不可比就拒判 | `pytest tests/test_judge_timefield.py -q` | 通过：口径不可比、精度不足、锚在同一份文书一律拒判 |
| 出站请求体合规且不重复建单 | `pytest tests/test_qc_issue_contract.py -q` | 通过：报文逐字段等于 `docs/qc-issue-api.md`；不合规拦在出站前；重复推对端只收到 1 次请求、回执号不变 |
| 六类失败都能演练 | `python scripts/run_failure_drills.py --out reports/failure-drills.md` | 退出码 0：8 个场景全通过，报告落到 `reports/failure-drills.md` |
| 一条命令验收整条链 | `bash scripts/verify.sh --fast` | 退出码 0，八步全绿；末尾打印「替身验证 / 正式对接」对照表 |

完整验收清单（逐项命令与期望结果）见 [`docs/acceptance.md`](docs/acceptance.md)。

## 项目结构

```text
core-system-chain-check/
├── README.md                  产品说明（本文件）· qrcode.jpg 关注公众号二维码
├── pyproject.toml             打包与 pytest 配置（src 布局）
├── requirements.txt           生产依赖：fastapi / networkx / openpyxl / PyYAML / httpx
├── requirements-dev.txt       开发与对照测试依赖 · .env.example 环境变量样例 · .gitignore 排除清单
├── docs/                      产品文档：接口规范、部署、运维手册、专项口径、输出样例
│   ├── cli.md                 命令与接口全参考（全部子命令 / 端点 / 错误降级 / 权限矩阵）
│   ├── examples.md            输出样例（验收脚本实跑片段）· acceptance.md 验收与自检全表
│   ├── qc-issue-api.md        出站整改单接口规范（字段 / 错误码 / 幂等 / 退避）
│   ├── runbook.md             交付运维手册（十类故障：现象 / 排查 / 处置）
│   ├── review-pack.md         等级评审材料包手册（包里有什么 / 两种回放口径 / 脱敏规则）
│   ├── DESIGN.md              设计令牌说明（色板 / 字体层级 / 动效三处 / 降级方式）
│   └── concepts/ screenshots/  视觉目标卡与真实运行截图
├── design-system/default/     设计令牌唯一真源：tokens.json（真源）· tokens.css（页面回源读取）
├── deploy/                    systemd / launchd 常驻单元、启动包装与环境变量模板
├── inbox/batch/               批次清单投递目录（服务监听此目录，仓库内只留 .gitkeep）
├── reports/                   判定质量证据：gold-matrix.csv（金标准对拍）· benchmark.md（人工基线）· failure-drills.md（故障演练）· workflow-e2e.md（协作剧本）
├── src/csqc/
│   ├── cli.py                 命令行入口（judge / weekly / pack / cluster / replay / bench / scale …）
│   ├── service/               常驻服务：FastAPI 应用、SSE 事件总线、轮询、监听、启停
│   ├── rules/ ingest/         条款表与归位映射表；三条取数适配层（xlsx / Oracle 只读视图 / MDM GET）
│   ├── graph/ judge/          异构图与邻域汇聚；判定内核（11 个确定性算子 + 拒判队列 + 共因聚类）
│   ├── evidence/ issues/      证据索引与判定回放；整改单闭环（状态机 / 出站 / 待重发队列）
│   ├── report/ web/           核查表与材料包导出与脱敏；静态托管与前端资源（断点墙 / 链图 SVG）
│   └── models.py db.py config.py auth.py audit.py obs.py   内部模型、本地库、配置、权限、审计、可观测
├── scripts/                   样例生成、合成数据集、闭环演示、故障演练、验收脚本、截图脚本
└── tests/                     单元与竖切测试、tests/gold/ 人工金标准、tests/stress/ 合成压力集
```

运行时另有两个目录，由程序自动创建、**不随仓库发布**（`.gitignore` 已排除）：
`data/`（本地库 `csqc.db` 与取数快照）、`out/`（断点清单、核查表、回执台账）。

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)