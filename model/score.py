#!/usr/bin/env python3
"""用法：python3 model/score.py 002749 600519 ...  数据源：东方财富、腾讯行情，只读。"""
import json, os, random, re, sys, time, threading, urllib.request
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
sys.path.insert(0, str(Path(__file__).parent))
from rules import _n, MANUAL, fiscal_dividends, recent_from_rows, action, blue_chip, grade, metrics, missing_fields, recent_state, score, state_unknown, vetoes, warnings
import tencent
from tencent import build_opener


OPENER = build_opener()
HDR = {"User-Agent": "Mozilla/5.0", "Referer": "https://emweb.securities.eastmoney.com/"}
F10 = "https://datacenter.eastmoney.com/securities/api/data"
PIT = Path(__file__).resolve().parent.parent / "data" / "pit"
_FINANCIAL_INDUSTRIES = {"J66": "银行", "J67": "证券", "J68": "保险", "J69": "多元金融"}


MAIN_FIELDS = ("REPORT_DATE", "NOTICE_DATE", "UPDATE_DATE", "TOTALOPERATEREVE", "PARENTNETPROFIT",
               "KCFJCXSYJLR", "ROEJQ", "XSMLL", "ROIC", "ZCFZL")
CF_FIELDS = ("REPORT_DATE", "NOTICE_DATE", "UPDATE_DATE", "NETPROFIT", "NETCASH_OPERATE", "CONSTRUCT_LONG_ASSET",
             "ACCEPT_INVEST_CASH", "ASSIGN_DIVIDEND_PORFIT", "SUBSIDIARY_PAY_DIVIDEND")
BS_FIELDS = ("REPORT_DATE", "NOTICE_DATE", "UPDATE_DATE", "TOTAL_ASSETS", "TOTAL_LIABILITIES", "TOTAL_PARENT_EQUITY",
             "MONETARYFUNDS", "TRADE_FINASSET_NOTFVTPL", "SHORT_LOAN", "LONG_LOAN", "BOND_PAYABLE",
             "NONCURRENT_LIAB_1YEAR", "LEASE_LIAB", "PERPETUAL_BOND", "GOODWILL", "OPINION_TYPE")
BS_DISPLAY_FIELDS = ("SHARE_CAPITAL", "OTHER_EQUITY_TOOL", "PERPETUAL_BOND_PAYBALE")


class SchemaError(ValueError):
    pass


def check_schema(rows, fields, label):
    """字段缺失说明接口变了，要明确失败，不能变成缺分。"""
    if rows:
        lost = [f for f in fields if f not in rows[0]]
        if lost:
            raise SchemaError(f"{label}缺字段: {lost}")


def pick(row, fields):
    return {k: row.get(k) for k in fields}


class RequestBudgetExceeded(RuntimeError):
    pass


class DatacenterCircuitOpen(RuntimeError):
    pass


_REQUEST_LOCK = threading.Lock()
_REQUEST_COUNT = 0
_LAST_REQUEST = None
_CONSECUTIVE_FAILURES = 0
_CIRCUIT_TRIPS = 0
_RESUME_AT = 0


def _request_slot():
    """持锁调用，等待全局冷却和请求间隔，并将本次尝试计入预算。"""
    global _REQUEST_COUNT, _LAST_REQUEST
    if _CIRCUIT_TRIPS >= 4:
        raise DatacenterCircuitOpen("东财 datacenter 累计熔断 4 次，停止请求")
    budget = int(os.environ.get("SCORE_REQUEST_BUDGET") or 0)
    if budget > 0 and _REQUEST_COUNT >= budget:
        raise RequestBudgetExceeded(f"东财 datacenter 请求数已达 {budget}，停止请求")
    ready_at = _RESUME_AT
    if _LAST_REQUEST is not None:
        ready_at = max(ready_at, _LAST_REQUEST + 1.0 + random.uniform(0, 0.5))
    delay = ready_at - time.monotonic()
    if delay > 0:
        time.sleep(delay)
    _REQUEST_COUNT += 1
    _LAST_REQUEST = time.monotonic()


