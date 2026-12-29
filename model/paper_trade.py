#!/usr/bin/env python3
"""模拟盘离线调仓成交落账工具（不联网）。

支持两种输入模式：
  1. --orders <orders.json>：按显式成交指令 JSON 落账；
  2. --from-result <results/dir> --date YYYY-MM-DD：复用 rebalance.py 生成调仓成交单并落账。

统一按 Decimal + ROUND_HALF_UP 计算佣金（万2.5最低5元）、滑点（0.05%）与卖出印花税，
按 FIFO 扣减批次成本、追加新买批次，并复用 paper_nav.py 的目录锁与事务日志原子更新
trades.jsonl 与 holdings.json。
"""
import argparse
import copy
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import fcntl
import json
import os
from pathlib import Path
import sys

MODEL_DIR = Path(__file__).resolve().parent
if str(MODEL_DIR) not in sys.path:
    sys.path.insert(0, str(MODEL_DIR))

import backtest
import paper_nav
import rebalance

COMMISSION_RATE = Decimal("0.00025")
MIN_COMMISSION = Decimal("5.00")
SLIPPAGE_RATE = Decimal("0.0005")
COST_TICK = Decimal("0.0001")
LOT = 100


def _parse_iso_date(value, label="交易日期"):
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"缺少{label}")
    return date.fromisoformat(text).isoformat()


def _unit_cost(cost_amount, shares):
    if shares <= 0:
        return 0.0
    return float((paper_nav.money(cost_amount) / Decimal(shares)).quantize(COST_TICK, rounding=ROUND_HALF_UP))


def calc_trade_record(
    *,
    trade_date,
    code,
    name,
    asset_type,
    action,
    shares,
    price,
    source_result="",
):
    """按统一费用口径计算单笔成交记录。"""
    day_str = _parse_iso_date(trade_date)
    day_obj = date.fromisoformat(day_str)
    code_str = rebalance.norm_code(code)
    if not code_str:
        raise ValueError("成交记录缺少标的代码")
    if asset_type not in ("stock", "etf"):
        raise ValueError(f"{code_str} 的 asset_type 无效: {asset_type!r}")
    if action not in ("buy", "sell"):
        raise ValueError(f"{code_str} 的 action 无效: {action!r}")
    if isinstance(shares, bool) or not isinstance(shares, int) or shares <= 0:
        raise ValueError(f"{code_str} 的成交份额必须为正整数: {shares!r}")
    px = paper_nav.positive(price, f"{code_str} 成交参考价")

    gross = paper_nav.money(px * Decimal(shares))
    commission = paper_nav.money(max(gross * COMMISSION_RATE, MIN_COMMISSION))
    slippage = paper_nav.money(gross * SLIPPAGE_RATE)
    if asset_type == "stock" and action == "sell":
        stamp_tax = paper_nav.money(gross * paper_nav.number(backtest.stamp_rate(day_obj)))
    else:
        stamp_tax = Decimal("0.00")

    if action == "buy":
        net = paper_nav.money(gross + commission + slippage)
    else:
        net = paper_nav.money(gross - commission - slippage - stamp_tax)

    return {
        "date": day_str,
        "code": code_str,
        "name": str(name or code_str).strip() or code_str,
        "asset_type": asset_type,
        "action": action,
        "shares": shares,
        "price": float(px),
        "gross_amount": float(gross),
        "commission": float(commission),
        "slippage": float(slippage),
        "stamp_tax": float(stamp_tax),
        "net_amount": float(net),
        "source_result": str(source_result or ""),
    }


