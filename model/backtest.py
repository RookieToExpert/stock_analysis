"""时点版回测引擎与交易模拟器。

实现 docs/STRATEGY_SPEC.md v1.0、docs/STRATEGY_SPEC_V1_1.md 与 docs/STRATEGY_SPEC_V1_2.md
规定的成交、费用、分红送转、顺延、退市清算、组合选择与指标计算规则。
只读本地 data/pit 与 data/cache，不联网、不跑 Baostock、不修改 rules.py / score.py 打分逻辑。
"""
import argparse
import csv
from dataclasses import dataclass, field
from datetime import date
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import pit_check
import pit_data
from rules import blue_chip, clean_years, dividend_years, grade, score as rules_score
from score import stats_from_daily

COMMISSION = 0.00025
MIN_COMMISSION = 5.0
TRANSFER = 0.00001
STAMP = 0.0005
STAMP_CUTOVER = date(2023, 8, 28)
SLIPPAGE = 0.001
LOT = 100
MAX_DEFER = 10
BLUE_MV = 200e8
DEV_END = "2021-12-31"
OOS_START = "2022-01-01"
OMITTED_V11 = ("invest_vs_paid", "net_cash", "gw_ratio")


def stamp_rate(day):
    """卖出印花税：2023-08-28 前千分之一，当日起万分之五。"""
    return 0.001 if day < STAMP_CUTOVER else 0.0005


def limit_pct(code, day, is_st=False):
    """当日涨跌幅限制。科创板及 2020-08-24 起创业板 20%，ST 5%，其余 10%。"""
    bare = code.split(".")[-1]
    if bare.startswith("688"):
        return 0.20
    if bare.startswith("30") and day >= date(2020, 8, 24):
        return 0.20
    if is_st:
        return 0.05
    return 0.10


def at_limit(bar, code, day, up):
    """开盘是否封在涨停或跌停。"""
    p = bar.get("open")
    prev = bar.get("prev_close") if bar.get("prev_close") is not None else bar.get("preclose")
    if not p or not prev:
        return False
    is_st = bool(bar.get("is_st") or bar.get("isST") == "1")
    limit = round(prev * (1 + limit_pct(code, day, is_st) * (1 if up else -1)), 2)
    return p >= limit if up else p <= limit


def fee(amount, sell, day=None):
    """单边交易费用：佣金（最低 5 元）+ 过户费 + 卖出印花税。"""
    rate = stamp_rate(day) if day is not None else STAMP
    return max(amount * COMMISSION, MIN_COMMISSION) + amount * TRANSFER + (amount * rate if sell else 0.0)


def dividend_tax_rate(buy_day, ex_day):
    """个人股息红利差别化税率：<=30 天 20%，<=365 天 10%，>365 天免税。"""
    days = (ex_day - buy_day).days
    return 0.20 if days <= 30 else 0.10 if days <= 365 else 0.0


@dataclass
class Lot:
    shares: int
    buy_day: date
    cost_basis: float = 0.0


