#!/usr/bin/env bash
set -euo pipefail

log_dir="$HOME/claude-handoffs/stock-paper-nav"
mkdir -p "$log_dir"
exec >> "$log_dir/weekly.log" 2>&1
printf '\n[%s] 更新模拟盘周净值\n' "$(date -u +'%FT%TZ')"

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"
git pull --rebase
# 追赶模式中途失败（例如基准点位还没发布）仍会写入前面的交易日，
# 此时照样提交已写入的部分，否则下一次 git pull --rebase 会撞上未提交改动而整体失败。
nav_status=0
nav_date=$(env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY \
    -u ALL_PROXY -u all_proxy -u STOCK_PROXY python3 model/paper_nav.py) || nav_status=$?
if [[ -z "$nav_date" ]]; then
    printf '本次未写入任何估值日，退出码 %s，尝试独立刷新待除息预告\n' "$nav_status"
    env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY \
        -u ALL_PROXY -u all_proxy -u STOCK_PROXY python3 model/paper_nav.py --refresh-pending || true
else
    printf '估值日 %s（退出码 %s）\n' "$nav_date" "$nav_status"
fi
changed_files=$(git status --porcelain -- portfolio/paper/nav.csv portfolio/paper/pending_dividends.json)
if [[ -z "$nav_date" && -z "$changed_files" ]]; then
    exit "$nav_status"
fi
python3 -I site/build_data.py
stage_files=(
    portfolio/paper/holdings.json
    portfolio/paper/nav.csv
    portfolio/paper/events.jsonl
    portfolio/paper/weekly.md
    site/data.js
)
for opt_file in portfolio/paper/trades.jsonl portfolio/paper/pending_dividends.json; do
    if [[ -e "$opt_file" ]] || git ls-files --error-unmatch -- "$opt_file" >/dev/null 2>&1; then
        stage_files+=("$opt_file")
    fi
done
git add -- "${stage_files[@]}"
if git diff --cached --quiet -- "${stage_files[@]}"; then
    :
else
    diff_status=$?
    if [[ "$diff_status" -ne 1 ]]; then
        exit "$diff_status"
    fi
    if git diff --cached --quiet -- portfolio/paper/nav.csv; then
        commit_msg="paper: refresh pending dividends"
    else
        commit_msg="paper: daily NAV ${nav_date:-update}"
    fi
    git commit --only -m "$commit_msg" -- "${stage_files[@]}"
fi
git push
exit "$nav_status"
