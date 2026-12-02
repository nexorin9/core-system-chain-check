"""取数适配层。

三条入站（批次清单文件投递 / HIS 只读视图 / MDM 主数据接口）都产出同一套
``VisitDocEvent``，因此判定内核不需要知道事件的来源路径。

* :mod:`csqc.ingest.base` —— 适配器协议、内部结构契约、源状态与降级模板方法；
* :mod:`csqc.ingest.normalize` —— 编码 / 住院号 / 时间 / 尾随空列的归一化；
* :mod:`csqc.ingest.file_drop` —— 批次清单投递（xlsx 与 csv）；
* :mod:`csqc.ingest.db_view` —— HIS / EMR Oracle 只读视图；
* :mod:`csqc.ingest.mdm_api` —— 院内主数据 MDM 正式接口（科室 / 人员）；
* :mod:`csqc.ingest.binding` —— 人员双键绑定（MDM 主键 ↔ HIS 工号）；
* :mod:`csqc.ingest.registry` —— 适配器注册表与统一取数入口；
* :mod:`csqc.ingest.snapshot` —— 上次成功取数的快照与回退。

脏数据**不静默丢弃**：跳过几条、补齐几格、剔掉几列、归不上位几条，都进
``IngestStats``；取数失败与判定结论分开显示（``stale`` / ``failed``）。
"""
