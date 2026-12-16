"""Compare two result files question by question.

    python -m evaluation.compare baseline.json candidate.json
    python -m evaluation.compare baseline.json candidate.json \\
        --gate prod_hit mrr --max-drop 0.03        # exit 1 on a regression (CI)

Each row shows the mean of both runs, the difference and a 95% bootstrap
interval over the paired questions. An interval that includes 0 means the
difference could be noise; with ~60 questions that is the usual outcome for
small changes.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from evaluation.stats import paired_bootstrap

HEADLINE_RANKING = {"hit@5", "recall@5", "ndcg@5", "mrr", "hit@25"}


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _metrics_by_id(result: dict) -> dict[str, dict[str, float]]:
    return {record["id"]: record["metrics"] for record in result["records"]}


def _default_metric(key: str) -> bool:
    return key in HEADLINE_RANKING if "@" in key else True


def compare(a: dict, b: dict, wanted: list[str] | None = None) -> list[dict]:
    """One row per metric present in both runs, paired by question id."""
    left, right = _metrics_by_id(a), _metrics_by_id(b)
    shared = sorted(set(left) & set(right))
    keys = sorted(
        {key for ident in shared for key in left[ident].keys() & right[ident].keys()}
    )
    rows = []
    for key in keys:
        if wanted is not None and key not in wanted:
            continue
        if wanted is None and not _default_metric(key):
            continue
        pairs = [
            (left[i][key], right[i][key])
            for i in shared
            if key in left[i] and key in right[i]
        ]
        xs, ys = [p[0] for p in pairs], [p[1] for p in pairs]
        diff, low, high = paired_bootstrap(xs, ys)
        rows.append(
            {
                "metric": key,
                "n": len(pairs),
                "a": sum(xs) / len(xs),
                "b": sum(ys) / len(ys),
                "diff": diff,
                "low": low,
                "high": high,
            }
        )
    return rows


def format_rows(rows: list[dict]) -> str:
    lines = ["| metric | n | A | B | B − A | 95% CI |", "|---|---|---|---|---|---|"]
    for row in rows:
        mark = "" if row["low"] <= 0 <= row["high"] else " *"
        lines.append(
            f"| {row['metric']} | {row['n']} | {row['a']:.3f} | {row['b']:.3f} | "
            f"{row['diff']:+.3f}{mark} | [{row['low']:+.3f}, {row['high']:+.3f}] |"
        )
    lines.append("\n`*` the interval excludes 0.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m evaluation.compare", description=__doc__
    )
    parser.add_argument("a", type=Path, help="baseline result")
    parser.add_argument("b", type=Path, help="candidate result")
    parser.add_argument(
        "--metrics", nargs="*", help="only these metrics (default: headline set)"
    )
    parser.add_argument(
        "--gate", nargs="*", default=[], help="metrics that must not regress"
    )
    parser.add_argument(
        "--max-drop", type=float, default=0.03, help="allowed drop for --gate"
    )
    args = parser.parse_args(argv)

    a, b = _load(args.a), _load(args.b)
    rows = compare(a, b, args.metrics)
    print(
        f"A: {a['meta'].get('label') or args.a.name}   B: {b['meta'].get('label') or args.b.name}\n"
    )
    print(format_rows(rows))
    for stage in ("retrieval_p50", "retrieval_p95", "generation_p50", "generation_p95"):
        x, y = (
            a["summary"]["latency_ms"].get(stage),
            b["summary"]["latency_ms"].get(stage),
        )
        if x is not None and y is not None:
            print(f"latency {stage}: {x:.0f} ms -> {y:.0f} ms")

    by_metric = (
        {row["metric"]: row for row in compare(a, b, args.gate)} if args.gate else {}
    )
    failed = [
        m
        for m in args.gate
        if m not in by_metric or by_metric[m]["diff"] < -args.max_drop
    ]
    if failed:
        print(f"\nREGRESSION (drop larger than {args.max_drop}): {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