@dataclass
class Portfolio:
    cash: float
    lots: dict = field(default_factory=dict)
    log: list = field(default_factory=list)
    total_cost: float = 0.0
    total_slippage: float = 0.0
    total_buy_amount: float = 0.0
    total_sell_amount: float = 0.0
    total_div_gross: float = 0.0
    total_div_tax: float = 0.0
    total_div_net: float = 0.0
    delist_events: list = field(default_factory=list)
    dividend_events: list = field(default_factory=list)

    def shares(self, code):
        return sum(x.shares for x in self.lots.get(code, []))

    def cost_basis(self, code):
        return sum(x.cost_basis for x in self.lots.get(code, []))

    def _record(self, day, code, action, status, shares=0, price=0.0, cost=0.0, cash=0.0, reason=""):
        self.log.append({
            "day": day.isoformat(), "code": code, "action": action, "status": status,
            "shares": shares, "price": price, "cost": round(cost, 2),
            "cash_change": round(cash, 2), "reason": reason,
        })

    @staticmethod
    def _suspended(bar):
        return bar is None or bar.get("suspended") or bar.get("tradestatus") == "0" or not bar.get("open")

    def buy(self, day, code, value, bar, reason=""):
        if self._suspended(bar):
            self._record(day, code, "buy", "停牌", reason=reason)
            return False
        if at_limit(bar, code, day, True):
            self._record(day, code, "buy", "涨停未成交", reason=reason)
            return False
        raw_open = bar["open"]
        price = raw_open * (1 + SLIPPAGE)
        n = int(min(value, self.cash) / price / LOT) * LOT
        while n > 0 and n * price + fee(n * price, False, day) > self.cash:
            n -= LOT
        if n <= 0:
            self._record(day, code, "buy", "资金不足一手", reason=reason)
            return False
        amount = n * price
        cost = fee(amount, False, day)
        self.cash -= amount + cost
        self.total_cost += cost
        self.total_slippage += n * raw_open * SLIPPAGE
        self.total_buy_amount += amount
        self.lots.setdefault(code, []).append(Lot(n, day, amount + cost))
        self._record(day, code, "buy", "成交", n, price, cost, -(amount + cost), reason=reason)
        return True

    def sell(self, day, code, bar, reason="规则卖出", target_shares=None):
        total = self.shares(code)
        if total == 0:
            return False
        if self._suspended(bar):
            self._record(day, code, "sell", "停牌顺延", reason=reason)
            return False
        if at_limit(bar, code, day, False):
            self._record(day, code, "sell", "跌停顺延", reason=reason)
            return False
        n = total if target_shares is None else min(int(target_shares), total)
        if n <= 0:
            return False
        raw_open = bar["open"]
        price = raw_open * (1 - SLIPPAGE)
        amount = n * price
        cost = fee(amount, True, day)
        self.cash += amount - cost
        self.total_cost += cost
        self.total_slippage += n * raw_open * SLIPPAGE
        self.total_sell_amount += amount
        if n >= total:
            del self.lots[code]
        else:
            rem = n
            new_lots = []
            for lot in self.lots[code]:
                if rem <= 0:
                    new_lots.append(lot)
                elif lot.shares <= rem:
                    rem -= lot.shares
                else:
                    ratio = (lot.shares - rem) / lot.shares
                    new_lots.append(Lot(lot.shares - rem, lot.buy_day, lot.cost_basis * ratio))
                    rem = 0
            self.lots[code] = new_lots
        self._record(day, code, "sell", reason, n, price, cost, amount - cost, reason=reason)
        return True

    def dividend(self, day, code, cash_per_share):
        gross = net = 0.0
        for lot in self.lots.get(code, []):
            g = lot.shares * cash_per_share
            gross += g
            net += g * (1 - dividend_tax_rate(lot.buy_day, day))
        tax = gross - net
        if gross:
            self.cash += net
            self.total_div_gross += gross
            self.total_div_tax += tax
            self.total_div_net += net
            self.dividend_events.append({
                "day": day.isoformat(), "code": code, "shares": self.shares(code),
                "cash_per_share": cash_per_share, "gross": round(gross, 2),
                "tax": round(tax, 2), "net": round(net, 2),
            })
            self._record(day, code, "dividend", "入账", self.shares(code), cash_per_share, round(tax, 2), net)

    def split(self, day, code, ratio):
        """送转：ratio=1.2 表示 10 转 2。不足一股的部分舍去。"""
        for lot in self.lots.get(code, []):
            lot.shares = int(lot.shares * ratio)
        self.lots[code] = [lot for lot in self.lots.get(code, []) if lot.shares > 0]
        if not self.lots[code]:
            del self.lots[code]
        self._record(day, code, "split", "股本调整", self.shares(code), ratio)

    def delist(self, day, code, last_price):
        n = self.shares(code)
        if n:
            basis = self.cost_basis(code)
            amount = n * last_price
            cost = fee(amount, True, day)
            self.cash += amount - cost
            self.total_cost += cost
            self.total_sell_amount += amount
            del self.lots[code]
            self.delist_events.append({
                "day": day.isoformat(), "code": code, "shares": n,
                "price": last_price, "gross": round(amount, 2), "cost": round(cost, 2),
                "net": round(amount - cost, 2), "cost_basis": round(basis, 2),
                "pnl": round(amount - cost - basis, 2),
            })
            self._record(day, code, "delist", "退市按最后价卖出", n, last_price, cost, amount - cost)

    def value(self, closes):
        missing = [c for c in self.lots if c not in closes]
        if missing:
            raise ValueError(f"缺收盘价: {missing}")
        return self.cash + sum(self.shares(c) * closes[c] for c in self.lots)


def choose(candidates, held, industries, top=20, single=0.10, group=0.25):
    """按已排序候选补足持仓。返回新增代码，执行行业上限和目标权重。"""
    max_group = max(1, int(top * group)) if group is not None else None
    used = {}
    for c in held:
        used[industries[c]] = used.get(industries[c], 0) + 1
    out = []
    for c in candidates:
        if len(held) + len(out) >= top:
            break
        if c in held:
            continue
        if max_group is not None and used.get(industries[c], 0) >= max_group:
            continue
        used[industries[c]] = used.get(industries[c], 0) + 1
        out.append(c)
    return out, min(1 / top, single)


