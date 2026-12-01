#!/usr/bin/env python3
"""下载时点版原始数据：python3 model/pit_fetch.py --lib <目录> [--lib <目录>] [--limit N] [--probe] [--industry]

每只股票一个 JSON，已存在就跳过。只保存 Baostock 原始字段，不计算分数。

请求限制由 pit_guard.py 执行：单进程、请求至少隔 1 秒、北京时间每天最多 4 万次。
收到 10001011 立即退出，并写 data/pit_state/blocked.json；标记存在时不会发出任何请求。
人工确认可以恢复后，才运行 --clear-block。

单次请求 60 秒没收完、连接断开或没有响应，都算网络错误：丢弃连接，等 5 分钟后重新登录。
重新登录时如果连 TCP 都建不起来（没发出请求），按 5/10/20/40 分钟加长等待再试，最多 4 次。
TCP 连上但登录失败、4 次都连不上，或之后没存下一只股票就又出网络错误，进程停止，等人工决定。
"""
import json, re, sys, time
from datetime import date, datetime
from pathlib import Path

from pit_guard import BLACKLIST, Blocked, ConnectFailed, Guard, NetworkError, QuotaDone, Stop
from pit_data import known, num, share_before, unique_rows

ROOT = Path(__file__).parent.parent
OUT = ROOT / "data" / "pit"
STATE = ROOT / "data" / "pit_state"
START = "2016-01-01"
FIRST_ANNUAL, LAST_YEAR, FIRST_QUARTER = 2012, 2026, 2016
PRE_IPO_YEARS = 2
STOCK_RESERVE = 160
RECONNECT_WAITS = (300, 600, 1200, 2400)
PROBE_CODE = "sh.600000"

bs = None
guard = None


def load_client(argv):
    global bs
    for i, a in enumerate(argv):
        if a == "--lib":
            sys.path.insert(0, argv[i + 1])
    import baostock
    import baostock.util.socketutil as sock
    bs = baostock
    return sock


def tables():
    return (("profit", bs.query_profit_data), ("cash", bs.query_cash_flow_data), ("balance", bs.query_balance_data), ("dupont", bs.query_dupont_data))


