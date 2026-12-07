"""时点数据层：从 data/pit/<代码>.json 取评价日当时可知的数据。只读本地文件，不联网，不打分。

口径来自 docs/STRATEGY_SPEC_V1_1.md；规格没写到、由数据层决定的规则登记在 docs/PIT_DATA.md。

- 财报只用 pubDate 早于评价日的行。
- 分红只用除息日早于评价日的已实施现金分红；财年按预案公告月份归属：1～6 月归上一年，7～12 月归当年。
  到下一年年底仍无除息的财年按不分配（0），未到这个时点按待实施。
- 财年分红金额 = 每股税前现金 × 除息日前最近已公告的 totalShare。
- 市值 = 评价日前最后一个交易日收盘价 × 评价日前最近已公告的 totalShare。
- ST 取评价日前最后一个交易日的 isST。
未知一律为 None，不用 0 代替。
"""
import json
from pathlib import Path

from rules import clean_years, dividend_years

ROOT = Path(__file__).parent.parent
PIT = ROOT / "data" / "pit"
CORE = ("rev", "np", "np_all", "ocf", "roe", "gm", "paid")


def num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None


def load(code, root=PIT):
    return json.loads((Path(root) / f"{code}.json").read_text())


def known(rows, day):
    """pubDate 早于评价日的行，按报告期索引；同一报告期多行取最晚公告的那行。"""
    out = {}
    for r in rows:
        pub, stat = r.get("pubDate") or "", r.get("statDate") or ""
        if pub and stat and pub < day and (stat not in out or pub >= out[stat]["pubDate"]):
            out[stat] = r
    return out


def share_before(profit, day):
    """评价日前最近一次公告的 totalShare；同一天公告多份时取报告期最新的。"""
    best = None
    for r in profit.values():
        s = num(r.get("totalShare"))
        k = (r["pubDate"], r.get("statDate") or "")
        if s and (best is None or k > best[0]):
            best = (k, s)
    return best[1] if best else None


def parent_np(p, du):
    """归母净利润 = netProfit × dupontPnitoni。"""
    a, b = num(p.get("netProfit")), num((du or {}).get("dupontPnitoni"))
    return a * b if a is not None and b is not None else None


def fiscal_year(r):
    ann = r.get("dividPlanAnnounceDate") or r.get("dividOperateDate") or ""
    if len(ann) < 7:
        return None
    y, m = int(ann[:4]), int(ann[5:7])
    return y - 1 if m <= 6 else y


def unique_rows(rows):
    """去掉完全相同的分红行。下载时按相邻年份分别查询，Baostock 会重复返回同一条（约 900 只股票），不去重会把分红放大数倍。"""
    seen, out = set(), []
    for r in rows:
        k = json.dumps(r, sort_keys=True, ensure_ascii=False)
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


def dividends(rows, profit_all, day):
    """{财年: (现金分红总额, 是否含年报分红)}。只含除息日早于评价日、每股现金 > 0 的分红。

    年报分红指次年 1～6 月公告的预案；只有中期分红时，这个财年可能还没分完。
    """
    out = {}
    for r in unique_rows(rows):
        ex, cash, fy = r.get("dividOperateDate") or "", num(r.get("dividCashPsBeforeTax")), fiscal_year(r)
        if not ex or ex >= day or not cash or fy is None:
            continue
        share = share_before(known(profit_all, ex), ex)
        total, final = out.get(fy, (0.0, False))
        final = final or fy < int((r.get("dividPlanAnnounceDate") or ex)[:4])
        out[fy] = (None if share is None or total is None else total + cash * share, final)
    return out


def paid_of(div, y, day):
    """财年 y 的分红和状态。

    Baostock 没有“不分配”记录：到 y+1 年底仍没有除息的财年按真实 0 处理（不分配）。
    还没到这个时点、年报分红也还没除息的（含只发了中期的），按“待实施”，交给 rules.dividend_years 前移一年。
    """
    closed = day > f"{y + 1}-12-31"
    total, final = div.get(y, (0.0, False))
    if total is None:
        return {"paid": None, "paid_status": "未知"}
    if final or closed:
        return {"paid": total, "paid_status": "实施" if total else "不分配"}
    return {"paid": None, "paid_status": "待实施"}


