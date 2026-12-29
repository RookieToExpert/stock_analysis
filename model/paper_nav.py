#!/usr/bin/env python3
"""更新模拟盘周净值。行情来自腾讯，基准来自中证指数。"""
import argparse
from collections import defaultdict
import csv
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
import fcntl
import gzip
from http.client import HTTPException
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import time as time_mod
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request
import zlib
from zoneinfo import ZoneInfo

from backtest import dividend_tax_rate
import score
import tencent

ROOT = Path(__file__).resolve().parents[1]
PAPER = ROOT / "portfolio/paper"
BENCH_CACHE = ROOT / "data/cache/csindex"
ETF_DIVIDEND_CACHE = ROOT / "data/cache/etf_dividends"
BENCH_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
ETF_DIVIDEND_URL = "https://fundf10.eastmoney.com/fhsp_{code}.html"
PENDING_DIVIDENDS_FILE = "pending_dividends.json"
BASE = "2026-12-08"
FIELDS = ("date", "stock_value", "etf_value", "cash", "total", "nav",
          "h00922", "bench_nav", "excess", "h00300", "bench300_nav", "excess300")
BENCH300_FIELDS = FIELDS[-3:]
CENT = Decimal("0.01")
ETF_TICK = Decimal("0.001")
_ETF_DIV_PLAN = re.compile(r"每\s*(\d*)\s*份派现金\s*([0-9]+(?:\.[0-9]+)?)\s*元")
_ETF_NO_DIV = re.compile(r"(暂无|没有|无).*(分红|数据|记录)")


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


def _trim_decimal(value):
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return Decimal(text)


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables = []
        self._stack = []

    def _flush_cell(self, current):
        if current["cell"] is not None and current["row"] is not None:
            cell_tag, parts = current["cell"]
            current["row"].append((cell_tag, "".join(parts).strip()))
            current["cell"] = None

    def _flush_row(self, current):
        self._flush_cell(current)
        if current["row"]:
            current["rows"].append(current["row"])
        current["row"] = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._stack.append({"rows": [], "row": None, "cell": None})
        elif self._stack:
            current = self._stack[-1]
            if tag == "tr":
                self._flush_row(current)
                current["row"] = []
            elif tag in ("th", "td") and current["row"] is not None:
                self._flush_cell(current)
                current["cell"] = [tag, []]

    def handle_endtag(self, tag):
        if not self._stack:
            return
        current = self._stack[-1]
        if tag in ("th", "td"):
            self._flush_cell(current)
        elif tag == "tr":
            self._flush_row(current)
        elif tag == "table":
            self._flush_row(current)
            self.tables.append(current["rows"])
            self._stack.pop()

    def handle_data(self, data):
        if self._stack and self._stack[-1]["cell"] is not None:
            self._stack[-1]["cell"][1].append(data)


def parse_etf_dividends(html):
    """解析天天基金分红送配页中的分红明细表，返回按除息日升序的 (除息日, 每份金额 Decimal)。"""
    parser = _TableParser()
    parser.feed(html)
    parser.close()

    matched = []
    for rows in parser.tables:
        if not rows:
            continue
        headers = [text for _, text in rows[0]]
        ex_cols = [i for i, header in enumerate(headers) if "除息日" in header]
        div_cols = [i for i, header in enumerate(headers) if "分红" in header and "日" not in header]
        if len(ex_cols) == 1 and len(div_cols) == 1:
            matched.append((rows, ex_cols[0], div_cols[0]))

    if len(matched) != 1:
        raise ValueError(f"官方分红页面结构异常：找到 {len(matched)} 张分红明细表")

    rows, ex_col, div_col = matched[0]
    data_rows = rows[1:]
    if not data_rows:
        raise ValueError("官方分红明细表缺少数据行")
    if len(data_rows) == 1 and len(data_rows[0]) == 1:
        message = data_rows[0][0][1]
        if _ETF_NO_DIV.search(message):
            return []
        raise ValueError(f"官方分红明细表内容异常：{message}")

    records = []
    for row in data_rows:
        cells = [text for _, text in row]
        if len(cells) <= max(ex_col, div_col):
            raise ValueError(f"官方分红明细表列数不足：{cells}")
        ex_text = cells[ex_col]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", ex_text):
            raise ValueError(f"官方分红除息日无法解析：{ex_text!r}")
        ex_date = date.fromisoformat(ex_text).isoformat()
        div_text = cells[div_col]
        match = _ETF_DIV_PLAN.fullmatch(div_text)
        if not match:
            raise ValueError(f"官方分红金额无法解析：{div_text!r}")
        unit_text, cash_text = match.groups()
        units = Decimal(unit_text) if unit_text else Decimal(1)
        cash = number(cash_text)
        if units <= 0 or cash <= 0:
            raise ValueError(f"官方分红金额无效：{div_text!r}")
        records.append((ex_date, _trim_decimal(cash / units)))
    return sorted(records, key=lambda item: item[0])


