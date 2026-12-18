"""Freeze the 937 versions. No research files are required by the running monitor."""
import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / 'outputs/T121/20261216-181652-614784/连亏上限9次/延迟验证/轮次复核/三场景轮次明细.csv'
DEST = ROOT / 'src/arb_research/live/candidates/t121.json'


def build():
    groups = {}
    with SOURCE.open(encoding='utf-8-sig') as file:
        for r in csv.DictReader(file):
            if r['倍投截止均正'] != 'True':
                continue
            features = tuple(r[k] for k in ('类别','量','形态','方向','颜色','条件'))
            groups.setdefault(features, []).append([int(r['信号组']),r['操作'],
                int(r['最多局'].replace('至赢','0')),r['分组'],int(r['跨缺口拼接最大连亏'])])
    assert len(groups) == 392 and sum(map(len,groups.values())) == 937
    return [[*k,sorted(v)] for k,v in sorted(groups.items())]


if __name__ == '__main__':
    DEST.write_text('[\n' + ',\n'.join(json.dumps(row,ensure_ascii=False,separators=(',',':'))
                                      for row in build()) + '\n]\n',encoding='utf-8')
