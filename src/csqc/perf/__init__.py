"""规模与性能基线。

把「一次住院 20–120 顶点毫秒级可判、批次级共因聚类在数百断点上出簇」
这句承诺，写成**可回归的阈值**而不是口头保证。

模块只做一件事：拿合成住院数据集（``tests/stress/synth/``）跑**产品真跑
的那条判定主路径**（归位 → 建图 → 判定 → 共因归并），把耗时与峰值内存量
出来，与写死在 :class:`Thresholds` 里的阈值逐条对照。

三条纪律：

* **阈值只写一份**——代码、测试、``docs/performance.md`` 都从这里读，
  免得三处各写一个数字，日后改了一处忘了另一处；
* **压力集不参与通过判定**——这里的数字只回答「够不够快」，不回答
  「判得对不对」；判得对不对由 ``tests/gold/`` 金标准对拍回答；
* **数字必须能复现**——同一条命令跑出来的数应基本一致，机器差异写进
  :attr:`ScaleReport.machine`，不藏在脚注里。
"""

from .scale import (
    CLUSTER_SECONDS,
    FULL_BATCH_SECONDS,
    SINGLE_VISIT_MS,
    ScaleReport,
    Thresholds,
    VisitTiming,
    load_synth_events,
    load_synth_visit_context,
    measure_scale,
)

__all__ = [
    "CLUSTER_SECONDS",
    "FULL_BATCH_SECONDS",
    "SINGLE_VISIT_MS",
    "ScaleReport",
    "Thresholds",
    "VisitTiming",
    "load_synth_events",
    "load_synth_visit_context",
    "measure_scale",
]
