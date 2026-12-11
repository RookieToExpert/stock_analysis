#!/usr/bin/env bash
set -euo pipefail

log_dir="$HOME/claude-handoffs/stock-paper-nav"
mkdir -p "$log_dir"
exec >> "$log_dir/weekly.log" 2>&1
printf '\n[%s] 更新模拟盘周净值\n' "$(date -u +'%FT%TZ')"

cd /home/ecs-user/stock_analysis
git pull --rebase
# 追赶模式中途失败（例如基准点位还没发布）仍会写入前面的交易日，
# 此时照样提交已写入的部分，否则下一次 git pull --rebase 会撞上未提交改动而整体失败。
nav_status=0
nav_date=$(env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY \
    -u ALL_PROXY -u all_proxy -u STOCK_PROXY python3 model/paper_nav.py) || nav_status=$?
if [[ -z "$nav_date" ]]; then
    printf '本次未写入任何估值日，退出码 %s\n' "$nav_status"
    exit "$nav_status"
fi
printf '估值日 %s（退出码 %s）\n' "$nav_date" "$nav_status"
python3 -I site/build_data.py
git add -- portfolio/paper site/data.js
if git diff --cached --quiet -- portfolio/paper site/data.js; then
    :
else
    diff_status=$?
    if [[ "$diff_status" -ne 1 ]]; then
        exit "$diff_status"
    fi
    git commit --only -m "paper: daily NAV $nav_date" -- portfolio/paper site/data.js
fi
git push
exit "$nav_status"
