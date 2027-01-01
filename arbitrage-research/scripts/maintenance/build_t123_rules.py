"""Freeze only T123 membership, never historical metrics or account data."""
import csv
import json
from collections import defaultdict
from pathlib import Path


def build(source):
    masks = defaultdict(int)
    with source.open(encoding='utf-8-sig', newline='') as stream:
        for r in csv.DictReader(stream):
            if r['category'] not in ('C1', 'C2', 'C3') or r['delay_pair'] != '300+1000':
                continue
            for delay in ('300', '1s'):
                n, wr = int(r['n'+delay]), float(r['winrate'+delay])
                if n <= 10 or (wr <= .5 and (n <= 50 or r['category'] == 'C2')):
                    break
            else:
                key = int(r['minutes']), int(r['ref']), int(r['mode']), r['word']
                offset = int(r['offset'])
                assert 0 <= offset < key[0] and offset % 5 == 0
                masks[key] |= 1 << (offset // 5)
    if sum(m.bit_count() for m in masks.values()) != 457004:
        raise ValueError('T123 冻结清单数量不符')
    return [[*key, mask] for key, mask in sorted(masks.items())]


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[2]
    rules = build(root/'outputs/T123/T123_分类候选_两延迟交集.csv')
    path = root/'src/arb_research/live/candidates/t123.json'
    path.write_bytes(('[\n' + ',\n'.join(json.dumps(r, separators=(',', ':')) for r in rules) + '\n]\n').encode())