def must_sell(vetoed, total, lost_main_times):
    """规格的三条卖出规则。"""
    return bool(vetoed) or total < 60 or lost_main_times >= 2


@dataclass
class PendingOrder:
    side: str
    code: str
    amount: float | int | None
    reason: str
    eval_day: str
    start_day: date
    waited: int = 0


def ex_events(div_rows):
    """提取快照里所有已实施（有除息日）的现金分红与送转股本调整事件。"""
    events = []
    for r in pit_data.unique_rows(div_rows or []):
        ex = (r.get("dividOperateDate") or "").strip()
        if len(ex) != 10:
            continue
        cash = pit_data.num(r.get("dividCashPsBeforeTax")) or 0.0
        send = pit_data.num(r.get("dividStocksPs")) or 0.0
        conv = pit_data.num(r.get("dividReserveToStockPs")) or 0.0
        ratio = 1.0 + max(0.0, send) + max(0.0, conv)
        if cash > 0 or ratio > 1.0:
            events.append((date.fromisoformat(ex), max(0.0, cash), ratio))
    events.sort(key=lambda x: x[0])
    return events


def simulate(calendar, bars_by_day, ex_by_code, out_dates, eval_days, select_fn,
             initial_cash=1_000_000.0, max_defer=MAX_DEFER):
    """按交易日历运行完整的日度事件驱动模拟（除息送转 -> 退市 -> 挂单开盘撮合 -> 收盘估值 -> 评价日信号）。"""
    p = Portfolio(initial_cash)
    pending_sells, pending_buys = [], []
    last_closes = {}
    nav_rows, signals_log, unexecuted_log, holdings_log = [], [], [], []
    eval_set = set(eval_days)
    prev_day = None

    for idx, day in enumerate(calendar):
        day_iso = day.isoformat()
        day_bars = bars_by_day.get(day_iso, {})

        # 1. 退市清算：到达 outDate 或已退市股票无后续行情时按最后交易价清算。
        for code in list(p.lots):
            out = out_dates.get(code)
            if out and day >= out:
                last_px = last_closes.get(code)
                if last_px is None:
                    b = day_bars.get(code)
                    last_px = b.get("close") if b else None
                if last_px is not None:
                    p.delist(day, code, last_px)
                pending_sells = [o for o in pending_sells if o.code != code]
                pending_buys = [o for o in pending_buys if o.code != code]

        # 2. 除息与送转：仅对除息日前已持有仓位在开盘前生效。
        for code in list(p.lots):
            for ex_day, cash_ps, ratio in ex_by_code.get(code, ()):
                if (prev_day is None and ex_day == day) or (prev_day is not None and prev_day < ex_day <= day):
                    if cash_ps > 0:
                        p.dividend(day, code, cash_ps)
                    if ratio > 1.0:
                        p.split(day, code, ratio)

        # 3. 先执行卖出挂单，再执行买入挂单（停牌/涨跌停顺延最多 max_defer 个交易日）。
        next_sells = []
        for o in pending_sells:
            if p.shares(o.code) == 0:
                continue
            bar = day_bars.get(o.code)
            if p.sell(day, o.code, bar, reason=o.reason, target_shares=o.amount):
                continue
            last_status = p.log[-1]["status"]
            o.waited += 1
            if o.waited > max_defer:
                unexecuted_log.append({
                    "eval_day": o.eval_day, "day": day_iso, "code": o.code,
                    "side": "sell", "reason": o.reason, "fail_reason": f"顺延{max_defer}日未成交({last_status})",
                    "waited": o.waited - 1,
                })
            else:
                next_sells.append(o)
        pending_sells = next_sells

        next_buys = []
        for o in pending_buys:
            bar = day_bars.get(o.code)
            if p.buy(day, o.code, o.amount, bar, reason=o.reason):
                continue
            last_status = p.log[-1]["status"]
            if last_status == "资金不足一手":
                unexecuted_log.append({
                    "eval_day": o.eval_day, "day": day_iso, "code": o.code,
                    "side": "buy", "reason": o.reason, "fail_reason": "资金不足一手",
                    "waited": o.waited,
                })
                continue
            o.waited += 1
            if o.waited > max_defer:
                unexecuted_log.append({
                    "eval_day": o.eval_day, "day": day_iso, "code": o.code,
                    "side": "buy", "reason": o.reason, "fail_reason": f"顺延{max_defer}日未成交({last_status})",
                    "waited": o.waited - 1,
                })
            else:
                next_buys.append(o)
        pending_buys = next_buys

        # 4. 当日收盘估值。
        for code, b in day_bars.items():
            if b.get("close") is not None:
                last_closes[code] = b["close"]
        closes = {c: day_bars[c]["close"] if c in day_bars and day_bars[c].get("close") is not None else last_closes[c]
                  for c in p.lots if (c in day_bars and day_bars[c].get("close") is not None) or c in last_closes}
        nav = p.value(closes)
        nav_rows.append({
            "day": day_iso, "nav": round(nav, 2), "cash": round(p.cash, 2),
            "equity": round(nav - p.cash, 2), "holdings": len(p.lots),
            "total_cost": round(p.total_cost, 2), "total_div_net": round(p.total_div_net, 2),
        })

        # 5. 评价日收盘后产生信号，排入下一交易日开盘执行。
        if day_iso in eval_set and idx + 1 < len(calendar):
            next_day = calendar[idx + 1]
            sells, buys, sigs = select_fn(day_iso, p, closes, nav)
            signals_log.extend(sigs)
            for code in sorted(p.lots):
                holdings_log.append({
                    "eval_day": day_iso, "code": code, "shares": p.shares(code),
                    "close": closes[code], "value": round(p.shares(code) * closes[code], 2),
                    "weight": round(p.shares(code) * closes[code] / nav, 6) if nav else 0.0,
                })
            for code, target_shares, reason in sells:
                pending_sells.append(PendingOrder("sell", code, target_shares, reason, day_iso, next_day))
            for code, target_val, reason in buys:
                pending_buys.append(PendingOrder("buy", code, target_val, reason, day_iso, next_day))

        prev_day = day

    return {
        "portfolio": p, "nav": nav_rows, "signals": signals_log,
        "unexecuted": unexecuted_log, "holdings": holdings_log,
    }


