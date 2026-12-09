# 模拟盘极简盯盘页

纯静态单页，不需要启动本地服务器。在 Mac 上 `git pull` 后直接双击 `site/index.html`（`file://` 协议打开）即可查看 v0.4 模拟盘实时走势。

## 文件说明

- `site/index.html`：单文件页面（样式、结构、脚本全部内联），通过动态 `<script>` 标签请求腾讯实时行情与分时数据，用完立即移除标签并清理全局变量。
- `site/data.js`：由 `site/build_data.py` 从本地持仓和周净值文件生成的静态数据（`window.PAPER`）。
- `site/build_data.py`：只读本地 `portfolio/paper/holdings.json` 和 `portfolio/paper/nav.csv`，不联网。
- `site/tools/selftest.js`：Node 自测脚本，通过 `vm` 加载 `site/index.html` 内的纯函数库 `window.PaperLib` 并校验解析、交易时段判断、色带插值与数据一致性。

## 数据更新

每周运行 `tools/paper_weekly.sh` 时会自动在 `model/paper_nav.py` 之后执行：

```bash
python3 -I site/build_data.py
```

调仓或手动更新 `portfolio/paper/holdings.json` / `nav.csv` 后，也可以直接运行上述命令重新生成 `site/data.js`。

## 自测

```bash
python3 -I site/build_data.py
node site/tools/selftest.js
```
