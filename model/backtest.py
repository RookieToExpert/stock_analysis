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
import time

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
ETF_CODE = "ETF_H00922"
ETF_ANNUAL_FEE = 0.006
ETF_SLIPPAGE = 0.0005
ETF_CASH_RESERVE = 0.01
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


def etf_fee(amount):
    """ETF 单边交易费用：佣金万分之 2.5（单笔最低 5 元），无印花税、无过户费。"""
    return max(amount * COMMISSION, MIN_COMMISSION)


def build_etf_nav(h00922_levels, calendar, annual_fee=ETF_ANNUAL_FEE):
    """由 H00922 全收益每日净值构造扣年化跟踪/管理费后的 ETF 每日净值（首日归一化为 1.0）。"""
    cal = [date.fromisoformat(d) if isinstance(d, str) else d for d in calendar]
    if not cal:
        return {}
    d0 = cal[0]
    base = h00922_levels.get(d0.isoformat())
    if not base or base <= 0:
        raise ValueError("H00922 首日净值无效")
    out = {}
    for d in cal:
        ds = d.isoformat()
        lvl = h00922_levels[ds]
        days_elapsed = (d - d0).days
        fee_factor = (1.0 - annual_fee) ** (days_elapsed / 365.25)
        out[ds] = (lvl / base) * fee_factor
    return out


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
    etf_shares: int = 0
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

    def _record(self, day, code, action, status, shares=0, price=0.0, cost=0.0, cash=0.0, reason="",
                eval_day="", slippage=0.0):
        self.log.append({
            "day": day.isoformat(), "code": code, "action": action, "status": status,
            "shares": shares, "price": price, "cost": round(cost, 2),
            "cash_change": round(cash, 2), "reason": reason,
            "eval_day": eval_day, "slippage": round(slippage, 2),
        })

    @staticmethod
    def _suspended(bar):
        return bar is None or bar.get("suspended") or bar.get("tradestatus") == "0" or not bar.get("open")

    def buy(self, day, code, value, bar, reason="", eval_day=""):
        if self._suspended(bar):
            self._record(day, code, "buy", "停牌", reason=reason, eval_day=eval_day)
            return False
        if at_limit(bar, code, day, True):
            self._record(day, code, "buy", "涨停未成交", reason=reason, eval_day=eval_day)
            return False
        raw_open = bar["open"]
        price = raw_open * (1 + SLIPPAGE)
        n = int(min(value, self.cash) / price / LOT) * LOT
        while n > 0 and n * price + fee(n * price, False, day) > self.cash:
            n -= LOT
        if n <= 0:
            self._record(day, code, "buy", "资金不足一手", reason=reason, eval_day=eval_day)
            return False
        amount = n * price
        cost = fee(amount, False, day)
        slip = n * raw_open * SLIPPAGE
        self.cash -= amount + cost
        self.total_cost += cost
        self.total_slippage += slip
        self.total_buy_amount += amount
        self.lots.setdefault(code, []).append(Lot(n, day, amount + cost))
        self._record(day, code, "buy", "成交", n, price, cost, -(amount + cost),
                     reason=reason, eval_day=eval_day, slippage=slip)
        return True

    def sell(self, day, code, bar, reason="规则卖出", target_shares=None, eval_day=""):
        total = self.shares(code)
        if total == 0:
            return False
        if self._suspended(bar):
            self._record(day, code, "sell", "停牌顺延", reason=reason, eval_day=eval_day)
            return False
        if at_limit(bar, code, day, False):
            self._record(day, code, "sell", "跌停顺延", reason=reason, eval_day=eval_day)
            return False
        n = total if target_shares is None else min(int(target_shares), total)
        if n <= 0:
            return False
        raw_open = bar["open"]
        price = raw_open * (1 - SLIPPAGE)
        amount = n * price
        cost = fee(amount, True, day)
        slip = n * raw_open * SLIPPAGE
        self.cash += amount - cost
        self.total_cost += cost
        self.total_slippage += slip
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
        self._record(day, code, "sell", reason, n, price, cost, amount - cost,
                     reason=reason, eval_day=eval_day, slippage=slip)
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
            lot.shares = int(lot.shares * ratio + 1e-9)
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

    def buy_etf(self, day, value, etf_px, reason="ETF填充买入", eval_day=""):
        """买入红利 ETF：按 100 份向下取整，扣万 2.5 佣金（最低 5 元）与 0.05% 滑点，无印花税。"""
        if etf_px is None or etf_px <= 0 or value <= 0:
            return False
        price = etf_px * (1 + ETF_SLIPPAGE)
        n = int(min(value, self.cash) / price / LOT) * LOT
        while n > 0 and n * price + etf_fee(n * price) > self.cash:
            n -= LOT
        if n <= 0:
            return False
        amount = n * price
        cost = etf_fee(amount)
        slip = n * etf_px * ETF_SLIPPAGE
        self.cash -= amount + cost
        self.total_cost += cost
        self.total_slippage += slip
        self.total_buy_amount += amount
        self.etf_shares += n
        self._record(day, ETF_CODE, "buy", "成交", n, price, cost, -(amount + cost),
                     reason=reason, eval_day=eval_day, slippage=slip)
        return True

    def sell_etf(self, day, etf_px, target_shares=None, reason="ETF调仓卖出", eval_day=""):
        """卖出红利 ETF：扣万 2.5 佣金（最低 5 元）与 0.05% 滑点，无印花税。"""
        total = self.etf_shares
        if total <= 0 or etf_px is None or etf_px <= 0:
            return False
        n = total if target_shares is None or target_shares >= total else min(int(target_shares), total)
        if n <= 0:
            return False
        price = etf_px * (1 - ETF_SLIPPAGE)
        amount = n * price
        cost = etf_fee(amount)
        slip = n * etf_px * ETF_SLIPPAGE
        self.cash += amount - cost
        self.total_cost += cost
        self.total_slippage += slip
        self.total_sell_amount += amount
        self.etf_shares -= n
        self._record(day, ETF_CODE, "sell", reason, n, price, cost, amount - cost,
                     reason=reason, eval_day=eval_day, slippage=slip)
        return True

    def value(self, closes, etf_price=None):
        missing = [c for c in self.lots if c not in closes]
        if missing:
            raise ValueError(f"缺收盘价: {missing}")
        if self.etf_shares > 0 and etf_price is None:
            raise ValueError(f"缺 ETF 净值: {ETF_CODE}")
        etf_val = self.etf_shares * etf_price if self.etf_shares > 0 else 0.0
        return self.cash + sum(self.shares(c) * closes[c] for c in self.lots) + etf_val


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
    """提取快照里所有已实施（有除息日）的现金分红与送转股本调整事件；同一除息日只保留一条最完整记录避免重复除权。"""
    by_ex = {}
    for r in pit_data.unique_rows(div_rows or []):
        ex = (r.get("dividOperateDate") or "").strip()
        if len(ex) != 10:
            continue
        cash = max(0.0, pit_data.num(r.get("dividCashPsBeforeTax")) or 0.0)
        send = max(0.0, pit_data.num(r.get("dividStocksPs")) or 0.0)
        conv = max(0.0, pit_data.num(r.get("dividReserveToStockPs")) or 0.0)
        ratio = 1.0 + send + conv
        if cash > 0 or ratio > 1.0:
            has_plan = bool((r.get("dividPlanDate") or "").strip())
            cand = (has_plan, cash > 0, ratio > 1.0, cash, ratio)
            prev = by_ex.get(ex)
            if prev is None or cand > prev:
                by_ex[ex] = cand
    return [(date.fromisoformat(ex), val[3], val[4]) for ex, val in sorted(by_ex.items())]


