#!/usr/bin/env python3
"""Shadow signal-quality report (read-only).

Reads shadow_signal.jsonl + journal.jsonl in this directory.
For each gate combo (marginal 2/3bp x age 0.5/0.4s) shows:
- shadow_signal snapshots passing (5s throttle, excess>=band)
- shadow_attempt rows passing, joined to journal outcomes:
  filled (position_open realized_entry_locked_bps), io no-fill
  abort, depth skip. Join = same symbol, journal ts within
  [-2s, +15s] of the attempt row, nearest dual_open_start /
  dual_open_depth_skip; lock from position_open same pair_id.
Usage: python3 shadow_report.py [hours]   (default: all)
"""
import json, os, statistics, sys
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
COMBOS = ["pass_m2_a05", "pass_m3_a05", "pass_m2_a04", "pass_m3_a04"]


def load(name):
    path = os.path.join(HERE, name)
    out = []
    if os.path.exists(path):
        for line in open(path):
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out


def ts(r):
    try:
        return datetime.fromisoformat(r["ts"])
    except Exception:
        return None


def main():
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else None
    shadow = load("shadow_signal.jsonl")
    journal = load("journal.jsonl")
    if hours and shadow:
        cutoff = max(t for t in (ts(r) for r in shadow) if t) \
            - timedelta(hours=hours)
        shadow = [r for r in shadow if ts(r) and ts(r) >= cutoff]
    sig = [r for r in shadow if r.get("event") == "shadow_signal"]
    att = [r for r in shadow if r.get("event") == "shadow_attempt"]
    print(f"shadow_signal={len(sig)} shadow_attempt={len(att)}")
    if sig:
        print(f"range {sig[0]['ts']} .. {sig[-1]['ts']}")

    locks = {r["pair_id"]: r.get("realized_entry_locked_bps")
             for r in journal if r.get("event") == "position_open"
             and r.get("pair_id")}
    starts = [r for r in journal if r.get("event") in
              ("dual_open_start", "dual_open_depth_skip",
               "dual_open_aborted_io_no_fill")]
    for a in att:
        at, best = ts(a), None
        for j in starts:
            if j.get("symbol") != a.get("symbol"):
                continue
            d = (ts(j) - at).total_seconds()
            if -2 <= d <= 15 and (best is None or abs(d) < best[0]):
                best = (abs(d), j)
        a["_outcome"] = "unmatched"
        a["_lock"] = None
        if best:
            j = best[1]
            if j["event"] == "dual_open_depth_skip":
                a["_outcome"] = "depth_skip"
            elif j["event"] == "dual_open_aborted_io_no_fill":
                a["_outcome"] = "io_rejected"
            else:
                a["_lock"] = locks.get(j.get("pair_id"))
                a["_outcome"] = "filled" if a["_lock"] is not None \
                    else "started_unfilled"

    for sym in ("NVDA", "SNDK"):
        s_rows = [r for r in sig if r["symbol"] == sym]
        a_rows = [r for r in att if r["symbol"] == sym]
        print(f"\n== {sym} signals={len(s_rows)} attempts={len(a_rows)}")
        print(f"{'combo':12} {'sig_pass':>8} {'att_pass':>8} "
              f"{'filled':>6} {'rej':>4} {'lock_med':>8} {'bad<0':>6}")
        for c in COMBOS:
            sp = sum(1 for r in s_rows if r.get(c))
            ap = [r for r in a_rows if r.get(c)]
            filled = [r for r in ap if r["_outcome"] == "filled"]
            rej = sum(1 for r in ap if r["_outcome"] == "io_rejected")
            lk = [r["_lock"] for r in filled if r["_lock"] is not None]
            med = f"{statistics.median(lk):.2f}" if lk else "-"
            bad = sum(1 for x in lk if x < 0)
            print(f"{c:12} {sp:8d} {len(ap):8d} {len(filled):6d} "
                  f"{rej:4d} {med:>8} {bad:6d}")
        # Lead-Lag grouping (2026-12-30): attempts by who widened
        # the excess in the 500ms/1s before the attempt.
        for w in ("w500", "w1000"):
            print(f"-- lead_lag {w}")
            print(f"{'class':12} {'att':>8} {'filled':>6} {'rej':>4} "
                  f"{'rej%':>6} {'lock_med':>8} {'bad<0':>6}")
            for cls in ("lt_led", "io_led", "both", "none", "no_data"):
                ap = [r for r in a_rows
                      if ((r.get("lead_lag") or {}).get(w) or {})
                      .get("class", "no_data") == cls]
                if not ap:
                    continue
                filled = [r for r in ap if r["_outcome"] == "filled"]
                rej = sum(1 for r in ap
                          if r["_outcome"] == "io_rejected")
                lk = [r["_lock"] for r in filled
                      if r["_lock"] is not None]
                med = f"{statistics.median(lk):.2f}" if lk else "-"
                bad = sum(1 for x in lk if x < 0)
                print(f"{cls:12} {len(ap):8d} {len(filled):6d} "
                      f"{rej:4d} {rej / len(ap) * 100:5.1f}% "
                      f"{med:>8} {bad:6d}")


if __name__ == "__main__":
    main()
