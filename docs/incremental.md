# 增量判定：只重判受影响的住院与链路

> 面向维护者。常驻服务来了一条新数据时，哪些结论要重算、哪些一个字都不许动。

## 为什么要增量

常驻服务不是批处理：HIS 只读视图按增量水位轮询、批次目录随时可能掉进一份
新的清单。每来一条就全量重判一遍，代价有两处：

1. **慢**——批次里几十上百次住院全判一遍，页面要等；
2. **更糟的是把历史抹掉**——等级评审现场回放一条旧结论时，如果它已经被后来
   的重算改写，质控科就答不出「当时依据的是哪一版、哪一条」。

增量判定把这三件事分开做：

| 收窄层 | 收窄到 | 落在哪 |
|---|---|---|
| 受影响住院 | 变更涉及的住院号 | `ChangeSet.grouped()` |
| 受影响子图 | 变更的制度节点在条款依赖图上的连通闭包 | `affected_node_kinds()` |
| 受影响条款 | 牵涉到受影响节点的条款 | `affected_rule_codes()` |

## 三条硬纪律

### 1. 未受影响的结论一个字节都不动

重判只**改写**结论确实变了的留痕行（`judgement_snapshots`），结论没变的行
连 `decided_at` 都保持原样。`SnapshotStore.upsert_judgement()` 返回三种落法：

- `inserted` —— 新结论；
- `unchanged` —— 哈希逐字相同，**不写**；
- `updated` —— 结论变了，就地改写这一行，不新增行。

按依赖图算不该受影响、结论却变了的情形，记进 `out_of_scope_changes` 报出来
——这是范围算窄了的信号，要改代码，不是改数据。

### 2. 重复投递什么也不做

住院指纹（`visit_fingerprint()`）覆盖事件的全部字段，与投递顺序无关。
重复投递同一批文书时，指纹与上次判定逐字相同 → 这次投递什么都没变 →
不重判、不新增断点、不动既有留痕。

「这次投递到底改没改数据」按**变更本身**判断，不扫全量事件：新增的文书是
新来的还是已经在库里、更新后的内容与库里的是不是逐字相同、要删的文书在不在
库里。

### 3. 全量路径与增量路径算出的哈希必须逐字相同

结论哈希覆盖采信的证据，所以算证据的算法只有一份：
`csqc.evidence.resolve.EvidenceResolver`——判定 worker（全量）与增量判定
共用它。两条路径若各算各的，增量就会把「其实没变的结论」算成变了，
「未受影响」的承诺就成了空话。

`tests/test_judge_incremental.py::test_full_path_and_incremental_path_same_hash`
逐条比对两条路径落库的行。

## 幂等键

断点幂等键 = **住院号 + 条款号 + 证据哈希**，与出站整改单同一套算法
（`csqc.issues.client.make_idempotency_key`）。同一条断点开出去的整改单，
幂等键与断点本身逐字相同——重投不会开第二张单。

## 结论不再成立时

文书被撤回、时间被更正之后，原来的那条结论可能已经不成立。留痕行**保留**
（它记的是「当时确实这么判过」），但这类结论会列进 `withdrawn_verdicts`
并记一条审计事件，让「这条为什么不算数了」有据可查。

## 怎么用

```python
from csqc.judge.incremental import ChangeSet, IncrementalJudge

judge = IncrementalJudge(table, connection=connection, events=event_store)
result = judge.apply(ChangeSet(added=(event,)), connection=connection)

result.judged_visits          # 真正重判了的住院
result.skipped_visits          # 重复投递，跳过的住院
result.new_breakpoints         # 新增断点
result.snapshots_updated       # 就地改写的留痕行
result.out_of_scope_changes    # 越界变更（受影响范围算窄了的信号）
```

## 实测

同一台机器、60 次住院、每例 8 份文书（生产口径，两条路径都写同一个本地库）：

| 做法 | 耗时 |
|---|---|
| 判定 worker 全量重判这一批（60 次住院） | 0.328 s |
| 逐次增量重判（每次到达一个住院） | 0.319 s |
| 朴素做法：每来一条就把到目前为止的全部住院重判一遍 | 8.773 s |

增量不比全量慢（0.97 倍），且把「每来一条就翻一遍全批」的代价压到约 1/27。
（机器不同数字会变；相对关系不变。回归断言见
`tests/test_judge_incremental.py::test_batch_incremental_not_slower_than_full_recompute`
与 `::test_incremental_avoids_rejudging_whole_batch_on_each_arrival`。）
