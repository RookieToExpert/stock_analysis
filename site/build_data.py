#!/usr/bin/env python3
"""从本地模拟盘持仓、净值与分红流水生成静态页数据 site/data.js。不联网。"""
import argparse
import csv
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
PAPER_DIR = ROOT / "portfolio" / "paper"
RESULTS_DIR = ROOT / "results"
HOLDINGS_PATH = PAPER_DIR / "holdings.json"
NAV_PATH = PAPER_DIR / "nav.csv"
EVENTS_PATH = PAPER_DIR / "events.jsonl"
PENDING_DIVIDENDS_PATH = PAPER_DIR / "pending_dividends.json"
PENDING_EVENTS_PATH = PAPER_DIR / "pending_events.jsonl"
OUT_PATH = ROOT / "site" / "data.js"
INITIAL_CAPITAL = 1_000_000.0
CENT = Decimal("0.01")
INDUSTRY_CODE_RE = re.compile(r"^([A-Z]\d{2})\s*(.+)$")
DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:-|$)")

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


def normalize_industry(raw_value: str | None) -> tuple[str, str, str]:
    text = str(raw_value or "").strip()
    if not text or text == "未知":
        return ("未分类", "", "")
    m = INDUSTRY_CODE_RE.match(text)
    if m:
        code = m.group(1)
        name = m.group(2).strip()
        if not name or name == "未知":
            return ("未分类", "", "")
        return (name, code, text)
    return (text, "", text)


def _has_tracked_industry_source(result_dir: Path) -> bool:
    return (result_dir / "list.csv").is_file() or (result_dir / "raw.jsonl.gz").is_file()


def resolve_result_dir(
    results_dir: Path,
    as_of: str = "",
    source_result: str | None = None,
) -> Path | None:
    if not results_dir or not results_dir.exists() or not results_dir.is_dir():
        return None
    results_root = results_dir.resolve()

    if source_result is not None and str(source_result).strip():
        rel = str(source_result).strip()
        if rel.startswith("results/"):
            rel = rel[len("results/"):]
        candidate = (results_root / rel).resolve()
        if not candidate.is_relative_to(results_root) or candidate == results_root:
            raise ValueError(f"source_result 路径非法（超出 results 目录边界）: {source_result}")
        if candidate.is_dir() and _has_tracked_industry_source(candidate):
            return candidate
        return None

    subdirs = [p for p in results_root.iterdir() if p.is_dir()]
    as_of_clean = str(as_of or "").strip()
    if as_of_clean:
        matched = [
            p for p in subdirs
            if (p.name == as_of_clean or p.name.startswith(as_of_clean + "-"))
            and _has_tracked_industry_source(p)
        ]
        if matched:
            return sorted(matched, key=lambda p: p.name)[-1]

    with_list = [p for p in subdirs if (p / "list.csv").is_file()]
    if with_list:
        return sorted(with_list, key=lambda p: p.name)[-1]

    with_dated_gz = [
        p for p in subdirs
        if DATE_PREFIX_RE.match(p.name) and (p / "raw.jsonl.gz").is_file()
    ]
    if with_dated_gz:
        return sorted(with_dated_gz, key=lambda p: p.name)[-1]

    return None


def load_industry_map(
    result_dir: Path | None,
    target_codes: set[str],
) -> dict[str, tuple[str, str, str]]:
    if not result_dir or not target_codes:
        return {}
    remaining = {str(c).strip() for c in target_codes if str(c).strip()}
    if not remaining:
        return {}
    mapping: dict[str, tuple[str, str, str]] = {}

    list_csv = result_dir / "list.csv"
    if list_csv.is_file():
        with list_csv.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                code = str(row.get("code") or "").strip()
                if code not in remaining:
                    continue
                norm = normalize_industry(row.get("industry"))
                if norm[0] != "未分类":
                    mapping[code] = norm
                    remaining.discard(code)
                    if not remaining:
                        return mapping

    raw_gz = result_dir / "raw.jsonl.gz"
    if remaining and raw_gz.is_file():
        with gzip.open(raw_gz, "rt", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                code = str(obj.get("code") or "").strip()
                if code not in remaining:
                    continue
                norm = normalize_industry(obj.get("industry"))
                if norm[0] != "未分类":
                    mapping[code] = norm
                remaining.discard(code)
                if not remaining:
                    break

    return mapping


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
            entry["_explicit_cost_amount"] = Decimal(str(item["cost_amount"]))
        holdings.append(entry)
    etf = {
        "code": str(raw["etf_code"]),
        "name": str(raw["etf_name"]),
        "shares": int(raw["etf_shares"]),
        "cost": float(raw["etf_price"]),
    }
    raw_etf_cost_amount = raw.get("etf_cost_amount")
    if raw_etf_cost_amount is None and isinstance(raw.get("etf"), dict):
        raw_etf_cost_amount = raw["etf"].get("cost_amount")
    if raw_etf_cost_amount is not None:
        etf["_explicit_cost_amount"] = Decimal(str(raw_etf_cost_amount))
    source_result = raw.get("source_result")
    return {
        "as_of": str(raw.get("as_of", "")),
        "source_result": str(source_result).strip() if source_result is not None else "",
        "cash": float(raw["cash"]),
        "etf": etf,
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
    results_dir: Path | None = None,
) -> dict:
    h = load_holdings(holdings_path)
    nav_rows = load_nav(nav_path)
    etf_code = h["etf"]["code"]
    name_map = {item["code"]: item["name"] for item in h["holdings"]}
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

    effective_results_dir = RESULTS_DIR if results_dir is None else results_dir
    result_dir = resolve_result_dir(
        effective_results_dir,
        as_of=h["as_of"],
        source_result=h.get("source_result") or None,
    )
    target_codes = {item["code"] for item in h["holdings"]}
    industry_map = load_industry_map(result_dir, target_codes)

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
        explicit_ca = item.pop("_explicit_cost_amount", None)
        if explicit_ca is not None:
            item["cost_amount"] = _money_float(explicit_ca)
        elif item["initial_shares"] > 0 and item["cost"] > 0:
            item["cost_amount"] = _money_float(Decimal(str(item["cost"])) * Decimal(item["initial_shares"]))
        else:
            item["cost_amount"] = 0.0
        ind_name, ind_code, ind_raw = industry_map.get(code, ("未分类", "", ""))
        item["industry"] = ind_name
        item["industry_code"] = ind_code
        item["industry_raw"] = ind_raw

    h["etf"]["initial_shares"] = h["etf"]["shares"] - extra_shares_by_code.get(etf_code, 0)
    h["etf"]["dividends_cash"] = _money_float(dividends_cash_by_code.get(etf_code, Decimal("0")))
    explicit_etf_ca = h["etf"].pop("_explicit_cost_amount", None)
    if explicit_etf_ca is not None:
        h["etf"]["cost_amount"] = _money_float(explicit_etf_ca)
    elif h["etf"]["initial_shares"] > 0 and h["etf"]["cost"] > 0:
        h["etf"]["cost_amount"] = _money_float(
            Decimal(str(h["etf"]["cost"])) * Decimal(h["etf"]["initial_shares"])
        )
    else:
        h["etf"]["cost_amount"] = 0.0
    h["etf"]["industry"] = "红利 ETF"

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