def _read_etf_dividend_cache(cache_path, code):
    if not cache_path.exists():
        return None
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("code") != code:
            return None
        covered_from = date.fromisoformat(str(payload["covered_from"])).isoformat()
        covered_through = date.fromisoformat(str(payload["covered_through"])).isoformat()
        if covered_from > covered_through:
            return None
        raw_rows = payload.get("dividends")
        if not isinstance(raw_rows, list):
            return None
        records = []
        for item in raw_rows:
            if not isinstance(item, dict):
                return None
            ex_date = date.fromisoformat(str(item["ex_date"])).isoformat()
            amount = positive(item["cash_per_share"], f"{code} {ex_date} 缓存分红")
            records.append((ex_date, _trim_decimal(amount)))
        records.sort(key=lambda item: item[0])
        return covered_from, covered_through, records
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_etf_dividend_cache(cache_path, code, covered_through, records):
    existing = _read_etf_dividend_cache(cache_path, code)
    if existing is not None:
        _, existing_through, _ = existing
        if existing_through > covered_through:
            covered_through = existing_through
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "code": code,
        "covered_from": BASE,
        "covered_through": covered_through,
        "dividends": [
            {"ex_date": ex_date, "cash_per_share": format(amount, "f")}
            for ex_date, amount in records
        ],
    }
    atomic_write(cache_path, dump(payload).encode("utf-8"))


def official_etf_dividends(code, *, covered_day=None, cache_dir=None, waits=(1, 2)):
    """读取天天基金分红送配页（带有效覆盖期本地缓存与有限次退避重试），返回按除息日升序的 (除息日, 每份金额 Decimal)。"""
    required_day = (
        date.fromisoformat(covered_day).isoformat()
        if covered_day is not None
        else exchange_cutoff()
    )
    target_cache_dir = Path(cache_dir) if cache_dir is not None else ETF_DIVIDEND_CACHE
    cache_path = target_cache_dir / f"{code}.json"
    cached = _read_etf_dividend_cache(cache_path, code)
    if cached is not None:
        covered_from, covered_through, cached_records = cached
        if covered_from <= BASE and covered_through >= required_day:
            return cached_records

    request = Request(ETF_DIVIDEND_URL.format(code=code), headers={"User-Agent": "Mozilla/5.0"})
    raw = None
    encoding = ""
    for attempt in range(len(waits) + 1):
        try:
            with tencent.build_opener().open(request, timeout=8) as response:
                raw = response.read()
                headers = getattr(response, "headers", None)
                encoding = (headers.get("Content-Encoding") or "").lower() if headers is not None else ""
            break
        except HTTPError as exc:
            retryable = exc.code in (408, 429) or exc.code >= 500
            if not retryable or attempt >= len(waits):
                raise
            time_mod.sleep(waits[attempt])
        except (OSError, HTTPException):
            if attempt >= len(waits):
                raise
            time_mod.sleep(waits[attempt])

    if "gzip" in encoding or raw.startswith(b"\x1f\x8b"):
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError, zlib.error) as exc:
            raise ValueError(f"{code} 官方分红页面 gzip 解压失败：{exc}") from exc
    records = parse_etf_dividends(raw.decode("utf-8"))
    covered_through = max(exchange_cutoff(), required_day)
    _write_etf_dividend_cache(cache_path, code, covered_through, records)
    return records


