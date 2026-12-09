"""腾讯 A 股批量报价和不复权日线。"""
import json
import math
import os
import re
import threading
import time
import urllib.request

QUOTE_URL = "https://qt.gtimg.cn/q="
DAILY_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param="
QUOTE_BATCH_SIZE = 60
_QUOTE_LINE = re.compile(r'^v_(\w+)="([^"]*)";?\s*$', re.MULTILINE)
_REQUEST_LOCK = threading.Lock()
_LAST_REQUEST = None


def build_opener():
    proxy = os.environ.get("STOCK_PROXY")
    proxies = {"http": proxy, "https": proxy} if proxy else {}
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies))


OPENER = build_opener()


def _read(url):
    global _LAST_REQUEST
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with _REQUEST_LOCK:
        if _LAST_REQUEST is not None:
            delay = _LAST_REQUEST + 0.3 - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        _LAST_REQUEST = time.monotonic()
        with OPENER.open(req, timeout=8) as response:
            return response.read()


def _symbol(code):
    if not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError(f"股票代码格式错误：{code}")
    return ("sh" if code.startswith(("5", "6")) else "sz") + code


def _number(value):
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def quotes(codes):
    """按六位代码返回报价，缺失代码不入表，停牌零价保留。总市值单位为元。"""
    symbols = list(dict.fromkeys(_symbol(code) for code in codes))
    out = {}
    for start in range(0, len(symbols), QUOTE_BATCH_SIZE):
        batch = symbols[start:start + QUOTE_BATCH_SIZE]
        body = _read(QUOTE_URL + ",".join(batch)).decode("gbk")
        lines = _QUOTE_LINE.findall(body)
        if not lines:
            raise ValueError("腾讯报价响应格式异常")
        for symbol, record in lines:
            if symbol not in batch:
                continue
            fields = record.split("~")
            if len(fields) <= 45 or fields[2] != symbol[2:]:
                continue
            price, mv = _number(fields[3]), _number(fields[45])
            if price is not None:
                out[fields[2]] = {"price": price, "name": fields[1],
                                  "mv": round(mv * 100_000_000) if mv is not None else None}
    return out


def parse_daily(payload, code, *, adjusted=False):
    """解析日线响应，输出按日期升序的 (日期, 收, 高)。"""
    if payload.get("code") != 0:
        raise ValueError(f"腾讯日线接口异常：{payload.get('code')} {payload.get('msg')}")
    stock = payload["data"][_symbol(code)]
    key = "qfqday" if adjusted and "qfqday" in stock else "day"
    if key not in stock:
        raise ValueError(f"腾讯日线响应缺少 {code} 的不复权日线")
    return sorted((row[0], float(row[2]), float(row[3])) for row in stock[key])


def daily(code, *, adjusted=False):
    adjustment = "qfq" if adjusted else ""
    payload = json.loads(_read(f"{DAILY_URL}{_symbol(code)},day,,,800,{adjustment}"))
    return parse_daily(payload, code, adjusted=adjusted)
