"""从原始逐对分数复算分布、阈值扫描和一致判定。"""

import argparse
import json
from collections import Counter
from pathlib import Path

import numpy as np

from calibrate import OLD_LINES, verdict


def distribution(rows, backend, view):
    scores = [row[backend][view] for row in rows]
    return " ".join(f"{n:.4f}" for n in np.quantile(scores, [0, .05, .5, .95, 1]))


def counts(rows, backend, confirm, gray):
    return Counter((r["class"], r["variant"], verdict(r[backend], confirm, gray)) for r in rows)


def results(rows, decisions):
    return Counter((row["class"], row["variant"], decision) for row, decision in zip(rows, decisions, strict=True))


def summary(totals):
    def confirmed(kind, mode=None):
        return sum(n for (category, variant, state), n in totals.items()
                   if category == kind and state == "confirmed" and (mode is None or variant == mode))

    return f"hard={confirmed('hard')} easy={confirmed('easy')} pos={confirmed('positive')} " + " ".join(
        f"{mode}={confirmed('positive', mode)}" for mode in ("original", "repost", "center60", "center40")
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scores", type=Path)
    parser.add_argument("--api", type=float, nargs=2, metavar=("CONFIRMED", "GRAY"))
    parser.add_argument("--local", type=float, nargs=2, metavar=("CONFIRMED", "GRAY"))
    args = parser.parse_args()
    data = json.loads(args.scores.read_text())
    rows = data["pairs"]
    by_category = {c: [r for r in rows if r["class"] == c] for c in ("positive", "easy", "hard")}
    for name in ("api", "local"):
        if name not in data:
            continue
        print(name, data[name])
        print("category   view   count min p05 p50 p95 max")
        for category, group in by_category.items():
            for view in ("full", "multi"):
                print(category, view, len(group), distribution(group, name, view))
        default_c, default_g = OLD_LINES[name]
        print(f"原确认/灰区 {default_c:.2f}/{default_g:.2f}", summary(counts(rows, name, default_c, default_g)))
        for th in sorted({default_c, *[i / 100 for i in range(max(70, round(default_g * 100)), 100)]}):
            print(f"{th:.2f}/{default_g:.2f}", summary(counts(rows, name, th, default_g)))
        if config := getattr(args, name):
            c, g = config
            print(f"指定确认/灰区 {c:.2f}/{g:.2f}", summary(counts(rows, name, c, g)))
            for gray in sorted({default_g, g, *[i / 100 for i in range(45, round(c * 100), 5)]}):
                print(f"{c:.2f}/{gray:.2f}", summary(counts(rows, name, c, gray)))
    if args.api and args.local:
        def combined(row):
            pair = (verdict(row["api"], *args.api), verdict(row["local"], *args.local))
            if "no" in pair:
                return "no"
            return "confirmed" if pair == ("confirmed", "confirmed") else "gray"
        print("一致判定", summary(results(rows, map(combined, rows))))
        print("固定硬反例", by_category["hard"][0])


if __name__ == "__main__":
    main()