def normalize_state(raw_state):
    """将 holdings.json 归一化为含多批次与精确 cost_amount 的结构（不修改入参）。"""
    state = copy.deepcopy(raw_state)
    as_of = str(state.get("as_of") or paper_nav.BASE)
    etf_code = str(state.get("etf_code") or "515080")
    etf_name = str(state.get("etf_name") or "中证红利ETF")
    etf_shares = int(state.get("etf_shares") or 0)
    etf_price = float(state.get("etf_price") or 0.0)

    if isinstance(state.get("etf_lots"), list):
        etf_lots = [
            {
                "buy_date": str(lot["buy_date"]),
                "shares": int(lot["shares"]),
                "cost_amount": float(paper_nav.money(lot["cost_amount"])),
            }
            for lot in state["etf_lots"]
            if int(lot["shares"]) > 0
        ]
    elif etf_shares > 0:
        if state.get("etf_cost_amount") is not None:
            etf_cost_amt = paper_nav.money(state["etf_cost_amount"])
        else:
            ref_unit = state.get("etf_cost") if state.get("etf_cost") is not None else etf_price
            etf_cost_amt = paper_nav.money(paper_nav.number(ref_unit) * Decimal(etf_shares))
        etf_lots = [{
            "buy_date": str(state.get("etf_buy_date") or as_of),
            "shares": etf_shares,
            "cost_amount": float(etf_cost_amt),
        }]
    else:
        etf_lots = []

    etf_shares_sum = sum(lot["shares"] for lot in etf_lots)
    etf_cost_amt_sum = paper_nav.money(
        sum((paper_nav.number(lot["cost_amount"]) for lot in etf_lots), Decimal(0))
    ) if etf_shares_sum > 0 else Decimal("0.00")

    state["etf_code"] = etf_code
    state["etf_name"] = etf_name
    state["etf_shares"] = etf_shares_sum
    state["etf_price"] = etf_price
    state["etf_cost_amount"] = float(etf_cost_amt_sum)
    state["etf_cost"] = _unit_cost(etf_cost_amt_sum, etf_shares_sum)
    state["etf_buy_date"] = min(lot["buy_date"] for lot in etf_lots) if etf_lots else ""
    state["etf_lots"] = etf_lots

    norm_holdings = []
    for item in state.get("holdings") or []:
        shares = int(item.get("shares") or 0)
        if isinstance(item.get("lots"), list):
            lots = [
                {
                    "buy_date": str(lot["buy_date"]),
                    "shares": int(lot["shares"]),
                    "cost_amount": float(paper_nav.money(lot["cost_amount"])),
                }
                for lot in item["lots"]
                if int(lot["shares"]) > 0
            ]
        elif shares > 0:
            if item.get("cost_amount") is not None:
                cost_amt = paper_nav.money(item["cost_amount"])
            else:
                cost_amt = paper_nav.money(paper_nav.number(item["cost"]) * Decimal(shares))
            lots = [{
                "buy_date": str(item.get("buy_date") or as_of),
                "shares": shares,
                "cost_amount": float(cost_amt),
            }]
        else:
            lots = []
        if not lots:
            continue
        total_shares = sum(lot["shares"] for lot in lots)
        total_cost = paper_nav.money(sum((paper_nav.number(lot["cost_amount"]) for lot in lots), Decimal(0)))
        entry = dict(item)
        entry["code"] = rebalance.norm_code(item["code"])
        entry["name"] = str(item.get("name") or entry["code"])
        entry["shares"] = total_shares
        entry["cost_amount"] = float(total_cost)
        entry["cost"] = _unit_cost(total_cost, total_shares) if item.get("cost") is None else float(item["cost"])
        entry["buy_date"] = min(lot["buy_date"] for lot in lots)
        entry["missed_main_count"] = int(item.get("missed_main_count") or 0)
        entry["lots"] = lots
        norm_holdings.append(entry)

    state["holdings"] = norm_holdings
    state["cash"] = float(paper_nav.money(state.get("cash") or 0))
    return state