def _etf_inferred_pair(raw, adjusted, prev, ex):
    if prev not in adjusted or ex not in adjusted:
        raise ValueError(f"ETF 缺少 {prev} 至 {ex} 的前复权收盘价")
    p0, p1 = (positive(raw[d], f"ETF {d} ") for d in (prev, ex))
    a0, a1 = (positive(adjusted[d], f"ETF 前复权 {d} ") for d in (prev, ex))
    amount = p0 - a0 * p1 / a1
    # 腾讯 ETF 前复权报价保留三位小数。因子区间重叠时，差异可由舍入解释。
    half_tick = ETF_TICK / 2
    if (a0 + half_tick) / p0 >= (a1 - half_tick) / p1:
        return None, (p0, a0, p1, a1)
    return amount.quantize(ETF_TICK, rounding=ROUND_HALF_UP), (p0, a0, p1, a1)


def etf_distributions(raw, adjusted, day):
    """相邻交易日复权因子的商可消除后续分红对两日的共同影响。"""
    days = sorted(d for d in raw if d <= day)
    for prev, ex in zip(days, days[1:]):
        if ex <= BASE:
            continue
        inferred, _ = _etf_inferred_pair(raw, adjusted, prev, ex)
        if inferred is not None:
            yield ex, inferred


def _compare_etf_distribution(etf, etf_bars, day, official_today, adjusted_cache=None):
    """仅用腾讯前复权倒推对照估值日当天一对相邻交易日，不一致或取数失败只打警告，不入账。"""
    days = sorted(d for d in etf_bars if d <= day)
    if len(days) < 2 or days[-1] != day:
        print(f"警告：ETF {etf} {day} 缺少相邻交易日不复权收盘价，跳过分红对照", file=sys.stderr)
        return
    prev = days[-2]
    try:
        if adjusted_cache is not None and etf in adjusted_cache:
            adjusted = adjusted_cache[etf]
        else:
            adjusted = {d: close for d, close, _ in tencent.daily(etf, adjusted=True)}
            if adjusted_cache is not None:
                adjusted_cache[etf] = adjusted
        inferred, (p0, a0, p1, a1) = _etf_inferred_pair(etf_bars, adjusted, prev, day)
    except (OSError, ValueError, ArithmeticError, RuntimeError, KeyError, TypeError) as exc:
        print(f"警告：ETF {etf} {day} 分红对照跳过（{exc}）", file=sys.stderr)
        return
    if (inferred is None) != (official_today is None):
        inferred_text = str(inferred) if inferred is not None else "无"
        official_text = str(official_today) if official_today is not None else "无"
        print(
            f"警告：ETF {etf} {day} 分红对照不一致："
            f"倒推={inferred_text}，官方={official_text}，"
            f"{prev} 不复权={p0} 前复权={a0}，{day} 不复权={p1} 前复权={a1}",
            file=sys.stderr,
        )


def equity_distributions(code, buy, day, *, dividend_cache=None):
    if dividend_cache is not None and code in dividend_cache:
        rows = dividend_cache[code]
    else:
        rows = score.dividend_rows(code)
        if dividend_cache is not None:
            dividend_cache[code] = rows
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


