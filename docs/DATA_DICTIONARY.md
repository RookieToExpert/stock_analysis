# 数据字段说明

数据来自东方财富公开接口。快照保存这些原始字段、公告日和更新时间，见各结果目录的 `inputs.jsonl.gz`。

| 模型字段 | 来源字段 | 含义 | 单位或口径 |
|---|---|---|---|
| `rev` | `TOTALOPERATEREVE` | 营业总收入 | 元，年报 |
| `np` | `PARENTNETPROFIT` | 归母净利润 | 元，年报 |
| `np_all` | 现金流量表 `NETPROFIT` | 合并净利润 | 元，年报 |
| `kf` | `KCFJCXSYJLR` | 扣非归母净利润 | 元，累计值 |
| `roe` | `ROEJQ` | 加权净资产收益率 | % |
| `roic` | `ROIC` | 投入资本回报率 | %，接口计算值 |
| `gm` | `XSMLL` | 销售毛利率 | % |
| `ocf` | `NETCASH_OPERATE` | 合并经营现金流净额 | 元 |
| `capex` | `CONSTRUCT_LONG_ASSET` | 购建长期资产支付的现金 | 元 |
| `invest` | `ACCEPT_INVEST_CASH` | 吸收投资收到的现金 | 元，空值按报表未列示 |
| `paid` | `RPT_F10_DIVIDEND_MAIN.TOTAL_DIVIDEND` | 所属财年现金分红总额 | 元，财年合计，不能逐行相加 |
| `mv` | 行情 `f20` | 总市值 | 元 |
| `high36` | 东方财富不复权日 K 线 + 分红表除权事件 | 36 个月等比前复权最高价 | 元，除权参考价 =（前收 − 每股现金）/（1 + 每股送转），见 `score.ratio_adjust`；配股等不在分红表里的事件未处理 |
| `vol` | 同上 | 36 个月等比前复权月收益年化波动率 | % |
| `kf_events` | 主要指标累计扣非差分 | 累计/单季扣非恶化事件 | 文字列表，进入近期状态 |

## 不使用的字段

`ASSIGN_DIVIDEND_PORFIT` 只保存作审计，不用于分红指标。它包含利息和少数股东分红，证据见 [字段核对](evidence/field_audit_600900_2025.md)。

## 口径规则

- 现金流比率使用合并经营现金流和合并净利润。
- 分红率使用普通股分红和归母净利润。
- 分红状态分为实施、不分配、待实施、未知；待实施和未知不得分。只有最新财年待实施时，分红计分窗口前移一年（见 MODEL.md），不判数据不足。
- 财务数据是接口当前值，可能已被后续年报追溯调整，见 [v0.3.2 抽查](evidence/v0.3.2_spot_audit.md)。
- `NOTICE_DATE` 是公告日，`UPDATE_DATE` 是接口数据更新时间。快照保存两者，但这不证明数据等于公告当时的原始版本。
- 接口缺少预期字段时脚本直接失败；字段存在但值为空时，按 `docs/MODEL.md` 处理。

## v0.3.3 B5（2026-12-07）：融资、负债和受限资金

- `invest` 继续取合并现金流量表 `ACCEPT_INVEST_CASH`，空值按未列示处理为 **0**，不加入核心缺失检查。这既混入子公司吸收的少数股东投资，又漏掉可转债转股、发行股份购买资产等非现金稀释；不能当成母公司普通股完整的股权融资额。
- `debt` = `SHORT_LOAN + LONG_LOAN + BOND_PAYABLE + NONCURRENT_LIAB_1YEAR + LEASE_LIAB + PERPETUAL_BOND`。`LEASE_LIAB` 是租赁负债；流动部分通常已经列入一年内到期非流动负债，不另加。`PERPETUAL_BOND` 是权益端「其他权益工具」中的永续债，加回经济债务；**不加整个 `OTHER_EQUITY_TOOL`**，也不再叠加债券负债端的永续债子项 `PERPETUAL_BOND_PAYBALE`（接口原拼写如此），以免与应付债券重复。未验证优先股的负债属性，不额外计入。
- 新增两项字段必须存在；字段存在但为 null 按报表未列示计 0，报表整行不存在时 debt 为 None；接口缺字段明确失败，不能静默当成 0。旧快照没有字段时不能据此回填历史 debt。`liab` / 资产负债率仍用法定报表总负债，不因经济债务口径变更而重算它。
- 只展示 `share_growth_5y`（%）：最近已披露年度末的 `SHARE_CAPITAL` / **严格五年前**年度末 `SHARE_CAPITAL` −1，再乘 100，需要六个年度末端点范围。不是五个财年间的四年增幅；缺端点或旧股本非正时为 None。不进打分或核心缺失检查。股本增幅也包括送转、回购等，不直接等同股权融资。
- `cash` 仍是 `MONETARYFUNDS + TRADE_FINASSET_NOTFVTPL`。未扣除保证金、冻结等受限货币资金；货币资金高不代表可以自由偿债。这里只披露边界，不更改计算。

字段验证：对东方财富 `RPT_F10_FINANCE_GBALANCE` / `F10_FINANCE_GBALANCE` 直连查询 601919、601668、600900，三只最新报告期均为 2026-09-30。中远海控 `LEASE_LIAB=31,496,981,422.25` 元；中国建筑 `PERPETUAL_BOND=9,000,000,000` 元，与 `OTHER_EQUITY_TOOL` 相等，负债端 `PERPETUAL_BOND_PAYBALE=null`。三只均有 `SHARE_CAPITAL`，返回 30 期，含 2025 / 2020 年末端点。证据及 URL 见 `results/b5-fields-2026-12-07/schema_samples.json`。这是当前接口证据，不代表原评价日未重述版本。
