# C 截面对比使用的历史行业缓存

从本地 Git 对象 `origin/codex`（e6da69de434c9d6f7ea12f1f1f4c419bb1e355b5）摘取 `2025H2` 官方分类和对应 manifest 条目，没有联网。`model/historical_industry.py` 同源摘取。

公告可用日为 2026-04-03，早于 2026-09-01 评价日；观察期不是可用日。lookup 校验 gzip 文件 SHA256，未知代码返回 None，不回退当前行业。只摘取本任务所需的一期，无法支持此前的评价日；不更改 data/pit/industry.json。

原始来源地址和散列记录在 manifest。未在本次重新下载官方 PDF 或重新审计其公告日期；这是对既有本地证据的复用。