def get(url, waits=(1, 2, 3, 4)):
    """串行请求东财 datacenter，多线程共享限速、预算和熔断状态。"""
    global _CONSECUTIVE_FAILURES, _CIRCUIT_TRIPS, _RESUME_AT
    req = urllib.request.Request(url, headers=HDR)
    for i in range(len(waits) + 1):
        with _REQUEST_LOCK:
            _request_slot()
            try:
                with OPENER.open(req, timeout=8) as response:
                    payload = response.read()
            except (OSError, HTTPException) as exc:
                if isinstance(exc, HTTPError):
                    exc.close()
                    if exc.code < 500 and exc.code not in (408, 429):
                        _CONSECUTIVE_FAILURES = _RESUME_AT = 0
                        raise
                _CONSECUTIVE_FAILURES += 1
                if _CONSECUTIVE_FAILURES >= 3:
                    _CIRCUIT_TRIPS += 1
                    if _CIRCUIT_TRIPS >= 4:
                        raise DatacenterCircuitOpen("东财 datacenter 累计熔断 4 次，停止请求") from exc
                    pause = min(300 * 2 ** (_CIRCUIT_TRIPS - 1), 1800)
                    _RESUME_AT = time.monotonic() + pause
                    print(f"东财 datacenter 第 {_CIRCUIT_TRIPS} 次熔断，暂停 {pause // 60} 分钟",
                          file=sys.stderr, flush=True)
                if i == len(waits):
                    raise
                retry_delay = 0 if _RESUME_AT else waits[i]
            else:
                _CONSECUTIVE_FAILURES = _RESUME_AT = 0
                return json.loads(payload)
        if retry_delay:
            time.sleep(retry_delay)


def rows(url):
    return ((get(url).get("result") or {}).get("data")) or []


DIV_FIELDS = ("REPORT_DATE", "REPORT_TIME", "NOTICE_DATE", "IMPL_PLAN_PROFILE", "ASSIGN_PROGRESS", "EX_DIVIDEND_DATE",
              "PAY_CASH_DATE", "IS_UNASSIGN", "TOTAL_DIVIDEND", "TOTAL_DIVIDEND_A")


def dividend_rows(code):
    """官方财年分红记录。接口返回空表示没有任何记录，不等于确认零分红。"""
    secu = f"{code}.{'SH' if code.startswith('6') else 'SZ'}"
    d = get(f"{F10}/v1/get?reportName=RPT_F10_DIVIDEND_MAIN&columns=ALL&filter=(SECUCODE=%22{secu}%22)"
            "&pageNumber=1&pageSize=120&sortTypes=-1&sortColumns=NOTICE_DATE&source=HSF10&client=PC")
    if not d.get("success") and d.get("code") != 9201:
        raise ValueError(f"分红接口异常: {d.get('code')} {d.get('message')}")
    rows = (d.get("result") or {}).get("data") or []
    check_schema(rows, DIV_FIELDS, "分红")
    return [pick(r, DIV_FIELDS) for r in rows]


def balance_metrics(b):
    """新增字段不存在与已存在但为空严格区分，前者是接口变化。"""
    if b:
        check_schema([b], BS_FIELDS, "资产负债表")
    z = lambda k: (b.get(k) or 0) if b else None
    return {"equity": b.get("TOTAL_PARENT_EQUITY"), "assets": b.get("TOTAL_ASSETS"),
            "liab": b.get("TOTAL_LIABILITIES"),
            "cash": ((b.get("MONETARYFUNDS") or 0) + (b.get("TRADE_FINASSET_NOTFVTPL") or 0))
                    if b.get("MONETARYFUNDS") is not None else None,
            "debt": sum(z(k) for k in ("SHORT_LOAN", "LONG_LOAN", "BOND_PAYABLE",
                                      "NONCURRENT_LIAB_1YEAR", "LEASE_LIAB", "PERPETUAL_BOND")) if b else None,
            "goodwill": z("GOODWILL")}


def share_growth_5y(balance):
    """最近已披露财年末 / 严格五年前财年末；不把五个财年间的四年跨度叫五年。"""
    by = {r["REPORT_DATE"][:4]: r for r in balance if r["REPORT_DATE"][5:10] == "12-31"}
    if not by:
        return None
    latest = max(by)
    old = by.get(str(int(latest) - 5)) or {}
    a, b = _n(by[latest].get("SHARE_CAPITAL")), _n(old.get("SHARE_CAPITAL"))
    return (a / b - 1) * 100 if a is not None and b is not None and b > 0 else None


def industry_for_rules(industry):
    """把证监会金融分类转换为评分规则识别的行业名。"""
    return _FINANCIAL_INDUSTRIES.get((industry or "")[:3], industry)


