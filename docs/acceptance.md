# 验收与自检全表

README「验收与自检」只留最常跑的几条；本文件是**全部**验收项的完整清单——
每一项写清「跑什么命令、期望看到什么」，供交付验收与回归时逐条对照。

命令默认在项目根目录（`core-system-chain-check/`）下、已激活虚拟环境里执行。

## 一、主路径

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 单元与竖切测试全绿 | `pytest tests/ -q` | 全部通过（无 error / 无 failed） |
| 一条命令跑通竖切 | `python -m csqc.cli judge --batch tests/samples/batch_sample.xlsx --out out/breakpoints.csv` | 退出码 0，输出含「断点 2 条」 |
| 断点清单列齐全 | `head -1 out/breakpoints.csv` | 9 列：住院号 / 条款号 / 条款位置 / 制度节点 / 文书 ID / 文书时间 / 期望时间口径 / 判定 / 依据原文 |
| 断点带条款依据 | `grep '术前讨论完成后' out/breakpoints.csv` | 至少命中 1 行 |
| 样例含真实脏数据 | `python scripts/make_batch_sample.py --out tests/samples/batch_sample.xlsx` | 提示生成 15 行明细、2 段合并表头 |
| 缺字段不判合规 | `pytest tests/test_vertical_slice.py -k undecided` | 通过：456003 落入未判定而非合规 |
| 补记不判违规 | `pytest tests/test_vertical_slice.py -k amend` | 通过：345002 只标记不产出断点 |
| 住院号归一 | `pytest tests/test_vertical_slice.py -k normalisation` | 通过：补零与科学计数法均归一 |

## 二、报表与材料

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 一条命令出核查表 | `python -m csqc.cli weekly --batch tests/samples/batch_sample.xlsx --out-dir out/` | 退出码 0，产出 `out/weekly-check-table.xlsx`（4 张表）与 `out/breakpoints.csv` |
| 常驻库口径也能出核查表 | `python -m csqc.cli weekly --db data/csqc.db --out-dir out/` | 退出码 0，产出核查表与断点清单；断点按**事件发生时间**带当时那版条款号 |
| 核查表把「没判」与「不违规」分开 | `python -m pytest tests/test_report_weekly.py -q` | 通过：待人工判定条数与合规条数各自单列成数 |
| 材料脱敏 | `python -m pytest tests/test_report_weekly.py -k masked` | 通过：住院号掩码后导出，材料内无姓名与身份证 |
| 一条命令出等级评审材料包 | `python -m csqc.cli pack --batch tests/samples/batch_sample.xlsx --out-dir out/ --week 2026-W48` | 退出码 0，产出 `out/等级评审材料包_2026-W48_质控科.zip`（6 个文件：材料清单 / 核查表 / 断点清单 / 条款表版本快照 / 判定回放 / 审计摘要） |
| 包内断点能回指依据 | `python -m pytest tests/test_report_pack.py -q` | 通过：每条断点在包里都带条款版本、依据原文、证据文书与原文行号；条款表快照与源文件逐字节相同 |
| 同源断点归成一条整改项 | `python -m csqc.cli cluster --batch tests/samples/cluster_batch.xlsx --out out/rectification-items.csv` | 退出码 0，输出「12 条断点归入 1 条整改项」，产出 1 行整改项清单 |
| 键不全不硬凑同因 | `python -m pytest tests/test_judge_cluster.py -k "missing or fallback"` | 通过：键缺一段时保持逐条并写明缺哪一段 |

## 三、判定内核质量

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 时间口径不可比就拒判 | `python -m pytest tests/test_judge_timefield.py -q` | 通过：口径可比判倒挂；口径不可比、精度不足、锚在同一份文书一律拒判 |
| 拒判说明能直接上屏 | `python -m pytest tests/test_judge_timefield.py -k reject_reason` | 通过：说明含「因缺少 X 无法判定」或「时间口径不可比」 |
| 每条依赖边都声明了比对口径 | `python -m pytest tests/test_rules_schema.py -q` | 通过：13 条依赖边均带 `comparable_when` 与理由 |
| 时限按实际分钟判定 | `python -m pytest tests/test_judge_deadline.py -q` | 通过：急会诊 10 分钟 / 普通 24 小时 / 抢救 6 小时 / 死亡讨论 7 天各按条款阈值判；跨日跨月按真实分钟算 |
| 精度不足与时刻矛盾不判违规 | `python -m pytest tests/test_judge_deadline.py -k "pending_human or conflict"` | 通过：抢救记录只有日期进待人工判定队列；记录早于触发时刻判不了，不判成合规 |
| 归位不确定不自动采信 | `python -m pytest tests/test_judge_operators.py -k ambiguous` | 通过：候选文书无法唯一确定时相关条款进待人工判定，不判倒挂也不判缺环 |
| 判定质量对得上金标准 | `python -m csqc.cli bench --out reports/gold-matrix.csv` | 退出码 0，输出 precision / recall / 拒判率三个数（门槛 0.90 / 0.85 / 0.10）并落 `reports/gold-matrix.csv` |
| 门槛固化不被人改坏 | `python -m pytest tests/test_gold_regression.py -q` | 通过：三个数达标、无假阳性假阴性、无「人工要人判而系统放过」的漏转人工；改坏一条条款后指标必须掉下门槛 |

