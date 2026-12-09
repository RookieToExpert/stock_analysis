#!/usr/bin/env python3
"""沪深 A 股筛选：python3 model/screen.py [--limit N] [--out 目录] [--page-sleep 秒]。

股票范围和上市日期来自本地 PIT，腾讯提供报价和日线，东方财富 datacenter 提供财报和分红。
报价按批保存，已完成的评分逐行保存。重跑同一输出目录可以续跑。
--page-sleep 可额外设置报价批次之间的等待，默认 0 秒。腾讯请求间隔至少 0.3 秒。
东财请求串行，间隔至少 1 秒并加随机抖动。第四次熔断或达到 SCORE_REQUEST_BUDGET 时停止。
设置 STOCK_PROXY 可切换 HTTP 和 HTTPS 出口，默认直连。
"""
import json, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import tencent
from rules import FINANCIAL
from score import DatacenterCircuitOpen, PIT, RequestBudgetExceeded, evaluate, fetch, industry_for_rules

_BOARD_PREFIXES = {"sh": ("600", "601", "603", "605", "688", "689"),
                   "sz": ("000", "001", "002", "003", "300", "301")}
_QUOTE_RETRIES = (5, 15, 45, 120)
OUT = Path(__file__).parent.parent / "results" / f"{date.today().isoformat()}-v0.3"
if "--out" in sys.argv:
    OUT = Path(sys.argv[sys.argv.index("--out") + 1])


def _checkpoint_rows(file):
    file.seek(0)
    while line := file.readline():
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            if line.endswith(b"\n"):
                raise
            file.truncate(file.tell() - len(line))
            break
        if not line.endswith(b"\n"):
            file.write(b"\n")
        yield record


def _listed(key):
    try:
        with (PIT / f"{key}.json").open(encoding="utf-8") as file:
            stock = json.load(file)
    except FileNotFoundError:
        return None
    basic = stock.get("basic") or []
    ipo = stock.get("ipoDate") or (basic[0].get("ipoDate") if basic else None)
    if not isinstance(ipo, str):
        return None
    try:
        return int(date.fromisoformat(ipo).strftime("%Y%m%d"))
    except ValueError:
        return None


def _delisted(key):
    """pit 的 Baostock basic 有 outDate 即已退市。腾讯对退市股仍返回停牌前的最后价格，所以不能靠报价判断。"""
    try:
        with (PIT / f"{key}.json").open(encoding="utf-8") as file:
            basic = json.load(file).get("basic") or []
    except FileNotFoundError:
        return False
    return bool(basic and basic[0].get("outDate"))


def _quote_batch(codes):
    for delay in (*_QUOTE_RETRIES, None):
        try:
            return tencent.quotes(codes)
        except (OSError, ValueError):
            if delay is None:
                raise
            time.sleep(delay)


def universe(page_sleep=0):
    industries = json.loads((PIT / "industry.json").read_text(encoding="utf-8"))
    keys = {}
    for key in industries:
        market, _, code = key.partition(".")
        if len(code) == 6 and code.isascii() and code.isdigit() and code.startswith(_BOARD_PREFIXES.get(market, ())):
            keys[code] = key

    OUT.mkdir(parents=True, exist_ok=True)
    saved = {}
    with (OUT / "universe_tencent_pages.jsonl").open("a+b") as pages:
        for batch in _checkpoint_rows(pages):
            saved.update((item["f12"], item) for item in batch)
        todo = [code for code in keys if code not in saved]
        for start in range(0, len(todo), tencent.QUOTE_BATCH_SIZE):
            if start and page_sleep:
                time.sleep(page_sleep)
            codes = todo[start:start + tencent.QUOTE_BATCH_SIZE]
            quotes = _quote_batch(codes)
            batch = []
            for code in codes:
                key = keys[code]
                industry = industries[key] or {}
                quote = {} if _delisted(key) else quotes.get(code, {})  # 退市股按无有效报价剔除
                batch.append({"f12": code, "f14": quote.get("name") or industry.get("code_name"),
                              "f2": quote.get("price"), "f20": quote.get("mv"),
                              "f100": industry.get("industry"), "f26": _listed(key)})
            pages.write((json.dumps(batch, ensure_ascii=False) + "\n").encode("utf-8"))
            pages.flush()
            saved.update((item["f12"], item) for item in batch)

    items = [saved[code] for code in keys]
    cache = OUT / "universe_list.json"
    tmp = cache.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    tmp.replace(cache)
    return items, len(items)


