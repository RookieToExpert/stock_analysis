# 模拟盘盯盘页

纯静态单页，不需要启动本地服务器。在 Mac 上 `git pull` 后直接双击 `site/index.html`（`file://` 协议打开）即可查看 v0.4 模拟盘走势、实时持仓与分红到账记录。

## 文件说明

- `site/index.html`：单文件页面（样式、结构、内联 SVG 趋势图与脚本全部内联），通过动态 `<script>` 标签请求腾讯实时行情与分时数据，用完立即移除标签并清理全局变量。
  - 主视觉为大趋势图，支持切换"今日"（午休压缩分时曲线对比红利 ETF）与"建仓以来"（日度净值收益率对比中证红利全收益 H00922，交易时段追加"今日估算"虚线段），带十字准线、键盘左右键逐点浏览与可展开数据表。
  - 下方依次为今日构成色带、含分红收益的持仓清单，以及按除息日倒序排列的分红到账记录。
- `site/data.js`：由 `site/build_data.py` 从本地持仓、日度净值与分红流水生成的静态数据（`window.PAPER`），含全量 `nav`、`events` 及每只持仓的 `initial_shares` / `dividends_cash`。
- `site/build_data.py`：只读本地 `portfolio/paper/holdings.json`、`portfolio/paper/nav.csv` 和 `portfolio/paper/events.jsonl`（不存在时按空列表处理），不联网。
- `site/tools/selftest.js`：Node 自测脚本，通过 `vm` 加载 `site/index.html` 内的纯函数库 `window.PaperLib`，校验 `build_data.py`、行情与分时解析、午休压缩坐标映射、组合分时曲线、含分红收益公式、稀疏净值与空分红状态及样式约束。

## 数据更新

每个交易日收盘后（北京时间 17:00）运行 `tools/paper_weekly.sh` 时会自动在 `model/paper_nav.py` 之后执行：

```bash
python3 -I site/build_data.py
```

调仓或手动更新 `portfolio/paper/holdings.json`、`nav.csv` 或 `events.jsonl` 后，也可以直接运行上述命令重新生成 `site/data.js`。

## 自测

```bash
python3 -I site/build_data.py
node site/tools/selftest.js
```
