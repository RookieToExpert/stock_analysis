# 回测前数据门槛

固定种子 3。从各评价日股票池的并集分层抽取 5 家已退市、15 家其他公司，再随机选一个有年报的在市年度。净利润按合并口径、分红按财年税前现金总额逐笔核对，金额容差 2%，首次正式年报公告日须相同。ST 从巨潮 2017～2026 年 4 月实施、6 月撤销检索的首批公告随机抽样，实施后简称决定预期状态。

|门槛|结论|依据|
|---|---|---|
|财报与分红|未通过|60 项中通过 57、未通过 3、待人工 0，见 annual.csv|
|ST|通过|30 项中一致 29、不一致 0，其余待人工，见 st.csv|
|覆盖率|通过|20 个评价日中 20 个不超过 5%，详见 coverage.json|
|基准|通过|{'H00300': {'code': 'H00300', 'gate': '通过', 'url': 'https://www.csindex.com.cn/csindex-home/perf/index-perf?indexCode=H00300&startDate=20170502&endDate=20261105'}, 'H00922': {'code': 'H00922', 'gate': '通过', 'url': 'https://www.csindex.com.cn/csindex-home/perf/index-perf?indexCode=H00922&startDate=20170502&endDate=20261105'}}，逐交易日收盘点位见 benchmarks.csv|

## 未通过明细

- sz.002013 2019 年 分红：快照 `216519995.51999998` vs 官方 `221616561.6`
- sz.301052 2021 年 分红：快照 `5673143.385` vs 官方 `7564193.39`
- sh.688560 2022 年 分红：快照 `36234345.24` vs 官方 `35101137.96`

## 待人工清单

原件地址及快照值见对应 CSV。财报须定位合并利润表及计量单位，分红须复核全部实施方案和零分配决议。ST 须核对生效日及变更后简称。

- sh.600515 公告 1209878698 海航基础设施投资集团股份有限公司关于公司股票被叠加实施其他风险警示及退市风险警示的公告

## 复现

`env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY python3 audit/pregate.py`。下载原件按来源缓存至 data/cache/。
