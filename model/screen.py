#!/usr/bin/env python3
"""全 A 筛选：python3 model/screen.py [--limit N] [--out 目录] [--page-sleep 秒]。

股票列表逐页保存，可断点续跑。--page-sleep 默认 1.5 秒，另加 0～0.5 秒抖动。
设置 STOCK_PROXY（如 http://127.0.0.1:7890）可切换 HTTP 和 HTTPS 出口，默认直连。
"""
import json, random, sys, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from rules import FINANCIAL
from score import RequestBudgetExceeded, evaluate, fetch, get

FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"  # 沪深主板、创业板、科创板，不含北交所
PAGE_SLEEP = 1.5
PAGE_RETRIES = (5, 15, 45, 120)
OUT = Path(__file__).parent.parent / "results" / f"{date.today().isoformat()}-v0.3"
if "--out" in sys.argv:
    OUT = Path(sys.argv[sys.argv.index("--out") + 1])


def fetch_universe_page(page, received):
    url = (f"https://push2.eastmoney.com/api/qt/clist/get?pn={page}&pz=100&po=0&np=1&fltt=2&fid=f12"
           f"&fs={FS}&fields=f12,f14,f2,f20,f100,f26")
    for delay in (*PAGE_RETRIES, None):
        try:
            data = get(url, waits=())["data"]
            total, diff = data["total"], data["diff"]
            if diff is None:
                diff = []
            if not isinstance(total, int) or total < 0 or not isinstance(diff, list):
                raise ValueError(f"股票列表第 {page} 页响应格式异常")
            if not diff and received < total:
                raise ValueError(f"股票列表第 {page} 页为空，尚未达到接口总数 {total}")
            if any(not isinstance(item, dict) or not item.get("f12") for item in diff):
                raise ValueError(f"股票列表第 {page} 页缺少股票代码")
            return {"page": page, "total": total, "diff": diff}
        except RequestBudgetExceeded:
            raise
        except Exception:
            if delay is None:
                raise
            time.sleep(delay)


def universe(page_sleep=PAGE_SLEEP):
    items, page, total = [], 0, None
    OUT.mkdir(parents=True, exist_ok=True)
    try:
        with (OUT / "universe_pages.jsonl").open("a+b") as pages:
            pages.seek(0)
            while line := pages.readline():
                try:
                    saved = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    if line.endswith(b"\n"):
                        raise
                    # 进程中断可能留下半行，重新抓取这一页。
                    pages.truncate(pages.tell() - len(line))
                    break
                if saved["page"] != page + 1:
                    raise ValueError(f"股票列表断点缺少第 {page + 1} 页")
                items.extend(saved["diff"])
                page, total = saved["page"], saved["total"]
                if not line.endswith(b"\n"):
                    pages.write(b"\n")
                    break

            while total is None or len(items) < total:
                saved = fetch_universe_page(page + 1, len(items))
                pages.write((json.dumps(saved, ensure_ascii=False) + "\n").encode("utf-8"))
                pages.flush()
                items.extend(saved["diff"])
                page, total = saved["page"], saved["total"]
                if len(items) < total:
                    time.sleep(page_sleep + random.uniform(0, 0.5))

        items = list({x["f12"]: x for x in items}.values())
        cache = OUT / "universe_list.json"
        tmp = cache.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        tmp.replace(cache)
        return items, total
    except (Exception, KeyboardInterrupt):
        print(f"股票列表已拿到第 {page} 页，重跑会从下一页续跑，换出口可设 STOCK_PROXY。", flush=True)
        raise


def prefilter(items):
    """返回 (待打分, 各剔除原因计数)。市值分界在全部有效报价股票上计算。"""
    live = [x for x in items if isinstance(x.get("f20"), (int, float)) and x["f20"] > 0]
    mvs = sorted(x["f20"] for x in live)
    cut = mvs[int(len(mvs) * 0.3)]
    cutoff_date = int(f"{date.today().year - 5}{date.today():%m%d}")
    keep, drop = [], {"无有效报价": len(items) - len(live), "ST/退市": 0, "金融股": 0, "上市不满5年": 0, "市值最小30%": 0}
    for x in live:
        name, ind, listed = x.get("f14") or "", x.get("f100") or "", x.get("f26")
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
    time.sleep(0.3)
    for attempt in range(2):
        try:
            d = fetch(code, quote)
            return {"input": d, "result": evaluate(d)}
        except Exception as e:
            err = repr(e)
            time.sleep(3)
    return {"result": {"code": code, "error": err}}


def main():
    limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else None
    OUT.mkdir(parents=True, exist_ok=True)
    cache = OUT / "universe_list.json"
    if cache.exists():  # 同一天只拉一次全市场列表
        items = json.loads(cache.read_text())
        total = len(items)
    else:
        page_sleep = float(sys.argv[sys.argv.index("--page-sleep") + 1]) if "--page-sleep" in sys.argv else PAGE_SLEEP
        items, total = universe(page_sleep=page_sleep)
    keep, drop, cut = prefilter(items)
    (OUT / "universe.json").write_text(json.dumps(
        {"列表返回": len(items), "接口总数": total, "剔除": drop, "待打分": len(keep), "市值分界": cut}, ensure_ascii=False, indent=1))
    print("universe", len(items), total, drop, "keep", len(keep), "cut", cut, flush=True)
    raw = OUT / "raw.jsonl"
    done = set()
    if raw.exists():
        for line in raw.read_text().splitlines():
            r = json.loads(line)
            if "error" not in r:
                done.add(r["code"])
    todo = [x for x in keep if x["f12"] not in done][:limit]
    lock, n, fails = threading.Lock(), [0], [0]
    with raw.open("a") as f, (OUT / "inputs.jsonl").open("a") as fin, ThreadPoolExecutor(3) as ex:
        for fu in as_completed([ex.submit(one, x) for x in todo]):
            pair = fu.result()
            r = pair["result"]
            with lock:
                if "input" in pair:
                    fin.write(json.dumps(pair["input"], ensure_ascii=False, default=str) + "\n")
                    fin.flush()
                f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
                f.flush()
                n[0] += 1
                fails[0] = fails[0] + 1 if "error" in r else 0
                if n[0] % 200 == 0:
                    print(n[0], "/", len(todo), flush=True)
                if fails[0] >= 20:  # 大概率被限流，停下而不是继续请求
                    print("stop: 连续失败20只", r.get("error"), flush=True)
                    ex.shutdown(wait=False, cancel_futures=True)
                    break
    print("done", n[0], flush=True)


if __name__ == "__main__":
    main()