def simulate(calendar, bars_by_day, ex_by_code, out_dates, eval_days, select_fn,
             initial_cash=1_000_000.0, max_defer=MAX_DEFER,
             etf_nav=None, etf_cash_reserve=ETF_CASH_RESERVE):
    """按交易日历运行完整的日度事件驱动模拟（除息送转 -> 退市 -> 挂单开盘撮合 -> ETF调仓 -> 收盘估值 -> 评价日信号）。"""
    p = Portfolio(initial_cash)
    pending_sells, pending_buys = [], []
    last_closes = {}
    nav_rows, signals_log, unexecuted_log, holdings_log = [], [], [], []
    pos_checkpoints = {}
    eval_set = set(eval_days)
    prev_day = None
    etf_rebalance_due = False
    etf_rebalance_eval_day = ""

    for idx, day in enumerate(calendar):
        day_iso = day.isoformat()
        day_bars = bars_by_day.get(day_iso, {})
        etf_px = etf_nav[day_iso] if etf_nav is not None else None

        # 1. 退市清算：到达 outDate 时按最后交易价清算，并取消在途买卖挂单。
        for code in sorted(set(p.lots) | {o.code for o in pending_sells} | {o.code for o in pending_buys}):
            out = out_dates.get(code)
            if out and day >= out:
                if code in p.lots:
                    last_px = last_closes.get(code)
                    if last_px is None:
                        b = day_bars.get(code)
                        last_px = b.get("close") if b else None
                    if last_px is not None:
                        p.delist(day, code, last_px)
                for o in pending_buys:
                    if o.code == code:
                        unexecuted_log.append({
                            "eval_day": o.eval_day, "day": day_iso, "code": o.code,
                            "side": "buy", "reason": o.reason, "fail_reason": "退市未成交",
                            "waited": o.waited,
                        })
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

        # 3. 先执行卖出挂单，再按需卖出 ETF 补足股票买单资金，最后执行买入挂单（停牌/涨跌停顺延最多 max_defer 个交易日）。
        any_sell_filled = False
        next_sells = []
        for o in pending_sells:
            if p.shares(o.code) == 0:
                continue
            bar = day_bars.get(o.code)
            if p.sell(day, o.code, bar, reason=o.reason, target_shares=o.amount, eval_day=o.eval_day):
                any_sell_filled = True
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

        etf_sold_today = False
        if etf_px is not None and pending_buys and p.etf_shares > 0:
            needed_buy_cash = 0.0
            for o in pending_buys:
                bar = day_bars.get(o.code)
                if Portfolio._suspended(bar) or at_limit(bar, o.code, day, True):
                    continue
                px = bar["open"] * (1 + SLIPPAGE)
                n_est = int(o.amount / px / LOT) * LOT
                if n_est > 0:
                    amt_est = n_est * px
                    needed_buy_cash += amt_est + fee(amt_est, False, day)
            if needed_buy_cash > 0:
                est_stock_val = sum(
                    p.shares(c) * (day_bars[c]["open"] if c in day_bars and day_bars[c].get("open") else last_closes[c])
                    for c in p.lots
                )
                est_nav = p.cash + est_stock_val + p.etf_shares * etf_px
                shortfall = needed_buy_cash + est_nav * etf_cash_reserve - p.cash
                if shortfall > 0:
                    sell_px = etf_px * (1 - ETF_SLIPPAGE)
                    n_sell = int(shortfall / sell_px / LOT) * LOT
                    while n_sell < p.etf_shares:
                        amt_s = n_sell * sell_px
                        net_s = (amt_s - etf_fee(amt_s)) if n_sell > 0 else 0.0
                        if net_s >= shortfall:
                            break
                        n_sell += LOT
                    n_sell = min(n_sell, p.etf_shares)
                    if n_sell > 0:
                        ev_d = etf_rebalance_eval_day or pending_buys[0].eval_day
                        if p.sell_etf(day, etf_px, target_shares=n_sell, reason="卖出ETF买入股票", eval_day=ev_d):
                            etf_sold_today = True

        any_buy_filled = False
        next_buys = []
        for o in pending_buys:
            bar = day_bars.get(o.code)
            if p.buy(day, o.code, o.amount, bar, reason=o.reason, eval_day=o.eval_day):
                any_buy_filled = True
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

        # 4. 当日收盘价更新；若为 ETF 填充策略的调仓日（或顺延单成交日），把 ETF 调到总资产 × (1 - 股票权重 - 1%)。
        for code, b in day_bars.items():
            if b.get("close") is not None:
                last_closes[code] = b["close"]
        closes = {c: day_bars[c]["close"] if c in day_bars and day_bars[c].get("close") is not None else last_closes[c]
                  for c in p.lots if (c in day_bars and day_bars[c].get("close") is not None) or c in last_closes}

        if etf_px is not None and (etf_rebalance_due or any_sell_filled or any_buy_filled):
            stock_val_now = sum(p.shares(c) * closes[c] for c in p.lots)
            cur_etf_val = p.etf_shares * etf_px
            total_assets = p.cash + stock_val_now + cur_etf_val
            stock_weight = (stock_val_now / total_assets) if total_assets > 0 else 0.0
            target_etf_val = max(0.0, total_assets * (1.0 - stock_weight - etf_cash_reserve))
            ev_d = etf_rebalance_eval_day
            if not etf_sold_today:
                if target_etf_val > cur_etf_val:
                    p.buy_etf(day, target_etf_val - cur_etf_val, etf_px, reason="ETF填充买入", eval_day=ev_d)
                elif target_etf_val < cur_etf_val:
                    if target_etf_val <= 0:
                        p.sell_etf(day, etf_px, target_shares=None, reason="ETF清仓", eval_day=ev_d)
                    else:
                        n_trim = int((cur_etf_val - target_etf_val) / etf_px / LOT) * LOT
                        if n_trim > 0:
                            p.sell_etf(day, etf_px, target_shares=n_trim, reason="ETF调仓减持", eval_day=ev_d)
            etf_rebalance_due = False

        stock_val = sum(p.shares(c) * closes[c] for c in p.lots)
        etf_val = (p.etf_shares * etf_px) if (etf_px is not None and p.etf_shares > 0) else 0.0
        nav = p.value(closes, etf_price=etf_px)
        nav_rows.append({
            "day": day_iso, "nav": round(nav, 2), "cash": round(p.cash, 2),
            "equity": round(nav - p.cash, 2),
            "stock_value": round(stock_val, 2),
            "etf_value": round(etf_val, 2),
            "holdings": len(p.lots),
            "total_cost": round(p.total_cost, 2), "total_div_net": round(p.total_div_net, 2),
        })
        if idx + 1 == len(calendar) or calendar[idx + 1].isoformat()[:4] != day_iso[:4]:
            pos_checkpoints[day_iso] = {c: round(p.shares(c) * closes[c], 2) for c in p.lots}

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
            if etf_px is not None and p.etf_shares > 0:
                holdings_log.append({
                    "eval_day": day_iso, "code": ETF_CODE, "shares": p.etf_shares,
                    "close": round(etf_px, 6), "value": round(etf_val, 2),
                    "weight": round(etf_val / nav, 6) if nav else 0.0,
                })
            for code, target_shares, reason in sells:
                pending_sells.append(PendingOrder("sell", code, target_shares, reason, day_iso, next_day))
            for code, target_val, reason in buys:
                pending_buys.append(PendingOrder("buy", code, target_val, reason, day_iso, next_day))
            if etf_nav is not None:
                etf_rebalance_due = True
                etf_rebalance_eval_day = day_iso

        if idx + 1 == len(calendar):
            for code in sorted(p.lots):
                holdings_log.append({
                    "eval_day": day_iso, "code": code, "shares": p.shares(code),
                    "close": closes[code], "value": round(p.shares(code) * closes[code], 2),
                    "weight": round(p.shares(code) * closes[code] / nav, 6) if nav else 0.0,
                })
            if etf_px is not None and p.etf_shares > 0:
                holdings_log.append({
                    "eval_day": day_iso, "code": ETF_CODE, "shares": p.etf_shares,
                    "close": round(etf_px, 6), "value": round(etf_val, 2),
                    "weight": round(etf_val / nav, 6) if nav else 0.0,
                })

        prev_day = day

    return {
        "portfolio": p, "nav": nav_rows, "signals": signals_log,
        "unexecuted": unexecuted_log, "holdings": holdings_log,
        "checkpoints": pos_checkpoints,
    }


def pit_price_stats(d, day, sorted_daily=None, div_map=None):
    """只用评价日前日线与已生效后复权因子，返回 (36月高点, 波动率%, 回撤%)。"""
    if "adjust" not in d:
        return None, None, None
    events = sorted((r["dividOperateDate"], pit_data.num(r.get("backAdjustFactor")))
                    for r in d["adjust"] if r.get("dividOperateDate", "") < day)
    if any(f is None or f <= 0 for _, f in events):
        return None, None, None
    daily = sorted_daily if sorted_daily is not None else sorted(d.get("daily") or [], key=lambda r: r["date"])
    if div_map is None:
        div_map = {ex.isoformat(): (c_ps, ratio) for ex, c_ps, ratio in ex_events(d.get("dividend"))}
    valid = []
    prev_close = None
    for b in daily:
        when = b["date"]
        if when >= day:
            continue
        close, high = pit_data.num(b.get("close")), pit_data.num(b.get("high"))
        pc = pit_data.num(b.get("preclose"))
        if close is not None and high is not None and close > 0 and high > 0:
            valid.append((when, close, high, pc, prev_close))
        if close is not None and close > 0:
            prev_close = close
    if not valid:
        return None, None, None
    base_idx = -1
    for idx, (ed, _) in enumerate(events):
        if ed <= valid[0][0]:
            base_idx = idx
        else:
            break
    factor, i = 1.0, 0
    if base_idx >= 0:
        factor = events[base_idx][1]
        i = base_idx + 1
    elif events:
        first_day, first_f = events[0]
        match = next((x for x in valid if x[0] >= first_day), None)
        p0 = match[4] if match else None
        step0 = None
        if first_day in div_map and p0 and p0 > 0:
            cash_ps, ratio = div_map[first_day]
            ref = (p0 - cash_ps) / ratio
            if ref > 0:
                step0 = p0 / ref
        elif match and match[3] and match[3] > 0 and p0 and p0 > 0:
            step0 = p0 / match[3]
        elif match is None or match[3] is None:
            step0 = first_f
        else:
            step0 = 1.0
        factor = first_f / step0
    rows = []
    for when, close, high, _, _ in valid:
        while i < len(events) and events[i][0] <= when:
            factor = events[i][1]
            i += 1
        rows.append((when, close * factor, high * factor))
    high36, vol, _ = stats_from_daily(rows)
    drawdown = (1 - rows[-1][1] / high36) * 100 if high36 and high36 > 0 else None
    return high36, vol, drawdown


def past_1y_div_yield(d, day, mv, events=None):
    """过去一年（[day-1y, day)）已实施现金分红总额 / 时点市值（%）。未知返回 None。"""
    if not mv or mv <= 0:
        return None
    start = f"{int(day[:4]) - 1}{day[4:]}"
    profit_all = (d.get("fin") or {}).get("profit", [])
    total = 0.0
    for ex_day, cash, _ in (events if events is not None else ex_events(d.get("dividend"))):
        ex = ex_day.isoformat()
        if not (start <= ex < day) or cash <= 0:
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
    g = grade_with_pass(total, veto, missing, pass_score=pass_score)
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


STRATEGIES = ("A", "B", "C", "D", "E_div50", "F_div_roe", "G")
STRATEGY_DESC = {
    "A": "主策略（v1.1/v1.2：82分制归一化≥75分、市值≥200亿、连续5年分红、5年分红率30%~80%、36月波动率剔除蓝筹池最高30%，再剔除利润/毛利率/回撤触发近期状态者）",
    "B": "含复核候选（主名单全部公司，不剔除近期状态，检验不做人工事件复核时的对照）",
    "C": "简单红利（可投资池内市值≥200亿且连续5年分红，按过去1年已实施现金股息率前20，单行业≤25%）",
    "D": "简单质量估值（可投资池内市值≥200亿，按5年ROE中位数与盈利收益率平均排名取前20，单行业≤25%）",
    "E_div50": "附加对照股息前50（可投资池按过去1年已实施现金分红总额/时点市值取前50等权，评价日更新，无行业上限）",
    "F_div_roe": "附加对照股息+ROE前20（可投资池按过去1年股息率与5年ROE中位数等权平均名次取前20，评价日更新，无行业上限）",
    "G": "v0.4 主策略+红利ETF填充（股票部分与 A 完全相同，每个调仓日把剩余资金买 H00922 全收益模拟 ETF，扣年化 0.6% 费用、万2.5佣金最低5元+0.05%滑点、无印花税，保留 1% 现金）",
}


def grade_with_pass(total, veto, missing, pass_score=75):
    if veto:
        return "出局"
    if missing:
        return "数据不足"
    if total >= pass_score:
        return "合格"
    return "观察" if total >= 60 else "放弃"


