#!/usr/bin/env python3
"""v0.4 实盘调仓清单生成器（只生成建议，不下单、不联网）。

用法：
  python3 model/rebalance.py [结果目录] [--holdings portfolio/holdings.json] [--capital 500000]
                             [--etf-price 1.50] [--out results/rebalance-2026-12-07.md]

读取已有 score/report 结果目录（list.csv / raw.jsonl(.gz)）与用户持仓 JSON，
按 v0.4 规格（选股与卖出沿用 v0.3.3，剩余资金配置中证红利 ETF，保留 1% 现金）
输出普通人能看懂的中文调仓建议与执行前人工确认清单。
"""
import argparse
import csv
from datetime import date
import json
import math
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from recompute import read_lines
import report as report_mod

LOT = 100
TOP = 20
SINGLE_CAP = 0.10
INDUSTRY_CAP = 0.25
CASH_RESERVE = 0.01
ETF_COMMISSION = 0.00025
ETF_MIN_COMMISSION = 5.0
DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def norm_code(code):
    """统一股票代码为 6 位数字（去掉 sh./sz. 前缀与空白）。"""
    s = str(code or "").strip()
    if "." in s:
        s = s.split(".")[-1]
    return s


def _to_float(val):
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_bool(val):
    if isinstance(val, bool):
        return val
    if val is None or val == "":
        return None
    s = str(val).strip().lower()
    if s in ("true", "1", "yes"):
        return True
    if s in ("false", "0", "no"):
        return False
    return None


def _split_notes(val):
    if val is None:
        return []
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    return [x.strip() for x in str(val).split("；") if x.strip()]


def find_latest_result_dir(results_dir=ROOT / "results"):
    """在 results/ 下查找最新的 score/report 结果目录（含 list.csv 或 raw.jsonl(.gz)）。"""
    results_dir = Path(results_dir)
    if not results_dir.exists():
        raise FileNotFoundError(f"结果目录不存在: {results_dir}")
    cands = []
    for p in results_dir.iterdir():
        if not p.is_dir() or not DATE_DIR_RE.match(p.name):
            continue
        has_data = (
            (p / "list.csv").exists()
            or (p / "raw.jsonl").exists()
            or (p / "raw.jsonl.gz").exists()
        )
        if has_data:
            cands.append(p)
    if not cands:
        raise FileNotFoundError(f"未在 {results_dir} 找到包含 list.csv 或 raw.jsonl(.gz) 的日期结果目录")
    return sorted(cands, key=lambda x: x.name)[-1]


