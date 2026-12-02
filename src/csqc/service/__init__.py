"""常驻服务：FastAPI 应用、SSE 推送、增量轮询与批次监听。

交付形态是「**常驻进程 + 浏览器实时页**」：质控科把批次清单放进投递目录，
服务自己发现、自己判定、自己推给页面；新数据到达就刷新，不做「跑完再看
导出的表格」。

本包分五个部分，各管一段，边界清楚：

* :mod:`csqc.service.bus` —— 事件总线（SSE 推送的**单一**入口）；
* :mod:`csqc.service.worker` —— 判定 worker 与运行摘要（谁在判定、判了多少、
  各源上次成功时间）；
* :mod:`csqc.service.poller` —— 只读数据源的增量水位轮询；
* :mod:`csqc.service.watcher` —— 批次投递目录监听；
* :mod:`csqc.service.app` —— FastAPI 应用（只读查询端点 + 一条 SSE 连接）。

入口是 ``python -m csqc.service``（见 :mod:`csqc.service.__main__`）。

**这一层不替人做决定**：服务只负责「发现 → 判定 → 送达」，断点状态仍由人
推进（见 :mod:`csqc.issues.state`），整改单仍要质控员确认后才外发。
"""

from __future__ import annotations

__all__ = ["bus", "worker", "poller", "watcher", "app"]
