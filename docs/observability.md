# 运行可观测性：日志、运行摘要条与数据源健康

> 现场判断「数据是不是断了」靠两样东西：**页面顶部的运行摘要条**和**日志**。
> 这一篇说清这两样东西各记什么、怎么查、以及出问题时先看哪一条。

## 一、日志：一行一条 JSON

日志落盘路径由环境变量 `$CSQC_LOG_PATH` 指定（默认 `logs/csqc.log`）。
每行一个 JSON 对象，**六个固定字段每行都在**，现场用 `grep` 与 `jq` 直接查：

| 字段 | 含义 |
|------|------|
| `ts` | 发生时间，`YYYY-MM-DD HH:MM:SS` |
| `level` | `info` / `warn` / `error` |
| `event` | 事件名（见下表） |
| `visit_no` | 住院号；与住院无关的事件留空串 |
| `duration_ms` | 耗时（毫秒）；与耗时无关的事件留 `null` |
| `result` | 结果码（`ok` / `stale` / `failed` / `倒挂` …） |

事件名与各事件自带的附加字段：

| 事件名 | 什么时候记 | 附加字段（节选） |
|--------|-----------|-----------------|
| `service_start` | 服务起来 | — |
| `source_poll` | 一次只读源轮询 | `source` / `event_count` / `last_success_at` / `stale_since` / `errors` |
| `source_status` | 数据源健康状态登记 | `source` / `last_success_at` / `stale_since` / `event_count` / `message` |
| `judge_batch` | 一批判定跑完 | `batch_no` / `visits` / `breakpoints` / `new_breakpoints` / `rejects` / `pending_resends` / `memory_mb` |
| `judge_visit` | 一次住院的判定 | `visit_no` |
| `breakpoint` | 发现一条断点 | `visit_no` / `rule_code` / `doc_id` |
| `run_summary` | **此刻现场是什么样** | `reason` / 各源健康明细 / `pending_resends` / `rejects` / `duration_ms` / `memory_mb` |

`run_summary` 与 `judge_batch` 的分工：`judge_batch` 记「这一批判出了什么」，
`run_summary` 记「**现在**数据在不在、还欠多少单」。运维问「现在 HIS 视图通了没、
还欠几张整改单」时查这一条，不必翻批次历史。

`run_summary` 只在两种时刻记：**每批判定跑完**、**某个源的状态真的变了**
（好 → 陈旧、陈旧 → 失败）。同一状态反复轮询不记——否则日志会被轮询刷屏。

### 常用查询

```bash
# 现在数据源健不健康（取最后一条运行摘要）
jq -c 'select(.event == "run_summary")' logs/csqc.log | tail -1

# 哪些源不可用、什么时候开始不可用的
jq -c 'select(.event == "run_summary") | .sources[] | select(.status != "ok")' logs/csqc.log | tail -5

# 还欠几张整改单（待重发）
jq -c 'select(.event == "run_summary") | {pending_resends, rejects, updated_at}' logs/csqc.log | tail -1

# 某个住院被判了哪些断点
jq -c 'select(.event == "breakpoint" and .visit_no == "<住院号>")' logs/csqc.log
```

## 二、运行摘要条：页顶那一行

页面顶部摘要条回答现场最常问的两句话：

* **数据在不在** —— 每个数据源一个状态点 + **上次成功时间**；
* **还欠多少** —— 断点、待人工判定、已开整改单、待重发、本批耗时、内存占用。

数据源不可用时，摘要条上会出现这句话（取数层、worker、日志三处**逐字一致**，
只有一份生成函数，不各写一份）：

```
数据源 his_db_view 自 14:32 起不可用，已按最后快照显示
```

### 接口

`GET /api/summary` 返回运行摘要，`banner` 字段就是摘要条要显示的内容：

| 字段 | 含义 |
|------|------|
| `banner.ok` | 各源状态的一句话（正常 / 未配置凭据） |
| `banner.stale` | 不可用源的一句话（陈旧 / 失败） |
| `banner.sources` | 各源**结构化**健康状态：`source` / `label` / `status` / `last_success_at` / `stale_since` / `event_count` / `message` |
| `banner.metrics` | `visits` / `breakpoints` / `rejects` / `pending_human` / `pending_resends` / `issued` / `duration_ms` / `memory_mb` / `log_path` / `log_degraded` / `log_write_errors` 等读数 |

`GET /api/sources` 单查各源健康状态。

**`last_success_at` 不会被失败抹掉**：源从「好」变成「不可用」时，「上次成功
时间」仍然留在摘要条上——那正是现场最想知道的一句话。

## 三、日志自身的健康

日志写不进去（磁盘满、目录权限不对）时，**服务照常跑**，日志降级为只写标准
输出；同时摘要条上的日志行变成告警色并点名：

```
运行日志写入异常（累计失败 3 次），已降级为仅标准输出，请检查日志目录权限与磁盘空间
```

摘要条上的 `log_path` 给出日志实际落点，`log_degraded` / `log_write_errors`
给出是否降级与累计失败次数。**服务「一切正常」但日志一个字都没落**，是最容易
被忽略的故障，所以这件事必须摆到页面上。

## 四、出问题时先看哪一条

| 现象 | 先看 |
|------|------|
| 页面显示某源不可用 | 摘要条 → 该源的 `stale_since` 与 `last_success_at`；日志 `source_status` |
| 断点数突然变多/变少 | 日志 `judge_batch` 的 `visits` / `breakpoints` / `rejects` |
| 整改单没发出去 | 摘要条 `pending_resends`；日志 `run_summary` 同名字段 |
| 页面上数字不动 | 摘要条 `updated_at`；日志 `run_summary` 的 `reason` |
| 页面正常但查不到日志 | 摘要条日志行是否显示「写入异常」；`log_path` 指向的目录是否可写 |