def apply_distributions(
    state,
    etf_bars,
    day,
    history,
    *,
    official_cache=None,
    adjusted_cache=None,
    dividend_cache=None,
    covered_day=None,
):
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
        for ex, per_share, bonus in equity_distributions(
            lot["code"], buy, day, dividend_cache=dividend_cache
        ):
            tax = number(dividend_tax_rate(date.fromisoformat(buy), date.fromisoformat(ex)))
            lot["shares"] += book(lot["code"], ex, per_share, lot["shares"], bonus, tax)

    etf = state["etf_code"]
    if official_cache is not None and etf in official_cache:
        official_rows = official_cache[etf]
    else:
        official_rows = official_etf_dividends(etf, covered_day=covered_day or day)
        if official_cache is not None:
            official_cache[etf] = official_rows

    official_by_day = defaultdict(Decimal)
    for ex, amount in official_rows:
        if BASE < ex <= day:
            official_by_day[ex] += amount
    for ex, amount in sorted(official_by_day.items()):
        book(etf, ex, amount, state["etf_shares"], 0, 0)
    _compare_etf_distribution(etf, etf_bars, day, official_by_day.get(day), adjusted_cache)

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
    lines.extend(["", "ETF 现金分红按天天基金公布的分红记录入账，除息日当天计入现金。",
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


def _clean_plan_decimal(value):
    return _trim_decimal(Decimal(str(round(float(value), 8))))


def _extract_stock_lots(state):
    """解析持仓股票批次，兼容单批次字段、内嵌 lots 列表及同代码多条目。"""
    lots_by_code = defaultdict(list)
    names_by_code = {}
    for item in state.get("holdings") or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        if not code:
            continue
        name = str(item.get("name") or "").strip()
        if name and code not in names_by_code:
            names_by_code[code] = name
        raw_lots = item.get("lots")
        default_buy = str(item.get("buy_date") or item.get("buy_day") or BASE).strip()[:10]
        if isinstance(raw_lots, list) and raw_lots:
            for sub in raw_lots:
                if not isinstance(sub, dict):
                    continue
                shares = int(sub.get("shares") or 0)
                if shares <= 0:
                    continue
                buy_raw = str(sub.get("buy_date") or sub.get("buy_day") or default_buy).strip()[:10]
                buy_iso = date.fromisoformat(buy_raw).isoformat()
                lots_by_code[code].append((shares, buy_iso))
        else:
            shares = int(item.get("shares") or 0)
            if shares <= 0:
                continue
            buy_iso = date.fromisoformat(default_buy).isoformat()
            lots_by_code[code].append((shares, buy_iso))
    active_lots = {code: lots for code, lots in lots_by_code.items() if lots}
    return active_lots, names_by_code


def _load_fallback_pending(pending_path, active_codes, stock_lots, is_eligible):
    fallback_by_code = defaultdict(list)
    if not pending_path.exists():
        return fallback_by_code
    try:
        raw = json.loads(pending_path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict) and isinstance(raw.get("pending_events"), list):
            items = raw["pending_events"]
        else:
            return fallback_by_code
    except (OSError, ValueError, TypeError) as exc:
        print(f"警告：读取既有待除息预告失败，忽略旧文件（{exc}）", file=sys.stderr)
        return fallback_by_code

    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            code = str(item.get("code") or "").strip()
            ex_date = date.fromisoformat(str(item.get("ex_date") or "").strip()).isoformat()
            if not code or code not in active_codes or not is_eligible(code, ex_date):
                continue
            if code in stock_lots and not any(ex_date > max(BASE, buy) for _, buy in stock_lots[code]):
                continue
            key = (code, ex_date)
            if key in seen:
                continue
            seen.add(key)
            record = {
                "code": code,
                "name": str(item.get("name") or code).strip() or code,
                "ex_date": ex_date,
                "cash_per_share": float(item.get("cash_per_share") or 0.0),
                "tax_rate": float(item.get("tax_rate") or 0.0),
                "net_cash": float(money(item.get("net_cash") or 0.0)),
                "extra_shares": int(item.get("extra_shares") or 0),
            }
            fallback_by_code[code].append(record)
        except (ValueError, TypeError, ArithmeticError):
            continue
    return fallback_by_code


def refresh_pending_dividends(
    paper,
    *,
    cutoff=None,
    official_cache=None,
    dividend_cache=None,
):
    """扫描有效持仓已披露除息日的未入账分红方案，幂等写入 pending_dividends.json。"""
    state = json.loads((paper / "holdings.json").read_bytes())
    _, nav_rows = read_nav(paper / "nav.csv")
    last_nav_date = max(nav_rows) if nav_rows else None
    history = read_events(paper / "events.jsonl")
    recorded = {(event["code"], event["ex_date"]) for event in history}
    effective_cutoff = (
        date.fromisoformat(cutoff).isoformat()
        if cutoff is not None
        else exchange_cutoff()
    )

    def is_eligible(code, ex_date):
        if ex_date <= BASE:
            return False
        if (code, ex_date) in recorded:
            return False
        if ex_date < effective_cutoff:
            return False
        if last_nav_date is not None and ex_date <= last_nav_date:
            return False
        return True

    stock_lots, stock_names = _extract_stock_lots(state)
    etf_code = str(state.get("etf_code") or "").strip()
    etf_shares = int(state.get("etf_shares") or 0)
    has_active_etf = bool(etf_code and etf_shares > 0)
    active_codes = set(stock_lots) | ({etf_code} if has_active_etf else set())

    pending_path = paper / PENDING_DIVIDENDS_FILE
    fallback_by_code = _load_fallback_pending(pending_path, active_codes, stock_lots, is_eligible)
    records = []

    for code, lots in stock_lots.items():
        name = stock_names.get(code) or code
        try:
            if dividend_cache is not None and code in dividend_cache:
                rows = dividend_cache[code]
            else:
                rows = score.dividend_rows(code)
                if dividend_cache is not None:
                    dividend_cache[code] = rows

            terms_by_day = defaultdict(set)
            for ex_raw, cash, bonus in score.ex_events(rows):
                try:
                    ex = date.fromisoformat(ex_raw).isoformat()
                except ValueError:
                    continue
                if is_eligible(code, ex):
                    terms_by_day[ex].add((_clean_plan_decimal(cash), _clean_plan_decimal(bonus)))

            unparsed_days = set()
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                ex_raw = (row.get("EX_DIVIDEND_DATE") or "")[:10]
                if len(ex_raw) != 10 or row.get("ASSIGN_PROGRESS") != "实施方案":
                    continue
                try:
                    ex = date.fromisoformat(ex_raw).isoformat()
                except ValueError:
                    continue
                if is_eligible(code, ex) and not score.plan_terms(row.get("IMPL_PLAN_PROFILE")):
                    print(
                        f"警告：{code} {ex} 的待除息分红方案无法解析：{row.get('IMPL_PLAN_PROFILE')!r}",
                        file=sys.stderr,
                    )
                    unparsed_days.add(ex)

            for ex, terms in sorted(terms_by_day.items()):
                eligible_lots = [(s, buy) for s, buy in lots if ex > max(BASE, buy)]
                if not eligible_lots:
                    continue
                per_share = sum((c for c, _ in terms), Decimal(0))
                bonus = sum((b for _, b in terms), Decimal(0))
                ex_date_obj = date.fromisoformat(ex)
                total_shares = sum(s for s, _ in eligible_lots)
                net_cash_raw = Decimal(0)
                weighted_tax = Decimal(0)
                extra_shares = 0
                for lot_shares, lot_buy in eligible_lots:
                    lot_tax = number(dividend_tax_rate(date.fromisoformat(lot_buy), ex_date_obj))
                    lot_s = Decimal(lot_shares)
                    net_cash_raw += lot_s * per_share * (Decimal(1) - lot_tax)
                    weighted_tax += lot_s * lot_tax
                    extra_shares += int(lot_s * bonus)
                avg_tax = weighted_tax / Decimal(total_shares)
                records.append({
                    "code": code,
                    "name": name,
                    "ex_date": ex,
                    "cash_per_share": float(_trim_decimal(per_share)),
                    "tax_rate": float(round(avg_tax, 6)),
                    "net_cash": float(money(net_cash_raw)),
                    "extra_shares": extra_shares,
                })

            if unparsed_days:
                for fb in fallback_by_code.get(code, []):
                    if fb["ex_date"] in unparsed_days and fb["ex_date"] not in terms_by_day:
                        records.append(fb)
        except (OSError, ValueError, ArithmeticError, RuntimeError, KeyError, TypeError, HTTPException) as exc:
            print(f"警告：获取 {code} 待除息分红失败，保留既有预告（{exc}）", file=sys.stderr)
            records.extend(fallback_by_code.get(code, []))

    if has_active_etf:
        try:
            if official_cache is not None and etf_code in official_cache:
                official_rows = official_cache[etf_code]
            else:
                official_rows = official_etf_dividends(etf_code, covered_day=effective_cutoff)
                if official_cache is not None:
                    official_cache[etf_code] = official_rows

            official_by_day = defaultdict(Decimal)
            for ex_raw, amount in official_rows:
                ex = date.fromisoformat(str(ex_raw)).isoformat()
                if is_eligible(etf_code, ex):
                    official_by_day[ex] += number(amount)

            for ex, amount in sorted(official_by_day.items()):
                records.append({
                    "code": etf_code,
                    "name": "红利 ETF",
                    "ex_date": ex,
                    "cash_per_share": float(_trim_decimal(amount)),
                    "tax_rate": 0.0,
                    "net_cash": float(money(Decimal(etf_shares) * amount)),
                    "extra_shares": 0,
                })
        except (OSError, ValueError, ArithmeticError, RuntimeError, KeyError, TypeError, HTTPException) as exc:
            print(f"警告：获取 ETF {etf_code} 待除息分红失败，保留既有预告（{exc}）", file=sys.stderr)
            records.extend(fallback_by_code.get(etf_code, []))

    records.sort(key=lambda item: (item["ex_date"], item["code"]))
    payload = dump(records).encode("utf-8")
    if not pending_path.exists() or pending_path.read_bytes() != payload:
        atomic_write(pending_path, payload)
    return records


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
    official_cache = {}
    adjusted_cache = {}
    dividend_cache = {}
    if rows:
        last_recorded = max(rows)
        pending = [d for d in trading_days if d > last_recorded]
        if not pending:
            refresh_pending_dividends(
                paper,
                cutoff=cutoff,
                official_cache=official_cache,
                dividend_cache=dividend_cache,
            )
            return last_recorded
    else:
        if not trading_days:
            raise ValueError("找不到建仓以来的交易日收盘价")
        pending = trading_days

    batch_covered_day = pending[-1]
    last_written = None
    for day in pending:
        try:
            last_written = update(
                paper, day, directory_fd, bars=bars,
                official_cache=official_cache, adjusted_cache=adjusted_cache,
                dividend_cache=dividend_cache,
                covered_day=batch_covered_day,
            )
        except (OSError, ValueError, ArithmeticError, RuntimeError, KeyError, TypeError) as exc:
            if last_written is not None:
                refresh_pending_dividends(
                    paper,
                    cutoff=cutoff,
                    official_cache=official_cache,
                    dividend_cache=dividend_cache,
                )
                raise PartialUpdateError(exc, last_written) from exc
            raise
    refresh_pending_dividends(
        paper,
        cutoff=cutoff,
        official_cache=official_cache,
        dividend_cache=dividend_cache,
    )
    return last_written


def update(
    paper,
    requested,
    directory_fd,
    *,
    bars=None,
    official_cache=None,
    adjusted_cache=None,
    dividend_cache=None,
    covered_day=None,
):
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

    etf_official_cache = official_cache if official_cache is not None else {}
    target_covered_day = covered_day or day
    if day != BASE:
        for code, prices in bars.items():
            close_on(prices, code, day)
        etf_code = state["etf_code"]
        if etf_code not in etf_official_cache:
            etf_official_cache[etf_code] = official_etf_dividends(
                etf_code, covered_day=target_covered_day
            )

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
    events = [] if day == BASE else apply_distributions(
        state, bars[state["etf_code"]], day, history,
        official_cache=etf_official_cache, adjusted_cache=adjusted_cache,
        dividend_cache=dividend_cache,
        covered_day=target_covered_day,
    )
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
    mode.add_argument("--refresh-pending", action="store_true", help="独立刷新待除息分红预告")
    args = parser.parse_args(argv)
    try:
        directory_fd = os.open(PAPER, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX)
            if args.backfill_bench300:
                print(backfill_bench300(PAPER, directory_fd))
            elif args.refresh_pending:
                journal = PAPER / ".paper-nav.pending"
                if journal.exists():
                    finish_update(journal, directory_fd)
                refresh_pending_dividends(PAPER)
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