def apply_trades(
    raw_state,
    orders,
    *,
    trade_date,
    existing_trades=(),
    source_result=None,
    result_dir=None,
    include_recent=False,
):
    """校验并应用一批成交单，返回 (new_state, trade_records, summary)。"""
    day_str = _parse_iso_date(trade_date)
    if day_str < paper_nav.BASE:
        raise ValueError(f"交易日期 {day_str} 早于建仓日 {paper_nav.BASE}")
    if existing_trades:
        latest_existing = max(str(tr["date"]) for tr in existing_trades)
        if day_str < latest_existing:
            raise ValueError(f"交易日期 {day_str} 早于已有最新交易日 {latest_existing}")

    state = normalize_state(raw_state)
    etf_code = state["etf_code"]
    etf_name = state["etf_name"]
    pre_existing_codes = {h["code"] for h in state["holdings"]}
    old_missed = {h["code"]: int(h.get("missed_main_count") or 0) for h in state["holdings"]}

    resolved_source = source_result
    eligible_codes = None
    if result_dir is not None:
        main_rows, _, meta = rebalance.load_result_dir(result_dir)
        if not resolved_source:
            resolved_source = meta["result_name"]
        cands = main_rows if include_recent else [r for r in main_rows if not r.get("近期状态")]
        eligible_codes = {r["code"] for r in cands}

    cash = paper_nav.money(state["cash"])
    holdings_by_code = {h["code"]: h for h in state["holdings"]}
    holdings_order = [h["code"] for h in state["holdings"]]
    etf_lots = list(state["etf_lots"])
    etf_price = state["etf_price"]

    trade_records = []
    for raw_order in orders:
        if not isinstance(raw_order, dict):
            raise ValueError(f"成交指令必须是对象: {raw_order!r}")
        order_date = _parse_iso_date(raw_order.get("date") or day_str)
        if order_date != day_str:
            raise ValueError(f"单笔成交日期 {order_date} 与批次日期 {day_str} 不一致")
        code = rebalance.norm_code(raw_order.get("code"))
        asset_type = raw_order.get("asset_type") or ("etf" if code == etf_code else "stock")
        action = str(raw_order.get("action") or "").strip().lower()
        shares = raw_order.get("shares")
        price = raw_order.get("price")
        default_name = etf_name if asset_type == "etf" else (
            holdings_by_code[code]["name"] if code in holdings_by_code else code
        )
        name = str(raw_order.get("name") or default_name).strip() or default_name
        order_source = raw_order.get("source_result") if raw_order.get("source_result") is not None else (resolved_source or "")

        rec = calc_trade_record(
            trade_date=day_str,
            code=code,
            name=name,
            asset_type=asset_type,
            action=action,
            shares=shares,
            price=price,
            source_result=order_source,
        )
        net = paper_nav.money(rec["net_amount"])

        if asset_type == "etf":
            if code != etf_code:
                raise ValueError(f"ETF 代码 {code} 与持仓配置的 {etf_code} 不一致")
            if action == "buy":
                cash = paper_nav.money(cash - net)
                if cash < Decimal("0.00"):
                    raise ValueError(f"买入 ETF {code} 后现金为负 ({cash:.2f})")
                etf_lots.append({
                    "buy_date": day_str,
                    "shares": rec["shares"],
                    "cost_amount": float(net),
                })
                etf_price = rec["price"]
            else:
                etf_lots = paper_nav._fifo_deduct_lots(etf_lots, rec["shares"], f"ETF {code}")
                cash = paper_nav.money(cash + net)
                etf_price = rec["price"]
        else:
            if action == "buy":
                cash = paper_nav.money(cash - net)
                if cash < Decimal("0.00"):
                    raise ValueError(f"买入股票 {code}({name}) 后现金为负 ({cash:.2f})")
                new_lot = {
                    "buy_date": day_str,
                    "shares": rec["shares"],
                    "cost_amount": float(net),
                }
                if code in holdings_by_code:
                    entry = holdings_by_code[code]
                    entry["name"] = name
                    entry["lots"].append(new_lot)
                else:
                    entry = {
                        "code": code,
                        "name": name,
                        "shares": 0,
                        "cost": 0.0,
                        "cost_amount": 0.0,
                        "buy_date": day_str,
                        "missed_main_count": 0,
                        "lots": [new_lot],
                    }
                    holdings_by_code[code] = entry
                    holdings_order.append(code)
            else:
                if code not in holdings_by_code:
                    raise ValueError(f"股票 {code}({name}) 当前无持仓，无法卖出")
                entry = holdings_by_code[code]
                entry["lots"] = paper_nav._fifo_deduct_lots(entry["lots"], rec["shares"], f"股票 {code}")
                cash = paper_nav.money(cash + net)
                if not entry["lots"]:
                    del holdings_by_code[code]
                    holdings_order.remove(code)

        trade_records.append(rec)

    final_holdings = []
    for code in holdings_order:
        entry = holdings_by_code[code]
        lots = entry["lots"]
        total_shares = sum(int(lot["shares"]) for lot in lots)
        if total_shares <= 0:
            continue
        total_cost = paper_nav.money(sum((paper_nav.number(lot["cost_amount"]) for lot in lots), Decimal(0)))
        entry["shares"] = total_shares
        entry["cost_amount"] = float(total_cost)
        entry["cost"] = _unit_cost(total_cost, total_shares)
        entry["buy_date"] = min(lot["buy_date"] for lot in lots)
        if eligible_codes is not None:
            if code not in pre_existing_codes:
                entry["missed_main_count"] = 0
            elif code in eligible_codes:
                entry["missed_main_count"] = 0
            else:
                entry["missed_main_count"] = old_missed.get(code, 0) + 1
        final_holdings.append(entry)

    etf_shares = sum(int(lot["shares"]) for lot in etf_lots)
    if etf_shares > 0:
        etf_cost_amount = paper_nav.money(sum((paper_nav.number(lot["cost_amount"]) for lot in etf_lots), Decimal(0)))
        etf_cost = _unit_cost(etf_cost_amount, etf_shares)
        etf_buy_date = min(lot["buy_date"] for lot in etf_lots)
    else:
        etf_cost_amount = Decimal("0.00")
        etf_cost = 0.0
        etf_buy_date = ""

    state["as_of"] = day_str
    if resolved_source:
        state["source_result"] = resolved_source
    state["cash"] = float(cash)
    state["etf_shares"] = etf_shares
    state["etf_price"] = float(etf_price)
    state["etf_cost"] = etf_cost
    state["etf_cost_amount"] = float(etf_cost_amount)
    state["etf_buy_date"] = etf_buy_date
    state["etf_lots"] = etf_lots
    state["holdings"] = final_holdings

    summary = {
        "date": day_str,
        "source_result": state.get("source_result", ""),
        "trade_count": len(trade_records),
        "buy_count": sum(1 for r in trade_records if r["action"] == "buy"),
        "sell_count": sum(1 for r in trade_records if r["action"] == "sell"),
        "cash_before": float(paper_nav.money(raw_state.get("cash") or 0)),
        "cash_after": float(cash),
        "holdings_count": len(final_holdings),
        "etf_shares": etf_shares,
    }
    return state, trade_records, summary


