#!/usr/bin/env python3
"""离线比较 PIT 评价日名单和冻结 v0.3.2；另做同输入规则对比。禁止联网。"""
import argparse
import csv
from collections import Counter
from datetime import date
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'model'))
import pit_data
from historical_industry import lookup as industry_at
from recompute import read_lines
from report import load, split
from rules import blue_chip, clean_years, dividend_years, grade, score
from score import stats_from_daily

# 每一项保存实际得分，便于解释名单差异；与 rules.score 的总和交叉检查。
SCORED = ('ROE中位数', 'ROE最低值', '毛利率极差', '现金流利润比', '收入增长',
          '盈利收益率', '现金流收益率', '可持续股息率', '连续分红', '分红率',
          '分红覆盖融资', '资产负债率', '净现金', '商誉')
OMITTED = ('分红覆盖融资', '净现金', '商誉')


def points(m):
    def tier(v, tiers):
        return next((p for t, p in tiers if v is not None and v >= t), 0)
    payout, dr = m['payout'], m['debt_ratio']
    out = dict(zip(SCORED, (
        tier(m['roe_med'], [(15, 12), (12, 8), (8, 4)]),
        4 if m['roe_min'] is not None and m['roe_min'] >= 8 else 0,
        4 if m['gm_range'] is not None and m['gm_range'] <= 8 else 0,
        tier(m['ocf_np'], [(1, 7), (.8, 4)]),
        3 if m['rev_cagr'] is not None and m['rev_cagr'] >= 8 else 0,
        tier(m['ep'], [(8, 12), (6, 8), (4, 4)]),
        tier(m['fcf_yield'], [(6, 12), (4, 8), (2, 4)]),
        tier(m['sust_yield'], [(4, 6), (2.5, 3)]),
        8 if m['paid_years'] == 5 else 0,
        0 if payout is None else 7 if 30 <= payout <= 100 else 3 if payout >= 10 else 0,
        5 if m.get('invest_vs_paid') else 0,
        0 if dr is None else 7 if dr <= 40 else 4 if dr <= 60 else 0,
        7 if m.get('net_cash') else 0,
        6 if m.get('gw_ratio') is not None and m['gw_ratio'] <= 10 else 0)))
    assert sum(out.values()) == score(m)['总分']
    return out


def v11_metrics(x, vol):
    """不调用实盘 metrics，防止 B4/B5 或 v0.3.3 混入 v1.1。"""
    y = clean_years(x['years'])
    dy, _ = dividend_years(x['years'])
    def vals(key, rows=y):
        v = [r.get(key) for r in rows]
        return v if len(v) == 5 and None not in v else None
    def total(key, rows=y):
        v = vals(key, rows)
        return sum(v) if v is not None else None
    def median(v):
        return sorted(v)[2] if v is not None else None
    np5, ocf5, all5 = total('np'), total('ocf'), total('np_all')
    paid, div_np = total('paid', dy), total('np', dy)
    ocf_avg = ocf5 / 5 if ocf5 is not None else None
    roe, gm, mv, ttm = vals('roe'), vals('gm'), x['mv'], x['ttm_np']
    rev = vals('rev')
    return dict(roe_med=median(roe), roe_min=min(roe) if roe is not None else None,
                gm_range=max(gm)-min(gm) if gm is not None else None,
                ocf_np=ocf5/all5 if ocf5 is not None and all5 is not None and all5 > 0 else None,
                rev_cagr=((rev[0]/rev[-1])**.25-1)*100 if rev and rev[0] > 0 and rev[-1] > 0 else None,
                ep=ttm/mv*100 if ttm is not None and mv else None,
                fcf_yield=ocf_avg/mv*100 if ocf_avg is not None and mv else None,
                sust_yield=max(min(paid/5, ocf_avg, ttm), 0)/mv*100
                    if None not in (paid, ocf_avg, ttm) and mv else None,
                paid_years=sum(r['paid'] > 0 for r in dy) if paid is not None else None,
                payout=paid/div_np*100 if paid is not None and div_np is not None and div_np > 0 else None,
                debt_ratio=x['debt_ratio'], invest_vs_paid=None, net_cash=None, gw_ratio=None,
                vol=vol, np5_nonpositive=np5 is not None and np5 <= 0,
                loss_3y=any(r.get('np') is not None and r['np'] < 0 for r in y[:3]),
                ttm_loss=ttm is not None and ttm < 0)


