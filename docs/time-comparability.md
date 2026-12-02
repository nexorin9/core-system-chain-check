# 依赖边比对口径：质控科自己维护的那份声明

> 一句话：这张声明回答「**这两条时间能不能拿来比先后**」。口径混用造出来的
> 假倒挂，比漏判更难解释——质控员拿着一条「违规」去问科室，科室一看时间就
> 不对，整批核查的可信度都没了。所以口径不可比就拒判，不硬比。

## 1. 声明写在哪儿

条款表 `src/csqc/rules/core_systems.yaml`（版本索引，指向当前版本文件）里，**每条依赖边**都带一段
`comparable_when`：

```yaml
- rule_code: R1
  title: 术前讨论完成后方可开具手术医嘱
  operator: inversion
  edges:
    - left_node_kind: preop_discussion
      relation: precedes
      right_node_kind: surgery_order
      left_time_field: doc_time        # 左侧拿哪个时间字段比
      right_time_field: order_time     # 右侧拿哪个时间字段比
      comparable_when:
        anchor: distinct               # 两侧必须落在两个不同事件上
        same_semantic_group: false     # 两侧是否必须同一类时刻
        require_minute_precision: true # 两侧是否都必须精确到分钟
        note: "……为什么这么声明……"      # 必填，写给人看
```

改口径**不用改代码**。质控科改完 YAML，重跑判定即可。

## 2. 四个字段各管什么

| 字段 | 取值 | 管什么 | 写错会怎样 |
|------|------|--------|-----------|
| `left_time_field` / `right_time_field` | `doc_time` / `order_time` / `report_time` / `receive_time` / `handle_time` / `event_time` | 这一条依赖边两侧**各拿哪个时间字段**比 | 不在白名单内 → 条款表加载就报错，指出字段路径 |
| `anchor` | `distinct` / `same` | 两侧是否必须落在**两个不同事件**上 | `distinct` 时两侧锚在同一份文书 → 拒判 |
| `same_semantic_group` | `true` / `false` | 两侧是否必须属于**同一语义族** | 声明与字段对不上 → 条款表加载就报错 |
| `require_minute_precision` | `true` / `false` | 两侧是否都必须**精确到分钟** | 只写了日期的记录参与先后比较 → 拒判「时间精度不足」 |

### 时间口径与语义族

| 时间字段 | 语义族 | 院内说法 |
|---------|--------|---------|
| `doc_time` | `written` | 文书记录时刻 |
| `order_time` | `ordered` | 医嘱开立时刻 |
| `report_time` | `reported` | 报告出具时刻 |
| `receive_time` | `received` | 接收时刻 |
| `handle_time` | `handled` | 处置时刻 |
| `event_time` | `occurred` | 事件发生时刻 |

**语义族**讲的是「这是哪一类时刻」。同一个族里的两个时间可以直接比先后；
跨族可比的前提是条款原文明确说了这两个时刻能比——所以跨不跨族由条款表
声明，不靠代码猜。

## 3. 判定时按什么顺序查

```
依赖边两侧各一个事件
        │
        ├─ ① 单侧口径：来源事件声明的时间字段 == 条款要求的时间字段？
        │      不等 → 拒判「时间口径不可比：条款要求用 X 比对，来源声明的是 Y」
        │      事件时间取不到 → 拒判「因缺少 X 无法判定」
        │
        ├─ ② 两侧合看：anchor = distinct 时两侧是两份不同文书？
        │      不是 → 拒判「时间口径不可比：依赖边两侧锚定在同一份文书上」
        │
        ├─ ③ 语义族：声明要求同族时两侧确实同族？
        │      不是 → 拒判「时间口径不可比：条款要求两侧都是同一类时刻」
        │
        └─ ④ 精度：声明要求到分钟时两侧都到分钟？
               不是 → 拒判「时间精度不足：……只有日期没有时分」
```

**四道检查任一不过，都不产出断点**，而是进「待人工判定」队列，说明里写清
差在哪。拒判**不等于合规**：核清之前不得按合规计入覆盖率。

## 4. 三个常见坑

| 坑 | 现象 | 怎么办 |
|----|------|--------|
| 拿医嘱**执行时间**去比文书**记录时间** | 造出「术前讨论晚于手术医嘱」的假倒挂 | 来源取数层要按条款表声明的字段映射；映射不上就拒判，不猜 |
| 记录只写到日期 | 同一天内的先后分不出来，边界判定来回翻车 | 院内导出保留时分；确实只有日期的，`require_minute_precision` 保持 `true`，让它进待人工判定 |
| 同一个文书号出现在依赖边两侧 | 比的是同一份文书上的两个时刻 | 取数层按文书号去重；`anchor: distinct` 会把它挡住 |

## 5. 怎么核对改对了

```bash
# 打印条款表：每条依赖边的比对口径与理由
python -m csqc.cli rules

# 口径算子的验收测试
python -m pytest tests/test_judge_timefield.py -q

# 条款表结构校验（声明与字段对不上时这里就报错）
python -m pytest tests/test_rules_schema.py -q
```

`python -m csqc.cli rules` 的输出里，每条依赖边都会打印：

```
比对口径：preop_discussion 用 doc_time（文书记录时间） 对 surgery_order 用 order_time（医嘱开立时间）；锚定 distinct、可跨族、要求到分钟
可比性说明：左侧取术前讨论的文书记录时刻、右侧取手术医嘱的开立时刻，分属两族；……
```

**说明写不出来，就说明这条边还没想清楚**——先别改 YAML。
