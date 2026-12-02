# 金标准夹具（tests/gold/）

本目录是**判定内核的对拍基准**：判定质量好不好，只能拿这里的 60 例去量，别的都不算数。

## 文件

| 文件 | 内容 |
|---|---|
| `case_schema.json` | 案例结构与词汇表的唯一真源（JSON Schema draft 2020-12）。`tests/test_gold_fixtures.py` 按它逐例校验，schema 改了不用改测试。 |
| `gold_set.jsonl` | 一行一例的标注集，字段固定 `case_id / input / expected_verdict / expected_basis / is_negative / source_ref`。 |
| `manual_baseline.jsonl` | **人工基线台账**：同一批 60 例的逐例人工耗时与人工结论（两个口径各一份）。字段与口径见 `docs/manual-baseline.md`；本轮每行都带 `provenance`（本轮是「按步骤模型推算，非秒表实测」，院内实测接入后改成「院内实测」）。台账由 `scripts/build_manual_baseline.py` 按公开的步骤模型展开，`--check` 可核对是否与模型漂移。 |

## 本轮这 60 例是怎么来的（重要，先看这段）

- **手写，不生成**：每一例都是按制度条文与既往人工判定经验逐条写出来的**事实描述 + 人工结论**。写这批样例的时候，判定内核（`src/csqc/judge/`）只有竖切用的一个偏序算子，条款表也只有 R1 一条 —— **不存在"按规则造数再拿规则去判"的自证循环**。
- **规程先行**：按「双人独立标注 + 医务科仲裁」的规程组织，字段按 `case_id / input / expected_verdict / expected_basis / is_negative / source_ref` 固定。但**本轮尚无第二标注人与仲裁人实签**，所以这是一份**规程样例集**，不是最终仲裁结果。
- **接入真实台账的路径**：本院既往质控台账接入后，按同一 schema 逐条替换即可，判定门槛（precision / recall / 拒判率）与对拍脚本都不用动。`source_ref` 里 `批次=Bxx` 就是留给真实台账的批次位。

## 六条字段怎么读

| 字段 | 读法 |
|---|---|
| `case_id` | `GOLD-001` 起的三位序号。 |
| `input` | 一次核查的输入：自然语言场景 `scenario` + 被核查的制度环节 `focus_node` + 事件清单 `events` + 住院上下文 `context`。 |
| `expected_verdict` | 人工结论四选一：`违规` / `不判违规` / `合规` / `拒判`。 |
| `expected_basis` | 人工结论的自然语言理由：依据哪条事实、命中哪种豁免、缺哪个字段。**不写条款号**。 |
| `is_negative` | `true` 表示本例**不该**被判成违规；`false` 表示应该被识别出来。 |
| `source_ref` | 标注来源：`标注集 / 批次 / 标注人 / 案例族`，分号分隔。`案例族` 用来统计负样本构成。 |

## 为什么金标准里不写条款号

条款号写在金标准里，等于把答案抄进题目：规则一改，样例也跟着改，判定质量就永远"合格"。所以 `expected_basis` 只写**事实与推理**（"手术医嘱开立在前，术前讨论记录在后"），不写"依据第几条"。条款号只出现在 `src/csqc/rules/core_systems.yaml` 那一侧 —— 那是规则该在的地方。

## 构成

| 类别 | 例数 | 说明 |
|---|---|---|
| 正例（应判违规） | 26 | 时序倒挂 4、缺环 3、会诊超时 3、会诊意见未处置 2、查房频次不足 3、术者术后查房缺失 2、危急值双签缺失 2、危急值环节缺失 3、交接班双签缺失 2、抢救记录超时 1、死亡讨论超时 1 |
| 负样本（不该判违规） | 34（56.7%） | 合法补记 12、急诊豁免 8、非适用范围 5、跨院转入 4、归位不确定或字段缺失 5 |

负样本的四类结论分布：`不判违规` 16、`合规` 10、`拒判` 8。

**负样本不是凑数的**：它们各自对应一种"看起来像违规、其实不是"或"根本判不了"的现场。合法补记要靠 `amend_flag` 拦住倒挂判定；急诊豁免要靠 `emergency_flag` 拦住缺环判定；跨院转入与字段缺失要靠**进待人工判定队列**而不是判成合规。少一类，判定内核就会把"查不到"当成"没问题"，这是最要命的误判方向。

## 词汇表（也写在 `case_schema.json` 里）

- **结论**：`违规` / `不判违规` / `合规` / `拒判`
- **制度节点**：`preop_discussion` `surgery_order` `operation_record` `informed_consent` `consult_request` `consult_note` `progress_note` `ward_round` `critical_report` `critical_recheck` `critical_notify` `critical_handle` `handover` `bedside_handover` `rescue_record` `death_discussion`
- **时间口径**：`doc_time` `order_time` `report_time` `receive_time` `handle_time` `sign_time` `notify_time` `request_time` `discussion_time`
- **缺失项**：`emergency_flag` `consult_urgency` `surgery_level` `critical_notify_source` `staff_level` `calendar` `placement_ambiguous` `transfer_record` `signature_source`

## 两条写法约定

1. **`context.missing_fields` 与结构化字段互斥**：列了 `emergency_flag` 缺失，`context` 里就不能再出现 `emergency_flag`。这样"字段缺失"和"字段取值为否"在数据上分得开，不会混成"当成合规"。
2. **双签场景写在 `events[].signers`**：交接班、危急值双人核对这类"两个不同工号"的判据，用 `signers` 数组表达（`role` 区分交班人 / 接班人 / 报告人 / 核对人）。同一工号签两次不构成双签 —— 样例里有专门反例。

## 隔离纪律

`tests/gold/`（人工标注，参与通过判定）与 `tests/stress/`（生成数据，只做规模与鲁棒性验证）**物理分开**：

- `tests/stress/` 的产物**不得**被任何金标准对拍测试引用；
- 合成数据的准确率**不得**当成判定质量对外报；
- 判定内核跑出混淆矩阵时，样本只能来自本目录。

详见 `tests/stress/README.md`。