def v11_evaluate(x, vol):
    m = v11_metrics(x, vol)
    item = points(m)
    raw = sum(v for k, v in item.items() if k not in OMITTED)
    total = raw / 82 * 100
    veto = []
    if x.get('st'):
        veto.append('ST/退市风险')
    if m['loss_3y'] or m['ttm_loss']:
        veto.append('近3年或TTM亏损')
    if m['np5_nonpositive']:
        veto.append('5年累计利润非正')
    if m['ocf_np'] is not None and m['ocf_np'] < .6:
        veto.append('5年现金流/利润<0.6')
    missing = pit_data.missing(x)
    return dict(code=x['code'].split('.')[-1], name=x['name'], mv=x['mv'], metrics=m,
                总分=total, 原始分=raw, 等级=grade(total, veto, missing), 排雷=veto, 缺数据=missing,
                蓝筹条件=blue_chip(x['mv'], m), items=item, prefilter=[])


def pit_vol(d, day):
    """只用评价日前的日线及已生效后复权因子，返回月波动率。"""
    if 'adjust' not in d:
        return None
    events = sorted((r['dividOperateDate'], pit_data.num(r.get('backAdjustFactor')))
                    for r in d['adjust'] if r.get('dividOperateDate', '') < day)
    if any(f is None or f <= 0 for _, f in events):
        return None
    rows, factor, i = [], 1.0, 0
    for b in sorted(d.get('daily') or [], key=lambda r: r['date']):
        when = b['date']
        if when >= day:
            continue
        while i < len(events) and events[i][0] <= when:
            factor = events[i][1]; i += 1
        close, high = pit_data.num(b.get('close')), pit_data.num(b.get('high'))
        if close is not None and high is not None and close > 0 and high > 0:
            rows.append((when, close * factor, high * factor))
    return stats_from_daily(rows)[1] if rows else None


def compare(a, b):
    a, b = set(a), set(b)
    union = a | b
    return dict(a_count=len(a), b_count=len(b), intersection=len(a & b), union=len(union),
                jaccard=len(a & b)/len(union) if union else None,
                a_only=sorted(a-b), b_only=sorted(b-a), common=sorted(a & b))


def membership_reason(r, cutoff):
    if r is None:
        return '没有本地输入'
    reasons = list(r.get('prefilter') or [])
    if r.get('等级') != '合格':
        reasons += [r.get('等级', '未知')] + r.get('排雷', []) + r.get('缺数据', [])
    m = r['metrics']
    if not r.get('蓝筹条件'):
        if r.get('mv') is None or r['mv'] < 200e8:
            reasons.append('市值不足200亿/未知')
        if m.get('paid_years') != 5:
            reasons.append('未连续5年分红/未知')
        p = m.get('payout')
        if p is None or not 30 <= p <= 80:
            reasons.append('5年分红率不在30%~80%/未知')
    vol = m.get('vol')
    if vol is None:
        reasons.append('波动率未知')
    elif cutoff is None or vol > cutoff:
        reasons.append('波动率超过蓝筹池70%分位/阈值未知')
    return '；'.join(reasons) or '满足主名单条件'


def differences(a, b):
    """a 是 v1.1，b 是 v0.3.2。并列保留所有最大绝对贡献。"""
    if a is None or b is None:
        return [], None
    ap, bp = a['items'], points(b['metrics'])
    deltas = {k: ap[k] / 82 * 100 - bp[k] for k in SCORED}
    magnitude = max(abs(v) for v in deltas.values())
    biggest = [f'{k} {v:+.2f}' for k, v in deltas.items() if abs(abs(v)-magnitude) < 1e-8]
    assert abs(sum(deltas.values()) - (a['总分'] - b['总分'])) < 1e-7
    return biggest, deltas


def directional_items(delta, prefer_v11):
    """独有名单按入选方向找贡献，避免把减分项解释成入选原因。"""
    if not delta:
        return "无法作打分归因"
    extreme = max(delta.values()) if prefer_v11 else min(delta.values())
    if (prefer_v11 and extreme <= 0) or (not prefer_v11 and extreme >= 0):
        return "非打分门槛/数据差异"
    return "；".join(f"{k} {v:+.2f}" for k, v in delta.items() if abs(v-extreme) < 1e-8)


