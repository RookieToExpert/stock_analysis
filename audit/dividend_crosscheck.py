#!/usr/bin/env python3
"""交叉核对东方财富与 Baostock 的每股税前现金分红。"""
import argparse, csv, json, sys, time
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "model"))
import pit_data
from score import dividend_rows, plan_terms


def eastmoney_by_year(code):
    out = defaultdict(float)
    bare = code.split(".", 1)[-1]
    for row in dividend_rows(bare):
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
    args = ap.parse_args(argv)
    root = Path(args.root)
    codes = args.codes or sorted(p.stem for p in root.glob("*.json") if p.name != "universe.json" and p.name != "industry.json")
    codes = [c if "." in c else (("sh." if c.startswith("6") else "sz.") + c) for c in codes]
    if args.limit:
        codes = codes[:args.limit]
    stamp = date.today().isoformat()
    outdir = ROOT / "results" / f"dividend-crosscheck-{stamp}"
    outdir.mkdir(parents=True, exist_ok=True)
    mismatches = []
    checked = 0
    for i, code in enumerate(codes):
        if i:
            time.sleep(0.5)
        snapshot = json.loads((root / f"{code}.json").read_text())
        try:
            em, bs = eastmoney_by_year(code), baostock_by_year(snapshot)
        except Exception as exc:
            mismatches.append({"code": code, "year": "", "eastmoney": "", "baostock": "", "difference": "", "status": f"接口错误: {exc}"})
            continue
        checked += 1
        for year in sorted(set(em) | set(bs)):
            a, b = em.get(year, 0.0), bs.get(year, 0.0)
            if abs(a - b) > 0.01:
                mismatches.append({"code": code, "year": year, "eastmoney": f"{a:.6f}", "baostock": f"{b:.6f}", "difference": f"{a-b:.6f}", "status": "金额不一致"})
        if (i + 1) % 20 == 0:
            print(i + 1, "/", len(codes), flush=True)
    with (outdir / "mismatches.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["code", "year", "eastmoney", "baostock", "difference", "status"])
        w.writeheader(); w.writerows(mismatches)
    (outdir / "README.md").write_text(
        f"# 分红交叉核对 {stamp}\n\n"
        f"核对股票 {checked} 只，记录不一致 {len(mismatches)} 条。\n"
        "东方财富来源为 RPT_F10_DIVIDEND_MAIN，按实施方案的每股派现文本合计。"
        "Baostock 使用快照中的 dividCashPsBeforeTax，按预案公告月份归属财年。"
        "金额差异阈值为 0.01 元/股。接口错误也列在 CSV，未修改 pit_data 口径。\n"
    )
    print("checked", checked, "mismatches", len(mismatches), "output", outdir)


if __name__ == "__main__":
    main()
