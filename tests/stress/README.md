# 压力集（tests/stress/）

本目录放**机器生成的**数据，只干两件事：

1. **规模与性能**：一次住院 20–120 个制度节点、300 例住院的量级下，判定要跑得动、跑得完；
2. **鲁棒性**：GB18030 生僻字、合并单元格、多表头、空值脏行、尾随空列、日期为文本、住院号补零与科学计数法、缺字段样本 —— 这些脏形态在真实投递里天天见，引擎必须扛得住。

## 与金标准的隔离（硬纪律）

| | `tests/gold/` | `tests/stress/` |
|---|---|---|
| 来源 | 人工标注 | 脚本生成 |
| 用途 | 判定质量对拍（precision / recall / 拒判率） | 规模、性能、鲁棒性 |
| 是否参与通过判定 | **是** | **否** |

- 生成器**不得**被用来生产金标准样例：生成器按规则造数，规则当然全过，那是自证循环。
- 反过来也成立：**压力集跑出来的数字不能当判定质量对外报**。混淆矩阵只认 `tests/gold/gold_set.jsonl`。
- 一句话纪律：**压力集产物不参与通过判定**，只参与规模、性能与鲁棒性验证。
- 两个目录物理分开；`tests/test_gold_fixtures.py` 会断言压力集里不存在金标准文件，也不引用本目录的数据。

## 产物约定

- 生成数据落在 `tests/stress/synth/` 下，由 `scripts/gen_dataset.py` 产出，同 seed 逐字节一致，哈希记在 `tests/stress/synth/MANIFEST.sha256`。
- 生成数据**不含**患者姓名、身份证与真实住院号，住院号统一用 `<SYNTH_VISIT_xxxx>` 占位。
- 真实院内数据暂不可得，公开数据集的来源、许可证与字段差异登记在 `docs/data-provenance.md`。

## 本轮已生成的产物（`tests/stress/synth/`）

```bash
python scripts/gen_dataset.py --visits 300 --seed 42 --out tests/stress/synth/
```

| 产物 | 内容 | 对应的院内视图 |
|------|------|----------------|
| `visits.csv` | 300 例住院根实体 + 院内上下文字段 | `v_ip_visit` |
| `doc_events.csv` | 16000+ 条文书事件（含非制度节点文书） | `v_ip_doc` |
| `orders.csv` | 4700+ 条医嘱 | `v_ip_order` |
| `critical_results.csv` | 700+ 条危急值结果 | `v_lab_critical_result` |
| `labels.csv` | 已知时序问题样本的真值标签 | —— |
| `context_gaps.csv` | 上下文字段缺失清单 | —— |
| `batch_export.xlsx` | 真实形态批次投递样例（xlsx） | 批次文件投递 |
| `batch_export_gb18030.csv` | 同上，GB18030 编码（含生僻字） | 批次文件投递 |
| `MANIFEST.sha256` | 各产物哈希（同 seed 重跑全等） | —— |

### 四类时序问题样本（每类 ≥40 例，`labels.csv`）

| 类型 | 条款 | 形态 |
|------|------|------|
| `preop_after_order` | R1 | 术前讨论记录时间晚于手术医嘱开立时间 |
| `consult_over_24h` | R5 | 会诊申请后超过 24 小时才有会诊记录 |
| `critical_missing_recheck` | R10 | 危急值报出后无复读（双人核对）记录 |
| `ward_round_insufficient` | R7 | 工作日应查房 2 次，实际只有 1 次 |

另有 `missing_preop_discussion`（R2）、`critical_missing_notify`（R11）、`rescue_over_6h`（R14）、`death_discussion_over_7d`（R15）四类补充样本。

### 缺字段样本口径

「缺字段样本占比」= **至少缺一个上下文字段的住院数 ÷ 总住院数**，下限 15%（当前 35%）。四个字段：`emergency_surgery_flag`（急诊豁免标志）、`consult_urgency`（会诊紧急度）、`surgery_grade`（手术分级）、`critical_notify_source`（危急值通知医师事件源）。

缺字段一律表现为**值就是空的**，不是「取值为否」——这两件事在数据上必须分得开，否则判定内核会把「查不到」当成「没问题」。

### 住院号的脏写法

现场导出表里同一个住院号有补零与科学计数法两种写法。合成数据把这两类脏形态放在占位的**数字尾部**（`<SYNTH_VISIT_00001234>` / `<SYNTH_VISIT_1.234E+03>`），既复刻了「同一个号多种写法」，又保证任何形态都不会长得像真住院号；归一用 `scripts/synth_core.py` 的 `canonical_visit_no()`。
