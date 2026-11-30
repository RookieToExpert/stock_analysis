#!/usr/bin/env python3
"""时点数据覆盖检查：python3 model/pit_check.py [--root data/pit] [--out 文件.json]

对 universe.json 里的每个评价日，统计股票池、已下载、在市、出局、历史不足、数据不足比例和主要缺失原因。
数据不足比例的分母 = 在市 − 出局 − 历史不足（不满 5 个年报的公司结构上进不了组合，不算数据缺陷）。
规格 v1.1 的门槛：每个评价日股票池缺财务数据比例不超过 5%。只读本地文件，不联网。
"""
import collections, json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import pit_data
from rules import clean_years, dividend_years

GATE = 5.0


FINANCIAL_TERMS = ("银行", "货币金融", "资本市场", "证券", "保险", "其他金融", "信托", "期货", "金融")


def is_financial(code, industries):
    row = industries.get(code)
    if isinstance(row, dict):
        name = row.get("industry") or row.get("industryName") or row.get("industryClassification") or ""
    else:
        name = row or ""
    return any(term in name for term in FINANCIAL_TERMS)


def classify(x, industries=None):
    """出局：已知的 ST 或近 3 年 / TTM 亏损（否决先于数据不足）；历史不足：不满 5 个连续年报，或分红窗口前移后不满 5 个财年；其余看缺失。"""
    if industries and is_financial(x["code"], industries):
        return "金融排除"
    recent = x["years"][:3]
    if x["st"] or (x["ttm_np"] is not None and x["ttm_np"] < 0) or any((r["np_all"] or 0) < 0 for r in recent):
        return "出局"
    # 5 月最新财年分红待实施时窗口前移，需要第 6 个年报；只有 5 个年报的公司是年限不够，不是数据缺陷
    if len(clean_years(x["years"])) < 5 or len(dividend_years(x["years"])[0]) < 5:
        return "历史不足"
    return "数据不足" if pit_data.missing(x) else "完整"


def check(root):
    root = Path(root)
    universe = json.loads((root / "universe.json").read_text())
    industry_path = root / "industry.json"
    industries = json.loads(industry_path.read_text()) if industry_path.exists() else {}
    cache, report = {}, []
    for day, codes in sorted(universe.items()):
        have = [c for c in codes if (root / f"{c}.json").exists()]
        reasons, short, live, bad, kinds = collections.Counter(), [], 0, 0, collections.Counter()
        for c in have:
            if c not in cache:
                cache[c] = pit_data.load(c, root)
            x = pit_data.asof(cache[c], day)
            if not x["listed"]:
                continue
            live += 1
            kind = classify(x, industries)
            kinds[kind] += 1
            if kind != "数据不足":
                continue
            miss = pit_data.missing(x)
            if miss:
                bad += 1
                reasons.update(m.rstrip("0123456789年") for m in miss)
                short.append(c)
        base = live - kinds["出局"] - kinds["历史不足"] - kinds["金融排除"]
        pct = bad / base * 100 if base else None
        report.append({"day": day, "universe": len(codes), "downloaded": len(have), "listed": live, "vetoed": kinds["出局"], "short_history": kinds["历史不足"], "insufficient": bad,
                       "insufficient_pct": round(pct, 1) if pct is not None else None,
                       "gate": "数据不足" if len(have) < len(codes) else ("通过" if pct is not None and pct <= GATE else "未通过"),
                       "top_reasons": reasons.most_common(6), "sample": short[:10]})
    return report


def main(argv):
    root = argv[argv.index("--root") + 1] if "--root" in argv else pit_data.PIT
    rep = check(root)
    for r in rep:
        print(f"{r['day']} 池 {r['universe']} 已下 {r['downloaded']} 在市 {r['listed']} 出局 {r['vetoed']} 历史不足 {r['short_history']} "
              f"不足 {r['insufficient']} ({r['insufficient_pct']}%) {r['gate']} {r['top_reasons'][:4]}")
    if "--out" in argv:
        Path(argv[argv.index("--out") + 1]).write_text(json.dumps(rep, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main(sys.argv[1:])
