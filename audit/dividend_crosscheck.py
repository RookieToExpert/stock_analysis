#!/usr/bin/env python3
"""交叉核对东方财富与 Baostock 的每股税前现金分红。"""
import argparse, csv, json, sys, time, urllib.parse, urllib.request
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "model"))
import pit_data
from score import plan_terms


F10 = "https://datacenter.eastmoney.com/securities/api/data"
HDR = {"User-Agent": "Mozilla/5.0", "Referer": "https://emweb.securities.eastmoney.com/"}


def eastmoney_response(code, cache_dir, refresh=False):
    """读取或缓存东方财富分红接口的完整原始响应。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    bare = code.split(".", 1)[-1]
    path = cache_dir / f"{bare}.json"
    if path.exists() and not refresh:
        return json.loads(path.read_text())
    secu = f"{bare}.{'SH' if bare.startswith('6') else 'SZ'}"
    query = {
        "reportName": "RPT_F10_DIVIDEND_MAIN", "columns": "ALL",
        "filter": f'(SECUCODE="{secu}")', "pageNumber": "1", "pageSize": "120",
        "sortTypes": "-1", "sortColumns": "NOTICE_DATE", "source": "HSF10", "client": "PC",
    }
    url = f"{F10}/v1/get?{urllib.parse.urlencode(query)}"
    req = urllib.request.Request(url, headers=HDR)
    with urllib.request.urlopen(req, timeout=15) as response:
        payload = json.load(response)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    return payload


def eastmoney_by_year(code, cache_dir, refresh=False):
    out = defaultdict(float)
    bare = code.split(".", 1)[-1]
    payload = eastmoney_response(code, cache_dir, refresh)
    rows = (payload.get("result") or {}).get("data") or []
    for row in rows:
        profile = row.get("IMPL_PLAN_PROFILE") or ""
        terms = plan_terms(profile)
        if terms is None or row.get("ASSIGN_PROGRESS") != "实施方案":
            continue
        year = (row.get("REPORT_TIME") or row.get("REPORT_DATE") or "")[:4]
        if year:
            out[year] += terms[0]
    return dict(out)


def baostock_by_year(snapshot):
    out = defaultdict(float)
    for row in pit_data.unique_rows(snapshot.get("dividend") or []):
        cash = pit_data.num(row.get("dividCashPsBeforeTax"))
        fy = pit_data.fiscal_year(row)
        if cash is not None and cash > 0 and fy is not None:
            out[str(fy)] += cash
    return dict(out)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(ROOT / "data" / "pit"))
    ap.add_argument("--limit", type=int)
    ap.add_argument("--codes", nargs="*")
    ap.add_argument("--refresh", action="store_true", help="忽略本地缓存，重新请求东方财富")
    args = ap.parse_args(argv)
    root = Path(args.root)
    codes = args.codes or sorted(p.stem for p in root.glob("*.json") if p.name != "universe.json" and p.name != "industry.json")
    codes = [c if "." in c else (("sh." if c.startswith("6") else "sz.") + c) for c in codes]
    if args.limit:
        codes = codes[:args.limit]
    stamp = date.today().isoformat()
    outdir = ROOT / "results" / f"dividend-crosscheck-{stamp}"
    cache_dir = ROOT / "data" / "cache" / "eastmoney_dividend"
    outdir.mkdir(parents=True, exist_ok=True)
    mismatches = []
    checked = 0
    requested = 0
    for i, code in enumerate(codes):
        snapshot = json.loads((root / f"{code}.json").read_text())
        try:
            cache_path = cache_dir / f"{code.split('.', 1)[-1]}.json"
            if args.refresh or not cache_path.exists():
                if requested:
                    time.sleep(0.5)
                requested += 1
            em, bs = eastmoney_by_year(code, cache_dir, args.refresh), baostock_by_year(snapshot)
        except Exception as exc:
            mismatches.append({"code": code, "year": "", "eastmoney": "", "baostock": "", "difference": "", "status": f"接口错误: {exc}"})
            continue
        checked += 1
        for year in sorted(set(em) | set(bs)):
            a, b = em.get(year, 0.0), bs.get(year, 0.0)
            if year < "2011":
                continue
            if year in em and year in bs:
                status = "金额不一致" if abs(a - b) > 0.01 else "两边都有且金额一致"
            elif year in em:
                status = "仅东财"
            else:
                status = "仅Baostock"
            mismatches.append({"code": code, "year": year, "eastmoney": f"{a:.6f}", "baostock": f"{b:.6f}", "difference": f"{a-b:.6f}", "status": status})
        if (i + 1) % 20 == 0:
            print(i + 1, "/", len(codes), flush=True)
    with (outdir / "mismatches.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["code", "year", "eastmoney", "baostock", "difference", "status"])
        w.writeheader(); w.writerows(mismatches)
    counts = defaultdict(int)
    for row in mismatches:
        counts[row["status"]] += 1
    examples = {
        "金额不一致": "常见于特别分红、送转同时派现、或财年归属月份不同。需结合两边原始行核对。",
        "仅东财": "东财有实施方案而 Baostock 快照没有对应记录，常见于 Baostock 下载缺行或特别分红。",
        "仅Baostock": "Baostock 有除息现金分红而东财实施方案筛选不到，常见于年份归属、历史接口记录差异或方案状态差异。",
    }
    lines = [
        f"# 分红交叉核对 {stamp}\n\n"
        f"核对股票 {checked} 只，按 ≥2011 年记录 {len(mismatches)} 条。\n"
        f"东方财富请求 {requested} 次，本地缓存目录为 `{cache_dir}`。"
        "东方财富来源为 RPT_F10_DIVIDEND_MAIN，按实施方案的每股派现文本合计。"
        "Baostock 使用快照中的 dividCashPsBeforeTax，按预案公告月份归属财年。"
        "金额差异阈值为 0.01 元/股。接口错误也列在 CSV，未修改 pit_data 口径。\n\n",
        "## 数量\n\n",
        "|类别|数量|\n|---|---:|\n",
        f"|两边都有但金额不同|{counts['金额不一致']}|\n",
        f"|仅东财|{counts['仅东财']}|\n",
        f"|仅 Baostock|{counts['仅Baostock']}|\n\n",
    ]
    for status in ("金额不一致", "仅东财", "仅Baostock"):
        lines.append(f"## {status} 前 10 条\n\n")
        lines.append("|代码|财年|东财|Baostock|差额|\n|---|---:|---:|---:|---:|\n")
        for row in [r for r in mismatches if r['status'] == status][:10]:
            lines.append(f"|{row['code']}|{row['year']}|{row['eastmoney']}|{row['baostock']}|{row['difference']}|\n")
        lines.append("\n")
        if status in examples:
            lines.append(f"抽样说明：{examples[status]}\n\n")
    lines.append("## 抽样核实\n\n")
    lines.append("本 README 的数量和前 10 条来自 `mismatches.csv`。差异解释按数据结构归纳，具体股票需要结合缓存中的东方财富原始响应和快照原始分红行复核。\n")
    (outdir / "README.md").write_text(''.join(lines))
    print("checked", checked, "mismatches", len(mismatches), "output", outdir)


if __name__ == "__main__":
    main()
