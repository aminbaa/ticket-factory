"""Run the final design under faults.

    uv run python -m sim.run [--seeds N]          # failure counts by kind
    uv run python -m sim.run --show SEED          # replay one seed with its event log
    uv run python -m sim.run --paths              # end state per kind of ticket
    uv run python -m sim.run --mutant no_unique_sandbox   # prove a known bug is caught
"""

from __future__ import annotations

import argparse
import random
import re
from collections import Counter, defaultdict

from sim.world import Config, Violation, simulate


def kind(msg: str) -> str:
    return re.sub(r"ENG-\d+|\d+", "#", msg)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=500)
    ap.add_argument("--show", type=int, metavar="SEED")
    ap.add_argument("--paths", action="store_true")
    ap.add_argument("--mutant")
    ap.add_argument("--no-loss", action="store_true", help="no dropped webhooks, no crashes")
    ap.add_argument("--p-drop", type=float)
    ap.add_argument("--p-crash", type=float)
    a = ap.parse_args()
    cfg = Config(mutant=a.mutant)
    if a.no_loss:
        cfg.p_drop = cfg.p_crash = 0.0
    if a.p_drop is not None:
        cfg.p_drop = a.p_drop
    if a.p_crash is not None:
        cfg.p_crash = a.p_crash

    if a.show is not None:
        try:
            w = simulate(cfg, random.Random(a.show))
            print("\n".join(w.log[-80:]) + "\nOK")
        except Violation as e:
            print("\n".join(e.world.log[-80:]) + f"\nseed {a.show}: {e}")
        return

    counts: Counter[str] = Counter()
    misses: Counter[str] = Counter()
    seeds_with_miss = 0
    first: dict[str, int] = {}
    paths: dict[str, Counter] = defaultdict(Counter)
    for seed in range(a.seeds):
        try:
            w = simulate(cfg, random.Random(seed))
        except Violation as e:
            k = kind(str(e))
            counts[k] += 1
            first.setdefault(k, seed)
            w = e.world
        seeds_with_miss += bool(w.misses)
        for m in w.misses:
            misses[kind(m)] += 1
        for tid, path in w.outcomes.items():
            ends = [p for p in path if p.startswith("END:")]
            if ends:
                paths[f"{w.expected[tid].name:8} {w.tickets[tid].text[:40]}"][ends[-1][4:]] += 1

    print(f"{a.seeds - sum(counts.values())}/{a.seeds} seeds clean" + (f"  (mutant: {a.mutant})" if a.mutant else ""))
    for k, n in counts.most_common():
        print(f"  {n:4}x  {k}   (first: seed {first[k]})")
    print(f"accepted-risk misses: {seeds_with_miss}/{a.seeds} seeds" + (" (no-loss mode)" if a.no_loss else ""))
    for k, n in misses.most_common():
        print(f"  {n:4}x  {k}")
    if a.paths:
        print("\nend state per ticket kind:")
        for k in sorted(paths):
            print(f"  {k}  {dict(paths[k].most_common())}")


if __name__ == "__main__":
    main()
