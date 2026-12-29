#!/usr/bin/env python3
"""从本地模拟盘持仓、净值与分红流水生成静态页数据 site/data.js。不联网。"""
import argparse
import csv
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
PAPER_DIR = ROOT / "portfolio" / "paper"
HOLDINGS_PATH = PAPER_DIR / "holdings.json"
NAV_PATH = PAPER_DIR / "nav.csv"
EVENTS_PATH = PAPER_DIR / "events.jsonl"
PENDING_DIVIDENDS_PATH = PAPER_DIR / "pending_dividends.json"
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
        entry = {
            "code": str(item["code"]),
            "name": str(item["name"]),
            "shares": int(item["shares"]),
            "cost": float(item["cost"]),
            "buy_date": str(item["buy_date"]),
        }
        if item.get("cost_amount") is not None:
            entry["cost_amount"] = _money_float(Decimal(str(item["cost_amount"])))
        holdings.append(entry)
    etf_cost_raw = raw.get("etf_cost") if raw.get("etf_cost") is not None else raw["etf_price"]
    etf = {
        "code": str(raw["etf_code"]),
        "name": str(raw["etf_name"]),
        "shares": int(raw["etf_shares"]),
        "cost": float(etf_cost_raw),
    }
    if raw.get("etf_cost_amount") is not None:
        etf["cost_amount"] = _money_float(Decimal(str(raw["etf_cost_amount"])))
    return {
        "as_of": str(raw.get("as_of", "")),
        "cash": float(raw["cash"]),
        "etf": etf,
        "holdings": holdings,
    }


def load_trade_names(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    names: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        item = json.loads(line)
        code = str(item.get("code") or "").strip()
        name = str(item.get("name") or "").strip()
        if code and name:
            names[code] = name
    return names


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
        explicit_name = str(item.get("name") or "").strip()
        if code == etf_code:
            name = "红利 ETF"
        elif explicit_name:
            name = explicit_name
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


def _parse_pending_items(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".jsonl":
        items = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError(f"{path.name} 每行必须是 JSON 对象")
            items.append(item)
        return items

    raw = json.loads(text)
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict) and isinstance(raw.get("pending_events"), list):
        items = raw["pending_events"]
    else:
        raise ValueError(f"{path.name} 必须是 JSON 数组或包含 pending_events 数组的对象")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError(f"{path.name} 中的每条待除息记录必须是 JSON 对象")
    return items


def load_pending_events(
    path: Path | list[Path],
    name_map: dict[str, str],
    etf_code: str,
    booked_keys: set[tuple[str, str]] | None = None,
) -> list[dict]:
    paths = [path] if isinstance(path, Path) else list(path)
    booked = booked_keys or set()
    pending = []
    seen: set[tuple[str, str]] = set()
    for candidate in paths:
        if not candidate.exists():
            continue
        for item in _parse_pending_items(candidate):
            code = str(item.get("code") or "").strip()
            ex_raw = str(item.get("ex_date") or "").strip()
            if not code or not ex_raw:
                raise ValueError(f"{candidate.name} 待除息记录缺少 code 或 ex_date")
            ex_date = date.fromisoformat(ex_raw).isoformat()
            key = (code, ex_date)
            if key in booked or key in seen:
                continue
            seen.add(key)
            explicit_name = str(item.get("name") or "").strip()
            if explicit_name:
                name = explicit_name
            elif code == etf_code:
                name = "红利 ETF"
            else:
                name = name_map.get(code, code)
            record = {
                "code": code,
                "name": name,
                "ex_date": ex_date,
                "cash_per_share": float(item["cash_per_share"]) if item.get("cash_per_share") is not None else 0.0,
                "tax_rate": float(item["tax_rate"]) if item.get("tax_rate") is not None else 0.0,
                "net_cash": float(item["net_cash"]) if item.get("net_cash") is not None else 0.0,
                "extra_shares": int(item["extra_shares"]) if item.get("extra_shares") is not None else 0,
            }
            for extra_key in sorted(item):
                if extra_key in record:
                    continue
                extra_val = item[extra_key]
                if extra_val is None or isinstance(extra_val, (str, int, float, bool)):
                    record[extra_key] = extra_val
            pending.append(record)
    pending.sort(key=lambda ev: (ev["ex_date"], ev["code"]))
    return pending


def build_payload(
    holdings_path: Path = HOLDINGS_PATH,
    nav_path: Path = NAV_PATH,
    events_path: Path = EVENTS_PATH,
    pending_path: Path | None = None,
    *,
    pending_events_path: Path | None = None,
) -> dict:
    h = load_holdings(holdings_path)
    nav_rows = load_nav(nav_path)
    etf_code = h["etf"]["code"]
    name_map = load_trade_names(holdings_path.parent / "trades.jsonl")
    name_map.update({item["code"]: item["name"] for item in h["holdings"]})
    events = load_events(events_path, name_map, etf_code)
    booked_keys = {(ev["code"], ev["ex_date"]) for ev in events}
    if pending_path is not None:
        pending_sources: Path | list[Path] = pending_path
    elif pending_events_path is not None:
        pending_sources = pending_events_path
    else:
        pending_sources = [
            holdings_path.parent / "pending_dividends.json",
            holdings_path.parent / "pending_events.jsonl",
        ]
    pending_events = load_pending_events(
        pending_sources, name_map, etf_code, booked_keys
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
        if "cost_amount" not in item:
            item["cost_amount"] = _money_float(
                Decimal(str(item["cost"])) * Decimal(item["initial_shares"])
            )

    h["etf"]["initial_shares"] = h["etf"]["shares"] - extra_shares_by_code.get(etf_code, 0)
    h["etf"]["dividends_cash"] = _money_float(dividends_cash_by_code.get(etf_code, Decimal("0")))
    if "cost_amount" not in h["etf"]:
        h["etf"]["cost_amount"] = _money_float(
            Decimal(str(h["etf"]["cost"])) * Decimal(h["etf"]["initial_shares"])
        )

    latest_nav = nav_rows[-1] if nav_rows else None
    inception_date = nav_rows[0]["date"] if nav_rows else h["as_of"]
    business_payload = {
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
    canonical = json.dumps(
        business_payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    content_hash = hashlib.sha256(canonical).hexdigest()
    return {
        **business_payload,
        "content_hash": content_hash,
    }


def render_data_js(payload: dict) -> str:
    return (
        "// Generated by site/build_data.py from portfolio/paper/holdings.json, nav.csv, and events.jsonl.\n"
        "// Do not edit manually.\n"
        f"window.PAPER = {json.dumps(payload, ensure_ascii=False, indent=2)};\n"
    )


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="只读校验 site/data.js 是否与本地账本一致，不一致时非零退出且不写盘。",
    )
    args = parser.parse_args(argv)
    expected = render_data_js(build_payload())
    if args.check:
        if not OUT_PATH.exists():
            print(f"{OUT_PATH} 不存在，请运行 python3 -I site/build_data.py 生成。", file=sys.stderr)
            return 1
        actual = OUT_PATH.read_text(encoding="utf-8")
        if actual != expected:
            print(
                f"{OUT_PATH} 与本地账本不一致，请运行 python3 -I site/build_data.py 重新生成。",
                file=sys.stderr,
            )
            return 1
        return 0
    atomic_write(OUT_PATH, expected)
    return 0


if __name__ == "__main__":
    sys.exit(main())