def orders_from_result(
    raw_state,
    result_dir,
    *,
    trade_date,
    etf_price=None,
    include_recent=False,
):
    """复用 rebalance.py 生成调仓成交单（先全卖后全买，并对 ETF 买单做含费滑点现金保护）。"""
    day_str = _parse_iso_date(trade_date)
    main_rows, all_by_code, meta = rebalance.load_result_dir(result_dir)
    holdings_for_plan = {
        "as_of": raw_state.get("as_of"),
        "cash": float(raw_state.get("cash") or 0.0),
        "etf_code": str(raw_state.get("etf_code") or "515080"),
        "etf_name": str(raw_state.get("etf_name") or "中证红利ETF"),
        "etf_shares": int(raw_state.get("etf_shares") or 0),
        "etf_price": etf_price if etf_price is not None else raw_state.get("etf_price"),
        "holdings": [
            {
                "code": rebalance.norm_code(h["code"]),
                "name": str(h.get("name") or h["code"]),
                "shares": int(h["shares"]),
                "cost": float(h["cost"]),
                "buy_date": h.get("buy_date"),
                "missed_main_count": int(h.get("missed_main_count") or 0),
            }
            for h in raw_state.get("holdings") or []
            if int(h.get("shares") or 0) > 0
        ],
    }
    plan = rebalance.build_rebalance_plan(
        main_rows,
        all_by_code,
        holdings_for_plan,
        etf_price=etf_price,
        include_recent=include_recent,
    )

    source_name = meta["result_name"]
    orders = []
    # 1. 先全部卖出股票（清仓与超上限减仓）
    for s in plan["sells"]:
        orders.append({
            "date": day_str,
            "code": s["code"],
            "name": s["name"],
            "asset_type": "stock",
            "action": "sell",
            "shares": int(s["sell_shares"]),
            "price": float(s["ref_price"]),
            "source_result": source_name,
        })

    # 2. 若需卖出 ETF，在买入股票前先卖出以最大化盘中可用现金
    etf = plan["etf"]
    if etf["action"] == "卖出" and etf["trade_shares"]:
        orders.append({
            "date": day_str,
            "code": etf["code"],
            "name": etf["name"],
            "asset_type": "etf",
            "action": "sell",
            "shares": int(etf["trade_shares"]),
            "price": float(etf["ref_price"]),
            "source_result": source_name,
        })

    # 3. 买入股票
    for b in plan["buys"]:
        orders.append({
            "date": day_str,
            "code": b["code"],
            "name": b["name"],
            "asset_type": "stock",
            "action": "buy",
            "shares": int(b["shares"]),
            "price": float(b["ref_price"]),
            "source_result": source_name,
        })

    # 4. 买入 ETF（按实际含佣金与滑点的净耗用现金做 100 份步进下调保护）
    if etf["action"] == "买入" and etf["trade_shares"] and etf["ref_price"] is not None:
        sim_cash = paper_nav.money(raw_state.get("cash") or 0)
        for o in orders:
            rec = calc_trade_record(
                trade_date=day_str,
                code=o["code"],
                name=o["name"],
                asset_type=o["asset_type"],
                action=o["action"],
                shares=o["shares"],
                price=o["price"],
                source_result=source_name,
            )
            net = paper_nav.money(rec["net_amount"])
            sim_cash = paper_nav.money(sim_cash + net if o["action"] == "sell" else sim_cash - net)
        n_buy = int(etf["trade_shares"])
        while n_buy >= LOT:
            rec = calc_trade_record(
                trade_date=day_str,
                code=etf["code"],
                name=etf["name"],
                asset_type="etf",
                action="buy",
                shares=n_buy,
                price=float(etf["ref_price"]),
                source_result=source_name,
            )
            if paper_nav.money(rec["net_amount"]) <= sim_cash:
                break
            n_buy -= LOT
        if n_buy >= LOT:
            orders.append({
                "date": day_str,
                "code": etf["code"],
                "name": etf["name"],
                "asset_type": "etf",
                "action": "buy",
                "shares": n_buy,
                "price": float(etf["ref_price"]),
                "source_result": source_name,
            })

    return {
        "date": day_str,
        "source_result": source_name,
        "result_dir": str(Path(result_dir)),
        "include_recent": bool(include_recent),
        "trades": orders,
    }


