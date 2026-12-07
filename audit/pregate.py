"""Issue #3 回测前核验。下载缓存位于 data/cache，可离线复读。"""
import csv
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import random
import re
import subprocess
import sys
import time

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "model"))
import pit_check
import pit_data

PIT = pit_data.PIT
CACHE = ROOT / "data/cache"
OUT = ROOT / "results" / f"pregate-{date.today()}"
SEED = 3
CN = "http://www.cninfo.com.cn"
CSI = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
DIRECT = "env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY"
PASS, FAIL, TODO = "通过", "未通过", "待人工"


def dump(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def table(path, rows):
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


class Fetch:
    def __init__(self):
        self.session = requests.Session()
        self.session.trust_env = False
        self.count = 0
        self.last = 0

    def get(self, source, name, url, data=None):
        path = CACHE / source / name
        if path.exists():
            return path
        if self.count >= 300:
            raise SystemExit(f"300 次请求已用完。续跑 {DIRECT} python3 audit/pregate.py")
        time.sleep(max(0, self.last + .55 - time.monotonic()))
        self.count += 1
        self.last = time.monotonic()
        print(f"[{self.count}/300] {source} {name}", flush=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        try:
            response = self.session.request("GET" if data is None else "POST", url, data=data,
                                            headers={"User-Agent": "Mozilla/5.0", "Referer": CN + "/"},
                                            timeout=(15, 60), allow_redirects=False, stream=True)
            response.raise_for_status()
            if response.is_redirect:
                raise ValueError("接口重定向")
            if name.endswith(".json"):
                body = response.content
                json.loads(body)
                tmp.write_bytes(body)
            else:
                deadline = time.monotonic() + 150
                first = True
                with tmp.open("wb") as f:
                    for chunk in response.iter_content(chunk_size=65536):
                        if time.monotonic() > deadline:
                            raise TimeoutError("下载超过 150 秒")
                        if not chunk:
                            continue
                        if first:
                            if not chunk.startswith(b"%PDF"):
                                raise ValueError("附件不是 PDF")
                            first = False
                        f.write(chunk)
                if first:
                    raise ValueError("附件为空")
            tmp.replace(path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return path

    def query(self, start, end, stock="", key="", category=""):
        params = dict(pageNum=1, pageSize=30, column="szse", tabName="fulltext", plate="",
                      stock=stock, searchkey=key, secid="", category=category, trade="",
                      seDate=f"{start}~{end}", sortName="", sortType="", isHLtitle="false")
        name = hashlib.sha256(json.dumps(params).encode()).hexdigest()[:24] + ".json"
        path = self.get("cninfo", name, CN + "/new/hisAnnouncement/query", params)
        return json.loads(path.read_bytes())["announcements"] or []

    def pdf(self, row):
        url = "http://static.cninfo.com.cn/" + row["adjunctUrl"]
        path = self.get("cninfo", row["announcementId"] + ".pdf", url)
        txt = path.with_suffix(".txt")
        if not txt.exists():
            subprocess.run(["pdftotext", "-layout", str(path), str(txt)], check=True)
        return txt.read_text(), url


def samples(universe):
    rng = random.Random(SEED)
    live, dead = [], []
    calendar = set()
    active_ends = []
    for code in sorted(set().union(*universe.values())):
        d = pit_data.load(code)
        calendar.update(b["date"] for b in d["daily"] if b["tradestatus"] == "1")
        basic = d["basic"][0]
        if not basic["outDate"] and d["daily"]:
            active_ends.append(d["daily"][-1]["date"])
        years = sorted({r["statDate"][:4] for r in d["fin"]["profit"]
                        if r["statDate"].endswith("-12-31") and "2016" <= r["statDate"][:4] <= "2025"
                        and r.get("pubDate") and basic["ipoDate"] <= r["statDate"]
                        and (not basic["outDate"] or basic["outDate"] >= r["pubDate"])})
        if years:
            (dead if basic["outDate"] and basic["outDate"] <= max(universe) else live).append((code, years))
    draw = rng.sample(dead, 5) + rng.sample(live, 15)
    common_end = min(active_ends)
    return [(code, rng.choice(years)) for code, years in draw], sorted(d for d in calendar if min(universe) <= d <= common_end)


def plain(row):
    return re.sub(r"<[^>]+>|\s+", "", row["announcementTitle"])


def parse_impl_div(text):
    """从权益分派/利润分配实施公告提取明确的税前现金分红总额（元）。"""
    c = re.sub(r"\s+", "", text)
    for pat in (
        r"(?:实际(?:派发|现金分红)?(?:的)?(?:现金)?(?:分红|股利)?总?(?:金额|额)|调整后的利润分配总额)[为：:=]*(?:[^。]{0,60}?即)?(?:[\d,]+股×[\d.]+元(?:/\d+股)?=)?([\d,]+(?:\.\d+)?)(万)?元",
        r"(?:共计|合计)(?:拟)?(?:派发|分配)(?:现金)?(?:红利|股利)?(?:总额)?(?:人民币)?([\d,]+(?:\.\d+)?)(万)?元",
    ):
        m = re.search(pat, c)
        if m:
            return float(m.group(1).replace(",", "")) * (10000 if m.group(2) else 1)
    if "回购" not in c and "差异化" not in c:
        m = re.search(r"以[^。]{0,40}?总股本([\d,]+)股为基数[^。]{0,40}?每(10)?股派(?:发现金(?:红利|股利)?)?(?:人民币)?([\d.]+)元", c)
        if m:
            return float(m.group(1).replace(",", "")) * float(m.group(3)) / (10 if m.group(2) else 1)
    return None


def annual_check(net, code, year, stock):
    d = pit_data.load(code)
    period = year + "-12-31"
    p = pit_data.known(d["fin"]["profit"], "9999").get(period, {})
    dy = pit_data.dividends(d["dividend"], d["fin"]["profit"], "9999")
    paid = pit_data.paid_of(dy, int(year), "9999")["paid"]
    row = dict(code=code, year=year, delisted=d["basic"][0]["outDate"] or None,
               pit_profit=pit_data.num(p.get("netProfit")), pit_pub=p.get("pubDate"), pit_dividend=paid,
               official_pub=None, official_profit=None, official_dividend=None, annual_url=None,
               dividend_sources=None, pub_check=TODO, profit_check=TODO, dividend_check=TODO, note=None)
    notes = []
    annual_text = ""
    try:
        if not stock:
            raise ValueError("巨潮证券 ID 待定位")
        y = int(year) + 1
        records = net.query(f"{y}-01-01", f"{y}-12-31", stock, category="category_ndbg_szsh;")
        base = [r for r in records if r["secCode"] == code[-6:] and re.search(year + r"年(?:度|年度)?报告", plain(r))
                and not re.search("摘要|英文|更正|修订|取消|说明|审计|董事|提示|意见|补充", plain(r))]
        full = [r for r in base if "更新" not in plain(r)] or base
        if full:
            first = min(full, key=lambda r: r["announcementTime"])
            annual_text, row["annual_url"] = net.pdf(first)
            row["official_pub"] = first["adjunctUrl"].split("/")[1]
            row["pub_check"] = PASS if row["official_pub"] == row["pit_pub"] else FAIL
            # 只接受合并利润表内以元列示的本期净利润行，排除母公司和上期值。
            for part in re.split(r"合\s*并\s*利\s*润\s*表", annual_text)[1:]:
                head = part[:11500]
                u = re.search(r"单位[^。\n]{0,12}?(?:人民币)?元", head[:900])
                if not u or re.search(r"[万千]元", u.group(0)):
                    continue
                matched = re.search(r'(?m)^\s*[四五]、\s*净利润[^\n\d]*?\s+(-?[\d,]+\.\d{2})\s+', head)
                if matched:
                    row["official_profit"] = float(matched[1].replace(",", ""))
                    row["profit_check"] = compare(row["pit_profit"], row["official_profit"])
                    break
    except (requests.RequestException, ValueError, OSError, subprocess.SubprocessError, TimeoutError) as exc:
        notes.append(f"年报:{exc}")
    try:
        if not stock:
            raise ValueError("巨潮证券 ID 待定位")
        y = int(year) + 1
        # 收集同财年所有实施文件供复核，避免把预案、单一末期分配当全年值。
        records = net.query(f"{year}-01-01", f"{y}-12-31", stock, key="权益分派实施")
        impl = [r for r in records if year in plain(r) and "实施" in plain(r) and r["secCode"] == code[-6:]
                and not re.search("回购|预案|调整|提示|更正|取消", plain(r))]
        if not impl or (paid and len(impl) == 1 and any("半年度" in plain(r) or "中期" in plain(r) for r in impl)):
            extra = net.query(f"{year}-01-01", f"{y}-12-31", stock, key="实施")
            seen_ids = {r["announcementId"] for r in impl}
            for r in extra:
                t = plain(r)
                if (r["secCode"] == code[-6:] and r["announcementId"] not in seen_ids and year in t and "实施" in t
                        and re.search("权益分派|利润分配|分红派息", t) and not re.search("回购|预案|调整|提示|更正|取消", t)):
                    impl.append(r)
                    seen_ids.add(r["announcementId"])
        if impl:
            parsed = [net.pdf(r) for r in impl]
            row["dividend_sources"] = " ".join(u for _, u in parsed)
            amts = [parse_impl_div(txt) for txt, _ in parsed]
            if all(a is not None for a in amts):
                row["official_dividend"] = round(sum(amts), 2)
                row["dividend_check"] = compare(row["pit_dividend"], row["official_dividend"])
        elif annual_text:
            compact_ann = re.sub(r"\s+", "", annual_text)
            if re.search(rf"(?:{year}年度?|本次|本报告期)(?:的)?(?:利润分配|现金分红)(?:的)?(?:预案|方案)为[：:]*(?:拟)?(?:不进行利润分配|不分配|不派发现金红利)|公司(?:拟定{year}年度|计划)?不派发现金红利|{year}年度[^。]{{0,20}}不进行利润分配", compact_ann):
                row["official_dividend"] = 0.0
                row["dividend_check"] = compare(row["pit_dividend"], 0.0)
    except (requests.RequestException, ValueError, OSError, subprocess.SubprocessError, TimeoutError) as exc:
        notes.append(f"分红:{exc}")
    if notes:
        row["note"] = "；".join(notes)
    return row


def compare(pit, official):
    if pit is None or official is None:
        return TODO
    return PASS if abs(pit - official) <= abs(official) * .02 else FAIL


def st_sample(net, universe):
    # 用官方公告建抽样框，能抽到 PIT 漏标的事件。跨年查询实施与撤销窗口。
    pool = {}
    eligible = {c[-6:] for codes in universe.values() for c in codes}
    for year in range(2017, 2027):
        for key, month in [("实施风险警示", "04"), ("撤销风险警示", "06")]:
            rows = net.query(f"{year}-{month}-01", f"{year}-{month}-30", key=key)
            for r in rows:
                t = plain(r)
                if (r["secCode"] in eligible and re.search("实施|撤销", t) and "风险警示" in t
                        and not re.search("申请|进展|提示|可能|继续|回复|延期|核查|尚未|澄清|更正|补充|律师|停牌进展", t)):
                    pool[r["announcementId"]] = r
    return random.Random(SEED).sample(sorted(pool.values(), key=lambda r:r["announcementId"]), 30)


def st_check(net, r, code_map=None):
    code = (code_map or {}).get(r["secCode"]) or (("sh." if r["secCode"].startswith("6") else "sz.") + r["secCode"])
    row = dict(code=code, title=plain(r), id=r["announcementId"], url=None, effective=None,
               expected=None, isST=None, check=TODO, note=None)
    try:
        text, row["url"] = net.pdf(r)
        compact = re.sub(r"\s+", "", text)
        lead = re.split(r"一、", compact, maxsplit=1)[0]
        def extract(txt):
            md = re.findall(
                r"(?:起始日|起始日期|开始日|实施日|实施日期|撤销日期|撤销日|复牌日)[为：:自]*(20\d{2})年(\d{1,2})月(\d{1,2})日"
                r"|自(20\d{2})年(\d{1,2})月(\d{1,2})日(?:（[^）]{1,6}）)?(?:开市)?起(?:复牌并)?(?:实施|撤销|被实行)"
                r"|将于(20\d{2})年(\d{1,2})月(\d{1,2})日(?:（[^）]{1,6}）)?(?:开市)?起(?:复牌并)?(?:实施|撤销)",
                txt,
            )
            ds = sorted({date(*map(int, [x for x in m if x])).isoformat() for m in md})
            mn = re.findall(r'(?:变更为|变为|更名为|仍为)[：:]*[“「"]+([^”」"]{2,14})[”」"]+', txt)
            ns = [n for n in mn if "%" not in n and not n.isdigit()]
            return ds, ns
        # 用实施后的简称判定，当撤销一种警示但继续另一种时仍是 ST；优先读取提示区避免正文历史回顾干扰。
        dates, names = extract(lead)
        if len(dates) != 1 or not names:
            dates2, names2 = extract(compact)
            dates = dates if len(dates) == 1 else dates2
            names = names or names2
        flags = {int("ST" in n.upper()) for n in names}
        if len(dates) == 1 and len(flags) == 1:
            check_st_day(row, code, dates[0], next(iter(flags)))
    except (requests.RequestException, ValueError, OSError, subprocess.SubprocessError, TimeoutError) as exc:
        row["note"] = str(exc)
    return row


def check_st_day(row, code, day, expected):
    bar = next((b for b in pit_data.load(code)["daily"] if b["date"] == day), {})
    flag = bar.get("isST")
    row.update(effective=day, expected=expected, isST=flag,
               check=TODO if flag not in ("0", "1") else PASS if int(flag) == expected else FAIL)


def benchmarks(net, calendar):
    output, levels = {}, {d: {"day": d} for d in calendar}
    for total, price in [("H00300", "000300"), ("H00922", "000922")]:
        for code in (total, price):
            a, b = [s.replace("-", "") for s in (calendar[0], calendar[-1])]
            try:
                url = f"{CSI}?indexCode={code}&startDate={a}&endDate={b}"
                path = net.get("csindex", f"{code}-{a}-{b}.json", url)
                rows = json.loads(path.read_bytes())["data"]
                vals = {date.fromisoformat(r["tradeDate"][:4]+"-"+r["tradeDate"][4:6]+"-"+r["tradeDate"][6:]).isoformat():r["close"]
                        for r in rows if r["indexCode"] == code and r["close"] and r["close"] > 0}
                if not all(d in vals for d in calendar):
                    raise ValueError("交易日覆盖不完整")
                for d in calendar:
                    levels[d][code] = vals[d]
                output[total] = dict(code=code, gate=PASS if code == total else "数据不足", url=url)
                break
            except (ValueError, KeyError, TypeError, requests.RequestException) as exc:
                output[total] = dict(code=None, gate="数据不足", note=str(exc))
    table(OUT / "benchmarks.csv", list(levels.values()))
    return output


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    universe = json.loads((PIT / "universe.json").read_bytes())
    draw, calendar = samples(universe)
    net = Fetch()
    bench = benchmarks(net, calendar)
    org = json.loads(net.get("cninfo", "stock-list.json", CN+"/new/data/szse_stock.json").read_bytes())
    stocks = {r["code"]:r["code"]+","+r["orgId"] for r in org["stockList"]}
    annual = [annual_check(net, c, y, stocks.get(c[-6:])) for c, y in draw]
    table(OUT / "annual.csv", annual)
    code_map = {c[-6:]: c for codes in universe.values() for c in codes}
    st = [st_check(net, r, code_map) for r in st_sample(net, universe)]
    table(OUT / "st.csv", st)
    cov = pit_check.check(PIT)
    dump(OUT / "coverage.json", cov)
    report(annual, st, cov, bench)


def report(annual, st, cov, bench):
    checks = [r[k] for r in annual for k in ("pub_check", "profit_check", "dividend_check")]
    mismatch = sum(r["check"] == FAIL for r in st)
    match = sum(r["check"] == PASS for r in st)
    gates = dict(财报分红=FAIL if FAIL in checks else TODO if TODO in checks else PASS,
                 ST=FAIL if mismatch >= 2 else PASS if match >= 29 else TODO,
                 覆盖率=PASS if all(r["gate"] == PASS for r in cov) else FAIL,
                 基准=PASS if all(r["gate"] == PASS for r in bench.values()) else "数据不足")
    dump(OUT / "gates.json", dict(gates=gates, benchmarks=bench))
    lines = ["# 回测前数据门槛", "", "固定种子 3。从各评价日股票池的并集分层抽取 5 家已退市、15 家其他公司，再随机选一个有年报的在市年度。"
             "净利润按合并口径、分红按财年税前现金总额逐笔核对，金额容差 2%，首次正式年报公告日须相同。"
             "ST 从巨潮 2017～2026 年 4 月实施、6 月撤销检索的首批公告随机抽样，实施后简称决定预期状态。", "",
             "|门槛|结论|依据|", "|---|---|---|",
             f"|财报与分红|{gates['财报分红']}|60 项中通过 {checks.count(PASS)}、未通过 {checks.count(FAIL)}、待人工 {checks.count(TODO)}，见 annual.csv|",
             f"|ST|{gates['ST']}|30 项中一致 {match}、不一致 {mismatch}，其余待人工，见 st.csv|",
             f"|覆盖率|{gates['覆盖率']}|20 个评价日中 {sum(r['gate']==PASS for r in cov)} 个不超过 5%，详见 coverage.json|",
             f"|基准|{gates['基准']}|{bench}，逐交易日收盘点位见 benchmarks.csv|"]
    if any(r[k] == FAIL for r in annual for k in ("pub_check", "profit_check", "dividend_check")) or mismatch:
        lines.extend(["", "## 未通过明细", ""])
        for r in annual:
            for label, pk, ok, ck in [
                ("公告日", "pit_pub", "official_pub", "pub_check"),
                ("净利润", "pit_profit", "official_profit", "profit_check"),
                ("分红", "pit_dividend", "official_dividend", "dividend_check"),
            ]:
                if r[ck] == FAIL:
                    lines.append(f"- {r['code']} {r['year']} 年 {label}：快照 `{r[pk]}` vs 官方 `{r[ok]}`")
        for r in st:
            if r["check"] == FAIL:
                lines.append(f"- {r['code']} 公告 {r['id']} {r['title']}：预期 `{r['expected']}` vs 快照 `{r['isST']}`")
    lines.extend(["", "## 待人工清单", "",
                  "原件地址及快照值见对应 CSV。财报须定位合并利润表及计量单位，分红须复核全部实施方案和零分配决议。ST 须核对生效日及变更后简称。", ""])
    todo_items = []
    for r in annual:
        keys = [label for label, k in [("公告日","pub_check"),("净利润","profit_check"),("分红","dividend_check")] if r[k] == TODO]
        if keys:
            todo_items.append(f"- {r['code']} {r['year']} 年 " + "、".join(keys))
    for r in st:
        if r["check"] == TODO:
            todo_items.append(f"- {r['code']} 公告 {r['id']} {r['title']}")
    lines.extend(todo_items or ["无"])
    lines.extend(["", "## 复现", "", f"`{DIRECT} python3 audit/pregate.py`。下载原件按来源缓存至 data/cache/。"])
    (OUT / "README.md").write_text("\n".join(lines)+"\n")


if __name__ == "__main__":
    main()