def period_end(y, q):
    return f"{y}-" + {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[q]


def period_deadline(y, q):
    return {1: f"{y}-04-30", 2: f"{y}-08-31", 3: f"{y}-10-31", 4: f"{y + 1}-04-30"}[q]


def clean_date(s):
    return s if isinstance(s, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else ""


def plan(basic, today):
    """返回 (要查的报告期, 要查的分红年份, 跳过项)。

    上市前保留 PRE_IPO_YEARS 年：招股期报告可能在上市前已公告，上市后的评价日能用到。
    退市后的报告公告日一定晚于退市日，回测用不到。
    法定披露截止日未到的报告期不查，避免把披露到一半的数据存成定稿。
    日期缺失或格式不对时，不按该日期跳过。
    """
    b = basic[0] if basic else {}
    ipo, out = clean_date(b.get("ipoDate")), clean_date(b.get("outDate"))
    first = int(ipo[:4]) - PRE_IPO_YEARS if ipo else FIRST_ANNUAL
    periods, years, skipped = [], [], {"periods": [], "dividend_years": []}
    for y in range(FIRST_ANNUAL, LAST_YEAR + 1):
        for q in ([4] if y < FIRST_QUARTER else [1, 2, 4]):
            late = out and period_end(y, q) > out
            if y < first or late or period_deadline(y, q) >= today:
                skipped["periods"].append([y, q])
            else:
                periods.append((y, q))
        if y < first or (out and y > int(out[:4])) or y > int(today[:4]):
            skipped["dividend_years"].append(y)
        else:
            years.append(y)
    return periods, years, skipped


def check(r):
    if r.error_code == BLACKLIST:
        guard.block(r.error_msg)
    if r.error_code != "0":
        raise RuntimeError(f"{r.error_code} {r.error_msg}")


def rows(r):
    check(r)
    out = []
    while r.next():
        out.append(dict(zip(r.fields, r.get_row_data())))
    check(r)
    return out


def login():
    check(bs.login())


def eval_days():
    days = []
    for y in range(2017, date.today().year + 1):
        for m in (5, 9):
            ds = rows(bs.query_trade_dates(start_date=f"{y}-{m:02d}-01", end_date=f"{y}-{m:02d}-15"))
            open_days = [d["calendar_date"] for d in ds if d["is_trading_day"] == "1"]
            if open_days and open_days[0] <= date.today().isoformat():
                days.append(open_days[0])
    return days


def universe():
    f = OUT / "universe.json"
    if f.exists():
        return json.loads(f.read_text())
    res = {}
    for d in eval_days():
        xs = [x for x in rows(bs.query_all_stock(day=d)) if x["code"][3:6] in ("600", "601", "603", "605", "688", "000", "001", "002", "003", "300", "301")
              and not (x["code"].startswith("sz.399") or x["code"].startswith("sh.000"))]
        res[d] = [x["code"] for x in xs]
        print(d, len(xs), flush=True)
    f.write_text(json.dumps(res))
    return res


def fetch_industry(args):
    """保存当前证监会行业分类，不改动股票快照。"""
    OUT.mkdir(parents=True, exist_ok=True)
    codes = sorted({c for xs in universe().values() for c in xs})
    target = OUT / "industry.json"
    data = json.loads(target.read_text()) if target.exists() else {}
    todo = [c for c in codes if c not in data]
    if "--limit" in args:
        todo = todo[:int(args[args.index("--limit") + 1])]
    for c in todo:
        rows_ = rows(bs.query_stock_industry(code=c))
        data[c] = rows_[0] if rows_ else None
        target.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    print("industry", len(data), "/", len(codes), flush=True)


def one(code):
    today = guard.today()
    basic = rows(bs.query_stock_basic(code=code))
    periods, years, skipped = plan(basic, today)
    d = {"code": code, "fetched": today, "basic": basic, "fin": {k: [] for k, _ in tables()}, "dividend": [], "skipped": skipped}
    for y, q in periods:
        for k, fn in tables():
            if k == "cash" and q != 4:
                continue
            d["fin"][k] += rows(fn(code, year=y, quarter=q))
    for y in years:
        d["dividend"] += rows(bs.query_dividend_data(code=code, year=str(y), yearType="report"))
    f = "date,open,high,low,close,preclose,volume,tradestatus,isST"
    d["daily"] = rows(bs.query_history_k_data_plus(code, f, start_date=START, end_date=today, frequency="d", adjustflag="3"))
    d["adjust"] = rows(bs.query_adjust_factor(code=code, start_date="2012-01-01", end_date=today))
    return d


def merge_rows(old, new):
    """按报告期和公告日去重，保留旧行并追加新行。"""
    def key(r):
        stat, pub = r.get("statDate"), r.get("pubDate")
        if stat or pub:
            return (stat, pub)
        return tuple(sorted(r.items()))
    seen = {key(r) for r in old}
    out = list(old)
    for r in new:
        if key(r) not in seen:
            out.append(r)
            seen.add(key(r))
    return out


def quarter_before(day):
    """返回除息日前最近的季度 (year, quarter)。季度末必须严格早于 day。"""
    d = datetime.strptime(day, "%Y-%m-%d").date()
    # 只需向前最多四个季度；先从同年 Q4 倒推，避免把季度末等于除息日算进去。
    y = d.year
    for q in (4, 3, 2, 1):
        if period_end(y, q) < day:
            return y, q
    return y - 1, 4


def previous_quarter(y, q):
    return (y - 1, 4) if q == 1 else (y, q - 1)


def supplement_share_candidates(root=OUT):
    """扫描快照，返回需要补季度利润表的候选清单。

    每个元素包含 code、ex_date、cash 和首选季度；清单只读本地，不联网。
    """
    candidates = {}
    for path in sorted(Path(root).glob("*.json")):
        if path.name in ("universe.json", "industry.json"):
            continue
        try:
            d = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        code = d.get("code") or path.stem
        profit = (d.get("fin") or {}).get("profit", [])
        for div in unique_rows(d.get("dividend") or []):
            ex = clean_date(div.get("dividOperateDate"))
            cash = num(div.get("dividCashPsBeforeTax"))
            if not ex or cash is None or cash <= 0:
                continue
            if share_before(known(profit, ex), ex) is not None:
                continue
            y, q = quarter_before(ex)
            candidates[(code, ex)] = {"code": code, "ex_date": ex, "cash": cash, "year": y, "quarter": q}
    return [candidates[k] for k in sorted(candidates)]


def supplement_share_one(item):
    """为一个候选最多查询两个季度，并只追加 fin.profit 行。返回请求和结果。"""
    path = OUT / f"{item['code']}.json"
    if not path.exists():
        return {"requests": 0, "added": 0, "resolved": False}
    d = json.loads(path.read_text())
    profit = (d.setdefault("fin", {})).setdefault("profit", [])
    ex = item["ex_date"]
    requests = added = 0
    y, q = item["year"], item["quarter"]
    for attempt in range(2):
        fetched = rows(bs.query_profit_data(code=item["code"], year=y, quarter=q))
        requests += 1
        before = len(profit)
        merged = merge_rows(profit, fetched)
        added += len(merged) - before
        profit[:] = merged
        if share_before(known(profit, ex), ex) is not None:
            break
        y, q = previous_quarter(y, q)
    if added:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False))
        tmp.rename(path)
    return {"requests": requests, "added": added,
            "resolved": share_before(known(profit, ex), ex) is not None}