## 四、回放、规模与基线

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 按当时的依据回放 | `python -m pytest tests/test_evidence_snapshot.py -q` | 通过：同版本回放逐条一致、版本切换后旧结论按旧版本仍能回放、快照哈希稳定 |
| 回放入口能真跑 | `python -m csqc.cli replay --visit 123456 --version 2026.12.01 --db data/csqc.db` | 退出码 0，输出「逐条比对 一致 N 条 / 不一致 0 条」；没有留痕时报错并列出留过结论的版本 |
| 真实规模下跑得动 | `python -m csqc.cli scale --out reports/scale-baseline.json` | 退出码 0：单住院 120 顶点 < 200ms、500 条断点聚类 < 3s、300 住院全量 < 60s（基线见 `docs/performance.md`） |
| 人工基线数字可复算 | `python -m csqc.cli baseline --out reports/benchmark.md` | 退出码 0：人工总耗时 11.82–16.18 小时、本产品 0.28 秒、人工漏检 7 条（逐环节推进口径）/ 0 条（查全口径）、系统漏检 0 条（口径见 `docs/manual-baseline.md`） |
| 台账与模型不漂移 | `python scripts/build_manual_baseline.py --check` | 退出码 0，输出「台账与模型一致：60 条」 |

## 五、出站整改单闭环

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 出站请求体符合接口规范 | `python -m pytest tests/test_qc_issue_contract.py -q` | 通过：对端收到的报文逐字段等于 `docs/qc-issue-api.md`；缺字段 / 类型不符 / 证据为空一律拦在出站前，对端收不到请求 |
| 错误码落到本地状态与页面提示 | `python -m pytest tests/test_qc_issue_contract.py -k "mapping or maps_to"` | 通过：重复单 → 已开单；参数错 / 权限不足 / 服务不可用 → 已确认（后者进待重发队列），页面提示与规范文档第八节逐行一致 |
| 重复推送不产生第二张单 | `python -m pytest tests/test_qc_issue_contract.py -k idempotent` | 通过：同一批证据重复推，对端只收到 1 次请求、回执台账 1 行、回执号不变 |

## 六、界面

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 链图上的节点与边跟后端一致 | `python -m pytest tests/test_web_chain.py -q` | 通过：链图条数 = 建图模块建出来的图 + 缺环占位；真 Chrome 渲染后 DOM 里的节点数与依赖边数逐个等于接口返回的条数 |
| 倒挂标得出、缺环看得见 | `python -m pytest tests/test_web_chain.py -k "inverted or missing"` | 通过：倒挂边带告警标记与依据原文；缺环环节是虚线占位并标「未发生」，且连着上下游那一环 |
| 点节点看清牵连范围 | `python -m pytest tests/test_web_chain.py -k focus` | 通过：聚焦的节点与下游高亮、另一条制度链的节点降透明度 |

## 七、失败演练与交付文档

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 六类失败都能演练 | `python scripts/run_failure_drills.py --out reports/failure-drills.md` | 退出码 0：8 个场景全通过（视图列改名 / MDM 401 / 批次列改名 / 目录不可读 / 出站 429 与 5xx / 出站凭据失效 + 恢复演练），报告落到 `reports/failure-drills.md` |
| 演练的核对项守得住 | `python -m pytest tests/test_failure_drills.py -q` | 通过：每个场景都核对「保留快照 / 标陈旧起点 / 标不可用 / 其他源不受影响 / 结论不改」五项；目录读不到、列被改名、陈旧标记不解除、失败原因被吞四处各有回归断言 |
| 交付文档与演练一一对应 | `python -m pytest tests/test_delivery_docs.py -q` | 通过：运维手册十类故障每条都指得到一条演练（演练与故障两头对得上，文档不跟代码漂）；权限矩阵与代码逐行一致；手册里的命令都是真命令 |

## 八、端到端验收脚本

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 一条命令验收整条链 | `bash scripts/verify.sh --fast` | 退出码 0，八步全绿：装依赖 → 跑测试 → 起服务 → 投批次 → curl 断点 → 确认开单（拿到回执号）→ 导出核查表；末尾打印「替身验证 / 正式对接」对照表 |
| README 与脚本说的是同一件事 | `python -m pytest tests/test_verify_script.py -q` | 通过：脚本头里标注的命令清单逐行出现在 README「快速开始」；脚本真跑一遍退出码 0 |