def fetch(code, quote=None):
    market = "sh" if code.startswith("6") else "sz"
    secu = f"{code}.{market.upper()}"
    flt = f'(SECUCODE="{secu}")'.replace('"', "%22")
    tail = f"filter={flt}&p=1&ps=30&sr=-1&st=REPORT_DATE&source=HSF10&client=PC"
    main = rows(f"{F10}/v1/get?reportName=RPT_F10_FINANCE_MAINFINADATA&columns=ALL&filter={flt}"
                "&pageNumber=1&pageSize=30&sortTypes=-1&sortColumns=REPORT_DATE&source=HSF10&client=PC")
    cf = rows(f"{F10}/get?type=RPT_F10_FINANCE_GCASHFLOW&sty=APP_F10_GCASHFLOW&{tail}")
    bal = rows(f"{F10}/get?type=RPT_F10_FINANCE_GBALANCE&sty=F10_FINANCE_GBALANCE&{tail}")
    check_schema(main, MAIN_FIELDS, "主要指标")
    check_schema(cf, CF_FIELDS, "现金流量表")
    check_schema(bal, BS_FIELDS, "资产负债表")
    cfy = {r["REPORT_DATE"][:4]: r for r in cf if r["REPORT_DATE"][5:10] == "12-31"}
    div_rows = dividend_rows(code)
    fy = fiscal_dividends(div_rows)
    years = []
    for r in main:
        if r["REPORT_DATE"][5:10] != "12-31":
            continue
        c = cfy.get(r["REPORT_DATE"][:4], {})
        years.append({"year": r["REPORT_DATE"][:4], "rev": r.get("TOTALOPERATEREVE"),
                      "np": r.get("PARENTNETPROFIT"), "np_all": c.get("NETPROFIT"), "kf": r.get("KCFJCXSYJLR"),
                      "roic": r.get("ROIC"), "roe": r.get("ROEJQ"), "gm": r.get("XSMLL"),
                      "ocf": c.get("NETCASH_OPERATE"), "capex": c.get("CONSTRUCT_LONG_ASSET"),
                      "invest": c.get("ACCEPT_INVEST_CASH") or 0, **{k: fy.get(r["REPORT_DATE"][:4], {"paid": None, "status": "未知"})[v]
                         for k, v in (("paid", "paid"), ("paid_status", "status"))}})
    ttm, kf_yoy, gm_delta, kf_events = recent_from_rows(main)
    b = bal[0] if bal else {}
    bs = balance_metrics(b)
    # 批量筛选时复用股票列表内的报价。
    if quote:
        name, price, mv, industry = quote.get("f58"), quote["f43"] / 100, quote.get("f116"), quote.get("f127")
    else:
        q = tencent.quotes([code]).get(code)
        if not q or q["price"] <= 0:
            raise ValueError(f"腾讯缺少 {code} 的有效报价")
        name, price, mv = q["name"], q["price"], q["mv"]
        industries = json.loads((PIT / "industry.json").read_text(encoding="utf-8"))
        industry = (industries.get(f"{market}.{code}") or {}).get("industry")
    return {"code": code, "name": name, "industry": industry_for_rules(industry), "price": price,
            "mv": mv, "share_growth_5y": share_growth_5y(bal), "ttm_np": ttm, "kf_yoy": kf_yoy, "kf_events": kf_events, "gm_delta": gm_delta, "bs": bs, "years": years,
            **dict(zip(("high36", "vol", "closes"), price_stats(code, div_rows))),
            "source": {"main": [pick(r, MAIN_FIELDS) for r in main[:24]],
                       "cash_flow": [pick(r, CF_FIELDS) for r in cf],
                       "balance": [pick(r, BS_FIELDS + BS_DISPLAY_FIELDS) for r in bal], "dividends": div_rows}}


PLAN = re.compile(r"^(\d+(?:\.\d+)?)(?:送(\d+(?:\.\d+)?)股?)?(?:转(?:增)?(\d+(?:\.\d+)?)股?)?(?:派(\d+(?:\.\d+)?)元)?")


def plan_terms(text):
    """'10送1转2派3元' -> (每股现金 0.3, 每股送转 0.3)。认不出返回 None。"""
    m = PLAN.match(text or "")
    if not m or not any(m.group(i) for i in (2, 3, 4)):
        return None
    base = float(m.group(1))
    send, conv, cash = (float(m.group(i) or 0) for i in (2, 3, 4))
    return cash / base, (send + conv) / base