def supplement_share(args):
    candidates = supplement_share_candidates()
    if "--limit" in args:
        candidates = candidates[:int(args[args.index("--limit") + 1])]
    estimate = len(candidates) * 2
    print("supplement-share candidates", len(candidates), "estimated query requests", estimate, flush=True)
    for c in candidates:
        print("candidate", c["code"], c["ex_date"], c["cash"], "quarter", c["year"], c["quarter"], flush=True)
    if "--dry-run" in args:
        return
    total_requests = total_added = resolved = 0
    net_failed = False
    for i, item in enumerate(candidates, 1):
        if guard.remaining() < 1:
            raise QuotaDone(f"今日剩余 {guard.remaining()} 次，停止补数")
        try:
            result = supplement_share_one(item)
            total_requests += result["requests"]
            total_added += result["added"]
            resolved += bool(result["resolved"])
            net_failed = False
        except NetworkError as e:
            print("network fail", item["code"], item["ex_date"], repr(e)[:120], flush=True)
            reconnect(net_failed)
            net_failed = True
        except Exception as e:
            print("supplement-share fail", item["code"], item["ex_date"], repr(e)[:120], flush=True)
        if i % 20 == 0:
            print("supplement-share", i, "/", len(candidates), "requests", total_requests,
                  "added", total_added, "resolved", resolved, "used today", guard.used(), flush=True)
    print("supplement-share done", len(candidates), "requests", total_requests,
          "added", total_added, "resolved", resolved, flush=True)


def supplement_one(code, year):
    path = OUT / f"{code}.json"
    if not path.exists():
        return False
    d = json.loads(path.read_text())
    if all(any(r.get("statDate") == f"{year}-12-31" for r in d.get("fin", {}).get(name, [])) for name in ("profit", "dupont", "cash", "balance")):
        return False
    rows(bs.query_stock_basic(code=code))
    for name, fn in tables():
        if name == "cash":
            fetched = rows(fn(code, year=year, quarter=4))
        else:
            fetched = rows(fn(code, year=year, quarter=4))
        d.setdefault("fin", {}).setdefault(name, [])
        d["fin"][name] = merge_rows(d["fin"][name], fetched)
    d["dividend"] = merge_rows(d.get("dividend", []), rows(bs.query_dividend_data(code=code, year=str(year), yearType="report")))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False))
    tmp.rename(path)
    return True


def supplement(args, year):
    u = json.loads((OUT / "universe.json").read_text())
    codes = sorted(set(u.get("2017-05-02", [])))
    if "--limit" in args:
        codes = codes[:int(args[args.index("--limit") + 1])]
    net_failed = False
    for i, code in enumerate(codes, 1):
        if guard.remaining() < 6:
            raise QuotaDone(f"今日剩余 {guard.remaining()} 次，不足补一只股票，停止")
        try:
            supplement_one(code, year)
            net_failed = False
        except NetworkError as e:
            print("network fail", code, repr(e)[:120], flush=True)
            reconnect(net_failed)
            net_failed = True
        except Exception as e:
            print("supplement fail", code, repr(e)[:120], flush=True)
        if i % 20 == 0:
            print("supplement", i, "/", len(codes), "used today", guard.used(), flush=True)
    print("supplement done", len(codes), flush=True)