def pit_price_stats(d, day):
    """只用评价日前日线与已生效后复权因子，返回 (36月高点, 波动率%, 回撤%)。"""
    if "adjust" not in d:
        return None, None, None
    events = sorted((r["dividOperateDate"], pit_data.num(r.get("backAdjustFactor")))
                    for r in d["adjust"] if r.get("dividOperateDate", "") < day)
    if any(f is None or f <= 0 for _, f in events):
        return None, None, None
    rows, factor, i = [], 1.0, 0
    for b in sorted(d.get("daily") or [], key=lambda r: r["date"]):
        when = b["date"]
        if when >= day:
            continue
        while i < len(events) and events[i][0] <= when:
            factor = events[i][1]
            i += 1
        close, high = pit_data.num(b.get("close")), pit_data.num(b.get("high"))
        if close is not None and high is not None and close > 0 and high > 0:
            rows.append((when, close * factor, high * factor))
    if not rows:
        return None, None, None
    high36, vol, _ = stats_from_daily(rows)
    drawdown = (1 - rows[-1][1] / high36) * 100 if high36 and high36 > 0 else None
    return high36, vol, drawdown


def past_1y_div_yield(d, day, mv):
    """过去一年（[day-1y, day)）已实施现金分红总额 / 时点市值（%）。未知返回 None。"""
    if not mv or mv <= 0:
        return None
    start = f"{int(day[:4]) - 1}{day[4:]}"
    profit_all = (d.get("fin") or {}).get("profit", [])
    total = 0.0
    for r in pit_data.unique_rows(d.get("dividend") or []):
        ex = r.get("dividOperateDate") or ""
        cash = pit_data.num(r.get("dividCashPsBeforeTax"))
        if not ex or not (start <= ex < day) or cash is None or cash <= 0:
            continue
        share = pit_data.share_before(pit_data.known(profit_all, ex), ex)
        if share is None:
            return None
        total += cash * share
    return total / mv * 100


