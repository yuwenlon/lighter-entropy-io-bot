"""Analyze v2 sampler output: basis deviation signal frequency + entry_locked
distribution. Deviation vs rolling mean over several windows (sample is
only ~20min, so 4h window is approximated by expanding mean; shorter
windows shown for sensitivity)."""
import json, statistics, sys
from collections import defaultdict

rows = [json.loads(l) for l in open(sys.argv[1])]
by = defaultdict(list)
for r in rows:
    by[r['symbol']].append(r)
GATES = {'AMD': (6.0, 5.0), 'GOOGL': (3.0, 3.0), 'META': (4.0, 3.0), 'NVDA': (3.0, 3.0)}

for sym, rs in sorted(by.items()):
    rs.sort(key=lambda r: r['ts'])
    dur = rs[-1]['ts'] - rs[0]['ts']
    basis = [r['basis'] for r in rs]
    eb = [r['entry_buy'] for r in rs]; es = [r['entry_sell'] for r in rs]
    print(f"\n{sym} samples={len(rs)} dur={dur:.0f}s")
    print(f" basis mean={statistics.mean(basis):+.2f} sd={statistics.pstdev(basis):.2f} "
          f"min={min(basis):+.2f} max={max(basis):+.2f}")
    for name, v in (('entry_buy', eb), ('entry_sell', es)):
        print(f" {name} mean={statistics.mean(v):+.2f} median={statistics.median(v):+.2f} "
              f"p90={sorted(v)[int(len(v)*0.9)]:+.2f} max={max(v):+.2f} "
              f">=2bp {sum(1 for x in v if x>=2)/len(v)*100:.1f}% "
              f">=3bp {sum(1 for x in v if x>=3)/len(v)*100:.1f}% "
              f">=6bp {sum(1 for x in v if x>=6)/len(v)*100:.1f}%")
    # deviation vs expanding mean (min 300 samples warmup) and 10min rolling
    for label, win in (('expanding', None), ('10min', 600), ('5min', 300)):
        sig = 0; sig_gate = 0; episodes = 0; in_ep = False; tot = 0
        e_min, d_min = GATES[sym]
        for i, r in enumerate(rs):
            if win is None:
                if i < 300: continue
                mean = statistics.mean(basis[:i])
            else:
                lo = r['ts'] - win
                hist = [x['basis'] for x in rs[:i] if x['ts'] >= lo]
                if len(hist) < win * 0.8: continue
                mean = statistics.mean(hist)
            tot += 1
            dev = r['basis'] - mean
            ok = (dev >= d_min and r['entry_buy'] >= e_min) or \
                 (dev <= -d_min and r['entry_sell'] >= e_min)
            ok_any = (dev >= 3 and r['entry_buy'] >= 2) or \
                     (dev <= -3 and r['entry_sell'] >= 2)
            if ok_any: sig += 1
            if ok:
                sig_gate += 1
                if not in_ep:
                    episodes += 1; in_ep = True
            else:
                in_ep = False
        if tot:
            print(f" dev[{label}] base(dev>=3,entry>=2) {sig/tot*100:.1f}% of time; "
                  f"symbol-gate(dev>={d_min},entry>={e_min}) {sig_gate/tot*100:.1f}% "
                  f"episodes={episodes} (~{episodes/max(dur,1)*3600:.1f}/h)")
