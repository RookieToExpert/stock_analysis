#!/usr/bin/env python3
"""从本地模拟盘持仓、净值与分红流水生成静态页数据 site/data.js。不联网。"""
import csv
from decimal import Decimal, ROUND_HALF_UP
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
PAPER_DIR = ROOT / "portfolio" / "paper"
HOLDINGS_PATH = PAPER_DIR / "holdings.json"
NAV_PATH = PAPER_DIR / "nav.csv"
EVENTS_PATH = PAPER_DIR / "events.jsonl"
PENDING_EVENTS_PATH = PAPER_DIR / "pending_events.jsonl"
OUT_PATH = ROOT / "site" / "data.js"
INITIAL_CAPITAL = 1_000_000.0
CENT = Decimal("0.01")

NAV_FLOAT_FIELDS = (
    "stock_value",
    "etf_value",
    "cash",
    "total",
    "nav",
    "h00922",
    "bench_nav",
    "excess",
)
OPTIONAL_NAV_FLOAT_FIELDS = ("h00300", "bench300_nav", "excess300")


def _money_float(value: Decimal) -> float:
    return float(value.quantize(CENT, rounding=ROUND_HALF_UP))


def load_holdings(path: Path) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    holdings = []
    for item in raw["holdings"]:
        holdings.append({
            "code": str(item["code"]),
            "name": str(item["name"]),
            "shares": int(item["shares"]),
            "cost": float(item["cost"]),
            "buy_date": str(item["buy_date"]),
        })
    return {
        "as_of": str(raw.get("as_of", "")),
        "cash": float(raw["cash"]),
        "etf": {
            "code": str(raw["etf_code"]),
            "name": str(raw["etf_name"]),
            "shares": int(raw["etf_shares"]),
            "cost": float(raw["etf_price"]),
        },
        "holdings": holdings,
    }


def load_nav(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if not row.get("date"):
                continue
            parsed = {"date": str(row["date"]).strip()}
            for key in NAV_FLOAT_FIELDS:
                parsed[key] = float(row[key])
            for key in OPTIONAL_NAV_FLOAT_FIELDS:
                value = row.get(key)
                parsed[key] = float(value) if value and value.strip() else None
            rows.append(parsed)
    rows.sort(key=lambda r: r["date"])
    return rows


def load_events(path: Path, name_map: dict[str, str], etf_code: str) -> list[dict]:
    if not path.exists():
        return []
    events = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        item = json.loads(line)
        code = str(item["code"]).strip()
        if code == etf_code:
            name = "红利 ETF"
        else:
            name = name_map.get(code, code)
        events.append({
            "code": code,
            "name": name,
            "ex_date": str(item["ex_date"]).strip(),
            "booked_on": str(item["booked_on"]).strip(),
            "cash_per_share": float(item["cash_per_share"]),
            "tax_rate": float(item["tax_rate"]),
            "net_cash": float(item["net_cash"]),
            "extra_shares": int(item["extra_shares"]),
        })
    return events


def load_pending_events(
    path: Path,
    name_map: dict[str, str],
    etf_code: str,
    booked_keys: set[tuple[str, str]],
) -> list[dict]:
    if not path.exists():
        return []
    pending = []
    seen: set[tuple[str, str]] = set()
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        item = json.loads(line)
        code = str(item["code"]).strip()
        ex_date = str(item["ex_date"]).strip()
        key = (code, ex_date)
        if not code or not ex_date or key in booked_keys or key in seen:
            continue
        seen.add(key)
        if code == etf_code:
            name = "红利 ETF"
        else:
            name = name_map.get(code) or str(item.get("name") or code)
        pending.append({
            "code": code,
            "name": name,
            "ex_date": ex_date,
            "cash_per_share": float(item.get("cash_per_share", 0.0)),
            "tax_rate": float(item.get("tax_rate", 0.0)),
            "net_cash": float(item.get("net_cash", 0.0)),
            "extra_shares": int(item.get("extra_shares", 0)),
        })
    return pending


def build_payload(
    holdings_path: Path = HOLDINGS_PATH,
    nav_path: Path = NAV_PATH,
    events_path: Path = EVENTS_PATH,
    pending_events_path: Path | None = None,
) -> dict:
    h = load_holdings(holdings_path)
    nav_rows = load_nav(nav_path)
    etf_code = h["etf"]["code"]
    name_map = {item["code"]: item["name"] for item in h["holdings"]}
    events = load_events(events_path, name_map, etf_code)
    booked_keys = {(ev["code"], ev["ex_date"]) for ev in events}
    resolved_pending_path = (
        pending_events_path
        if pending_events_path is not None
        else holdings_path.parent / "pending_events.jsonl"
    )
    pending_events = load_pending_events(
        resolved_pending_path, name_map, etf_code, booked_keys
    )

    extra_shares_by_code: dict[str, int] = {}
    dividends_cash_by_code: dict[str, Decimal] = {}
    for ev in events:
        code = ev["code"]
        extra_shares_by_code[code] = extra_shares_by_code.get(code, 0) + ev["extra_shares"]
        dividends_cash_by_code[code] = (
            dividends_cash_by_code.get(code, Decimal("0")) + Decimal(str(ev["net_cash"]))
        )

    for item in h["holdings"]:
        code = item["code"]
        item["initial_shares"] = item["shares"] - extra_shares_by_code.get(code, 0)
        item["dividends_cash"] = _money_float(dividends_cash_by_code.get(code, Decimal("0")))

    h["etf"]["initial_shares"] = h["etf"]["shares"] - extra_shares_by_code.get(etf_code, 0)
    h["etf"]["dividends_cash"] = _money_float(dividends_cash_by_code.get(etf_code, Decimal("0")))

    latest_nav = nav_rows[-1] if nav_rows else None
    inception_date = nav_rows[0]["date"] if nav_rows else h["as_of"]
    return {
        "as_of": h["as_of"],
        "inception_date": inception_date,
        "initial_capital": INITIAL_CAPITAL,
        "cash": h["cash"],
        "etf": h["etf"],
        "holdings": h["holdings"],
        "nav": nav_rows,
        "events": events,
        "pending_events": pending_events,
        "latest_nav": latest_nav,
    }


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def main() -> int:
    payload = build_payload()
    content = (
        "// Generated by site/build_data.py from portfolio/paper/holdings.json, nav.csv, and events.jsonl.\n"
        "// Do not edit manually.\n"
        f"window.PAPER = {json.dumps(payload, ensure_ascii=False, indent=2)};\n"
    )
    atomic_write(OUT_PATH, content)
    return 0


if __name__ == "__main__":
    sys.exit(main())