def v11_metrics(x, vol=None, drawdown=None):
    """严格按 v1.1/v1.2 口径计算指标，不混入实盘 B4/B5 规则。"""
    y = clean_years(x["years"])
    dy, _ = dividend_years(x["years"])

    def vals(key, rows=y):
        v = [r.get(key) for r in rows]
        return v if len(v) == 5 and None not in v else None

    def total(key, rows=y):
        v = vals(key, rows)
        return sum(v) if v is not None else None

    np5, ocf5, all5 = total("np"), total("ocf"), total("np_all")
    paid, div_np = total("paid", dy), total("np", dy)
    ocf_avg = ocf5 / 5 if ocf5 is not None else None
    roe, gm, rev, mv, ttm = vals("roe"), vals("gm"), vals("rev"), x["mv"], x["ttm_np"]
    return {
        "roe_med": sorted(roe)[2] if roe is not None else None,
        "roe_min": min(roe) if roe is not None else None,
        "gm_range": max(gm) - min(gm) if gm is not None else None,
        "ocf_np": ocf5 / all5 if ocf5 is not None and all5 and all5 > 0 else None,
        "rev_cagr": ((rev[0] / rev[-1]) ** 0.25 - 1) * 100 if rev and rev[0] > 0 and rev[-1] > 0 else None,
        "ep": ttm / mv * 100 if ttm is not None and mv else None,
        "fcf_yield": ocf_avg / mv * 100 if ocf_avg is not None and mv else None,
        "sust_yield": max(min(paid / 5, ocf_avg, ttm), 0) / mv * 100 if None not in (paid, ocf_avg, ttm) and mv else None,
        "paid_years": sum(r["paid"] > 0 for r in dy) if paid is not None else None,
        "payout": paid / div_np * 100 if paid is not None and div_np and div_np > 0 else None,
        "debt_ratio": x["debt_ratio"],
        "invest_vs_paid": None, "net_cash": None, "gw_ratio": None,
        "vol": vol, "drawdown": drawdown,
        "np_yoy": x.get("np_yoy"), "gm_delta": x.get("gm_delta"),
        "np5_nonpositive": np5 is not None and np5 <= 0,
        "loss_3y": any(r.get("np") is not None and r["np"] < 0 for r in y[:3]),
        "ttm_loss": ttm is not None and ttm < 0,
    }


def v11_evaluate(x, vol=None, drawdown=None, pass_score=75):
    """按 v1.1 82 分制归一化打分并输出档位、否决与近期状态。"""
    m = v11_metrics(x, vol, drawdown)
    raw_items = rules_score(m)
    raw = sum(raw_items[k] for k in ("质量", "估值", "回报", "安全"))
    total = raw / 82 * 100
    veto = []
    if x.get("st"):
        veto.append("ST/退市风险")
    if m["loss_3y"] or m["ttm_loss"]:
        veto.append("近3年或TTM亏损")
    if m["np5_nonpositive"]:
        veto.append("5年累计利润非正")
    if m["ocf_np"] is not None and m["ocf_np"] < 0.6:
        veto.append("5年现金流/利润<0.6")
    missing = pit_data.missing(x)
    if veto:
        g = "出局"
    elif missing:
        g = "数据不足"
    else:
        g = "合格" if total >= pass_score else grade(total, veto, missing)
    recent = []
    if m["np_yoy"] is not None and m["np_yoy"] <= -20:
        recent.append(f"归母利润同比{m['np_yoy']:.0f}%")
    if m["gm_delta"] is not None and m["gm_delta"] <= -3:
        recent.append(f"毛利率同比{m['gm_delta']:.1f}pp")
    if m["drawdown"] is not None and m["drawdown"] >= 30:
        recent.append(f"较3年高点回撤{m['drawdown']:.0f}%")
    return {
        "code": x["code"], "name": x.get("name"), "mv": x["mv"], "metrics": m,
        "总分": total, "原始分": raw, "等级": g, "排雷": veto, "缺数据": missing,
        "蓝筹条件": blue_chip(x["mv"], m), "近期状态": recent,
    }


def average_ranks(rows, keys):
    """多指标降序平均排名（1 为最佳，同分取平均名次）。"""
    sums = {r["code"]: 0.0 for r in rows}
    for key in keys:
        ordered = sorted(rows, key=lambda r: r[key], reverse=True)
        i = 0
        while i < len(ordered):
            j = i + 1
            while j < len(ordered) and ordered[j][key] == ordered[i][key]:
                j += 1
            avg_r = (i + 1 + j) / 2.0
            for k in range(i, j):
                sums[ordered[k]["code"]] += avg_r
            i = j
    return {code: val / len(keys) for code, val in sums.items()}


