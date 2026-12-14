#!/usr/bin/env python3
"""更新模拟盘周净值。行情来自腾讯，基准来自中证指数。"""
import argparse
from collections import defaultdict
import csv
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
import fcntl
import io
import json
import os
from pathlib import Path
import stat
import sys
from urllib.parse import urlencode
from urllib.request import Request
from zoneinfo import ZoneInfo

from backtest import dividend_tax_rate
import score
import tencent

ROOT = Path(__file__).resolve().parents[1]
PAPER = ROOT / "portfolio/paper"
BENCH_CACHE = ROOT / "data/cache/csindex"
BENCH_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
BASE = "2026-12-08"
FIELDS = ("date", "stock_value", "etf_value", "cash", "total", "nav",
          "h00922", "bench_nav", "excess", "h00300", "bench300_nav", "excess300")
BENCH300_FIELDS = FIELDS[-3:]
CENT = Decimal("0.01")
ETF_TICK = Decimal("0.001")


def number(value):
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError(f"无效数值 {value}")
    return result


def positive(value, label):
    result = number(value)
    if result <= 0:
        raise ValueError(f"{label}缺少有效收盘价")
    return result


def money(value):
    return number(value).quantize(CENT, rounding=ROUND_HALF_UP)


def dump(data):
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def benchmark_rows(payload, code):
    for row in payload["data"]:
        if row["indexCode"] == code and row["close"] is not None:
            trade_date = str(row["tradeDate"])
            day = date(int(trade_date[:4]), int(trade_date[4:6]), int(trade_date[6:])).isoformat()
            yield day, positive(row["close"], f"{code} {day}")


def benchmark_levels(code, days):
    """先读对应指数的缓存，覆盖不到的日期用中证官方日行情补齐。"""
    levels = {}
    for path in sorted(BENCH_CACHE.glob(f"{code}-*.json"), reverse=True):
        for day, close in benchmark_rows(json.loads(path.read_bytes()), code):
            if day in days:
                levels.setdefault(day, close)
        if days <= levels.keys():
            return levels
    missing = days - levels.keys()
    query = urlencode({"indexCode": code,
                       "startDate": min(missing).replace("-", ""),
                       "endDate": max(missing).replace("-", "")})
    request = Request(f"{BENCH_URL}?{query}", headers={"User-Agent": "Mozilla/5.0"})
    with tencent.build_opener().open(request, timeout=8) as response:
        payload = json.load(response)
    if not payload.get("success"):
        raise ValueError(f"{code} 接口异常 {payload.get('msg')}")
    levels.update((day, close) for day, close in benchmark_rows(payload, code) if day in missing)
    if days - levels.keys():
        raise ValueError(f"{code} 缺少 {', '.join(sorted(days - levels.keys()))} 的收盘点位")
    return levels


def close_on(bars, code, day, *, exact=False):
    eligible = [d for d in bars if d <= day]
    if not eligible or (exact and day not in bars):
        raise ValueError(f"{code} 缺少 {day} 的可用收盘价")
    return positive(bars[max(eligible)], f"{code} {day} ")


def exchange_cutoff():
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    day = now.date()
    if now.time() < time(15):
        day -= timedelta(days=1)
    return day.isoformat()


def etf_distributions(raw, adjusted, day):
    """相邻交易日复权因子的商可消除后续分红对两日的共同影响。"""
    days = sorted(d for d in raw if d <= day)
    for prev, ex in zip(days, days[1:]):
        if ex <= BASE:
            continue
        if prev not in adjusted or ex not in adjusted:
            raise ValueError(f"ETF 缺少 {prev} 至 {ex} 的前复权收盘价")
        p0, p1 = (positive(raw[d], f"ETF {d} ") for d in (prev, ex))
        a0, a1 = (positive(adjusted[d], f"ETF 前复权 {d} ") for d in (prev, ex))
        amount = p0 - a0 * p1 / a1
        # 腾讯 ETF 前复权报价保留三位小数。因子区间重叠时，差异可由舍入解释。
        half_tick = ETF_TICK / 2
        if (a0 + half_tick) / p0 >= (a1 - half_tick) / p1:
            continue
        yield ex, amount.quantize(ETF_TICK, rounding=ROUND_HALF_UP)