def write_csv(path, rows):
    if not rows:
        path.write_text('code\n'); return
    with path.open('w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        w.writeheader(); w.writerows(rows)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--day', default='2026-09-01')
    p.add_argument('--pit-root', type=Path, default=ROOT/'data/pit')
    p.add_argument('--live', type=Path)
    p.add_argument('--out', type=Path, default=ROOT/f'results/v11-vs-v032-{date.today()}')
    args = p.parse_args(argv)
    live = args.live or max((ROOT/'results').glob('????-??-??-v0.3.2'))
    old = {r['code']: r for r in load(live) if 'error' not in r}
    live_main, _, live_cut = split(list(old.values()))
    live_codes = {r['code'] for r in live_main}
    # 同日期、同股票池、同输入的字段替代对比；不是历史 v0.3.2 的伪 PIT 重建。
    bridge, manifests = {}, []
    for d in map(json.loads, read_lines(live)):
        x = dict(code=d['code'], name=d['name'], mv=d['mv'], ttm_np=None,
                 years=d['years'], debt_ratio=old[d['code']]['metrics']['debt_ratio'], st=False)
        # 两种利润定义的差异在同输入对比里仍需替代为归母：从主要指标重建 TTM。
        main_rows = d['source']['main']
        latest = main_rows[0]['REPORT_DATE'][:10] if main_rows else None
        by = {r['REPORT_DATE'][:10]: r for r in main_rows}
        if latest:
            y, tail = int(latest[:4]), latest[4:]
            np_at = lambda day: pit_data.num((by.get(day) or {}).get('PARENTNETPROFIT'))
            now = np_at(latest)
            annual, prev = np_at(f'{y-1}-12-31'), np_at(f'{y-1}{tail}')
            x['ttm_np'] = now if tail == '-12-31' else now+annual-prev if None not in (now, annual, prev) else None
        bridge[d['code']] = v11_evaluate(x, old[d['code']]['metrics']['vol'])
    bridge_main, _, bridge_cut = split(list(bridge.values()))
    universe_bytes = (args.pit_root/'universe.json').read_bytes()
    universe = json.loads(universe_bytes)[args.day]
    pit_rows, absent, fallback = {}, [], 0
    for n, code in enumerate(universe, 1):
        path = args.pit_root/f'{code}.json'
        if not path.exists():
            absent.append(code); continue
        data = path.read_bytes()
        manifests.append(dict(code=code, sha256=hashlib.sha256(data).hexdigest(), bytes=len(data)))
        d = json.loads(data)
        x = pit_data.asof(d, args.day)
        # asof 现在是 v1.2：严格 v1.1 不接受 CFOToOR 替代。
        for row in x['years']:
            if row.get('ocf_basis') == 'CFOToOR':
                row['ocf'] = None; fallback += 1
        r = v11_evaluate(x, pit_vol(d, args.day))
        r['industry'] = industry_at(code, args.day)
        r['prefilter'] = []
        if not x['listed']:
            r['prefilter'].append('评价日未在市')
        if x['st'] is None:
            r['prefilter'].append('ST未知')
        elif x['st']:
            r['prefilter'].append('ST')
        industry = r['industry']
        if industry is None:
            r['prefilter'].append('历史行业未知')
        elif industry['financial']:
            r['prefilter'].append('金融业')
        ipo = (d.get('basic') or [{}])[0].get('ipoDate')
        if not ipo or ipo > f'{int(args.day[:4])-5}{args.day[4:]}':
            r['prefilter'].append('上市不足5年/未知')
        if not x['mv'] or x['mv'] <= 0:
            r['prefilter'].append('市值未知/非正')
        pit_rows[r['code']] = r
        if n % 1000 == 0:
            print(f'local PIT {n}/{len(universe)}', flush=True)
    # 市值最小30%在评价日全部在市且有市值的股票上计算，先于行业/ST剔除。
    mvs = sorted(r['mv'] for r in pit_rows.values() if r['mv'] and r['mv'] > 0
                 and '评价日未在市' not in r['prefilter'])
    mv_cut = mvs[int(len(mvs)*.3)] if mvs else None
    for r in pit_rows.values():
        if r['mv'] and mv_cut and r['mv'] < mv_cut:
            r['prefilter'].append('市值最小30%')
    eligible = [r for r in pit_rows.values() if not r['prefilter']]
    pit_main, _, pit_cut = split(eligible)
    pit_codes = {r['code'] for r in pit_main}
    bridge_codes = {r['code'] for r in bridge_main}
    cross = compare(pit_codes, live_codes)
    same = compare(bridge_codes, live_codes)
    args.out.mkdir(parents=True, exist_ok=True)
    output, item_rows = [], []
    for code in sorted(pit_codes | live_codes):
        a, b = pit_rows.get(code), old.get(code)
        biggest, delta = differences(a, b)
        output.append(dict(code=code, name=(a or b)['name'],
                           membership='交集' if code in pit_codes & live_codes else '仅PIT' if code in pit_codes else '仅实盘',
                           pit_score=a['总分'] if a else None, live_score=b['总分'] if b else None,
                           pit_exclusion=membership_reason(a, pit_cut) if code not in pit_codes else '',
                           live_exclusion=membership_reason(b, live_cut) if code not in live_codes else '',
                           largest_score_items='；'.join(biggest),
                           entry_driver_items=directional_items(delta, code in pit_codes) if code not in pit_codes & live_codes else ''))
        if delta:
            item_rows += [dict(code=code, item=k, pit_raw_points=a['items'][k], pit_normalized_points=a['items'][k]/82*100,
                               live_points=points(b['metrics'])[k], delta=v) for k, v in delta.items()]
    write_csv(args.out/'overlap.csv', output)
    write_csv(args.out/'score_items.csv', item_rows)
    bridge_rows = []
    for code in sorted(bridge_codes | live_codes):
        a, b = bridge.get(code), old.get(code)
        biggest, delta = differences(a, b)
        bridge_rows.append(dict(code=code, name=(a or b)['name'], v11_main=code in bridge_codes, v032_main=code in live_codes,
                                v11_score=a['总分'] if a else None, v032_score=b['总分'] if b else None,
                                v11_exclusion=membership_reason(a, bridge_cut) if code not in bridge_codes else '',
                                v032_exclusion=membership_reason(b, live_cut) if code not in live_codes else '',
                                largest_score_items='；'.join(biggest),
                                entry_driver_items=directional_items(delta, code in bridge_codes) if code not in bridge_codes & live_codes else ''))
    assert sum(bool(r['entry_driver_items']) for r in bridge_rows) == len(bridge_codes ^ live_codes)
    write_csv(args.out/'same_input_bridge.csv', bridge_rows)
    write_csv(args.out/'pit_input_hashes.csv', manifests)
    # 对完整评分池输出状态，让不入选原因也可复核。
    write_csv(args.out/'pit_scores.csv', [dict(code=r['code'], name=r['name'], score=r['总分'], raw_score=r['原始分'], grade=r['等级'],
                                            main=r['code'] in pit_codes, exclusion=membership_reason(r, pit_cut)) for r in pit_rows.values()])
    summary = dict(pit_day=args.day, live_day=live.name[:10], live_path=str(live.relative_to(ROOT)) if live.is_relative_to(ROOT) else str(live),
                   cross_date=cross, same_input=same, absent=absent, pit_universe=len(universe), pit_eligible=len(eligible),
                   pit_cut=pit_cut, live_cut=live_cut, bridge_cut=bridge_cut, mv_cut=mv_cut,
                   strict_v11_discarded_cfo_to_or_years=fallback,
                   universe_sha256=hashlib.sha256(universe_bytes).hexdigest(),
                   live_input_sha256=hashlib.sha256((live/'inputs.jsonl.gz').read_bytes()).hexdigest(),
                   live_raw_sha256=hashlib.sha256((live/'raw.jsonl.gz').read_bytes()).hexdigest())
    (args.out/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n')
    uniques = [r for r in output if r['membership'] != '交集']
    drivers = Counter(r['entry_driver_items'].split(' ')[0] for r in bridge_rows if r['entry_driver_items'])
    lines = ['# v1.1 与 v0.3.2 主名单重合度', '',
             f'PIT 评价日：{args.day}；最近冻结实盘：{live.name[:10]}（{live.name}）。',
             '**两个日期不相同，现有本地文件不足以生成 2026-09-01 的东方财富 v0.3.2 同日实盘快照。跨日期结果同时包含价格、财报、股本、分红和数据源差异，不能单独归因于打分规则。**', '',
             f"指定截面对比：PIT {cross['a_count']} 只、实盘 {cross['b_count']} 只；交集 {cross['intersection']}，并集 {cross['union']}，Jaccard {cross['jaccard']:.2%}。",
             f"PIT 独有 {len(cross['a_only'])} 只，实盘独有 {len(cross['b_only'])} 只。全部代码、分数、未入选原因和最大分项差异见 overlap.csv。", '',
             f"同日期同输入规则对比（{live.name[:10]}）：冻结股票池和全部原始财务输入，v1.1 {same['a_count']} 只、v0.3.2 {same['b_count']} 只；交集 {same['intersection']}，并集 {same['union']}，Jaccard {same['jaccard']:.2%}。",
             f'同输入独有名单中，按入选方向最大的分项贡献计数：{dict(drivers)}。门槛、否决和数据不足另列，分项贡献本身不证明单项足以改变入选。',
             '同输入对比只替代 TTM 归母利润、OCF 和删去的 18 分，重新计算蓝筹池波动率阈值；它量化字段替代/归一化的机械影响，不代表历史 PIT 数据质量已被验证。详见 same_input_bridge.csv。', '',
             '## 计算口径与限制', '',
             '- 严格 v1.1：82 分归一化为 100 分；经营现金流只取 CFOToNP × 合并净利润。当前数据层 v1.2 的 CFOToOR 替代被显式撤销，不混报为 v1.1。',
             '- 不加载 B4/B5 实盘 metrics。质量分项、盈利收益率、OCF 收益率、股息约束和删去的安全/融资项均单独归因，逐只输出；最大项并列时全部保留。归一化也计入分项贡献。',
             '- 主名单不是组合前20名，也不剔除事件复核候选。沿用75分、市值200亿、连续5年分红、分红率30%~80%、蓝筹池70%波动率分位条件。',
             '- PIT 日线以评价日前已生效 backAdjustFactor 做等比后复权；波动率取最近37个月收盘，36个月收益率，至少13个月。与实盘冻结波动率的取数/复权来源差异仍可能改变名单。',
             '- 行业使用 origin/codex 的历史公告缓存 2025H2（2026-04-03可用），按可用日选择且验哈希；未知为 None，不回退当前行业。没有联网，也不改 data/pit/。',
             '- PIT 市值前筛遵循 v1.0 最小30%和上市满5年。缺失市值的股票无法参与分位估计，已列明缺失；实盘使用原冻结的前筛股票池。',
             f'- PIT 当日股票池 {len(universe)} 只，本地缺文件 {len(absent)} 只，前筛后 {len(eligible)} 只。严格 v1.1 撤销 CFOToOR 替代年度行 {fallback} 条（覆盖全部年度，非仅最近5年）。',
             '- 缺文件/财务值不补0；没有对PIT回测的数据门槛做放行，本次仅为截面诊断，无收益回测。Baostock 当前缓存的公告日过滤不证明财报未经追溯重述；分红归属及股本近似风险沿用 PIT_DATA.md。', '',
             '## 独有名单及主要差异', '', '| 代码 | 名称 | 归属 | 另一侧未入选原因 | 入选方向最大分项贡献 |',
             '|---|---|---|---|---|']
    for r in uniques:
        lines.append(f"| {r['code']} | {r['name']} | {r['membership']} | {r['pit_exclusion'] or r['live_exclusion']} | {r['entry_driver_items']} |")
    lines += ['', '## 文件与复现', '',
              '`overlap.csv` 指定截面交集/独有名单；`score_items.csv` 联合名单逐项得分；`pit_scores.csv` 全池状态；`same_input_bridge.csv` 同输入对比；`summary.json` 汇总；`pit_input_hashes.csv` 逐文件 SHA256。',
              '```bash', 'python3 audit/v11_vs_v032_overlap.py', '```', '',
              '本脚本只读本地数据，不导入 pit_fetch、不下载 Baostock、不写 data/pit/。输入若后续补齐或变化，重跑结果可能不同，依据所存哈希区分。']
    (args.out/'README.md').write_text('\n'.join(lines)+'\n')
    print(json.dumps(dict(cross_date=cross,same_input=same),ensure_ascii=False),flush=True)
    return summary


if __name__ == '__main__':
    main()
