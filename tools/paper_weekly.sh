#!/usr/bin/env bash
set -euo pipefail

log_dir="$HOME/claude-handoffs/stock-paper-nav"
mkdir -p "$log_dir"
exec >> "$log_dir/weekly.log" 2>&1
printf '\n[%s] 更新模拟盘周净值\n' "$(date -u +'%FT%TZ')"

cd /home/ecs-user/stock_analysis
git pull --rebase
nav_date=$(env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY \
    -u ALL_PROXY -u all_proxy -u STOCK_PROXY python3 model/paper_nav.py)
printf '估值日 %s\n' "$nav_date"
python3 -I site/build_data.py
git add -- portfolio/paper site/data.js
if git diff --cached --quiet -- portfolio/paper site/data.js; then
    :
else
    diff_status=$?
    if [[ "$diff_status" -ne 1 ]]; then
        exit "$diff_status"
    fi
    git commit --only -m "paper: weekly NAV $nav_date" -- portfolio/paper site/data.js
fi
git push