def prefilter(items):
    """返回 (待打分, 各剔除原因计数)。市值分界在全部有效报价股票上计算。"""
    live = [x for x in items if isinstance(x.get("f2"), (int, float)) and x["f2"] > 0
            and isinstance(x.get("f20"), (int, float)) and x["f20"] > 0]
    mvs = sorted(x["f20"] for x in live)
    cut = mvs[int(len(mvs) * 0.3)] if mvs else None
    cutoff_date = int(f"{date.today().year - 5}{date.today():%m%d}")
    keep, drop = [], {"无有效报价": len(items) - len(live), "ST/退市": 0, "金融股": 0, "上市不满5年": 0, "市值最小30%": 0}
    for x in live:
        name, ind, listed = x.get("f14") or "", industry_for_rules(x.get("f100")) or "", x.get("f26")
        if "ST" in name.upper() or "退" in name:
            drop["ST/退市"] += 1
        elif any(k in ind for k in FINANCIAL):
            drop["金融股"] += 1
        elif not isinstance(listed, int) or listed > cutoff_date:
            drop["上市不满5年"] += 1
        elif x["f20"] < cut:
            drop["市值最小30%"] += 1
        else:
            keep.append(x)
    return keep, drop, cut


def one(x):
    code = x["f12"]
    quote = {"f43": x["f2"] * 100, "f58": x["f14"], "f116": x["f20"], "f127": x["f100"]}
    for attempt in range(2):
        try:
            d = fetch(code, quote)
            return {"input": d, "result": evaluate(d)}
        except (RequestBudgetExceeded, DatacenterCircuitOpen):
            raise
        except Exception as e:
            err = repr(e)
            if attempt == 0:
                time.sleep(3)
    return {"result": {"code": code, "error": err}}


def main():
    limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else None
    OUT.mkdir(parents=True, exist_ok=True)
    page_sleep = float(sys.argv[sys.argv.index("--page-sleep") + 1]) if "--page-sleep" in sys.argv else 0
    items, total = universe(page_sleep=page_sleep)
    keep, drop, cut = prefilter(items)
    (OUT / "universe.json").write_text(json.dumps(
        {"列表返回": len(items), "接口总数": total, "剔除": drop, "待打分": len(keep), "市值分界": cut}, ensure_ascii=False, indent=1))
    print("universe", len(items), total, drop, "keep", len(keep), "cut", cut, flush=True)
    raw = OUT / "raw.jsonl"
    n, fails = 0, 0
    with raw.open("a+b") as f, (OUT / "inputs.jsonl").open("a", encoding="utf-8") as fin, ThreadPoolExecutor(3) as ex:
        done = {r["code"] for r in _checkpoint_rows(f) if "error" not in r}
        todo = [x for x in keep if x["f12"] not in done][:limit]
        for fu in as_completed([ex.submit(one, x) for x in todo]):
            try:
                pair = fu.result()
            except (RequestBudgetExceeded, DatacenterCircuitOpen):
                ex.shutdown(wait=False, cancel_futures=True)
                raise
            r = pair["result"]
            if "input" in pair:
                fin.write(json.dumps(pair["input"], ensure_ascii=False, default=str) + "\n")
                fin.flush()
            f.write((json.dumps(r, ensure_ascii=False, default=str) + "\n").encode("utf-8"))
            f.flush()
            n += 1
            fails = fails + 1 if "error" in r else 0
            if n % 200 == 0:
                print(n, "/", len(todo), flush=True)
            if fails >= 20:
                print("stop: 连续失败20只", r.get("error"), flush=True)
                ex.shutdown(wait=False, cancel_futures=True)
                break
    print("done", n, flush=True)


if __name__ == "__main__":
    main()