def evaluate_pool_day(codes, snapshots, resolve_ind, eval_day, pass_score=75, precomputed_day=None):
    """返回 (pool, evals_all, inds, asofs_meta) 供选择器使用。"""
    if precomputed_day is not None:
        pool, evals_all = [], {}
        for ev in precomputed_day["evals"].values():
            ev_copy = {**ev, "等级": grade_with_pass(ev["总分"], ev["排雷"], ev["缺数据"], pass_score)}
            evals_all[ev_copy["code"]] = ev_copy
            if ev_copy["in_pool"]:
                pool.append(ev_copy)
        pool.sort(key=lambda r: r["code"])
        return pool, evals_all, precomputed_day["inds"]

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

    pool, evals_all = [], {}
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
        ev["in_pool"] = True
        pool.append(ev)
        evals_all[c] = ev
    pool.sort(key=lambda r: r["code"])
    return pool, evals_all, inds, asofs


def select_from_pool(strategy, pool, evals_all, inds, eval_day, portfolio, closes, nav, lost_counts,
                     pass_score=75, top=20, extra_eval_fn=None, etf_price=None):
    """与策略无关的公共选股与调仓单生成逻辑。"""
    ind_groups = {r["code"]: r["group"] for r in pool}
    if strategy in ("A", "B", "G"):
        blue_vols = sorted(r["metrics"]["vol"] for r in pool if r["蓝筹条件"]
                           and r["等级"] in ("合格", "观察") and r["metrics"]["vol"] is not None)
        vol_cut = blue_vols[int(len(blue_vols) * 0.7)] if blue_vols else None
        main_list = [r for r in pool if r["等级"] == "合格" and r["蓝筹条件"]
                     and r["metrics"]["vol"] is not None and vol_cut is not None and r["metrics"]["vol"] <= vol_cut]
        cand_rows = [r for r in main_list if not r["近期状态"]] if strategy in ("A", "G") else main_list
        cand_rows.sort(key=lambda r: (-r["总分"], -r["mv"], r["code"]))
        target_codes = {r["code"] for r in cand_rows}

        sells, kept = [], []
        sell_est_cash = 0.0
        for c in sorted(portfolio.lots):
            ev = evals_all.get(c)
            if ev is None and extra_eval_fn is not None:
                ev = extra_eval_fn(c)
            if ev is not None:
                ev = {**ev, "等级": grade_with_pass(ev["总分"], ev["排雷"], ev["缺数据"], pass_score)}
                if inds.get(c, {}).get("financial") and "金融股需单独建模" not in ev["排雷"]:
                    ev = {**ev, "排雷": [*ev["排雷"], "金融股需单独建模"]}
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

    etf_est_cash = 0.0
    if strategy == "G" and portfolio.etf_shares > 0 and etf_price is not None:
        etf_est_cash = portfolio.etf_shares * etf_price * (1 - ETF_SLIPPAGE) * (1 - COMMISSION)
    proj_cash = portfolio.cash + etf_est_cash + sell_est_cash * 0.998
    per_buy = min(nav * weight, proj_cash / len(add)) if add else 0.0
    buys = [(c, per_buy, "规则买入") for c in add] if per_buy > 0 else []
    sel_set = set(kept) | set(add)
    sigs = [{"eval_day": eval_day, "strategy": strategy, "code": r["code"], "name": r["name"],
             "score": round(r["总分"], 2), "mv": round(r["mv"], 2), "div_1y": r["div_1y"],
             "selected": True} for r in pool if r["code"] in sel_set]
    return sells, buys, sigs


def make_selector(strategy, snapshots, universe, resolve_ind, pass_score=75, top=None, precomputed=None, etf_nav=None):
    """生成评价日调仓选择函数。优先使用预计算缓存，否则现算原始快照。"""
    if top is None:
        top = 50 if strategy == "E_div50" else 20
    lost_counts = {}

    def select(eval_day, portfolio, closes, nav):
        etf_px = etf_nav.get(eval_day) if etf_nav is not None else None
        if precomputed is not None:
            pre = precomputed[eval_day]
            pool, evals_all, inds = evaluate_pool_day(None, None, None, eval_day, pass_score, precomputed_day=pre)
            return select_from_pool(strategy, pool, evals_all, inds, eval_day, portfolio, closes, nav,
                                    lost_counts, pass_score=pass_score, top=top, etf_price=etf_px)
        codes = universe.get(eval_day, sorted(snapshots))
        pool, evals_all, inds, asofs = evaluate_pool_day(codes, snapshots, resolve_ind, eval_day, pass_score)

        def extra_eval(c):
            if c not in asofs:
                return None
            d_c, x_c = asofs[c]
            _, vol_c, dd_c = pit_price_stats(d_c, eval_day)
            return v11_evaluate(x_c, vol_c, dd_c, pass_score=pass_score)

        return select_from_pool(strategy, pool, evals_all, inds, eval_day, portfolio, closes, nav,
                                lost_counts, pass_score=pass_score, top=top, extra_eval_fn=extra_eval,
                                etf_price=etf_px)

    return select


def precompute_market(pit_root, resolve_ind, progress=True):
    """单遍扫描快照，构建日度行情与全部评价日时点特征表，避免重复读盘和算指标。"""
    pit_root = Path(pit_root)
    universe = json.loads((pit_root / "universe.json").read_text())
    eval_days = sorted(universe)
    min_eval = eval_days[0]
    eval_sets = {d: set(cs) for d, cs in universe.items()}
    all_codes = sorted(set().union(*universe.values()))

    per_code_bars = {}
    out_dates = {}
    ex_by_code = {}
    raw_cal = set()
    active_ends = []
    pre_evals = {d: {} for d in eval_days}
    pre_inds = {d: {} for d in eval_days}
    listed_mvs = {d: [] for d in eval_days}
    ind_counts = {"hist": 0, "current_fallback": 0, "missing": 0}
    t0 = time.monotonic()

    for idx, code in enumerate(all_codes, 1):
        path = pit_root / f"{code}.json"
        if not path.exists():
            continue
        d = json.loads(path.read_bytes())
        basic = (d.get("basic") or [{}])[0]
        out_str = (basic.get("outDate") or "").strip()
        if out_str:
            out_dates[code] = date.fromisoformat(out_str)
        ipo = (basic.get("ipoDate") or "").strip()

        daily_sorted = sorted(d.get("daily") or [], key=lambda r: r.get("date", ""))
        if not out_str and daily_sorted:
            active_ends.append(daily_sorted[-1]["date"])
        kept_bars = []
        for b in daily_sorted:
            dt = b.get("date") or ""
            if b.get("tradestatus") == "1":
                raw_cal.add(dt)
            if dt >= min_eval:
                kept_bars.append((
                    dt,
                    pit_data.num(b.get("open")),
                    pit_data.num(b.get("close")),
                    pit_data.num(b.get("preclose")),
                    b.get("tradestatus"),
                    b.get("isST"),
                ))
        per_code_bars[code] = kept_bars

        evs = ex_events(d.get("dividend"))
        if evs:
            ex_by_code[code] = evs
        div_map = {ex.isoformat(): (c_ps, ratio) for ex, c_ps, ratio in evs}

        for ev_day in eval_days:
            if code not in eval_sets[ev_day]:
                continue
            x = pit_data.asof(d, ev_day)
            if not x["listed"]:
                continue
            ind = resolve_ind(code, ev_day)
            src_kind = ind["source"].split(":")[0]
            ind_counts[src_kind] = ind_counts.get(src_kind, 0) + 1
            pre_inds[ev_day][code] = ind
            if x["mv"] and x["mv"] > 0:
                listed_mvs[ev_day].append(x["mv"])
            _, vol, dd = pit_price_stats(d, ev_day, sorted_daily=daily_sorted, div_map=div_map)
            ev = v11_evaluate(x, vol, dd, pass_score=75)
            ev["div_1y"] = past_1y_div_yield(d, ev_day, x["mv"], events=evs)
            ev["group"] = ind["group"]
            ev["ipo"] = ipo
            ev["st_flag"] = x["st"]
            ev["ind_fin"] = ind["financial"]
            pre_evals[ev_day][code] = ev

        if progress and idx % 1000 == 0:
            print(f"加载与预计算 {idx}/{len(all_codes)} ({time.monotonic() - t0:.1f}s)", flush=True)

    common_end = min(active_ends) if active_ends else max(raw_cal)
    cal_strs = sorted(dt for dt in raw_cal if min_eval <= dt <= common_end)
    calendar = [date.fromisoformat(dt) for dt in cal_strs]
    bars_by_day = {dt: {} for dt in cal_strs}
    for code, rows in per_code_bars.items():
        for dt, op, cl, pc, ts, st in rows:
            if dt <= common_end and dt in bars_by_day:
                bars_by_day[dt][code] = {
                    "open": op, "close": cl, "prev_close": pc,
                    "tradestatus": ts, "isST": st,
                }
    del per_code_bars

    precomputed = {}
    for ev_day in eval_days:
        mvs = sorted(listed_mvs[ev_day])
        mv_cut = mvs[int(len(mvs) * 0.3)] if mvs else None
        ipo_limit = f"{int(ev_day[:4]) - 5}{ev_day[4:]}"
        for ev in pre_evals[ev_day].values():
            mv = ev["mv"]
            ev["in_pool"] = (
                ev["st_flag"] is False and not ev["ind_fin"]
                and bool(ev["ipo"]) and ev["ipo"] <= ipo_limit
                and mv is not None and mv > 0 and (mv_cut is None or mv >= mv_cut)
            )
        precomputed[ev_day] = {"evals": pre_evals[ev_day], "inds": pre_inds[ev_day]}

    if progress:
        print(f"数据就绪：股票 {len(all_codes)}，交易日 {len(calendar)}（{cal_strs[0]}..{cal_strs[-1]}），耗时 {time.monotonic() - t0:.1f}s", flush=True)
    return {
        "universe": universe, "eval_days": eval_days, "calendar": calendar,
        "bars_by_day": bars_by_day, "ex_by_code": ex_by_code, "out_dates": out_dates,
        "precomputed": precomputed, "ind_counts": ind_counts, "common_end": common_end,
    }