def load_industry_resolver(pit_root, hist_cache=None):
    """优先使用评价日之前官方已公告的历史行业分类；缺失时回退到当前 industry.json。"""
    hist_dir = Path(hist_cache) if hist_cache else ROOT / "data/cache/historical_industry"
    manifest = []
    if (hist_dir / "manifest.json").exists():
        manifest = json.loads((hist_dir / "manifest.json").read_text())
    tables = {}
    ind_path = Path(pit_root) / "industry.json"
    current_ind = json.loads(ind_path.read_text()) if ind_path.exists() else {}

    def load_table(entry):
        fn = entry["file"]
        if fn not in tables:
            raw = (hist_dir / fn).read_bytes()
            if hashlib.sha256(raw).hexdigest() != entry["classification_sha256"]:
                raise ValueError(f"行业缓存哈希校验失败: {fn}")
            tables[fn] = json.loads(gzip.decompress(raw).decode())
        return tables[fn]

    def resolve(code, day):
        eligible = [e for e in manifest if e["available_date"] < day]
        if eligible:
            latest = max(eligible, key=lambda e: e["available_date"])
            row = load_table(latest).get(code.split(".")[-1])
            if row is not None:
                return {"financial": bool(row["financial"]), "group": str(row["major"]), "source": f"hist:{latest['period']}"}
        cur = current_ind.get(code)
        name = (cur.get("industry") or "") if isinstance(cur, dict) else (cur or "")
        if name:
            m = re.match(r"^[A-S](\d{2})", name)
            return {"financial": pit_check.is_financial(code, current_ind),
                    "group": m.group(1) if m else name, "source": "current_fallback"}
        return {"financial": False, "group": f"UNKNOWN_{code}", "source": "missing"}

    return resolve


def compute_metrics(nav_rows, bench_map, start_day, end_day, portfolio=None):
    """按给定起止区间计算 CAGR、年度收益、最大回撤、年化波动、收益回撤比与超额。"""
    sliced = [r for r in nav_rows if start_day <= r["day"] <= end_day]
    if len(sliced) < 2:
        return {}
    s_nav, e_nav = sliced[0]["nav"], sliced[-1]["nav"]
    d0, d1 = date.fromisoformat(sliced[0]["day"]), date.fromisoformat(sliced[-1]["day"])
    years = (d1 - d0).days / 365.25
    cagr = (e_nav / s_nav) ** (1 / years) - 1 if years > 0 and s_nav > 0 else None
    peak, mdd = -1.0, 0.0
    for r in sliced:
        peak = max(peak, r["nav"])
        mdd = min(mdd, r["nav"] / peak - 1)
    rets = [b["nav"] / a["nav"] - 1 for a, b in zip(sliced, sliced[1:]) if a["nav"] > 0]
    mean = sum(rets) / len(rets) if rets else 0.0
    vol = math.sqrt(sum((x - mean) ** 2 for x in rets) / (len(rets) - 1)) * math.sqrt(252) if len(rets) > 1 else None
    annual = {}
    by_year = {}
    for r in sliced:
        by_year.setdefault(r["day"][:4], []).append(r)
    prev_close = s_nav
    for yr in sorted(by_year):
        yr_end = by_year[yr][-1]["nav"]
        annual[yr] = yr_end / prev_close - 1 if prev_close > 0 else None
        prev_close = yr_end
    excess = {}
    for bcode, bvals in (bench_map or {}).items():
        b0, b1 = bvals.get(sliced[0]["day"]), bvals.get(sliced[-1]["day"])
        if b0 and b1 and years > 0 and cagr is not None:
            bcagr = (b1 / b0) ** (1 / years) - 1
            excess[bcode] = cagr - bcagr
    avg_nav = sum(r["nav"] for r in sliced) / len(sliced)
    out = {
        "start": sliced[0]["day"], "end": sliced[-1]["day"], "years": round(years, 4),
        "start_nav": s_nav, "end_nav": e_nav,
        "total_return": e_nav / s_nav - 1, "cagr": cagr,
        "max_drawdown": mdd, "volatility": vol,
        "return_drawdown": cagr / abs(mdd) if cagr is not None and mdd < 0 else None,
        "annual_returns": annual, "excess_cagr": excess,
    }
    if portfolio is not None and years > 0 and avg_nav > 0:
        turnover_yr = (portfolio.total_buy_amount + portfolio.total_sell_amount) / 2 / avg_nav / years
        out["turnover_annual"] = turnover_yr
        out["cost_total"] = round(portfolio.total_cost, 2)
        out["slippage_total"] = round(portfolio.total_slippage, 2)
    return out