def equity_distributions(code, buy, day):
    rows = score.dividend_rows(code)
    terms_by_day = defaultdict(set)
    for ex, cash, bonus in score.ex_events(rows):
        if max(BASE, buy) < ex <= day:
            terms_by_day[ex].add((number(cash), number(bonus)))
    for row in rows:
        ex = (row.get("EX_DIVIDEND_DATE") or "")[:10]
        if (max(BASE, buy) < ex <= day and row.get("ASSIGN_PROGRESS") == "实施方案"
                and not score.plan_terms(row.get("IMPL_PLAN_PROFILE"))):
            raise ValueError(f"{code} {ex} 的分红方案无法解析")
    for ex, terms in sorted(terms_by_day.items()):
        yield ex, sum(cash for cash, _ in terms), sum(bonus for _, bonus in terms)


def apply_distributions(state, etf_bars, day, history):
    recorded = {(event["code"], event["ex_date"]) for event in history}
    events = []

    def book(code, ex, per_share, shares, bonus, tax):
        key = code, ex
        if key in recorded:
            return 0
        net = money(shares * per_share * (1 - tax))
        extra = int(shares * bonus)
        events.append({"code": code, "ex_date": ex, "booked_on": day,
                       "cash_per_share": float(per_share), "tax_rate": float(tax),
                       "net_cash": float(net), "extra_shares": extra})
        recorded.add(key)
        return extra

    for lot in state["holdings"]:
        buy = lot["buy_date"]
        for ex, per_share, bonus in equity_distributions(lot["code"], buy, day):
            tax = number(dividend_tax_rate(date.fromisoformat(buy), date.fromisoformat(ex)))
            lot["shares"] += book(lot["code"], ex, per_share, lot["shares"], bonus, tax)

    etf = state["etf_code"]
    adjusted = {d: close for d, close, _ in tencent.daily(etf, adjusted=True)}
    for ex, amount in etf_distributions(etf_bars, adjusted, day):
        book(etf, ex, amount, state["etf_shares"], 0, 0)

    if events:
        state["cash"] = float(money(number(state["cash"]) + sum(
            number(event["net_cash"]) for event in events)))
    return sorted(events, key=lambda event: (event["ex_date"], event["code"]))


def rewind_distributions(state, history, day):
    """回填旧交易日时，用已入账的增量还原该日收盘后的持仓。"""
    later = [event for event in history if event["ex_date"] > day]
    shares = defaultdict(int)
    for event in later:
        shares[event["code"]] += event["extra_shares"]
    for lot in state["holdings"]:
        lot["shares"] -= shares[lot["code"]]
    state["cash"] = float(money(number(state["cash"]) - sum(
        number(event["net_cash"]) for event in later)))


def bench300_columns(level, base_level, nav):
    bench_nav = level / base_level
    return dict(zip(BENCH300_FIELDS, (str(level), f"{bench_nav:.4f}", f"{nav / bench_nav - 1:.6f}")))


def nav_row(day, state, bars, level, level300, base=None):
    def price(code):
        return close_on(bars[code], code, day, exact=day == BASE)

    stock = money(sum(lot["shares"] * price(lot["code"]) for lot in state["holdings"]))
    etf = money(state["etf_shares"] * price(state["etf_code"]))
    cash = money(state["cash"])
    total = positive(stock + etf + cash, "模拟盘总资产")
    nav = total / number(base["total"]) if base else Decimal(1)
    bench_nav = level / number(base["h00922"]) if base else Decimal(1)
    row = dict(zip(FIELDS[:-3], (day, f"{stock:.2f}", f"{etf:.2f}", f"{cash:.2f}", f"{total:.2f}",
                                  f"{nav:.4f}", str(level), f"{bench_nav:.4f}",
                                  f"{nav / bench_nav - 1:.6f}")))
    row.update(bench300_columns(level300, number(base["h00300"]) if base else level300, nav))
    return row


def weekly(row, history):
    day = date.fromisoformat(row["date"])
    monday = (day - timedelta(days=day.weekday())).isoformat()
    lines = ["# 模拟盘周报", "", f"估值日 {day}", "",
             "| 日期 | 股票市值 | ETF 市值 | 现金 | 总资产 | 净值 | H00922 | 红利净值 | 红利超额 | "
             "H00300 | 沪深300净值 | 沪深300超额 |",
             "| " + " | ".join(["---"] * len(FIELDS)) + " |",
             "| " + " | ".join(row[field] for field in FIELDS) + " |", "",
             f"- 建仓以来收益 {number(row['nav']) - 1:+.2%}",
             f"- 中证红利同期收益 {number(row['bench_nav']) - 1:+.2%}",
             f"- 沪深300同期收益 {number(row['bench300_nav']) - 1:+.2%}",
             f"- 相对中证红利超额 {number(row['excess']):+.2%}", "", "## 本周入账分红", ""]
    events = [event for event in history if monday <= event["booked_on"] <= row["date"]]
    lines.extend(
        f"- {e['code']} 除权除息日 {e['ex_date']}，入账日 {e['booked_on']}，"
        f"净现金 {e['net_cash']:.2f} 元，新增 {e['extra_shares']} 股" for e in events)
    if not events:
        lines.append("- 无")
    lines.extend(["", "ETF 现金分红按腾讯前复权和不复权收盘价的相邻复权因子变化估算，"
                  "剔除可由报价取整造成的差异，按每份 0.001 元取整并全额入账。",
                  "", "至少 2~3 年才有参考意义，不据此调参", ""])
    return "\n".join(lines)