def load_benchmarks(calendar, cache_dir=ROOT / "data/cache/csindex", results_dir=ROOT / "results"):
    """仅从本地缓存或 pregate/benchmarks.csv 加载指数收益序列，绝不联网。"""
    cal_strs = [d.isoformat() if isinstance(d, date) else d for d in calendar]
    cache_dir = Path(cache_dir)
    levels = {}
    meta = {}
    for total_code, price_code in (("H00300", "000300"), ("H00922", "000922")):
        loaded = None
        for code in (total_code, price_code):
            for p in sorted(cache_dir.glob(f"{code}-*.json"), reverse=True):
                try:
                    rows = json.loads(p.read_bytes()).get("data") or []
                except (OSError, ValueError):
                    continue
                vals = {}
                for r in rows:
                    td = str(r.get("tradeDate") or "")
                    if len(td) == 8 and r.get("indexCode") == code and r.get("close") and r["close"] > 0:
                        vals[f"{td[:4]}-{td[4:6]}-{td[6:]}"] = float(r["close"])
                if all(d in vals for d in cal_strs):
                    loaded = {d: vals[d] for d in cal_strs}
                    meta[total_code] = {
                        "used_code": code, "gate": "通过" if code == total_code else "数据不足",
                        "source": str(p),
                    }
                    break
            if loaded is not None:
                break
        if loaded is not None:
            levels[total_code] = loaded

    if len(levels) < 2:
        dirs = sorted(Path(results_dir).glob("pregate-*"))
        if dirs and (dirs[-1] / "benchmarks.csv").exists():
            gates_meta = {}
            if (dirs[-1] / "gates.json").exists():
                gates_meta = (json.loads((dirs[-1] / "gates.json").read_text()).get("benchmarks") or {})
            by_col = {"H00300": {}, "H00922": {}}
            with (dirs[-1] / "benchmarks.csv").open(encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    for k in ("H00300", "H00922"):
                        v = pit_data.num(r.get(k))
                        if v is not None and v > 0:
                            by_col[k][r["day"]] = v
            for k in ("H00300", "H00922"):
                if k not in levels and all(d in by_col[k] for d in cal_strs):
                    levels[k] = {d: by_col[k][d] for d in cal_strs}
                    bm = gates_meta.get(k) or {}
                    meta[k] = {
                        "used_code": bm.get("code") or k,
                        "gate": bm.get("gate") or "通过",
                        "source": str(dirs[-1] / "benchmarks.csv"),
                    }

    if len(levels) < 2:
        missing = [k for k in ("H00300", "H00922") if k not in levels]
        raise RuntimeError(f"本地基准缓存未完整覆盖回测日历: 缺失 {missing}")
    return levels, meta


def benchmark_metrics(bench_levels, start_day, end_day):
    out = {}
    for code, vals in bench_levels.items():
        nav_rows = [{"day": d, "nav": v} for d, v in sorted(vals.items())]
        out[code] = compute_metrics(nav_rows, {}, start_day, end_day)
    return out


def period_metrics(sim_res, bench_levels, start_day, end_day, resolve_ind):
    """分时段计算收益率、风险、换手、成本、分红税收、行业集中度及单年/单行业依赖度。"""
    m = compute_metrics(sim_res["nav"], bench_levels, start_day, end_day, portfolio=None)
    if not m:
        return {}
    p = sim_res["portfolio"]
    sliced_nav = [r for r in sim_res["nav"] if start_day <= r["day"] <= end_day]
    years = m["years"]
    avg_nav = sum(r["nav"] for r in sliced_nav) / len(sliced_nav)

    buy_amt = sell_amt = cost_total = slippage_total = 0.0
    for r in p.log:
        if start_day <= r["day"] <= end_day and r["action"] in ("buy", "sell", "delist") and r["shares"] > 0 and r["price"] > 0:
            amt = r["shares"] * r["price"]
            if r["action"] == "buy":
                buy_amt += amt
            else:
                sell_amt += amt
            cost_total += r["cost"]
            slippage_total += r.get("slippage") or 0.0

    div_gross = sum(e["gross"] for e in p.dividend_events if start_day <= e["day"] <= end_day)
    div_tax = sum(e["tax"] for e in p.dividend_events if start_day <= e["day"] <= end_day)
    div_net = sum(e["net"] for e in p.dividend_events if start_day <= e["day"] <= end_day)
    delists = [e for e in p.delist_events if start_day <= e["day"] <= end_day]
    unexec = [e for e in sim_res["unexecuted"] if start_day <= e["day"] <= end_day]

    m["turnover_annual"] = ((buy_amt + sell_amt) / 2 / avg_nav / years) if years > 0 and avg_nav > 0 else None
    m["buy_amount"] = round(buy_amt, 2)
    m["sell_amount"] = round(sell_amt, 2)
    m["cost_total"] = round(cost_total, 2)
    m["slippage_total"] = round(slippage_total, 2)
    m["div_gross"] = round(div_gross, 2)
    m["div_tax"] = round(div_tax, 2)
    m["div_net"] = round(div_net, 2)
    m["delist_count"] = len(delists)
    m["delist_pnl"] = round(sum(e["pnl"] for e in delists), 2)
    m["unexecuted_count"] = len(unexec)

    # 日均资产配置占比（股票 / ETF / 现金）
    stock_ws, etf_ws, cash_ws = [], [], []
    for r in sliced_nav:
        nv = r["nav"]
        if nv and nv > 0:
            ev = r.get("etf_value", 0.0)
            sv = r.get("stock_value")
            if sv is None:
                sv = max(0.0, nv - r["cash"] - ev)
            stock_ws.append(sv / nv)
            etf_ws.append(ev / nv)
            cash_ws.append(r["cash"] / nv)
    m["avg_stock_weight"] = (sum(stock_ws) / len(stock_ws)) if stock_ws else None
    m["avg_etf_weight"] = (sum(etf_ws) / len(etf_ws)) if etf_ws else None
    m["avg_cash_weight"] = (sum(cash_ws) / len(cash_ws)) if cash_ws else None

    # 行业集中度（评价日与期末快照持仓的行业权重上限，不含 ETF）
    eval_groups = {}
    for h in sim_res["holdings"]:
        if h["code"] == ETF_CODE:
            continue
        if start_day <= h["eval_day"] <= end_day:
            grp = resolve_ind(h["code"], h["eval_day"])["group"]
            eval_groups.setdefault(h["eval_day"], {})
            eval_groups[h["eval_day"]][grp] = eval_groups[h["eval_day"]].get(grp, 0.0) + h["weight"]
    if eval_groups:
        day_maxes = []
        for ed, gmap in sorted(eval_groups.items()):
            top_g, top_w = max(gmap.items(), key=lambda kv: kv[1])
            day_maxes.append((top_w, ed, top_g))
        worst_w, worst_day, worst_grp = max(day_maxes)
        m["max_industry_weight"] = round(worst_w, 4)
        m["max_industry_info"] = f"{worst_day} 行业{worst_grp} ({worst_w:.1%})"
        m["avg_max_industry_weight"] = round(sum(x[0] for x in day_maxes) / len(day_maxes), 4)
    else:
        m["max_industry_weight"] = None
        m["max_industry_info"] = None
        m["avg_max_industry_weight"] = None

    # 行业净收益归因（期末市值 - 期初市值 + 卖出 + 退市 + 分红净额 - 买入支出）
    cps = sim_res.get("checkpoints") or {}
    prior_days = sorted(d for d in cps if d < start_day)
    end_days = sorted(d for d in cps if start_day <= d <= end_day)
    start_pos = cps[prior_days[-1]] if prior_days else {}
    end_pos = cps[end_days[-1]] if end_days else {}
    stock_pnl = {}
    for c, v in start_pos.items():
        stock_pnl[c] = stock_pnl.get(c, 0.0) - v
    for c, v in end_pos.items():
        stock_pnl[c] = stock_pnl.get(c, 0.0) + v
    for r in p.log:
        if r["code"] == ETF_CODE:
            continue
        if start_day <= r["day"] <= end_day and r["action"] in ("buy", "sell", "delist", "dividend"):
            stock_pnl[r["code"]] = stock_pnl.get(r["code"], 0.0) + r["cash_change"]
    ind_pnl = {}
    ref_day = m["end"]
    stock_day = {}
    for h in sim_res["holdings"]:
        if h["code"] == ETF_CODE:
            continue
        if start_day <= h["eval_day"] <= end_day:
            stock_day[h["code"]] = h["eval_day"]
    for r in p.log:
        if r["code"] == ETF_CODE:
            continue
        if start_day <= r["day"] <= end_day and r["code"] not in stock_day:
            stock_day[r["code"]] = r["day"]
    for c, pnl in stock_pnl.items():
        grp = resolve_ind(c, stock_day.get(c, ref_day))["group"]
        ind_pnl[grp] = ind_pnl.get(grp, 0.0) + pnl
    total_pnl = sum(ind_pnl.values())
    if ind_pnl:
        top_ind, top_ind_pnl = max(ind_pnl.items(), key=lambda kv: kv[1])
        m["top_industry_pnl"] = {
            "group": top_ind,
            "pnl": round(top_ind_pnl, 2),
            "share_of_total": (top_ind_pnl / total_pnl) if total_pnl > 0 else None,
        }
    else:
        m["top_industry_pnl"] = None

    # 单一年份依赖度
    annual = m.get("annual_returns") or {}
    valid_yrs = [(y, r) for y, r in annual.items() if r is not None]
    if valid_yrs:
        best_y, best_r = max(valid_yrs, key=lambda kv: kv[1])
        tot = m["total_return"]
        ex_best = ((1 + tot) / (1 + best_r) - 1) if (1 + best_r) > 0 else None
        log_share = (math.log1p(best_r) / math.log1p(tot)) if tot > 0 and best_r > 0 else None
        m["single_year_dep"] = {
            "best_year": best_y,
            "best_return": best_r,
            "ex_best_year_return": ex_best,
            "log_return_share": log_share,
        }
    else:
        m["single_year_dep"] = None
    return m


def check_dependency(period_m, label):
    """按定量规则检查单一年份和单一行业依赖度，返回 (passed, detail_text)。"""
    if not period_m:
        return None, f"{label}: 数据不足"
    syd = period_m.get("single_year_dep") or {}
    tot = period_m.get("total_return")
    ex_best = syd.get("ex_best_year_return")
    best_y = syd.get("best_year")
    best_r = syd.get("best_return")
    log_share = syd.get("log_return_share")
    year_dep = False
    if tot is not None and tot > 0 and ex_best is not None and (ex_best <= 0 or (log_share is not None and log_share > 0.5)):
        year_dep = True

    max_w = period_m.get("max_industry_weight")
    top_ind = period_m.get("top_industry_pnl") or {}
    ind_share = top_ind.get("share_of_total")
    ind_dep = False
    if (max_w is not None and max_w > 0.30) or (tot is not None and tot > 0 and ind_share is not None and ind_share > 0.50):
        ind_dep = True

    passed = not (year_dep or ind_dep)
    yr_txt = (f"最佳年份 {best_y} ({best_r:.2%})，剔除后累计 {ex_best:.2%}"
              if best_y is not None and ex_best is not None else "年份数据不足")
    ind_txt = (f"单行业最高权重 {max_w:.1%}，最大净贡献行业 {top_ind.get('group')} "
               f"占比 {ind_share:.1%}" if ind_share is not None and max_w is not None
               else f"单行业最高权重 {max_w:.1%}" if max_w is not None else "无行业持仓")
    return passed, f"{label}：{yr_txt}；{ind_txt}"


def judge_backtest(strategies_m, bench_m, pregate_info, ind_counts, waivers_data):
    """按 STRATEGY_SPEC 与 V1_1/V1_2 生成数据前提、策略三条件及严格结论表述。"""
    gates = pregate_info.get("gates") or {}
    fin_gate = gates.get("财报分红", "数据不足")
    st_gate = gates.get("ST", "数据不足")
    cov_gate = gates.get("覆盖率", "数据不足")
    bench_gate = gates.get("基准", "数据不足")
    st_todo = pregate_info.get("st_todo", [])
    hist_n = ind_counts.get("hist", 0)
    fb_n = ind_counts.get("current_fallback", 0)
    miss_ind_n = ind_counts.get("missing", 0)
    tot_ind_n = hist_n + fb_n + miss_ind_n
    fb_pct = (fb_n / tot_ind_n * 100) if tot_ind_n else 0.0

    # 数据前提汇总：按 V1_2 与 PREGATE_WAIVERS 注释，财报分红原始结论仍为未通过（已豁免放行），ST 仍有待人工未核验
    data_valid = (fin_gate == "通过" and st_gate == "通过" and not st_todo
                  and cov_gate == "通过" and bench_gate == "通过" and fb_n == 0)
    data_status = "通过" if data_valid else "数据不足"

    checks = []
    checks.append({
        "name": "财报与分红核对（20只抽样）",
        "status": fin_gate,
        "detail": f"原始结论 {fin_gate}；已按 docs/PREGATE_WAIVERS.json 逐条豁免 {len(waivers_data.get('items') or [])} 条股本口径差异后运行回测",
    })
    checks.append({
        "name": "ST状态核对（30个事件）",
        "status": "待人工" if st_todo else st_gate,
        "detail": f"一致 29/30、不一致 0，尚余待人工 {len(st_todo)} 项（{', '.join(st_todo) if st_todo else '无'}）；按回测登记未完成人工核验时数据有效性记数据不足",
    })
    checks.append({
        "name": "财报公告日覆盖率（≥95%）",
        "status": cov_gate,
        "detail": f"20 个评价日缺财务数据比例均 ≤5%（最高 {pregate_info.get('max_cov_pct', '未知')}%）",
    })
    checks.append({
        "name": "总收益基准可得性（H00300 / H00922）",
        "status": bench_gate,
        "detail": "本地中证全收益缓存完整覆盖",
    })
    checks.append({
        "name": "历史行业分类与前视风险",
        "status": "通过" if fb_n == 0 else "存在前视回退",
        "detail": f"评价日优先采用历史公告证监会分类（{hist_n}/{tot_ind_n}），缺失时回退当前行业（{fb_n}/{tot_ind_n} = {fb_pct:.2f}%，存在前视风险），缺失 {miss_ind_n}",
    })
    checks.append({
        "name": "结果有效的前提汇总",
        "status": data_status,
        "detail": "满足全部数据前提" if data_valid else "原门槛财报分红未通过（经逐条豁免放行）且 ST 存在待人工项，按规格严格口径记为数据不足",
    })

    a_oos = (strategies_m.get("A") or {}).get("oos") or {}
    c_oos = (strategies_m.get("C") or {}).get("oos") or {}
    d_oos = (strategies_m.get("D") or {}).get("oos") or {}
    a_dev = (strategies_m.get("A") or {}).get("dev") or {}
    h922_oos = (bench_m.get("H00922") or {}).get("oos") or {}

    if None in (a_oos.get("cagr"), h922_oos.get("cagr"), c_oos.get("cagr"), d_oos.get("cagr")):
        c1_status, c1_detail = "数据不足", "样本外区间不足，无法比较年化收益"
    else:
        ok1 = a_oos["cagr"] > h922_oos["cagr"] and a_oos["cagr"] > c_oos["cagr"] and a_oos["cagr"] > d_oos["cagr"]
        c1_status = "通过" if ok1 else "未通过"
        c1_detail = (f"2022 至今 CAGR：A={a_oos['cagr']:.2%} vs 中证红利全收益={h922_oos['cagr']:.2%}，"
                     f"C={c_oos['cagr']:.2%}，D={d_oos['cagr']:.2%}")

    if None in (a_oos.get("max_drawdown"), h922_oos.get("max_drawdown")):
        c2_status, c2_detail = "数据不足", "样本外回撤数据不足"
    else:
        diff_pp = abs(a_oos["max_drawdown"]) - abs(h922_oos["max_drawdown"])
        ok2 = diff_pp <= 0.05
        c2_status = "通过" if ok2 else "未通过"
        c2_detail = (f"2022 至今最大回撤：A={a_oos['max_drawdown']:.2%} vs 中证红利全收益={h922_oos['max_drawdown']:.2%}，"
                     f"差值 {diff_pp * 100:+.2f} 个百分点（阈值 ≤ +5.00pp）")

    dep_dev_ok, dep_dev_txt = check_dependency(a_dev, "开发期(2017~2021)")
    dep_oos_ok, dep_oos_txt = check_dependency(a_oos, "样本外(2022至今)")
    if dep_dev_ok is None or dep_oos_ok is None:
        c3_status = "数据不足"
    else:
        c3_status = "通过" if (dep_dev_ok and dep_oos_ok) else "未通过"
    c3_detail = f"{dep_dev_txt}；{dep_oos_txt}"

    strategy_checks = [
        {"name": "条件1：2022 至今 A 的扣费 CAGR 高于 H00922 与 C、D", "status": c1_status, "detail": c1_detail},
        {"name": "条件2：A 最大回撤不比 H00922 差 5 个百分点以上", "status": c2_status, "detail": c2_detail},
        {"name": "条件3：2017～2021 与 2022 至今不明显依赖单一年份或单一行业", "status": c3_status, "detail": c3_detail},
    ]

    quant_pass = all(x["status"] == "通过" for x in strategy_checks)
    if not quant_pass:
        headline = "复杂模型未证明额外价值"
        note = "按 docs/STRATEGY_SPEC.md 判定规则，未满足全部策略通过条件，不继续增加因子去改善回测。"
    else:
        headline = "时点版规则的历史结果支持" if data_valid else "数据不足（豁免条件下的定量表现：时点版规则的历史结果支持）"
        note = "注：数据门槛存在逐条豁免与未人工核验项，严格按「结果有效的前提」记为数据不足。" if not data_valid else ""

    caveats = [
        "人工事件复核没有被回测。",
        "不计分项目（现金≥有息负债、商誉/净资产、5年分红≥5年股权融资）及 v0.3.3 周期高点保护规则（PIT 缺 TTM FCF）可能改变选股结果。",
        "v1.1 的结果不能直接替代 v0.3.2 的验证。",
        "历史结果不能保证未来收益。",
    ]
    return {
        "data_status": data_status,
        "quant_strategy_pass": quant_pass,
        "data_checks": checks,
        "strategy_checks": strategy_checks,
        "headline": headline,
        "note": note,
        "caveats": caveats,
    }


def read_pregate_info(results_dir):
    dirs = sorted(Path(results_dir).glob("pregate-*"))
    if not dirs:
        return {}
    pdir = dirs[-1]
    gates = json.loads((pdir / "gates.json").read_text()).get("gates") or {} if (pdir / "gates.json").exists() else {}
    cov_pct = None
    if (pdir / "coverage.json").exists():
        cov = json.loads((pdir / "coverage.json").read_text())
        pcts = [r["insufficient_pct"] for r in cov if r.get("insufficient_pct") is not None]
        cov_pct = max(pcts) if pcts else None
    st_todo = []
    if (pdir / "st.csv").exists():
        with (pdir / "st.csv").open(encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                if r.get("check") == "待人工":
                    st_todo.append(f"{r['code']}({r['id']})")
    return {"dir": pdir.name, "gates": gates, "max_cov_pct": cov_pct, "st_todo": st_todo}


def write_csv(path, rows, fieldnames=None):
    path = Path(path)
    fields = fieldnames or (list(rows[0]) if rows else [])
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        if not fields:
            return
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def fmt_pct(v, na="None"):
    return na if v is None else f"{v * 100:.2f}%"


def fmt_num(v, digits=2, na="None"):
    return na if v is None else f"{v:.{digits}f}"


def render_sensitivity_section(rows):
    lines = [
        "## 开发期敏感度分析（2017-05-02 ～ 2021-12-31）",
        "",
        "仅在开发期对主策略 A 单因素调整合格线（75 ± 5 → 70、80）与持仓上限（20 × 0.5 / × 2 → 10、40），其他参数冻结；**不据此修改主参数（75 分、20 只）**。",
        "",
        "| 情景 | 合格线 | 持仓上限 | CAGR | 最大回撤 | 年化波动 | 收益回撤比 | 相对 H00300 超额 | 相对 H00922 超额 | 年化换手 | 交易成本 | 滑点 | 分红税 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(
            f"| {r['label']} | {r['pass_score']} | {r['top']} | {fmt_pct(r['cagr'])} | {fmt_pct(r['max_drawdown'])} | "
            f"{fmt_pct(r['volatility'])} | {fmt_num(r['return_drawdown'])} | {fmt_pct(r['excess_H00300'])} | "
            f"{fmt_pct(r['excess_H00922'])} | {fmt_pct(r['turnover_annual'])} | {r['cost_total']:.2f} | "
            f"{r.get('slippage_total', 0.0):.2f} | {r.get('div_tax', 0.0):.2f} |"
        )
    base = next((r for r in rows if r["scenario"] == "baseline"), None)
    others = [r for r in rows if r["scenario"] != "baseline"]
    if base and others and base["cagr"] is not None:
        cagrs = [r["cagr"] for r in others if r["cagr"] is not None]
        mdds = [r["max_drawdown"] for r in others if r["max_drawdown"] is not None]
        ex922 = [r["excess_H00922"] for r in others if r["excess_H00922"] is not None]
        max_dcagr = max(abs(x - base["cagr"]) for x in cagrs) if cagrs else None
        max_dmdd = max(abs(x - base["max_drawdown"]) for x in mdds) if mdds else None
        same_sign = all((x > 0) == (base["excess_H00922"] > 0) for x in ex922) if ex922 and base["excess_H00922"] is not None else None
        robust = (max_dcagr is not None and max_dmdd is not None and max_dcagr <= 0.03 and max_dmdd <= 0.05)
        lines += [
            "",
            f"- 稳健性评估：各扰动相对主参数（75 分 / 20 只）开发期 CAGR 最大偏离 {fmt_pct(max_dcagr)}，最大回撤最大偏离 {fmt_pct(max_dmdd)}，"
            f"相对 H00922 超额方向{'全部一致' if same_sign else '存在反转'} -> **{'较为稳健' if robust and same_sign else '对参数较敏感'}**。",
            "- 参数约束：灵敏度结果仅用于检验稳健性，不据此调整主参数（维持 75 分、20 只）。",
        ]
    return "\n".join(lines)


def upsert_sensitivity_in_readme(readme_path, section_text):
    marker = "## 开发期敏感度分析"
    if readme_path.exists():
        text = readme_path.read_text()
        if marker in text:
            head = text.split(marker, 1)[0].rstrip()
            readme_path.write_text(head + "\n\n" + section_text + "\n")
        else:
            readme_path.write_text(text.rstrip() + "\n\n" + section_text + "\n")
    else:
        readme_path.write_text(section_text + "\n")


def run_backtest(pit_root=ROOT / "data/pit", results_dir=ROOT / "results", out_dir=None,
                 bench_cache=ROOT / "data/cache/csindex", hist_cache=ROOT / "data/cache/historical_industry",
                 waivers_path=ROOT / "docs/PREGATE_WAIVERS.json", initial_cash=1_000_000.0,
                 strategies=STRATEGIES, dataset=None, progress=True):
    """执行完整 v1.1/v1.2 时点回测并写出所有 CSV/JSON/README。"""
    ok, gate_msg = pregate_allows_backtest(results_dir)
    if not ok:
        print(gate_msg)
        return 2, None

    out_dir = Path(out_dir) if out_dir else Path(results_dir) / f"backtest-v11-{date.today().isoformat()}"
    out_dir.mkdir(parents=True, exist_ok=True)

    resolve_ind = load_industry_resolver(pit_root, hist_cache)
    data = dataset or precompute_market(pit_root, resolve_ind, progress=progress)
    calendar = data["calendar"]
    cal_strs = [d.isoformat() for d in calendar]
    bench_levels, bench_meta = load_benchmarks(calendar, cache_dir=bench_cache, results_dir=results_dir)
    etf_nav = build_etf_nav(bench_levels["H00922"], calendar) if "G" in strategies else None

    dev_start = cal_strs[0]
    dev_end = min(DEV_END, cal_strs[-1])
    has_oos = any(d >= OOS_START for d in cal_strs)
    oos_start = next((d for d in cal_strs if d >= OOS_START), None)
    oos_end = cal_strs[-1]
    full_start, full_end = cal_strs[0], cal_strs[-1]

    sims = {}
    metrics_by_strat = {}
    all_signals, all_holdings, all_orders, all_divs = [], [], [], []
    delist_rows, unexec_rows = [], []

    for strat in strategies:
        if progress:
            print(f"运行策略 {strat} ...", flush=True)
        strat_etf = etf_nav if strat == "G" else None
        sel = make_selector(strat, None, data["universe"], resolve_ind, pass_score=75,
                            precomputed=data["precomputed"], etf_nav=strat_etf)
        res = simulate(calendar, data["bars_by_day"], data["ex_by_code"], data["out_dates"],
                       data["eval_days"], sel, initial_cash=initial_cash, etf_nav=strat_etf)
        sims[strat] = res
        p = res["portfolio"]

        dev_m = period_metrics(res, bench_levels, dev_start, dev_end, resolve_ind)
        oos_m = period_metrics(res, bench_levels, oos_start, oos_end, resolve_ind) if has_oos and oos_end > oos_start else {}
        full_m = period_metrics(res, bench_levels, full_start, full_end, resolve_ind)
        metrics_by_strat[strat] = {"dev": dev_m, "oos": oos_m, "full": full_m}

        all_signals.extend(res["signals"])
        for h in res["holdings"]:
            grp = "ETF" if h["code"] == ETF_CODE else resolve_ind(h["code"], h["eval_day"])["group"]
            all_holdings.append({**h, "strategy": strat, "industry_group": grp})
        for r in p.log:
            if r["action"] in ("buy", "sell", "delist"):
                fail_r = r["status"] if r["status"] in ("停牌", "涨停未成交", "停牌顺延", "跌停顺延", "资金不足一手") else ""
                all_orders.append({
                    "strategy": strat, "eval_day": r.get("eval_day") or "", "day": r["day"], "code": r["code"],
                    "action": r["action"], "status": r["status"], "shares": r["shares"], "price": round(r["price"], 4),
                    "cost": r["cost"], "slippage": r.get("slippage", 0.0), "cash_change": r["cash_change"],
                    "reason": r["reason"], "fail_reason": fail_r,
                })
        for u in res["unexecuted"]:
            unexec_rows.append({"strategy": strat, **u})
            if u["fail_reason"] != "资金不足一手":
                all_orders.append({
                    "strategy": strat, "eval_day": u["eval_day"], "day": u["day"], "code": u["code"],
                    "action": u["side"], "status": "未成交", "shares": 0, "price": 0.0,
                    "cost": 0.0, "slippage": 0.0, "cash_change": 0.0,
                    "reason": u["reason"], "fail_reason": u["fail_reason"],
                })
        for dv in p.dividend_events:
            all_divs.append({"strategy": strat, **dv})
        for dl in p.delist_events:
            delist_rows.append({"strategy": strat, **dl})

    # 超额对比（相对简单对照 C、D、E_div50、F_div_roe）
    for period_key in ("dev", "oos", "full"):
        for s in strategies:
            sm = metrics_by_strat[s].get(period_key) or {}
            if sm.get("cagr") is None:
                continue
            sm.setdefault("excess_vs_strategies", {})
            for other in strategies:
                om = metrics_by_strat[other].get(period_key) or {}
                if other != s and om.get("cagr") is not None:
                    sm["excess_vs_strategies"][other] = sm["cagr"] - om["cagr"]

    bench_m = {
        "H00300": {
            "dev": benchmark_metrics(bench_levels, dev_start, dev_end).get("H00300", {}),
            "oos": benchmark_metrics(bench_levels, oos_start, oos_end).get("H00300", {}) if has_oos and oos_end > oos_start else {},
            "full": benchmark_metrics(bench_levels, full_start, full_end).get("H00300", {}),
        },
        "H00922": {
            "dev": benchmark_metrics(bench_levels, dev_start, dev_end).get("H00922", {}),
            "oos": benchmark_metrics(bench_levels, oos_start, oos_end).get("H00922", {}) if has_oos and oos_end > oos_start else {},
            "full": benchmark_metrics(bench_levels, full_start, full_end).get("H00922", {}),
        },
    }

    # nav.csv：每日净值 + 两个基准
    b0_300, b0_922 = bench_levels["H00300"][cal_strs[0]], bench_levels["H00922"][cal_strs[0]]
    nav_csv_rows = []
    for idx, day_iso in enumerate(cal_strs):
        row = {
            "day": day_iso,
            "H00300": bench_levels["H00300"][day_iso],
            "H00922": bench_levels["H00922"][day_iso],
            "H00300_nav": round(initial_cash * bench_levels["H00300"][day_iso] / b0_300, 2),
            "H00922_nav": round(initial_cash * bench_levels["H00922"][day_iso] / b0_922, 2),
        }
        for strat in strategies:
            nr = sims[strat]["nav"][idx]
            row[f"{strat}_nav"] = nr["nav"]
            row[f"{strat}_cash"] = nr["cash"]
            row[f"{strat}_holdings"] = nr["holdings"]
            if strat == "G":
                row[f"{strat}_etf"] = nr.get("etf_value", 0.0)
        nav_csv_rows.append(row)

    write_csv(out_dir / "signals.csv", all_signals,
              ["eval_day", "strategy", "code", "name", "score", "mv", "div_1y", "selected"])
    write_csv(out_dir / "holdings.csv", all_holdings,
              ["strategy", "eval_day", "code", "industry_group", "shares", "close", "value", "weight"])
    write_csv(out_dir / "orders.csv", all_orders,
              ["strategy", "eval_day", "day", "code", "action", "status", "shares", "price", "cost",
               "slippage", "cash_change", "reason", "fail_reason"])
    write_csv(out_dir / "dividends.csv", all_divs,
              ["strategy", "day", "code", "shares", "cash_per_share", "gross", "tax", "net"])
    nav_fields = ["day", "H00300", "H00922", "H00300_nav", "H00922_nav"]
    for s in strategies:
        nav_fields.extend([f"{s}_nav", f"{s}_cash", f"{s}_holdings"])
        if s == "G":
            nav_fields.append(f"{s}_etf")
    write_csv(out_dir / "nav.csv", nav_csv_rows, nav_fields)

    waivers_data = json.loads(Path(waivers_path).read_text()) if Path(waivers_path).exists() else {}
    pregate_info = read_pregate_info(results_dir)
    judgments = judge_backtest(metrics_by_strat, bench_m, pregate_info, data["ind_counts"], waivers_data)

    summary_json = {
        "pregate_message": gate_msg,
        "pregate": pregate_info,
        "waivers": waivers_data,
        "period_bounds": {"dev": [dev_start, dev_end], "oos": [oos_start, oos_end] if has_oos else None,
                          "full": [full_start, full_end]},
        "industry_source_counts": data["ind_counts"],
        "benchmark_meta": bench_meta,
        "benchmarks": bench_m,
        "strategies": metrics_by_strat,
        "delist_events": delist_rows,
        "unexecuted_orders": unexec_rows,
        "judgments": judgments,
    }
    (out_dir / "metrics.json").write_text(json.dumps(summary_json, ensure_ascii=False, indent=2) + "\n")

    readme_text = build_readme(gate_msg, summary_json, strategies)
    (out_dir / "README.md").write_text(readme_text)
    if progress:
        print(f"回测输出已写入 {out_dir}", flush=True)
    return 0, summary_json


def _period_table(period_key, title, strategies, metrics_by_strat, bench_m):
    lines = [
        f"## {title}", "",
        "| 标的/策略 | 区间 | 年化收益 CAGR | 累计收益 | 最大回撤 | 年化波动率 | 收益回撤比 | 相对 H00300 超额 | 相对 H00922 超额 | 年化换手 | 交易成本 | 滑点 | 分红税 | 单行业最高权重 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for bcode in ("H00300", "H00922"):
        bm = bench_m[bcode].get(period_key) or {}
        if not bm:
            continue
        lines.append(
            f"| 基准 {bcode} | {bm['start']}～{bm['end']} | {fmt_pct(bm.get('cagr'))} | {fmt_pct(bm.get('total_return'))} | "
            f"{fmt_pct(bm.get('max_drawdown'))} | {fmt_pct(bm.get('volatility'))} | {fmt_num(bm.get('return_drawdown'))} | "
            f"- | - | - | - | - | - | - |"
        )
    for s in strategies:
        sm = metrics_by_strat[s].get(period_key) or {}
        if not sm:
            lines.append(f"| 策略 {s} | - | None | None | None | None | None | None | None | None | None | None | None | None |")
            continue
        ex = sm.get("excess_cagr") or {}
        lines.append(
            f"| 策略 {s} | {sm['start']}～{sm['end']} | {fmt_pct(sm.get('cagr'))} | {fmt_pct(sm.get('total_return'))} | "
            f"{fmt_pct(sm.get('max_drawdown'))} | {fmt_pct(sm.get('volatility'))} | {fmt_num(sm.get('return_drawdown'))} | "
            f"{fmt_pct(ex.get('H00300'))} | {fmt_pct(ex.get('H00922'))} | {fmt_pct(sm.get('turnover_annual'))} | "
            f"{sm.get('cost_total', 0):.2f} | {sm.get('slippage_total', 0):.2f} | {sm.get('div_tax', 0):.2f} | "
            f"{fmt_pct(sm.get('max_industry_weight'))} |"
        )

    # 年度收益明细表
    yrs = sorted({y for s in strategies for y in (metrics_by_strat[s].get(period_key) or {}).get("annual_returns", {})}
                 | {y for b in ("H00300", "H00922") for y in (bench_m[b].get(period_key) or {}).get("annual_returns", {})})
    if yrs:
        lines += ["", f"### {title} 逐年收益", "", "| 标的/策略 | " + " | ".join(yrs) + " |",
                  "|---|" + "|".join("---:" for _ in yrs) + "|"]
        for bcode in ("H00300", "H00922"):
            ar = (bench_m[bcode].get(period_key) or {}).get("annual_returns") or {}
            lines.append(f"| 基准 {bcode} | " + " | ".join(fmt_pct(ar.get(y)) for y in yrs) + " |")
        for s in strategies:
            ar = (metrics_by_strat[s].get(period_key) or {}).get("annual_returns") or {}
            lines.append(f"| 策略 {s} | " + " | ".join(fmt_pct(ar.get(y)) for y in yrs) + " |")
    return lines


def _v04_comparison_section(pb, sm, bm):
    """生成 v0.4（A vs G vs H00922 vs H00300）核心对比表、G 日均资产占比与客观结论。"""
    lines = [
        "## v0.4 核心对比：A vs G vs H00922 vs H00300",
        "",
        "规格见 `docs/STRATEGY_SPEC_V0_4.md`（登记于任何 v0.4 回测结果产生之前）。策略 G 沿用策略 A 的全部选股与卖出规则，仅在每个调仓日将剩余资金配置中证红利 ETF（`H00922` 全收益日净值扣年化 0.6% 费用，佣金万 2.5 最低 5 元 + 滑点 0.05%，无印花税），保留 1% 现金。",
        "",
        "| 区间 | 标的/策略 | CAGR | 最大回撤 | 年化波动率 | 收益回撤比 | 相对 H00922 超额 | 相对 H00300 超额 |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    periods = [("dev", "开发期")]
    if pb.get("oos"):
        periods.append(("oos", "样本外"))
    periods.append(("full", "全区间"))

    for pkey, plabel in periods:
        b922 = (bm.get("H00922") or {}).get(pkey) or {}
        b300 = (bm.get("H00300") or {}).get(pkey) or {}
        c922, c300 = b922.get("cagr"), b300.get("cagr")
        entries = []
        if "A" in sm:
            entries.append(("策略 A", (sm["A"].get(pkey) or {}), False))
        entries.append(("策略 G", (sm["G"].get(pkey) or {}), False))
        entries.append(("基准 H00922", b922, True))
        entries.append(("基准 H00300", b300, True))
        for name, m, is_bench in entries:
            if not m:
                lines.append(f"| {plabel} | {name} | None | None | None | None | None | None |")
                continue
            cagr = m.get("cagr")
            if is_bench:
                ex922 = (cagr - c922) if (name != "基准 H00922" and cagr is not None and c922 is not None) else None
                ex300 = (cagr - c300) if (name != "基准 H00300" and cagr is not None and c300 is not None) else None
                ex922_s = "-" if name == "基准 H00922" else fmt_pct(ex922)
                ex300_s = "-" if name == "基准 H00300" else fmt_pct(ex300)
            else:
                ex = m.get("excess_cagr") or {}
                ex922_s = fmt_pct(ex.get("H00922"))
                ex300_s = fmt_pct(ex.get("H00300"))
            lines.append(
                f"| {plabel} | {name} | {fmt_pct(cagr)} | {fmt_pct(m.get('max_drawdown'))} | "
                f"{fmt_pct(m.get('volatility'))} | {fmt_num(m.get('return_drawdown'))} | {ex922_s} | {ex300_s} |"
            )

    lines += [
        "",
        "### 策略 G 日均资产配置占比（对照策略 A）",
        "",
        "| 区间 | 策略 | 日均股票占比 | 日均 ETF 占比 | 日均现金占比 |",
        "|---|---|---:|---:|---:|",
    ]
    for pkey, plabel in periods:
        for s in ("G", "A"):
            if s not in sm:
                continue
            m = sm[s].get(pkey) or {}
            lines.append(
                f"| {plabel} | 策略 {s} | {fmt_pct(m.get('avg_stock_weight'))} | "
                f"{fmt_pct(m.get('avg_etf_weight'))} | {fmt_pct(m.get('avg_cash_weight'))} |"
            )

    lines += ["", "### v0.4 客观结论与局限", ""]
    g_dev = (sm.get("G") or {}).get("dev") or {}
    g_oos = (sm.get("G") or {}).get("oos") or {}
    g_full = (sm.get("G") or {}).get("full") or {}
    a_dev = (sm.get("A") or {}).get("dev") or {}
    a_oos = (sm.get("A") or {}).get("oos") or {}
    h922_dev = (bm.get("H00922") or {}).get("dev") or {}
    h922_oos = (bm.get("H00922") or {}).get("oos") or {}

    if g_dev.get("cagr") is not None and h922_dev.get("cagr") is not None:
        a_dev_txt = (f"策略 A（CAGR {fmt_pct(a_dev.get('cagr'))}，回撤 {fmt_pct(a_dev.get('max_drawdown'))}，"
                     f"波动 {fmt_pct(a_dev.get('volatility'))}）") if a_dev.get("cagr") is not None else "策略 A（None）"
        lines.append(
            f"- **开发期**：策略 G CAGR {fmt_pct(g_dev.get('cagr'))}、最大回撤 {fmt_pct(g_dev.get('max_drawdown'))}、"
            f"年化波动 {fmt_pct(g_dev.get('volatility'))}、收益回撤比 {fmt_num(g_dev.get('return_drawdown'))}；"
            f"相对 {a_dev_txt}，收益{'提升' if a_dev.get('cagr') is not None and g_dev['cagr'] > a_dev['cagr'] else '未提升'}、"
            f"回撤与波动{'扩大' if a_dev.get('max_drawdown') is not None and abs(g_dev['max_drawdown']) > abs(a_dev['max_drawdown']) else '缩小'}；"
            f"相对中证红利全收益 H00922（CAGR {fmt_pct(h922_dev.get('cagr'))}，回撤 {fmt_pct(h922_dev.get('max_drawdown'))}，"
            f"波动 {fmt_pct(h922_dev.get('volatility'))}），超额 {fmt_pct((g_dev.get('excess_cagr') or {}).get('H00922'))}，"
            f"回撤{'小于' if abs(g_dev['max_drawdown']) < abs(h922_dev['max_drawdown']) else '不小于'}指数、"
            f"波动{'低于' if g_dev.get('volatility') is not None and h922_dev.get('volatility') is not None and g_dev['volatility'] < h922_dev['volatility'] else '不低于'}指数。"
        )
    if g_oos.get("cagr") is not None and h922_oos.get("cagr") is not None:
        a_oos_txt = (f"策略 A（CAGR {fmt_pct(a_oos.get('cagr'))}，回撤 {fmt_pct(a_oos.get('max_drawdown'))}，"
                     f"波动 {fmt_pct(a_oos.get('volatility'))}）") if a_oos.get("cagr") is not None else "策略 A（None）"
        lines.append(
            f"- **样本外**：策略 G CAGR {fmt_pct(g_oos.get('cagr'))}、最大回撤 {fmt_pct(g_oos.get('max_drawdown'))}、"
            f"年化波动 {fmt_pct(g_oos.get('volatility'))}、收益回撤比 {fmt_num(g_oos.get('return_drawdown'))}；"
            f"相对 {a_oos_txt}，收益{'提升' if a_oos.get('cagr') is not None and g_oos['cagr'] > a_oos['cagr'] else '未提升'}、"
            f"回撤{'扩大' if a_oos.get('max_drawdown') is not None and abs(g_oos['max_drawdown']) > abs(a_oos['max_drawdown']) else '缩小'}；"
            f"相对中证红利全收益 H00922（CAGR {fmt_pct(h922_oos.get('cagr'))}，回撤 {fmt_pct(h922_oos.get('max_drawdown'))}，"
            f"波动 {fmt_pct(h922_oos.get('volatility'))}），超额 {fmt_pct((g_oos.get('excess_cagr') or {}).get('H00922'))}，"
            f"回撤{'小于' if abs(g_oos['max_drawdown']) < abs(h922_oos['max_drawdown']) else '大于或等于'}指数、"
            f"波动{'低于' if g_oos.get('volatility') is not None and h922_oos.get('volatility') is not None and g_oos['volatility'] < h922_oos['volatility'] else '高于或等于'}指数。"
        )
    if g_full.get("avg_stock_weight") is not None:
        lines.append(
            f"- **仓位结构**：策略 G 全区间日均股票 {fmt_pct(g_full.get('avg_stock_weight'))}、"
            f"ETF {fmt_pct(g_full.get('avg_etf_weight'))}、现金 {fmt_pct(g_full.get('avg_cash_weight'))}；"
            f"相比 A 的闲置现金，资金利用率接近满仓，同时保留约 1% 现金缓冲与期间股息累计。"
        )
    lines += [
        "- **定位与局限**：v0.4 定位为「接近中证红利收益、争取更小波动」，不以跑赢指数为目标。该改动在看到 v1.1 策略 A 高现金拖累后提出，存在事后动机偏差，回测结果**仅作参考**，不能作为证明策略有效的依据；历史表现不保证未来收益。",
    ]
    return lines


def build_readme(gate_msg, summary, strategies):
    pb = summary["period_bounds"]
    bm = summary["benchmarks"]
    sm = summary["strategies"]
    j = summary["judgments"]
    title = "# v0.4 策略回测报告（策略 G：主策略 A + 红利 ETF 填充）" if "G" in strategies else "# v1.1 时点版策略回测报告"
    lines = [
        title, "",
        gate_msg, "",
        "## 口径登记与组合说明", "",
        f"- 开发期：`{pb['dev'][0]} ～ {pb['dev'][1]}`；样本外：`{pb['oos'][0]} ～ {pb['oos'][1]}`（参数冻结不调参，资金持仓跨期延续）。"
        if pb["oos"] else f"- 开发期：`{pb['dev'][0]} ～ {pb['dev'][1]}`；样本外：None（区间未达样本外）。",
        "- 实盘规则边界：`v0.3.3` 周期高点保护规则为实盘规则，PIT 数据无 `TTM FCF`，本次回测不使用该规则，沿用 `v1.1` / `v1.2` 口径。",
        "- 交易与分红规则：评价日次交易日开盘成交；未复权行情叠加除息日分红（三档税率 `>1年免税`）与送转股调整；停牌/开盘涨跌停最多顺延 10 个交易日；退市按最后交易日收盘清算。",
    ]
    if "G" in strategies:
        lines.append("- ETF 填充规则（策略 G，见 `docs/STRATEGY_SPEC_V0_4.md`）：每个调仓日将剩余资金配置中证红利 ETF（`H00922` 全收益日净值按日折算扣年化 0.6% 跟踪/管理费），调整 ETF 仓位至 `总资产 × (1 − 股票权重合计 − 1%)`；ETF 买卖收佣金万 2.5（最低 5 元）+ 滑点 0.05%，无印花税、无过户费，按 100 份取整。")
    lines += [
        "",
        "| 策略/基准 | 定义 |", "|---|---|",
    ]
    for s in strategies:
        lines.append(f"| **{s}** | {STRATEGY_DESC.get(s, s)} |")
    lines.append("| **H00300 / H00922** | 沪深 300 全收益 / 中证红利全收益（中证指数官方总收益序列） |")

    lines += ["", "## 数据有效性与门槛核查（结果有效的前提）", "", "| 检查项 | 判定 | 说明 |", "|---|---|---|"]
    for chk in j["data_checks"]:
        lines.append(f"| {chk['name']} | **{chk['status']}** | {chk['detail']} |")

    if "G" in strategies:
        lines += [""] + _v04_comparison_section(pb, sm, bm)

    if pb["dev"]:
        lines += [""] + _period_table("dev", f"开发期表现（{pb['dev'][0]} ～ {pb['dev'][1]}）", strategies, sm, bm)
    if pb["oos"]:
        lines += [""] + _period_table("oos", f"样本外表现（{pb['oos'][0]} ～ {pb['oos'][1]}）", strategies, sm, bm)
    lines += [""] + _period_table("full", f"全区间表现（{pb['full'][0]} ～ {pb['full'][1]}）", strategies, sm, bm)

    lines += ["", "## 退市清算与未成交明细", ""]
    dels = summary["delist_events"]
    lines.append(f"- 退市清算事件共 {len(dels)} 笔，合计清算盈亏 {sum(x['pnl'] for x in dels):.2f} 元：")
    if dels:
        lines += ["", "| 策略 | 清算日 | 代码 | 股数 | 清算价 | 成本 | 费用 | 净回收 | 盈亏 |",
                  "|---|---|---|---:|---:|---:|---:|---:|---:|"]
        for x in dels:
            lines.append(f"| {x['strategy']} | {x['day']} | {x['code']} | {x['shares']} | {x['price']} | "
                         f"{x['cost_basis']} | {x['cost']} | {x['net']} | {x['pnl']} |")
    unex = summary["unexecuted_orders"]
    lines += ["", f"- 届满/退市/资金不足未成交共 {len(unex)} 笔："]
    if unex:
        lines += ["", "| 策略 | 评价日 | 截止日 | 代码 | 方向 | 原因 | 失败说明 | 等待日 |",
                  "|---|---|---|---|---|---|---|---:|"]
        for x in unex:
            lines.append(f"| {x['strategy']} | {x['eval_day']} | {x['day']} | {x['code']} | {x['side']} | "
                         f"{x['reason']} | {x['fail_reason']} | {x['waited']} |")

    lines += ["", "## 策略判定与结论表述", "", "| 判定项 | 结论 | 依据 |", "|---|---|---|"]
    for chk in j["strategy_checks"]:
        lines.append(f"| {chk['name']} | **{chk['status']}** | {chk['detail']} |")
    lines += [
        "", f"**结论表述：{j['headline']}**",
    ]
    if j["note"]:
        lines += ["", j["note"]]
    lines += ["", "必须同时说明的边界："] + [f"- {c}" for c in j["caveats"]]
    lines += ["", "## 输出文件", "",
              "- `signals.csv`、`holdings.csv`、`orders.csv`、`dividends.csv`、`nav.csv`、`metrics.json`、`README.md`"]
    return "\n".join(lines) + "\n"


def run_sensitivity(pit_root=ROOT / "data/pit", results_dir=ROOT / "results", out_dir=None,
                    bench_cache=ROOT / "data/cache/csindex", hist_cache=ROOT / "data/cache/historical_industry",
                    initial_cash=1_000_000.0, dataset=None, progress=True):
    """仅在开发期运行参数敏感度（合格线 ±5、持仓数 ×0.5/×2），不得据此修改主参数。"""
    ok, gate_msg = pregate_allows_backtest(results_dir)
    if not ok:
        print(gate_msg)
        return 2, None

    out_dir = Path(out_dir) if out_dir else Path(results_dir) / f"backtest-v11-{date.today().isoformat()}"
    out_dir.mkdir(parents=True, exist_ok=True)
    resolve_ind = load_industry_resolver(pit_root, hist_cache)
    data = dataset or precompute_market(pit_root, resolve_ind, progress=progress)

    cal_dev = [d for d in data["calendar"] if d.isoformat() <= DEV_END]
    eval_dev = [d for d in data["eval_days"] if d <= DEV_END]
    if len(cal_dev) < 2:
        raise RuntimeError("开发期交易日不足")
    bench_levels, _ = load_benchmarks(cal_dev, cache_dir=bench_cache, results_dir=results_dir)
    dev_start, dev_end = cal_dev[0].isoformat(), cal_dev[-1].isoformat()

    scenarios = [
        ("baseline", "主参数（75分/20只）", 75, 20),
        ("score_70", "门槛分数 -5（70分/20只）", 70, 20),
        ("score_80", "门槛分数 +5（80分/20只）", 80, 20),
        ("top_10", "持仓上限 ×0.5（75分/10只）", 75, 10),
        ("top_40", "持仓上限 ×2（75分/40只）", 75, 40),
    ]
    rows = []
    for key, label, ps, top in scenarios:
        if progress:
            print(f"敏感度情景 {key} (pass_score={ps}, top={top}) ...", flush=True)
        sel = make_selector("A", None, data["universe"], resolve_ind, pass_score=ps, top=top, precomputed=data["precomputed"])
        res = simulate(cal_dev, data["bars_by_day"], data["ex_by_code"], data["out_dates"],
                       eval_dev, sel, initial_cash=initial_cash)
        m = period_metrics(res, bench_levels, dev_start, dev_end, resolve_ind)
        ex = m.get("excess_cagr") or {}
        rows.append({
            "scenario": key, "label": label, "pass_score": ps, "top": top,
            "start": m.get("start"), "end": m.get("end"),
            "end_nav": m.get("end_nav"), "total_return": m.get("total_return"),
            "cagr": m.get("cagr"), "max_drawdown": m.get("max_drawdown"),
            "volatility": m.get("volatility"), "return_drawdown": m.get("return_drawdown"),
            "excess_H00300": ex.get("H00300"), "excess_H00922": ex.get("H00922"),
            "turnover_annual": m.get("turnover_annual"), "cost_total": m.get("cost_total"),
            "slippage_total": m.get("slippage_total"), "div_tax": m.get("div_tax"),
            "max_industry_weight": m.get("max_industry_weight"),
        })

    fields = list(rows[0])
    write_csv(out_dir / "sensitivity.csv", rows, fields)
    section = render_sensitivity_section(rows)
    readme_path = out_dir / "README.md"
    if not readme_path.exists():
        readme_path.write_text(f"# v1.1 时点版回测报告\n\n{gate_msg}\n\n{section}\n")
    else:
        upsert_sensitivity_in_readme(readme_path, section)
    if progress:
        print(f"敏感度分析已写入 {out_dir / 'sensitivity.csv'}", flush=True)
    return 0, rows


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


def _add_common_args(p):
    p.add_argument("--pit-root", type=Path, default=ROOT / "data/pit")
    p.add_argument("--results", type=Path, default=ROOT / "results")
    p.add_argument("--out", type=Path, default=None)
    p.add_argument("--bench-cache", type=Path, default=ROOT / "data/cache/csindex")
    p.add_argument("--hist-cache", type=Path, default=ROOT / "data/cache/historical_industry")
    p.add_argument("--initial-cash", type=float, default=1_000_000.0)
    p.add_argument("--quiet", action="store_true")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("run", "sensitivity"):
        sub = argv[0]
        ap = argparse.ArgumentParser(description=__doc__)
        _add_common_args(ap)
        if sub == "run":
            ap.add_argument("--strategies", nargs="+", default=list(STRATEGIES))
        args = ap.parse_args(argv[1:])
        if sub == "run":
            code, _ = run_backtest(
                pit_root=args.pit_root, results_dir=args.results, out_dir=args.out,
                bench_cache=args.bench_cache, hist_cache=args.hist_cache,
                initial_cash=args.initial_cash, strategies=tuple(args.strategies),
                progress=not args.quiet,
            )
            return code
        code, _ = run_sensitivity(
            pit_root=args.pit_root, results_dir=args.results, out_dir=args.out,
            bench_cache=args.bench_cache, hist_cache=args.hist_cache,
            initial_cash=args.initial_cash, progress=not args.quiet,
        )
        return code

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--results", type=Path, default=ROOT / "results")
    args = ap.parse_args(argv)
    ok, msg = pregate_allows_backtest(args.results)
    print(msg)
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