def make_selector(strategy, snapshots, universe, resolve_ind, pass_score=75, top=None):
    """生成评价日调仓选择函数。snapshots: {code: raw_pit_dict}。"""
    if top is None:
        top = 50 if strategy == "E_div50" else 20
    lost_counts = {}

    def select(eval_day, portfolio, closes, nav):
        codes = universe.get(eval_day, sorted(snapshots))
        listed_mvs, asofs, inds = [], {}, {}
        for c in codes:
            d = snapshots.get(c)
            if not d:
                continue
            x = pit_data.asof(d, eval_day)
            if not x["listed"]:
                continue
            asofs[c] = (d, x)
            inds[c] = resolve_ind(c, eval_day)
            if x["mv"] and x["mv"] > 0:
                listed_mvs.append(x["mv"])
        listed_mvs.sort()
        mv_cut = listed_mvs[int(len(listed_mvs) * 0.3)] if listed_mvs else None
        ipo_limit = f"{int(eval_day[:4]) - 5}{eval_day[4:]}"

        pool = []
        evals = {}
        for c, (d, x) in asofs.items():
            ind = inds[c]
            ipo = ((d.get("basic") or [{}])[0]).get("ipoDate") or ""
            in_pool = (
                x["st"] is False and not ind["financial"]
                and bool(ipo) and ipo <= ipo_limit
                and x["mv"] is not None and x["mv"] > 0 and (mv_cut is None or x["mv"] >= mv_cut)
            )
            if not in_pool:
                continue
            _, vol, dd = pit_price_stats(d, eval_day)
            ev = v11_evaluate(x, vol, dd, pass_score=pass_score)
            ev["div_1y"] = past_1y_div_yield(d, eval_day, x["mv"])
            ev["group"] = ind["group"]
            pool.append(ev)
            evals[c] = ev

        ind_groups = {r["code"]: r["group"] for r in pool}
        if strategy in ("A", "B"):
            blue_vols = sorted(r["metrics"]["vol"] for r in pool if r["蓝筹条件"]
                               and r["等级"] in ("合格", "观察") and r["metrics"]["vol"] is not None)
            vol_cut = blue_vols[int(len(blue_vols) * 0.7)] if blue_vols else None
            main_list = [r for r in pool if r["等级"] == "合格" and r["蓝筹条件"]
                         and r["metrics"]["vol"] is not None and vol_cut is not None and r["metrics"]["vol"] <= vol_cut]
            cand_rows = [r for r in main_list if not r["近期状态"]] if strategy == "A" else main_list
            cand_rows.sort(key=lambda r: (-r["总分"], -r["mv"], r["code"]))
            target_codes = {r["code"] for r in cand_rows}

            sells, kept = [], []
            sell_est_cash = 0.0
            for c in sorted(portfolio.lots):
                ev = evals.get(c)
                if ev is None and c in asofs:
                    d_c, x_c = asofs[c]
                    _, vol_c, dd_c = pit_price_stats(d_c, eval_day)
                    ev = v11_evaluate(x_c, vol_c, dd_c, pass_score=pass_score)
                    if inds[c]["financial"]:
                        ev["排雷"].append("金融股需单独建模")
                if ev is None:
                    lost_counts[c] = lost_counts.get(c, 0) + 1
                    should_exit = lost_counts[c] >= 2
                else:
                    lost_counts[c] = 0 if c in target_codes else lost_counts.get(c, 0) + 1
                    should_exit = must_sell(ev["排雷"], ev["总分"], lost_counts[c])
                if should_exit:
                    sells.append((c, None, "规则卖出"))
                    sell_est_cash += portfolio.shares(c) * closes[c] * (1 - SLIPPAGE)
                else:
                    kept.append(c)
                    ind_groups.setdefault(c, inds.get(c, {}).get("group", f"UNKNOWN_{c}"))
            add, weight = choose([r["code"] for r in cand_rows], kept, ind_groups, top=top, single=0.10, group=0.25)
        else:
            if strategy == "C":
                cands = [r for r in pool if r["mv"] >= BLUE_MV and r["metrics"]["paid_years"] == 5 and r["div_1y"] is not None]
                cands.sort(key=lambda r: (-r["div_1y"], -r["mv"], r["code"]))
                group_cap = 0.25
            elif strategy == "D":
                cands = [r for r in pool if r["mv"] >= BLUE_MV and r["metrics"]["roe_med"] is not None and r["metrics"]["ep"] is not None]
                ar = average_ranks([{"code": r["code"], "roe_med": r["metrics"]["roe_med"], "ep": r["metrics"]["ep"]} for r in cands], ("roe_med", "ep"))
                cands.sort(key=lambda r: (ar[r["code"]], -r["mv"], r["code"]))
                group_cap = 0.25
            elif strategy == "E_div50":
                cands = [r for r in pool if r["div_1y"] is not None]
                cands.sort(key=lambda r: (-r["div_1y"], -r["mv"], r["code"]))
                group_cap = None
            elif strategy == "F_div_roe":
                cands = [r for r in pool if r["div_1y"] is not None and r["metrics"]["roe_med"] is not None]
                ar = average_ranks([{"code": r["code"], "div_1y": r["div_1y"], "roe_med": r["metrics"]["roe_med"]} for r in cands], ("div_1y", "roe_med"))
                cands.sort(key=lambda r: (ar[r["code"]], -r["mv"], r["code"]))
                group_cap = None
            else:
                raise ValueError(f"未知策略: {strategy}")

            chosen, weight = choose([r["code"] for r in cands], [], ind_groups, top=top, single=0.10, group=group_cap)
            chosen_set = set(chosen)
            sells, kept = [], []
            sell_est_cash = 0.0
            for c in sorted(portfolio.lots):
                if c not in chosen_set:
                    sells.append((c, None, "调仓换出"))
                    sell_est_cash += portfolio.shares(c) * closes[c] * (1 - SLIPPAGE)
                else:
                    kept.append(c)
            add = [c for c in chosen if c not in set(kept)]

        for c in kept:
            val = portfolio.shares(c) * closes[c]
            if nav > 0 and val > nav * 0.10:
                excess = int((val - nav * 0.10) / closes[c] / LOT) * LOT
                if excess >= LOT:
                    sells.append((c, excess, "超上限降仓"))
                    sell_est_cash += excess * closes[c] * (1 - SLIPPAGE)

        proj_cash = portfolio.cash + sell_est_cash * 0.998
        per_buy = min(nav * weight, proj_cash / len(add)) if add else 0.0
        buys = [(c, per_buy, "规则买入") for c in add] if per_buy > 0 else []
        sigs = [{"eval_day": eval_day, "strategy": strategy, "code": r["code"], "name": r["name"],
                 "score": round(r["总分"], 2), "mv": round(r["mv"], 2), "div_1y": r["div_1y"],
                 "selected": r["code"] in set(kept) | set(add)} for r in pool if r["code"] in set(kept) | set(add)]
        return sells, buys, sigs

    return select