def atomic_write(path, content):
    temp = path.parent / ".paper-nav.tmp"
    with temp.open("wb") as file:
        if path.exists():
            os.fchmod(file.fileno(), stat.S_IMODE(path.stat().st_mode))
        file.write(content)
        file.flush()
        os.fsync(file.fileno())
    temp.replace(path)


def finish_update(journal, directory_fd):
    """按记录的偏移补写，支持中途退出后继续，原有 CSV 和事件行保持原样。"""
    for name, update in json.loads(journal.read_bytes()).items():
        path = journal.parent / name
        content = update["text"].encode("utf-8")
        if "offset" not in update:
            atomic_write(path, content)
            continue
        offset = update["offset"]
        with path.open("a+b") as file:
            file.seek(offset)
            written = file.read()
            if file.tell() < offset or not content.startswith(written):
                raise ValueError(f"{name} 的追加位置与待完成的更新不一致")
            file.write(content[len(written):])
            file.flush()
            os.fsync(file.fileno())
    os.fsync(directory_fd)
    journal.unlink()
    os.fsync(directory_fd)


def write_update(journal, updates, directory_fd):
    atomic_write(journal, dump(updates).encode("utf-8"))
    os.fsync(directory_fd)
    finish_update(journal, directory_fd)


def read_nav(path):
    if not path.exists():
        return (), {}
    with path.open(encoding="utf-8", newline="") as file:
        reader = csv.DictReader(file)
        return tuple(reader.fieldnames or ()), {row["date"]: row for row in reader}


def read_events(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def missing_bench300(rows):
    return {day for day, row in rows.items() if any(not row.get(field) for field in BENCH300_FIELDS)}


def fill_bench300(rows, missing, levels):
    base = rows[BASE]
    base_level = levels[BASE] if BASE in missing else number(base["h00300"])
    base_total = number(base["total"])
    for day in missing:
        row = rows[day]
        row.update(bench300_columns(levels[day], base_level, number(row["total"]) / base_total))


def nav_csv(rows, *, header):
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=FIELDS, lineterminator="\n")
    if header:
        writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def backfill_bench300(paper, directory_fd):
    """仅补齐既有估值行的沪深300列，无需重新获取持仓行情。"""
    journal = paper / ".paper-nav.pending"
    if journal.exists():
        finish_update(journal, directory_fd)
    _, rows = read_nav(paper / "nav.csv")
    if BASE not in rows:
        raise ValueError("净值流水缺少建仓行")
    missing = missing_bench300(rows)
    latest = max(rows)
    if missing:
        levels = benchmark_levels("H00300", missing)
        fill_bench300(rows, missing, levels)
        history = read_events(paper / "events.jsonl")
        write_update(journal, {
            "nav.csv": {"text": nav_csv(rows.values(), header=True)},
            "weekly.md": {"text": weekly(rows[latest], history)},
        }, directory_fd)
    return latest


class PartialUpdateError(RuntimeError):
    """追赶模式中途失败时携带最后成功写入的日期。"""

    def __init__(self, cause, last_written):
        super().__init__(str(cause))
        self.cause = cause
        self.last_written = last_written


def load_bars(state):
    codes = [state["etf_code"], *(lot["code"] for lot in state["holdings"])]
    return {code: {day: close for day, close, _ in tencent.daily(code)}
            for code in dict.fromkeys(codes)}