def load_orders_file(path):
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return {"trades": raw}
    if isinstance(raw, dict) and isinstance(raw.get("trades"), list):
        return raw
    raise ValueError(f"{path} 必须是交易数组或包含 trades 数组的对象")


def execute_rebalance(
    paper_dir,
    orders,
    *,
    trade_date,
    source_result=None,
    result_dir=None,
    include_recent=False,
    dry_run=False,
):
    """持目录锁执行落账（或 --dry-run 预览），原子更新 trades.jsonl 与 holdings.json。"""
    paper = Path(paper_dir)
    directory_fd = os.open(paper, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        journal = paper / ".paper-nav.pending"
        if journal.exists() and not dry_run:
            paper_nav.finish_update(journal, directory_fd)

        holdings_path = paper / "holdings.json"
        trades_path = paper / "trades.jsonl"
        raw_state = json.loads(holdings_path.read_bytes())
        existing_trades = paper_nav.read_trades(trades_path)

        new_state, trade_records, summary = apply_trades(
            raw_state,
            orders,
            trade_date=trade_date,
            existing_trades=existing_trades,
            source_result=source_result,
            result_dir=result_dir,
            include_recent=include_recent,
        )

        if not dry_run:
            updates = {"holdings.json": {"text": paper_nav.dump(new_state)}}
            if trade_records:
                offset = trades_path.stat().st_size if trades_path.exists() else 0
                updates["trades.jsonl"] = {
                    "offset": offset,
                    "text": "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in trade_records),
                }
            paper_nav.write_update(journal, updates, directory_fd)

        return new_state, trade_records, summary
    finally:
        os.close(directory_fd)


def _format_summary(summary, trade_records, *, dry_run=False):
    prefix = "[DRY-RUN] " if dry_run else ""
    lines = [
        f"{prefix}调仓落账日期: {summary['date']}（源: {summary['source_result'] or '-'}）",
        f"{prefix}成交笔数: {summary['trade_count']}（卖 {summary['sell_count']} / 买 {summary['buy_count']}）",
        f"{prefix}现金变化: {summary['cash_before']:.2f} -> {summary['cash_after']:.2f}",
        f"{prefix}调仓后持仓: 股票 {summary['holdings_count']} 只，ETF {summary['etf_shares']} 份",
    ]
    for r in trade_records:
        act = "买入" if r["action"] == "buy" else "卖出"
        lines.append(
            f"  - {act} {r['code']} {r['name']} {r['shares']} 股/份 @ {r['price']} "
            f"(成交额 {r['gross_amount']:.2f}, 佣金 {r['commission']:.2f}, 滑点 {r['slippage']:.2f}, "
            f"印花税 {r['stamp_tax']:.2f}, 净额 {r['net_amount']:.2f})"
        )
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--orders", type=Path, help="显式成交指令 JSON 文件路径")
    src.add_argument("--from-result", type=Path, help="复用 rebalance.py 从结果目录生成调仓单")
    parser.add_argument("--date", help="交易日期 YYYY-MM-DD（--from-result 时必填；--orders 可覆盖）")
    parser.add_argument("--paper-dir", type=Path, default=paper_nav.PAPER, help="模拟盘账本目录")
    parser.add_argument("--result-dir", type=Path, help="用于更新 missed_main_count 的结果目录")
    parser.add_argument("--source-result", help="写入 trades.jsonl 与 holdings.json 的 source_result 标识")
    parser.add_argument("--etf-price", type=float, help="--from-result 模式下的 ETF 参考价")
    parser.add_argument("--include-recent", action="store_true", help="将触发近期状态的主名单也视为合格候选")
    parser.add_argument("--export-orders", type=Path, help="--from-result 模式下导出生成的成交指令 JSON")
    parser.add_argument("--dry-run", action="store_true", help="仅预览变更摘要，不写入账本文件")
    args = parser.parse_args(argv)

    try:
        if args.from_result is not None:
            if not args.date:
                raise ValueError("--from-result 模式必须提供 --date YYYY-MM-DD")
            raw_state = json.loads((args.paper_dir / "holdings.json").read_bytes())
            payload = orders_from_result(
                raw_state,
                args.from_result,
                trade_date=args.date,
                etf_price=args.etf_price,
                include_recent=args.include_recent,
            )
            if args.export_orders is not None:
                args.export_orders.parent.mkdir(parents=True, exist_ok=True)
                args.export_orders.write_text(paper_nav.dump(payload), encoding="utf-8")
            trade_date = payload["date"]
            orders = payload["trades"]
            result_dir = args.result_dir or args.from_result
            source_result = args.source_result or payload["source_result"]
            include_recent = args.include_recent
        else:
            payload = load_orders_file(args.orders)
            trade_date = args.date or payload.get("date")
            if not trade_date:
                raise ValueError("缺少交易日期，请在 --orders JSON 中提供 date 或传入 --date")
            orders = payload["trades"]
            result_dir = args.result_dir or (Path(payload["result_dir"]) if payload.get("result_dir") else None)
            source_result = args.source_result if args.source_result is not None else payload.get("source_result")
            include_recent = bool(args.include_recent or payload.get("include_recent"))

        _, trade_records, summary = execute_rebalance(
            args.paper_dir,
            orders,
            trade_date=trade_date,
            source_result=source_result,
            result_dir=result_dir,
            include_recent=include_recent,
            dry_run=args.dry_run,
        )
        print(_format_summary(summary, trade_records, dry_run=args.dry_run))
    except (OSError, ValueError, ArithmeticError, RuntimeError, KeyError, TypeError) as exc:
        print(f"模拟盘调仓落账失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
