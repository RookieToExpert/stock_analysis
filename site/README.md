# 模拟盘盯盘页

纯静态单页，不需要启动本地服务器。在 Mac 上 `git pull` 后直接双击 `site/index.html`（`file://` 协议打开）即可查看 v0.4 模拟盘走势、实时持仓与分红到账记录。

## 文件说明

- `site/index.html`：单文件黑底大屏页面（样式、结构、内联 SVG 趋势图与脚本全部内联），通过动态 `<script>` 标签请求腾讯实时行情与分时数据，用完立即移除标签并清理全局变量。
  - 首屏全宽趋势图（`#050505` 纯黑底，模拟盘 `#6F8FF5` 带 18% 渐隐面积，基准 `#C2924A`），支持切换“今日”（午休压缩分时曲线对比红利 ETF）与“建仓以来”（日度净值收益率对比中证红利全收益 H00922，交易时段追加“今日估算”虚线段与呼吸光晕）。
  - 交互包括：悬停/拖动查看（scrub，左上大数字实时同步，右侧曲线变暗，离开 300ms 回到实时值）、点击固定（点按或聚焦后按回车/空格将十字线与 8px 双点固定在目标时刻，左上大数字显示该时刻模拟盘总资产，下方展示同期买基准金额与差额，并显示“回到实时”按钮；固定期间悬停仍显示淡十字线但不改变大数字，点“回到实时”/按 `Esc`/再点同一固定点/切换视图即可取消，今日视图固定在最新分钟时随刷新更新）、区间测量（鼠标拖选、手机双指或长按 300ms 拖选、键盘 Shift 加左右方向键）、持仓联动（今日视图下悬停或点按持仓行/色带叠加个股分时，首屏移出视口时右下角显示 220×80 迷你图）、里程表逐位滚动、首次加载画线动画，以及全局快捷键（`1`、`2`、左右方向键、回车/空格、`Esc`）。
  - 首屏以下依次为今日构成色带、可展开的数据表、含分红收益的持仓清单，以及按除息日倒序排列的分红到账记录。
- `site/data.js`：由 `site/build_data.py` 从本地持仓、日度净值与分红流水生成的静态数据（`window.PAPER`），含全量 `nav`、`events` 及每只持仓的 `initial_shares` / `dividends_cash`。
- `site/build_data.py`：只读本地 `portfolio/paper/holdings.json`、`portfolio/paper/nav.csv` 和 `portfolio/paper/events.jsonl`（不存在时按空列表处理），不联网。
- `site/tools/selftest.js`：Node 自测脚本，通过 `vm` 加载 `site/index.html` 内的纯函数库 `window.PaperLib`，校验 `build_data.py`、行情与分时解析、午休压缩坐标映射与 scrub 查找、点击/拖动/长按手势判定、固定点资产与基准对比计算、区间收益计算、组合与单股分时曲线、里程表滚动位差、含分红收益公式、稀疏净值与空分红状态及样式与无障碍约束。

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