def load_result_dir(result_dir):
    """读取 score/report 结果目录，返回 (main_list, all_by_code, meta)。"""
    rdir = Path(result_dir)
    if not rdir.exists():
        raise FileNotFoundError(f"结果目录不存在: {rdir}")

    raw_by_code = {}
    has_raw = (rdir / "raw.jsonl").exists() or (rdir / "raw.jsonl.gz").exists()
    if has_raw:
        for line in read_lines(rdir, "raw"):
            r = json.loads(line)
            code = norm_code(r.get("code"))
            if not code:
                continue
            if code not in raw_by_code or "error" not in r:
                r["code"] = code
                raw_by_code[code] = r

    main_rows = []
    list_by_code = {}
    list_csv = rdir / "list.csv"
    if list_csv.exists():
        with list_csv.open(encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                code = norm_code(row.get("code"))
                if not code:
                    continue
                raw = raw_by_code.get(code) or {}
                metrics = raw.get("metrics") or {}
                item = {
                    "tier": (row.get("层级") or "").strip(),
                    "code": code,
                    "name": (row.get("name") or raw.get("name") or code).replace(" ", ""),
                    "industry": (row.get("industry") or raw.get("industry") or "未知").strip() or "未知",
                    "price": _to_float(row.get("price")) if _to_float(row.get("price")) is not None else _to_float(raw.get("price")),
                    "mv": _to_float(row.get("mv")) if _to_float(row.get("mv")) is not None else _to_float(raw.get("mv")),
                    "总分": _to_float(row.get("总分")) if _to_float(row.get("总分")) is not None else _to_float(raw.get("总分")),
                    "质量": _to_float(row.get("质量")),
                    "估值": _to_float(row.get("估值")),
                    "回报": _to_float(row.get("回报")),
                    "安全": _to_float(row.get("安全")),
                    "等级": raw.get("等级") or "合格",
                    "动作": (row.get("动作") or raw.get("动作") or "").strip(),
                    "排雷": list(raw.get("排雷") or []),
                    "缺数据": list(raw.get("缺数据") or []),
                    "近期状态": _split_notes(row.get("近期状态")) or list(raw.get("近期状态") or []),
                    "人工警示": _split_notes(row.get("人工警示")) or list(raw.get("人工警示") or []),
                    "状态未知": list(raw.get("状态未知") or []),
                    "cycle_peak": _to_bool(row.get("cycle_peak")) if "cycle_peak" in row else raw.get("cycle_peak"),
                    "cycle_peak_reasons": _split_notes(row.get("cycle_peak_reasons")) or list(raw.get("cycle_peak_reasons") or []),
                    "cycle_peak_missing": _split_notes(row.get("cycle_peak_missing")) or list(raw.get("cycle_peak_missing") or []),
                    "metrics": metrics,
                }
                list_by_code[code] = item
                if item["tier"] == "主名单":
                    main_rows.append(item)
    elif raw_by_code:
        ok = [r for r in raw_by_code.values() if "error" not in r]
        main_raw, other_raw, _ = report_mod.split(ok)
        for tier, xs in (("主名单", main_raw), ("副名单", other_raw)):
            for raw in xs:
                item = {
                    "tier": tier,
                    "code": raw["code"],
                    "name": (raw.get("name") or raw["code"]).replace(" ", ""),
                    "industry": (raw.get("industry") or "未知").strip() or "未知",
                    "price": _to_float(raw.get("price")),
                    "mv": _to_float(raw.get("mv")),
                    "总分": _to_float(raw.get("总分")),
                    "质量": _to_float(raw.get("质量")),
                    "估值": _to_float(raw.get("估值")),
                    "回报": _to_float(raw.get("回报")),
                    "安全": _to_float(raw.get("安全")),
                    "等级": raw.get("等级") or "合格",
                    "动作": raw.get("动作") or "",
                    "排雷": list(raw.get("排雷") or []),
                    "缺数据": list(raw.get("缺数据") or []),
                    "近期状态": list(raw.get("近期状态") or []),
                    "人工警示": list(raw.get("人工警示") or []),
                    "状态未知": list(raw.get("状态未知") or []),
                    "cycle_peak": raw.get("cycle_peak"),
                    "cycle_peak_reasons": list(raw.get("cycle_peak_reasons") or []),
                    "cycle_peak_missing": list(raw.get("cycle_peak_missing") or []),
                    "metrics": raw.get("metrics") or {},
                }
                list_by_code[item["code"]] = item
                if tier == "主名单":
                    main_rows.append(item)
    else:
        raise FileNotFoundError(f"结果目录缺少 list.csv 与 raw.jsonl(.gz): {rdir}")

    all_by_code = dict(list_by_code)
    for code, raw in raw_by_code.items():
        if code in all_by_code or "error" in raw:
            continue
        all_by_code[code] = {
            "tier": None,
            "code": code,
            "name": (raw.get("name") or code).replace(" ", ""),
            "industry": (raw.get("industry") or "未知").strip() or "未知",
            "price": _to_float(raw.get("price")),
            "mv": _to_float(raw.get("mv")),
            "总分": _to_float(raw.get("总分")),
            "质量": _to_float(raw.get("质量")),
            "估值": _to_float(raw.get("估值")),
            "回报": _to_float(raw.get("回报")),
            "安全": _to_float(raw.get("安全")),
            "等级": raw.get("等级"),
            "动作": raw.get("动作") or "",
            "排雷": list(raw.get("排雷") or []),
            "缺数据": list(raw.get("缺数据") or []),
            "近期状态": list(raw.get("近期状态") or []),
            "人工警示": list(raw.get("人工警示") or []),
            "状态未知": list(raw.get("状态未知") or []),
            "cycle_peak": raw.get("cycle_peak"),
            "cycle_peak_reasons": list(raw.get("cycle_peak_reasons") or []),
            "cycle_peak_missing": list(raw.get("cycle_peak_missing") or []),
            "metrics": raw.get("metrics") or {},
        }

    main_rows.sort(key=lambda r: (-(r["总分"] if r["总分"] is not None else -1), -(r["mv"] or 0.0), r["code"]))
    meta = {"result_dir": str(rdir), "result_name": rdir.name, "has_raw": has_raw, "main_count": len(main_rows)}
    return main_rows, all_by_code, meta


def load_holdings(path):
    """读取用户持仓 JSON（支持空持仓）。"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"持仓文件不存在: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    raw_positions = data.get("holdings")
    if raw_positions is None:
        raw_positions = data.get("positions") or []
    positions = []
    for item in raw_positions:
        shares = int(item.get("shares") or 0)
        if shares <= 0:
            continue
        positions.append({
            "code": norm_code(item.get("code")),
            "name": str(item.get("name") or item.get("code") or "").replace(" ", ""),
            "shares": shares,
            "cost": _to_float(item.get("cost")),
            "buy_date": item.get("buy_date"),
            "missed_main_count": int(item.get("missed_main_count") or 0),
        })
    return {
        "as_of": data.get("as_of"),
        "cash": float(data.get("cash") or 0.0),
        "etf_code": str(data.get("etf_code") or "515080"),
        "etf_name": str(data.get("etf_name") or "中证红利ETF"),
        "etf_shares": int(data.get("etf_shares") or 0),
        "etf_price": _to_float(data.get("etf_price")),
        "holdings": positions,
    }


def _etf_fee(amount):
    return max(amount * ETF_COMMISSION, ETF_MIN_COMMISSION) if amount > 0 else 0.0


def _format_reason_metrics(item):
    """把分数与关键指标组织成普通人易懂的一句理由。"""
    parts = []
    if item.get("总分") is not None:
        sc = item["总分"]
        parts.append(f"总分{sc:.0f}" if abs(sc - round(sc)) < 1e-6 else f"总分{sc:.1f}")
    m = item.get("metrics") or {}
    if m.get("roe_med") is not None:
        parts.append(f"ROE中位{m['roe_med']:.1f}%")
    if m.get("ep") is not None:
        parts.append(f"盈利收益率{m['ep']:.1f}%")
    if m.get("sust_yield") is not None:
        parts.append(f"可持续股息率{m['sust_yield']:.1f}%")
    if m.get("payout") is not None:
        parts.append(f"5年分红率{m['payout']:.0f}%")
    if item.get("质量") is not None and not m:
        parts.append(f"质{item['质量']:.0f}/估{item['估值']:.0f}/回{item['回报']:.0f}/安{item['安全']:.0f}")
    if item.get("cycle_peak") is True:
        parts.append("【周期高点警示】")
    elif item.get("人工警示"):
        parts.append(f"【警示：{'、'.join(item['人工警示'])}】")
    return "，".join(parts) if parts else "符合主名单标准"


def build_rebalance_plan(main_rows, all_by_code, holdings_data, capital=None, etf_price=None,
                         etf_code=None, etf_name=None, include_recent=False,
                         top=TOP, single_cap=SINGLE_CAP, industry_cap=INDUSTRY_CAP,
                         cash_reserve=CASH_RESERVE):
    """根据主名单和当前持仓生成完整的 v0.4 调仓建议结构。"""
    etf_code = etf_code or holdings_data.get("etf_code") or "515080"
    etf_name = etf_name or holdings_data.get("etf_name") or "中证红利ETF"
    ref_etf_price = etf_price if etf_price is not None else holdings_data.get("etf_price")
    cur_etf_shares = int(holdings_data.get("etf_shares") or 0)
    cur_cash = float(holdings_data.get("cash") or 0.0)
    positions = holdings_data.get("holdings") or []

    if cur_etf_shares > 0 and ref_etf_price is None and capital is None:
        raise ValueError("当前持有红利 ETF，但缺少 ETF 参考价；请传入 --etf-price 或在持仓文件中填写 etf_price")

    cur_etf_val = (cur_etf_shares * ref_etf_price) if (cur_etf_shares > 0 and ref_etf_price is not None) else 0.0

    # 1. 对现有持仓估价
    priced_positions = []
    missing_price_notes = []
    cur_stock_val = 0.0
    for pos in positions:
        code = pos["code"]
        rec = all_by_code.get(code)
        px = rec["price"] if (rec and rec.get("price") is not None and rec["price"] > 0) else None
        px_source = "最新结果"
        if px is None:
            px = pos.get("cost")
            px_source = "成本价（结果缺最新价）"
            missing_price_notes.append(f"{pos['name']}({code}) 在最新结果中缺价格，暂按成本价估价")
        if px is None or px <= 0:
            raise ValueError(f"持仓 {pos['name']}({code}) 缺少最新参考价且未填成本价，无法估价")
        val = pos["shares"] * px
        cur_stock_val += val
        priced_positions.append({
            **pos,
            "name": (rec["name"] if rec and rec.get("name") else pos["name"]).replace(" ", ""),
            "industry": (rec["industry"] if rec and rec.get("industry") else "未知"),
            "ref_price": px,
            "price_source": px_source,
            "market_value": val,
            "rec": rec,
        })

    inferred_capital = cur_stock_val + cur_etf_val + cur_cash
    if capital is not None:
        total_capital = float(capital)
        capital_source = "参数 --capital 指定"
        extra_cash = total_capital - inferred_capital
    else:
        total_capital = inferred_capital
        capital_source = "按当前持仓 + ETF + 现金自动计算"
        extra_cash = 0.0

    if total_capital <= 0:
        raise ValueError("总资金必须大于 0（空持仓请通过 --capital 指定计划投入总资金）")

    # 2. 主名单与候选池（默认策略 A 口径：排除触发近期状态者）
    main_by_code = {r["code"]: r for r in main_rows}
    if include_recent:
        eligible_cands = list(main_rows)
        excluded_recent_main = []
    else:
        eligible_cands = [r for r in main_rows if not r.get("近期状态")]
        excluded_recent_main = [r for r in main_rows if r.get("近期状态")]
    eligible_codes = {r["code"] for r in eligible_cands}

    # 3. 判定现有持仓：卖出 / 超上限减仓 / 继续持有
    sells = []
    keeps = []
    for p in priced_positions:
        code = p["code"]
        rec = p["rec"]
        in_main = code in main_by_code
        in_eligible = code in eligible_codes
        reasons = []
        hard_sell = False

        if rec is None:
            next_missed = p["missed_main_count"] + 1
            if next_missed >= 2:
                hard_sell = True
                reasons.append("跌出主名单（连续2期未进入最新打分结果）")
            else:
                reasons.append("首次未出现在最新结果目录（可能停牌/预筛剔除），请人工核查；下次仍不在将触发卖出")
        else:
            if rec.get("排雷") or rec.get("等级") == "出局":
                hard_sell = True
                v_txt = "、".join(rec.get("排雷") or ["命中否决项"])
                reasons.append(f"触发卖出规则（命中否决项：{v_txt}）")
            if rec.get("总分") is not None and rec["总分"] < 60:
                hard_sell = True
                reasons.append(f"触发卖出规则（总分 {rec['总分']:.1f} < 60）")
            next_missed = 0 if in_eligible else (p["missed_main_count"] + 1)
            if not hard_sell and next_missed >= 2:
                hard_sell = True
                if in_main and not in_eligible:
                    reasons.append(f"跌出主策略候选（连续2期触发近期状态：{'；'.join(rec.get('近期状态') or [])}）")
                else:
                    reasons.append(f"跌出主名单（连续2个评价日不满足主名单条件，当前等级：{rec.get('等级') or '未知'}）")
            elif not hard_sell and not in_eligible:
                if in_main:
                    reasons.append(f"触发近期状态警示（{'；'.join(rec.get('近期状态') or [])}），按规则未满2期暂保留，务必做事件复核")
                else:
                    reasons.append(f"首次跌出主名单（当前等级：{rec.get('等级') or '未知'}），按规则满2期才卖，本次暂继续持有并重点复核")

        if hard_sell:
            sells.append({
                "code": code,
                "name": p["name"],
                "industry": p["industry"],
                "cur_shares": p["shares"],
                "sell_shares": p["shares"],
                "ref_price": p["ref_price"],
                "amount": p["shares"] * p["ref_price"],
                "reason": "；".join(reasons),
                "is_trim": False,
                "rec": rec,
            })
            continue

        # 未触发清仓卖出，检查单只是否超过 10% 上限
        rem_shares = p["shares"]
        max_val = total_capital * single_cap
        if p["market_value"] > max_val:
            excess_shares = int((p["market_value"] - max_val) / p["ref_price"] // LOT) * LOT
            if excess_shares >= LOT and excess_shares < rem_shares:
                sells.append({
                    "code": code,
                    "name": p["name"],
                    "industry": p["industry"],
                    "cur_shares": p["shares"],
                    "sell_shares": excess_shares,
                    "ref_price": p["ref_price"],
                    "amount": excess_shares * p["ref_price"],
                    "reason": f"单只占比 {p['market_value'] / total_capital:.1%} 超过 {single_cap:.0%} 上限，减仓至上限以内",
                    "is_trim": True,
                    "rec": rec,
                })
                rem_shares -= excess_shares

        keep_notes = list(reasons)
        if rec and rec.get("cycle_peak") is True:
            keep_notes.append("周期高点警示")
        if rec and rec.get("人工警示"):
            keep_notes.append("人工警示：" + "、".join(rec["人工警示"]))
        keeps.append({
            "code": code,
            "name": p["name"],
            "industry": p["industry"],
            "shares": rem_shares,
            "ref_price": p["ref_price"],
            "market_value": rem_shares * p["ref_price"],
            "weight": (rem_shares * p["ref_price"]) / total_capital,
            "score": rec.get("总分") if rec else None,
            "next_missed_main_count": 0 if in_eligible else (p["missed_main_count"] + 1),
            "note": "；".join(keep_notes) if keep_notes else "正常持有",
            "rec": rec,
        })

    # 4. 从主名单候选中补足持仓（最多 top=20 只，单一行业最多 int(top * 0.25) = 5 只）
    kept_codes = {k["code"] for k in keeps}
    max_group = max(1, int(top * industry_cap))
    used_ind = {}
    for k in keeps:
        used_ind[k["industry"]] = used_ind.get(k["industry"], 0) + 1

    to_add = []
    skipped_industry = []
    for item in eligible_cands:
        if len(kept_codes) + len(to_add) >= top:
            break
        if item["code"] in kept_codes:
            continue
        ind = item["industry"]
        if used_ind.get(ind, 0) >= max_group:
            skipped_industry.append(item)
            continue
        used_ind[ind] = used_ind.get(ind, 0) + 1
        to_add.append(item)

    kept_stock_val = sum(k["market_value"] for k in keeps)
    avail_for_new_stocks = max(0.0, total_capital - kept_stock_val)
    target_weight = min(1.0 / top, single_cap)
    per_buy_budget = min(total_capital * target_weight, avail_for_new_stocks / len(to_add)) if to_add else 0.0

    buys = []
    skipped_too_expensive = []
    buy_stock_val = 0.0
    for item in to_add:
        px = item.get("price")
        if px is None or px <= 0:
            skipped_too_expensive.append({**item, "skip_reason": "缺少参考价"})
            continue
        shares = int(per_buy_budget / px // LOT) * LOT
        if shares < LOT:
            skipped_too_expensive.append({
                **item,
                "skip_reason": f"资金不足1手（单只预算 {per_buy_budget:,.0f} 元 < 100股需 {px * LOT:,.0f} 元）",
            })
            continue
        amt = shares * px
        buy_stock_val += amt
        buys.append({
            "code": item["code"],
            "name": item["name"],
            "industry": item["industry"],
            "shares": shares,
            "ref_price": px,
            "amount": amt,
            "weight": amt / total_capital,
            "score": item.get("总分"),
            "reason": _format_reason_metrics(item),
            "rec": item,
        })

    # 5. 计算调仓后股票占比与红利 ETF 目标仓位：总资金 × (1 - 股票权重合计 - 1%)
    post_stock_val = kept_stock_val + buy_stock_val
    post_stock_weight = post_stock_val / total_capital
    target_etf_val = max(0.0, total_capital * (1.0 - post_stock_weight - cash_reserve))

    # 调仓操作对现金的净影响（不含 ETF 交易本身）
    sell_stock_proceeds = sum(s["amount"] for s in sells)
    cash_after_stocks = cur_cash + extra_cash + sell_stock_proceeds - buy_stock_val

    etf_action = "无需调整"
    etf_trade_shares = 0
    etf_trade_amount = 0.0
    post_etf_shares = cur_etf_shares
    post_etf_val = cur_etf_val
    need_sell_etf_first = False

    if ref_etf_price is not None and ref_etf_price > 0:
        delta_val = target_etf_val - cur_etf_val
        if delta_val > 0:
            # 最多花费不超过可用现金（同时保持目标留存现金）
            max_buy_val = min(delta_val, max(0.0, cash_after_stocks))
            n_buy = int(max_buy_val / ref_etf_price // LOT) * LOT
            while n_buy > 0 and n_buy * ref_etf_price + _etf_fee(n_buy * ref_etf_price) > cash_after_stocks:
                n_buy -= LOT
            if n_buy >= LOT:
                etf_action = "买入"
                etf_trade_shares = n_buy
                etf_trade_amount = n_buy * ref_etf_price
                post_etf_shares = cur_etf_shares + n_buy
                post_etf_val = post_etf_shares * ref_etf_price
        elif delta_val < 0 and cur_etf_shares > 0:
            if target_etf_val <= 0:
                n_sell = cur_etf_shares
            else:
                # 若买股票前现金不足，优先保证卖出足够 ETF 覆盖股票买单资金
                if cash_after_stocks < 0:
                    need_sell_etf_first = True
                    need_val = max(abs(delta_val), abs(cash_after_stocks) + total_capital * cash_reserve)
                    n_sell = min(cur_etf_shares, int(math.ceil(need_val / ref_etf_price / LOT)) * LOT)
                else:
                    n_sell = min(cur_etf_shares, int(abs(delta_val) / ref_etf_price // LOT) * LOT)
            if n_sell > 0:
                etf_action = "卖出"
                etf_trade_shares = n_sell
                etf_trade_amount = n_sell * ref_etf_price
                post_etf_shares = cur_etf_shares - n_sell
                post_etf_val = post_etf_shares * ref_etf_price
                if cash_after_stocks < 0:
                    need_sell_etf_first = True
    else:
        # 未提供 ETF 参考价，按金额给出目标，份数记为 None
        post_etf_val = target_etf_val
        post_etf_shares = None
        if target_etf_val > 0:
            etf_action = "买入（待按实盘价折算份数）"
            etf_trade_shares = None
            etf_trade_amount = target_etf_val

    if etf_action == "买入":
        post_cash = cash_after_stocks - etf_trade_amount
    elif etf_action == "卖出":
        post_cash = cash_after_stocks + etf_trade_amount
    elif ref_etf_price is None:
        post_cash = total_capital - post_stock_val - post_etf_val
    else:
        post_cash = cash_after_stocks

    # 6. 汇总执行前人工确认清单所需信息
    cycle_peak_items = []
    warn_items = []
    for group_label, rows in (("本次拟买入", buys), ("继续持有", keeps)):
        for x in rows:
            rec = x.get("rec") or {}
            if rec.get("cycle_peak") is True or rec.get("cycle_peak_missing"):
                cycle_peak_items.append({
                    "group": group_label,
                    "code": x["code"],
                    "name": x["name"],
                    "cycle_peak": rec.get("cycle_peak"),
                    "reasons": rec.get("cycle_peak_reasons") or [],
                    "missing": rec.get("cycle_peak_missing") or [],
                })
            if rec.get("人工警示") or rec.get("近期状态") or rec.get("状态未知"):
                warn_items.append({
                    "group": group_label,
                    "code": x["code"],
                    "name": x["name"],
                    "recent": rec.get("近期状态") or [],
                    "warnings": rec.get("人工警示") or [],
                    "unknown": rec.get("状态未知") or [],
                })

    return {
        "total_capital": total_capital,
        "capital_source": capital_source,
        "inferred_capital": inferred_capital,
        "extra_cash": extra_cash,
        "pre": {
            "stock_val": cur_stock_val,
            "stock_weight": cur_stock_val / total_capital,
            "etf_shares": cur_etf_shares,
            "etf_val": cur_etf_val,
            "etf_weight": cur_etf_val / total_capital,
            "cash": cur_cash,
            "cash_weight": cur_cash / total_capital,
        },
        "post": {
            "stock_count": len(keeps) + len(buys),
            "stock_val": post_stock_val,
            "stock_weight": post_stock_val / total_capital,
            "etf_shares": post_etf_shares,
            "etf_val": post_etf_val,
            "etf_weight": post_etf_val / total_capital,
            "cash": post_cash,
            "cash_weight": post_cash / total_capital,
        },
        "etf": {
            "code": etf_code,
            "name": etf_name,
            "ref_price": ref_etf_price,
            "cur_shares": cur_etf_shares,
            "cur_val": cur_etf_val,
            "target_val": target_etf_val,
            "action": etf_action,
            "trade_shares": etf_trade_shares,
            "trade_amount": etf_trade_amount,
            "post_shares": post_etf_shares,
            "post_val": post_etf_val,
            "need_sell_first": need_sell_etf_first,
        },
        "buys": buys,
        "sells": sells,
        "keeps": keeps,
        "skipped_too_expensive": skipped_too_expensive,
        "skipped_industry": skipped_industry,
        "excluded_recent_main": excluded_recent_main,
        "missing_price_notes": missing_price_notes,
        "checklist": {
            "cycle_peak": cycle_peak_items,
            "warnings": warn_items,
        },
        "params": {
            "top": top,
            "single_cap": single_cap,
            "industry_cap": industry_cap,
            "cash_reserve": cash_reserve,
            "include_recent": include_recent,
            "main_total": len(main_rows),
            "eligible_total": len(eligible_cands),
        },
    }


def _fmt_money(v):
    return "None" if v is None else f"{v:,.2f}"


def _fmt_pct(v):
    return "None" if v is None else f"{v * 100:.2f}%"


def render_markdown(plan, meta, run_date):
    """生成普通人易读的中文调仓建议 Markdown 报告。"""
    pre = plan["pre"]
    post = plan["post"]
    etf = plan["etf"]
    params = plan["params"]

    lines = [
        f"# v0.4 实盘调仓建议清单（{run_date}）",
        "",
        "> **重要提示**：本清单仅根据本地已有的筛选结果与持仓文件自动生成建议，**不联网、不自动下单**。所有股票在下单前均须逐项完成末尾的「执行前人工确认清单」。",
        "",
        "## 基本信息与仓位对比",
        "",
        f"- **数据来源目录**：`{meta['result_name']}`（主名单共 {params['main_total']} 只；其中无近期恶化警示的直接候选 {params['eligible_total']} 只）",
        f"- **计划总资金**：**{_fmt_money(plan['total_capital'])} 元**（{plan['capital_source']}）",
    ]
    if abs(plan["extra_cash"]) >= 1.0:
        direction = "追加" if plan["extra_cash"] > 0 else "转出"
        lines.append(f"- **相对现有账户资金变动**：当前持仓+ETF+现金合计 {_fmt_money(plan['inferred_capital'])} 元，本次按目标总资金预计{direction} **{_fmt_money(abs(plan['extra_cash']))} 元**")
    lines += [
        f"- **规则口径**：股票最多 {params['top']} 只、单只目标 5%（上限 10%）、单一行业上限 25%（最多 5 只）；未选满部分买中证红利 ETF（`{etf['code']}` {etf['name']}），保留 **1%** 现金应付交易费用。",
        "",
        "| 资产类别 | 调仓前金额(元) | 调仓前占比 | 调仓后预计金额(元) | 调仓后预计占比 |",
        "|---|---:|---:|---:|---:|",
        f"| 股票（调仓后 {post['stock_count']} 只） | {_fmt_money(pre['stock_val'])} | {_fmt_pct(pre['stock_weight'])} | {_fmt_money(post['stock_val'])} | {_fmt_pct(post['stock_weight'])} |",
        f"| 红利 ETF（{etf['code']}） | {_fmt_money(pre['etf_val'])} | {_fmt_pct(pre['etf_weight'])} | {_fmt_money(post['etf_val'])} | {_fmt_pct(post['etf_weight'])} |",
        f"| 现金 | {_fmt_money(pre['cash'])} | {_fmt_pct(pre['cash_weight'])} | {_fmt_money(post['cash'])} | {_fmt_pct(post['cash_weight'])} |",
        f"| **合计** | **{_fmt_money(plan['inferred_capital'])}** | **{_fmt_pct(plan['inferred_capital'] / plan['total_capital'])}** | **{_fmt_money(plan['total_capital'])}** | **100.00%** |",
    ]

    if etf["need_sell_first"]:
        lines += [
            "",
            f"> **操作顺序提醒**：本次需先卖出 **{etf['trade_shares']:,} 份** {etf['name']}（{etf['code']}）腾出资金，再买入下表中的股票。",
        ]

    # 一、本次要买哪些股票
    lines += ["", f"## 一、本次要买哪些股票（{len(plan['buys'])} 只）", ""]
    if plan["buys"]:
        lines += [
            "| 公司名称 | 代码 | 行业 | 建议买入(股) | 参考价(元) | 预计金额(元) | 占总资金 | 理由（分数与关键指标） |",
            "|---|---|---|---:|---:|---:|---:|---|",
        ]
        for b in plan["buys"]:
            lines.append(
                f"| {b['name']} | {b['code']} | {b['industry']} | {b['shares']:,} | {b['ref_price']:.2f} | "
                f"{_fmt_money(b['amount'])} | {_fmt_pct(b['weight'])} | {b['reason']} |"
            )
    else:
        lines.append("本次无新增买入股票。")

    if plan["skipped_too_expensive"]:
        lines.append("")
        lines.append("以下候选因单手金额超过单只预算本次跳过（资金将自动并入红利 ETF）：")
        for s in plan["skipped_too_expensive"]:
            lines.append(f"- **{s['name']}（{s['code']}）**：{s['skip_reason']}")

    # 二、本次要卖（或减仓）哪些股票
    lines += ["", f"## 二、本次要卖（或减仓）哪些股票（{len(plan['sells'])} 只）", ""]
    if plan["sells"]:
        lines += [
            "| 公司名称 | 代码 | 类型 | 当前持仓(股) | 建议卖出(股) | 参考价(元) | 预计回收(元) | 原因 |",
            "|---|---|---|---:|---:|---:|---:|---|",
        ]
        for s in plan["sells"]:
            kind = "超上限减仓" if s["is_trim"] else "清仓卖出"
            lines.append(
                f"| {s['name']} | {s['code']} | {kind} | {s['cur_shares']:,} | {s['sell_shares']:,} | "
                f"{s['ref_price']:.2f} | {_fmt_money(s['amount'])} | {s['reason']} |"
            )
    else:
        lines.append("本次无需卖出股票。")

    # 三、继续持有股票
    lines += ["", f"## 三、继续持有哪些股票（{len(plan['keeps'])} 只）", ""]
    if plan["keeps"]:
        lines += [
            "| 公司名称 | 代码 | 行业 | 持有股数 | 参考价(元) | 市值(元) | 占总资金 | 当前分数 | 状态与提醒 |",
            "|---|---|---|---:|---:|---:|---:|---:|---|",
        ]
        for k in plan["keeps"]:
            sc_s = "None" if k["score"] is None else f"{k['score']:.0f}"
            lines.append(
                f"| {k['name']} | {k['code']} | {k['industry']} | {k['shares']:,} | {k['ref_price']:.2f} | "
                f"{_fmt_money(k['market_value'])} | {_fmt_pct(k['weight'])} | {sc_s} | {k['note']} |"
            )
    else:
        lines.append("当前无继续持有的股票。")

    # 四、红利 ETF 调仓操作
    lines += ["", "## 四、红利 ETF 调仓操作", ""]
    px_txt = f"{etf['ref_price']:.3f} 元/份" if etf["ref_price"] is not None else "未提供（请传入 `--etf-price` 或在持仓文件填 `etf_price`）"
    trade_shares_txt = f"{etf['trade_shares']:,} 份" if etf["trade_shares"] is not None else "待按实盘价折算（按 100 份向下取整）"
    post_shares_txt = f"{etf['post_shares']:,} 份" if etf["post_shares"] is not None else "待按实盘价折算"
    lines += [
        f"- **标的**：{etf['name']}（代码 `{etf['code']}`，也可替换为其他低费率中证红利 ETF）",
        f"- **参考价**：{px_txt}",
        f"- **目标公式**：`总资金 × (1 − 股票占比 − 1%)` = `{_fmt_money(plan['total_capital'])} × (1 − {_fmt_pct(post['stock_weight'])} − 1.00%)` = **{_fmt_money(etf['target_val'])} 元**",
        f"- **当前持有**：{etf['cur_shares']:,} 份（约 {_fmt_money(etf['cur_val'])} 元）",
        f"- **本次操作**：**{etf['action']}** {trade_shares_txt}（预计金额 **{_fmt_money(etf['trade_amount'])} 元**）",
        f"- **调仓后持有**：{post_shares_txt}（约 **{_fmt_money(etf['post_val'])} 元**，占总资金 **{_fmt_pct(post['etf_weight'])}**）",
    ]

    # 五、调仓后占比小结
    lines += [
        "",
        "## 五、调仓后仓位小结",
        "",
        f"- **股票**：{post['stock_count']} 只，合计 **{_fmt_money(post['stock_val'])} 元**（占比 **{_fmt_pct(post['stock_weight'])}**）",
        f"- **红利 ETF**：合计 **{_fmt_money(post['etf_val'])} 元**（占比 **{_fmt_pct(post['etf_weight'])}**）",
        f"- **预留现金**：合计 **{_fmt_money(post['cash'])} 元**（占比 **{_fmt_pct(post['cash_weight'])}**，含 1% 费用缓冲及整手取整余量）",
    ]
    if plan["missing_price_notes"]:
        lines.append("- **估价说明**：" + "；".join(plan["missing_price_notes"]))

    # 六、执行前人工确认清单
    lines += [
        "",
        "## 六、执行前人工确认清单",
        "",
        "下单前请逐条核对以下事项，确认无误后再在券商软件手动委托：",
        "",
    ]
    cp_items = plan["checklist"]["cycle_peak"]
    if cp_items:
        cp_desc = "；".join(
            f"{x['name']}({x['code']}，{x['group']}：{'、'.join(x['reasons'] + x['missing']) or '触发周期高点'})"
            for x in cp_items
        )
        lines.append(f"- [ ] **周期高点警示复核**：以下标的触发 v0.3.3 周期高点警示或缺少 TTM 现金流，请核查当下盈利是否处于景气顶点：{cp_desc}。")
    else:
        lines.append("- [ ] **周期高点警示复核**：本次拟买及持有标的中未标记周期高点触发项（若结果目录为 v0.3.2 旧快照，需另行核对煤炭/航运/有色等周期行业的当期业绩）。")

    warn_items = plan["checklist"]["warnings"]
    if warn_items:
        w_desc = "；".join(
            f"{x['name']}({x['code']}，{x['group']}：{'、'.join(x['recent'] + x['warnings'] + x['unknown'])})"
            for x in warn_items
        )
        lines.append(f"- [ ] **近期事件与警示复核**：以下标的触发近期状态或人工警示（如存贷双高），请按 `docs/MODEL.md` 事件复核五问核查：{w_desc}。")
    else:
        lines.append("- [ ] **近期事件与警示复核**：本次拟买及持有标的均无自动近期恶化警示；仍须人工确认最新财报审计意见（标准无保留）、无立案调查/财务重述/资金占用/大股东高比例质押减持。")

    if plan["excluded_recent_main"]:
        top_ex = "、".join(f"{r['name']}({r['code']}，{r['总分']:.0f}分)" for r in plan["excluded_recent_main"][:8])
        more = f" 等共 {len(plan['excluded_recent_main'])} 只" if len(plan["excluded_recent_main"]) > 8 else ""
        lines.append(f"- [ ] **主名单事件复核候选（本次未自动买入）**：{top_ex}{more}，因触发利润/毛利率下滑或回撤 ≥30% 暂未自动纳入；如已完成人工事件复核，可用 `--include-recent` 重新生成清单。")

    lines += [
        "- [ ] **停牌与涨跌停确认**：下单前在券商软件确认本次所有买卖股票当日正常交易（未停牌、未开盘一字涨跌停），ETF 盘口流动性正常、无明显溢价；所有委托按 100 股 / 100 份整数倍下单。",
        "- [ ] **更新持仓记录**：调仓成交后，把最新持仓股数、成本价、买入日期、ETF 份额与剩余现金更新到 `portfolio/holdings.json` 供下次调仓使用。",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description="生成 v0.4 实盘调仓建议清单（不联网、不下单）")
    ap.add_argument("result_dir", nargs="?", type=Path, default=None,
                    help="score/report 结果目录；省略时自动选取 results/ 下最新的日期结果目录")
    ap.add_argument("--holdings", type=Path, default=ROOT / "portfolio/holdings.json",
                    help="用户持仓 JSON 文件路径（默认 portfolio/holdings.json）")
    ap.add_argument("--capital", type=float, default=None,
                    help="计划总资金（元，可选；不填则按持仓市值 + ETF + 现金计算）")
    ap.add_argument("--etf-price", type=float, default=None,
                    help="中证红利 ETF 参考价（元/份，可选；优先覆盖持仓文件中的 etf_price）")
    ap.add_argument("--etf-code", type=str, default=None, help="红利 ETF 代码（默认取持仓文件或 515080）")
    ap.add_argument("--etf-name", type=str, default=None, help="红利 ETF 名称（默认取持仓文件或 中证红利ETF）")
    ap.add_argument("--include-recent", action="store_true",
                    help="将主名单中触发近期状态的股票也纳入候选（需先完成人工事件复核）")
    ap.add_argument("--date", type=str, default=None, help="报告日期 YYYY-MM-DD（默认今天）")
    ap.add_argument("--out", type=Path, default=None,
                    help="输出 Markdown 路径（默认 results/rebalance-<日期>.md）")
    args = ap.parse_args(argv)

    run_date = args.date or date.today().isoformat()
    rdir = args.result_dir or find_latest_result_dir(ROOT / "results")
    main_rows, all_by_code, meta = load_result_dir(rdir)
    holdings_data = load_holdings(args.holdings)
    plan = build_rebalance_plan(
        main_rows, all_by_code, holdings_data,
        capital=args.capital, etf_price=args.etf_price,
        etf_code=args.etf_code, etf_name=args.etf_name,
        include_recent=args.include_recent,
    )
    out_path = args.out or (ROOT / "results" / f"rebalance-{run_date}.md")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    text = render_markdown(plan, meta, run_date)
    out_path.write_text(text, encoding="utf-8")
    print(f"调仓建议已写入 {out_path}（买 {len(plan['buys'])} 只、卖 {len(plan['sells'])} 只、持有 {len(plan['keeps'])} 只、ETF {plan['etf']['action']}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
