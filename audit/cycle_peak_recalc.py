#!/usr/bin/env python3
"""只读本地冻结输入，隔离 B4 对上一期主名单的影响，不调用网络。"""
import argparse
import csv
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'model'))
from recompute import read_lines
from report import load, split
from score import evaluate


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--snapshot', type=Path, default=Path('results/2026-11-05-v0.3.2'))
    p.add_argument('--out', type=Path, default=Path(f'results/cycle-peak-{date.today()}'))
    p.add_argument('--ttm-json', type=Path, help='可选：score.py 输出，仅抽取 metrics.ttm_fcf；不替换原股票的其他字段')
    a = p.parse_args()
    old, _, _ = split(load(a.snapshot))
    inputs = {d['code']: d for d in map(json.loads, read_lines(a.snapshot))}
    supplement = {}
    if a.ttm_json:
        supplement = {r['code']: r.get('metrics', {}).get('ttm_fcf') for r in json.loads(a.ttm_json.read_text()) if 'error' not in r}
    rows = []
    for r in old:
        d = dict(inputs[r['code']])
        if r['code'] in supplement:
            d['ttm_fcf'] = supplement[r['code']]
        new = evaluate(d)
        unknown = bool(new['cycle_peak_missing'])
        # 缺 TTM FCF 时，封顶规则决定其最高不能超过旧 FCF 分和旧股息率分。
        # 不假设未知的 TTM FCF 是 0；评分器的 0 是“未知不得分”的得分下界。
        rows.append(dict(code=r['code'], name=r['name'], before=r['总分'],
                         after=None if unknown else new['总分'], lower=new['总分'],
                         upper=r['总分'] if unknown else new['总分'], cycle_peak=new['cycle_peak'],
                         reasons='；'.join(new['cycle_peak_reasons']), missing='；'.join(new['cycle_peak_missing']),
                         old_fcf_yield=r['metrics']['fcf_yield'], new_fcf_yield=new['metrics']['fcf_yield']))
    a.out.mkdir(parents=True, exist_ok=True)
    with (a.out / 'main_list.csv').open('w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        w.writeheader(); w.writerows(rows)
    impacted = [r for r in rows if r['cycle_peak']]
    lines = ['# B4 上一期主名单离线重算', '',
             f'输入：`{a.snapshot}`。{len(old)} 只原主名单固定，不重新估计全池波动率阈值，不混入 B5。',
             '规则先登记于 docs/STRATEGY_SPEC_V0_3_3.md，再执行本脚本；没有运行回测或网络请求。', '',
             f'补充 TTM FCF 来源：{a.ttm_json if a.ttm_json else "无，仅冻结输入"}。',
             f'触发 {len(impacted)} 只；非触发 {len(rows)-len(impacted)} 只分数不变。',
             'after 空表示无法精确重算；lower 是未知估值项不得分的下界，upper 是 TTM FCF 不降低原估值分时的上界。',
             '这些区间不是已经确认的降分，不可据此宣称股票已经跌出主名单。', '',
             '| 代码 | 股票 | 原分数 | 新分数/可能范围 | 原因 |', '|---|---|---:|---|---|']
    for r in impacted:
        value = f"[{r['lower']}, {r['upper']}]（TTM FCF 缺失）" if r['after'] is None else str(r['after'])
        lines.append(f"| {r['code']} | {r['name']} | {r['before']} | {value} | {r['reasons']} |")
    assert all(r['before'] == r['after'] for r in rows if not r['cycle_peak'])
    codes = ' '.join(r['code'] for r in impacted if r['after'] is None)
    lines += ['', '## 缺口与用户可运行命令', '',
              '旧快照仅保存年报现金流，本地缓存也只有分红。精确恢复当时 TTM FCF 需要评价时点的季度现金流原始版本。没有发起全市场请求。',
              '如接受用接口当前财务版本做补充复核（不是复原 11 月 5 日原值），只需重取上述触发股票，无须全市场筛选。下面命令由用户运行；逐只串行，最多每只 6 个逻辑请求（含重试最坏 34 个），请求数硬上限 200：',
              '', '```bash',
              f'env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY python3 model/score.py {codes} > /tmp/issue7-cycle-current.json',
              'python3 audit/cycle_peak_recalc.py --ttm-json /tmp/issue7-cycle-current.json --out results/cycle-peak-current-supplement',
              '```', '', '补充模式仅抽取 TTM FCF，其他财务、行情和股本继续冻结；混合版本需保留来源说明。', '', '复现本地报告：`python3 audit/cycle_peak_recalc.py`。']
    (a.out / 'README.md').write_text('\n'.join(lines) + '\n')
    print('\n'.join(lines[5:]))


if __name__ == '__main__':
    main()