def ex_events(div_rows):
    """已实施分红送转 -> [(除权日, 每股现金, 每股送转)]。配股等不在分红表里的事件不处理。"""
    out = []
    for r in div_rows or []:
        terms = plan_terms(r.get("IMPL_PLAN_PROFILE"))
        ex = (r.get("EX_DIVIDEND_DATE") or "")[:10]
        if r.get("ASSIGN_PROGRESS") == "实施方案" and terms and len(ex) == 10:
            out.append((ex, *terms))
    return out


def ratio_adjust(raw, events):
    """不复权日线 + 除权事件 -> 等比前复权日线。

    除权参考价 ref = (前收 - 每股现金) / (1 + 每股送转)，除权日之前的价格都乘 ref / 前收。
    东方财富 fqt=1 是直接减去每股分红，高分红股的历史高点会被压得过低，所以不用。
    最新一天因子为 1，结果与当前价可直接相比。raw：[(日期, 收盘, 最高)]，按日期升序。
    参考价非正时返回 None，按未知处理。
    """
    if not raw:
        return None
    days = [x[0] for x in raw]
    step = [1.0] * len(raw)  # step[i]：第 i 天及以前要乘的因子（来自第 i+1 天的除权）
    for ex, cash, shares in events:
        if not days[0] < ex <= days[-1]:
            continue
        i = next(j for j, d in enumerate(days) if d >= ex)
        prev = raw[i - 1][1]
        ref = (prev - cash) / (1 + shares)
        if prev <= 0 or ref <= 0:
            return None
        step[i - 1] *= ref / prev
    out, f = [], 1.0
    for i in range(len(raw) - 1, -1, -1):
        f *= step[i] if i < len(raw) - 1 else 1.0
        out.append((raw[i][0], raw[i][1] * f, raw[i][2] * f))
    return out[::-1]


def stats_from_daily(rows_):
    """等比前复权日线 -> (近36个月最高价, 月收益年化波动率%, 月收盘价)。"""
    months = {}
    for day, close, high in rows_:
        months.setdefault(day[:7], []).append((close, high))
    keys = sorted(months)[-37:]
    closes = [months[k][-1][0] for k in keys]
    if len(keys) < 13:
        return None, None, closes
    rets = [b / a - 1 for a, b in zip(closes, closes[1:]) if a > 0]
    mean = sum(rets) / len(rets)
    vol = (sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)) ** 0.5 * 12 ** 0.5 * 100
    return max(h for k in keys[-36:] for _, h in months[k]), vol, closes


def price_stats(code, div_rows=()):
    """返回 (近36个月等比前复权最高价, 月收益年化波动率%, 月收盘价)。复权失败时返回 None，按未知处理。"""
    adj = ratio_adjust(tencent.daily(code), ex_events(div_rows))
    if adj is None:
        return None, None, []
    return stats_from_daily(adj)


def evaluate(d):
    """fetch 结果 -> 输出记录。分数档、近期状态、人工项分开。"""
    m = metrics(d)
    v, s, miss = vetoes(d, m), score(m), missing_fields(d)
    st, w, unk = recent_state(m), warnings(m), state_unknown(m)
    g = grade(s["总分"], v, miss)
    return {"code": d["code"], "name": d["name"], "industry": d["industry"], "price": d["price"], "mv": d["mv"], **s,
            "share_growth_5y": m["share_growth_5y"],
            "cycle_peak": m["cycle_peak"], "cycle_peak_reasons": m["cycle_peak_reasons"], "cycle_peak_missing": m["cycle_peak_missing"],
            "等级": g, "数据状态": "待核查" if miss else "完整", "动作": action(g, st, w, unk), "蓝筹条件": blue_chip(d["mv"], m), "排雷": v, "缺数据": miss,
            "近期状态": st, "状态未知": unk, "人工警示": w, "人工核查": {k: "未查" for k in MANUAL}, "metrics": m}


def main(codes):
    out = []
    for c in codes:
        try:
            out.append(evaluate(fetch(c)))
        except (RequestBudgetExceeded, DatacenterCircuitOpen) as e:
            out.append({"code": c, "error": str(e)})
            break
        except Exception as e:
            out.append({"code": c, "error": repr(e)})
        time.sleep(0.5)
    return out


if __name__ == "__main__":
    res = main(sys.argv[1:])
    print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