def pregate_allows_backtest(results_dir=ROOT / "results"):
    """检查最新 pregate 结论：任一门槛（财报分红/ST）为未通过时阻止回测。"""
    dirs = sorted(Path(results_dir).glob("pregate-*"))
    if not dirs:
        return False, "未找到 pregate-* 结果目录"
    gates_file = dirs[-1] / "gates.json"
    if not gates_file.exists():
        return False, f"缺少 {gates_file}"
    gates = json.loads(gates_file.read_text()).get("gates") or {}
    waivers = load_waivers()
    notes = []
    for k in ("财报分红", "ST"):
        if gates.get(k) != "未通过":
            continue
        failed = failed_items(dirs[-1], k)
        if failed is None or not failed or not all((k, c, y, chk) in waivers for c, y, chk in failed):
            return False, f"数据门槛 {k} 为「未通过」（见 {dirs[-1]}），按规则停止于引擎阶段"
        notes.append(f"{k} 未通过项 {len(failed)} 条已全部在 docs/PREGATE_WAIVERS.json 逐条豁免：" +
                     "、".join(f"{c} {y} {chk}" for c, y, chk in failed))
    return True, f"门槛允许运行（{dirs[-1].name}: {gates}）" + ("；" + "；".join(notes) if notes else "")


def load_waivers(path=ROOT / "docs" / "PREGATE_WAIVERS.json"):
    try:
        items = json.loads(Path(path).read_text()).get("items") or []
    except (OSError, ValueError):
        return set()
    return {(i["gate"], i["code"], str(i["year"]), i["check"]) for i in items}


def failed_items(pregate_dir, gate):
    """返回该门槛下未通过的 (code, year, check)；无法判定时返回 None（不放行）。"""
    if gate != "财报分红":
        return None
    path = Path(pregate_dir) / "annual.csv"
    if not path.exists():
        return None
    out = []
    with path.open(encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            for chk in ("pub_check", "profit_check", "dividend_check"):
                if r.get(chk) == "未通过":
                    out.append((r["code"], str(r["year"]), chk))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--results", type=Path, default=ROOT / "results")
    args = ap.parse_args(argv)
    ok, msg = pregate_allows_backtest(args.results)
    print(msg)
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
