# 模拟盘盯盘页

纯静态单页，不需要启动本地服务器。在 Mac 上 `git pull` 后直接双击 `site/index.html`（`file://` 协议打开）即可查看 v0.4 模拟盘走势、实时持仓与分红到账记录。

## 线上访问

- 线上地址：<https://rookie-stock.pages.dev>（受 Cloudflare Access 保护）。
- 推送 `site/**` 到 `main` 后会自动触发部署；每日净值定时任务提交 `site/data.js` 后也会自动更新线上页面。

## 文件说明

- `site/index.html`：单文件黑底大屏页面（样式、结构、内联 SVG 趋势图与脚本全部内联），通过动态 `<script>` 标签请求腾讯实时行情与分时数据，用完立即移除标签并清理全局变量。
  - 日度图的主基准是中证红利全收益 H00922（金色 `#C2924A`），沪深300全收益 H00300 是第二条参考线（灰色 `#8A8F98`，无面积填充）。“近1周 / 近1月 / 近1年 / 建仓以来”按日历区间截取，最早从建仓日开始，模拟盘与两个指数各以区间起点归零。数据不足一个区间时标注“数据自 2026-12-08 起”。“今日”图使用午休压缩的腾讯分时，对比中证红利 ETF 和沪深300 ETF（510300），按昨收计算涨跌幅。组合与双基准分别校验腾讯报价时间戳 `quoteDate` 且确认紧接最新正式净值日后，在交易日盘中、午休与盘后正式净值入账前保留同日估算点（盘中/午休标注“今日估算”，盘后标注“收盘估算”，正式净值入账后自动收起）；法定节假日旧行情不重复估算，正式净值断更落后 2 个及以上交易日时暂停拼接单日 ETF 估算。沪深300数据缺失时隐藏相应曲线和指标。
  - 首屏展示模拟盘、中证红利、沪深300在当前日度区间的最大回撤。“今日”视图沿用建仓以来的日度回撤。悬停或键盘聚焦回撤项可在日度图上标出峰值和谷值。
  - 单击或按回车/空格固定点位，可查看该时刻的模拟盘资产、以区间初始资金买入两个指数（今日为对应 ETF）的估算金额及差额。点“回到实时”、按 `Esc`、再点同一固定点或切换视图可取消。区间测量展示模拟盘与两条参考线的收益和差值，支持鼠标拖选、触屏双指或长按 300ms 拖选及 Shift 加左右方向键。鼠标单纯悬停经过时保持当前视图。触屏横滑与键盘方向键可逐点查看。今日视图下可点击持仓行或色带切换个股叠加分时。首屏移出视口时，右下角显示 220×80 迷你图。快捷键 `1` 至 `5` 用于切换视图。
  - 自动刷新：常驻 30 秒调度器结合时钟与最新报价日期 `quoteDate` 判定真实交易态并自动启停行情/分时轮询，工作日法定节假日返回旧交易日行情时立即归为休市态并降频为 10 分钟低频探测，收盘后（15:00 后首次检查）补拉一次确保收盘价落盘；`visibilitychange` 切回可见和 `window.focus` 时立即刷新一次；盘中/非收盘时段每 10 分钟、收盘后每 30 分钟通过带时间戳参数的动态 `<script>` 重载 `data.js`（兼容 `file://`，不依赖 `fetch`/XHR），仅在净值等数据实际变化时重算派生状态并重渲染，无变化或失败时静默保留旧数据；状态区同时展示行情截至时间与正式净值截至日期（“行情截至 MM-DD HH:MM，净值截至 YYYY-MM-DD”）。
  - 首屏以下依次为今日构成色带、可展开的数据表、持仓清单（头部展示股票 / 红利 ETF / 现金三层仓位金额与配平后 `100.00%` 占比及下次评价调仓窗口；表格含可排序的市值列、送转股除权摊薄成本与原价说明、单股占比接近或达 `10%` 上限时的「下次评价时复核」提示，窄屏自动折叠市值与占比至名称副行），以及按除息日倒序排列的「分红入账」记录（头部展示累计已入账净分红、当年已入账净分红及占初始本金比例）。若存在除息日当日尚未收盘入账的 `PAPER.pending_events`，首屏、对应持仓行与分红区会展示待入账及除权缺口提示，收盘正式写入 `PAPER.events` 后自动隐藏。
- `site/data.js`：由 `site/build_data.py` 从本地持仓、日度净值、分红流水与可选待除息流水生成的静态数据（`window.PAPER`），含全量 `nav`、`events`、`pending_events`、每只持仓的 `initial_shares` / `dividends_cash`，以及对全部业务字段规范化计算的 64 位 SHA-256 确定性摘要 `content_hash`。
- `site/build_data.py` 读取本地持仓、净值、分红流水以及可选的 `portfolio/paper/pending_dividends.json` / `pending_events.jsonl`（不存在时 `pending_events` 为 `[]`，并自动过滤已正式入账的 `(code, ex_date)` 记录）。净值新增 `h00300`、`bench300_nav`、`excess300`，旧行缺列时输出 `null`。支持 `--check` 只读一致性校验（不写盘，不一致或缺失时返回非零退出码）。生成与校验过程均无需联网。
- `site/tools/selftest.js` 先以 `python3 -I site/build_data.py --check` 验证工作区 `site/data.js` 一致性，再通过 Node 的 `vm` 加载 `window.PaperLib`，验证双基准归零、新旧净值列兼容、双基准固定点和区间测量、沪深300最大回撤、510300 行情与分时解析、可变持仓数与零份额 ETF、三层仓位 `100.00%` 配平与评价窗口、送转摊薄成本与市值排序、分红入账三项汇总与 `pending_events` 待除息提示，以及刷新、交互与无障碍约束。

## 数据更新

每个交易日收盘后由 `tools/systemd/stock-paper-nav.timer` 在两个时点触发（工作日 `09:00:00 UTC` / 北京时间 17:00，以及 `13:00:00 UTC` / 北京时间 21:00）运行 `tools/paper_weekly.sh`，并在 `model/paper_nav.py` 之后自动执行：

```bash
python3 -I site/build_data.py
```

调仓或手动更新 `portfolio/paper/holdings.json`、`nav.csv`、`events.jsonl` 或 `pending_dividends.json` 后，也可以直接运行上述命令重新生成 `site/data.js`。

首次补齐现有沪深300日度数据时，从仓库根目录运行下列命令。回填只需沪深300全收益收盘点位，优先读取 `data/cache/csindex/H00300-*.json`，缺少的交易日通过中证官网补齐。

```bash
env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u all_proxy -u STOCK_PROXY \
  python3 model/paper_nav.py --backfill-bench300 && python3 -I site/build_data.py
```

## 自测

```bash
python3 -I site/build_data.py --check
node site/tools/selftest.js
```

GitHub Actions 工作流（`.github/workflows/site.yml`）在组装 `dist` 部署前也会执行上述 `--check` 与 `selftest.js` 门禁。