def catch_up(paper, directory_fd):
    journal = paper / ".paper-nav.pending"
    if journal.exists():
        finish_update(journal, directory_fd)
    state = json.loads((paper / "holdings.json").read_bytes())
    _, rows = read_nav(paper / "nav.csv")
    if rows and BASE not in rows:
        raise ValueError("净值流水缺少建仓行")

    cutoff = exchange_cutoff()
    if cutoff < BASE:
        raise ValueError(f"估值日早于建仓日 {BASE}")
    bars = load_bars(state)
    trading_days = sorted({d for prices in bars.values() for d in prices if BASE <= d <= cutoff})
    if rows:
        last_recorded = max(rows)
        pending = [d for d in trading_days if d > last_recorded]
        if not pending:
            return last_recorded
    else:
        if not trading_days:
            raise ValueError("找不到建仓以来的交易日收盘价")
        pending = trading_days

    last_written = None
    for day in pending:
        try:
            last_written = update(paper, day, directory_fd, bars=bars)
        except (OSError, ValueError, ArithmeticError, RuntimeError, KeyError, TypeError) as exc:
            if last_written is not None:
                raise PartialUpdateError(exc, last_written) from exc
            raise
    return last_written


def update(paper, requested, directory_fd, *, bars=None):
    if requested is None:
        return catch_up(paper, directory_fd)
    journal = paper / ".paper-nav.pending"
    if journal.exists():
        finish_update(journal, directory_fd)
    nav_file = paper / "nav.csv"
    event_file = paper / "events.jsonl"
    state = json.loads((paper / "holdings.json").read_bytes())
    fields, rows = read_nav(nav_file)
    if requested in rows:
        return requested

    cutoff = exchange_cutoff()
    if requested > cutoff:
        raise ValueError(f"{requested} 尚无完整收盘行情")
    if requested < BASE:
        raise ValueError(f"估值日早于建仓日 {BASE}")
    if bars is None:
        bars = load_bars(state)
    day = requested
    if rows and BASE not in rows:
        raise ValueError("净值流水缺少建仓行")

    needed = {day} if rows else {BASE, day}
    levels = benchmark_levels("H00922", needed)
    missing = missing_bench300(rows)
    levels300 = benchmark_levels("H00300", needed | missing)
    if missing:
        fill_bench300(rows, missing, levels300)
    base = rows.get(BASE)
    initial = None if base else nav_row(BASE, state, bars, levels[BASE], levels300[BASE])
    history = read_events(event_file)
    if not rows and history:
        raise ValueError("事件流水已有入账记录，缺少建仓净值")
    backfill = bool(rows and day < max(rows))
    if backfill:
        rewind_distributions(state, history, day)
    if day != BASE:
        for code, prices in bars.items():
            close_on(prices, code, day)
    events = [] if day == BASE else apply_distributions(state, bars[state["etf_code"]], day, history)
    if backfill and events:
        raise ValueError("历史估值发现未入账分红，现有流水无法还原该日持仓")
    latest = initial if day == BASE else nav_row(day, state, bars, levels[day], levels300[day], base or initial)

    new_rows = []
    if initial and day != BASE:
        new_rows.append(initial)
    new_rows.append(latest)
    if missing or fields != FIELDS:
        nav_update = {"text": nav_csv([*rows.values(), *new_rows], header=True)}
    else:
        nav_update = {"offset": nav_file.stat().st_size, "text": nav_csv(new_rows, header=False)}
    updates = {"nav.csv": nav_update}
    if not backfill:
        updates["weekly.md"] = {"text": weekly(latest, history + events)}
    elif missing:
        updates["weekly.md"] = {"text": weekly(rows[max(rows)], history)}
    if events:
        event_size = event_file.stat().st_size if event_file.exists() else 0
        updates["events.jsonl"] = {
            "offset": event_size,
            "text": "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events),
        }
        updates["holdings.json"] = {"text": dump(state)}
    write_update(journal, updates, directory_fd)
    return day


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--date", type=lambda value: date.fromisoformat(value).isoformat(),
                      metavar="YYYY-MM-DD")
    mode.add_argument("--backfill-bench300", action="store_true", help="补齐既有净值的沪深300列")
    args = parser.parse_args(argv)
    try:
        directory_fd = os.open(PAPER, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX)
            if args.backfill_bench300:
                print(backfill_bench300(PAPER, directory_fd))
            else:
                print(update(PAPER, args.date, directory_fd))
        finally:
            os.close(directory_fd)
    except PartialUpdateError as exc:
        if exc.last_written:
            print(exc.last_written)
        print(f"模拟盘净值更新失败：{exc.cause}", file=sys.stderr)
        return 1
    except (OSError, ValueError, ArithmeticError, RuntimeError, KeyError, TypeError) as exc:
        print(f"模拟盘净值更新失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