def last_bar(daily, day):
    bars = [b for b in daily if b.get("date", "") < day and num(b.get("close"))]
    return bars[-1] if bars else None


def listed(basic, day):
    b = basic[0] if basic else {}
    ipo, out = b.get("ipoDate") or "", b.get("outDate") or ""
    return bool(ipo) and ipo < day and (not out or out > day)


def asof(d, day):
    """评价日 day（YYYY-MM-DD）当时可知的数据。"""
    fin = d.get("fin") or {}
    profit, dupont = known(fin.get("profit", []), day), known(fin.get("dupont", []), day)
    cash, balance = known(fin.get("cash", []), day), known(fin.get("balance", []), day)
    div = dividends(d.get("dividend") or [], fin.get("profit", []), day)
    years = []
    for stat in sorted((s for s in profit if s.endswith("-12-31")), reverse=True):
        p, y = profit[stat], int(stat[:4])
        np_all = num(p.get("netProfit"))
        cash_row = cash.get(stat) or {}
        cfo = num(cash_row.get("CFOToNP"))
        revenue = num(p.get("MBRevenue"))
        cfo_or = num(cash_row.get("CFOToOR"))
        if cfo is not None and np_all is not None:
            ocf = cfo * np_all
            ocf_basis = "CFOToNP"
        elif cfo_or is not None and revenue is not None:
            ocf = cfo_or * revenue
            ocf_basis = "CFOToOR"
        else:
            ocf = None
            ocf_basis = None
        roe, gm = num(p.get("roeAvg")), num(p.get("gpMargin"))
        years.append({"year": str(y), "pub": p["pubDate"], "rev": revenue, "np": parent_np(p, dupont.get(stat)),
                      "np_all": np_all, "ocf": ocf, "ocf_basis": ocf_basis,
                      "roe": roe * 100 if roe is not None else None, "gm": gm * 100 if gm is not None else None,
                      **paid_of(div, y, day)})
    latest = max(profit) if profit else None
    np_now = lambda s: parent_np(profit[s], dupont.get(s)) if s in profit else None
    ttm = yoy = gm_delta = None
    if latest:
        y, tail = int(latest[:4]), latest[4:]
        same = f"{y - 1}{tail}"
        cur, prev = np_now(latest), np_now(same)
        if tail == "-12-31":
            ttm = cur
        else:
            a = np_now(f"{y - 1}-12-31")
            ttm = cur + a - prev if None not in (cur, a, prev) else None
        if cur is not None and prev is not None and prev > 0:
            yoy = (cur / prev - 1) * 100
        g0 = num(profit[latest].get("gpMargin"))
        g1 = num(profit[same].get("gpMargin")) if same in profit else None
        if g0 is not None and g1 is not None:
            gm_delta = (g0 - g1) * 100
    bar, share = last_bar(d.get("daily") or [], day), share_before(profit, day)
    price = num(bar.get("close")) if bar else None
    debt = num((balance.get(latest) or {}).get("liabilityToAsset")) if latest else None
    b = (d.get("basic") or [{}])[0]
    return {"code": d["code"], "name": b.get("code_name"), "day": day, "listed": listed(d.get("basic"), day),
            "st": bar.get("isST") == "1" if bar else None, "price": price, "total_share": share,
            "mv": price * share if price and share else None, "years": years, "latest": latest,
            "ttm_np": ttm, "np_yoy": yoy, "gm_delta": gm_delta, "debt_ratio": debt * 100 if debt is not None else None}


def missing(x):
    """核心字段缺失项：最近 5 个连续年报、各核心字段、TTM、市值。非空即数据不足。

    分红用 rules.dividend_years：最新财年待实施时前移一年。
    """
    ys, out = clean_years(x["years"]), []
    dy, _ = dividend_years(x["years"])
    if len(ys) < 5:
        out.append(f"连续年报{len(ys)}年")
    elif len(dy) < 5:
        out.append(f"分红连续财年{len(dy)}年")
    for k in CORE:
        n = sum(1 for r in (dy if k == "paid" else ys) if r[k] is None)
        if n:
            out.append(f"{k}缺{n}年")
    for k, label in (("ttm_np", "TTM利润"), ("mv", "市值"), ("debt_ratio", "资产负债率")):
        if x[k] is None:
            out.append(f"缺{label}")
    return out