def reconnect(again):
    """断线后重新登录。

    TCP 连不上（ConnectFailed）时没有发出请求，按 RECONNECT_WAITS 逐次加长等待再试；
    全部用完仍连不上就停止。TCP 连上了但登录失败，仍然立刻停止，等人工决定。
    """
    if again:
        raise Stop("重新登录后再次出现网络错误，停止，等人工决定")
    for i, wait in enumerate(RECONNECT_WAITS, 1):
        print("wait", wait, f"s then login ({i}/{len(RECONNECT_WAITS)})", flush=True)
        time.sleep(wait)
        try:
            login()
            return
        except ConnectFailed as e:
            print("connect fail", repr(e)[:120], flush=True)
        except (NetworkError, RuntimeError) as e:
            raise Stop(f"重新登录失败，停止，等人工决定：{e!r}")
    raise Stop(f"连续 {len(RECONNECT_WAITS)} 次连不上服务器（共等 {sum(RECONNECT_WAITS)} 秒），停止，等人工决定")


def download(args):
    OUT.mkdir(parents=True, exist_ok=True)
    codes = sorted({c for xs in universe().values() for c in xs})
    todo = [c for c in codes if not (OUT / f"{c}.json").exists()]
    if "--limit" in args:
        todo = todo[:int(args[args.index("--limit") + 1])]
    print("codes", len(codes), "todo", len(todo), "used today", guard.used(), flush=True)
    t0, bad, net_failed = time.time(), 0, False
    for n, c in enumerate(todo, 1):
        if guard.remaining() < STOCK_RESERVE:
            raise QuotaDone(f"今日剩余 {guard.remaining()} 次，不足一只股票，停止")
        try:
            d = one(c)
            tmp = OUT / f"{c}.tmp"
            tmp.write_text(json.dumps(d, ensure_ascii=False))
            tmp.rename(OUT / f"{c}.json")
            bad, net_failed = 0, False
        except NetworkError as e:
            print("network fail", c, repr(e)[:120], flush=True)
            reconnect(net_failed)
            net_failed = True
        except Exception as e:
            bad += 1
            print("fail", c, repr(e)[:120], flush=True)
            if bad >= 10:
                raise Stop("连续失败 10 只，停止")
            time.sleep(5)
            try:
                login()
            except Exception as e:
                print("login fail", repr(e)[:120], flush=True)
        if n % 20 == 0:
            print(n, "/", len(todo), round((time.time() - t0) / n, 1), "s/stock", "used today", guard.used(), flush=True)
    print("done", flush=True)


def probe():
    print(rows(bs.query_stock_basic(code=PROBE_CODE)), flush=True)
    print("probe ok", flush=True)


def main(argv=None):
    global guard
    args = sys.argv[1:] if argv is None else argv
    if "--shard" in args:
        raise Stop("--shard 已移除：Baostock 不允许并发")
    guard = Guard(STATE)
    if "--clear-block" in args:
        guard.block_file.unlink(missing_ok=True)
        print("已清除黑名单标记，未发送请求")
        return
    guard.acquire()
    if "--supplement-share" in args and "--dry-run" in args:
        supplement_share(args)
        return
    sock = load_client(args)
    guard.install(sock)
    try:
        login()
        if "--probe" in args:
            probe()
        elif "--industry" in args:
            fetch_industry(args)
        elif "--supplement-year" in args:
            supplement(args, int(args[args.index("--supplement-year") + 1]))
        elif "--supplement-share" in args:
            supplement_share(args)
        else:
            download(args)
    except Blocked:
        raise
    except BaseException:
        logout()
        raise
    logout()


def logout():
    try:
        if not guard.block_file.exists():
            bs.logout()
    except (Exception, SystemExit) as e:
        print("logout skipped", repr(e)[:80], flush=True)


if __name__ == "__main__":
    main()
