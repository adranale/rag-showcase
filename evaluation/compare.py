"""Compare two result files question by question.

    python -m evaluation.compare baseline.json candidate.json
    python -m evaluation.compare baseline.json candidate.json \\
        --gate prod_hit mrr --max-drop 0.03        # exit 1 on a regression (CI)
    python -m evaluation.compare baseline.json candidate.json \\
        --ci --judge gemini:gemini-3.5-flash-lite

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
RETRIEVAL_GATE = ("prod_hit", "prod_recall", "mrr")
ERROR_RATES = {"false_refusal", "false_answer", "generation_failure"}


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _metrics_by_id(result: dict) -> dict[str, dict[str, float]]:
    records = result["records"]
    by_id = {record["id"]: record["metrics"] for record in records}
    if len(by_id) != len(records):
        raise ValueError("result contains duplicate question IDs")
    return by_id


def _validate_pair(a: dict, b: dict, require_fingerprints: bool = False) -> None:
    left = {record["id"]: record for record in a["records"]}
    right = {record["id"]: record for record in b["records"]}
    if len(left) != len(a["records"]) or len(right) != len(b["records"]):
        raise ValueError("result contains duplicate question IDs")
    if left.keys() != right.keys():
        raise ValueError("runs contain different question IDs")

    fields = ("question", "type", "lang", "answerable", "reference_answer")
    for question_id, left_record in left.items():
        if any(
            left_record.get(field) != right[question_id].get(field) for field in fields
        ):
            raise ValueError(f"question {question_id!r} differs between runs")

    for key in ("dataset_sha256", "corpus_sha256"):
        left_hash, right_hash = a["meta"].get(key), b["meta"].get(key)
        if left_hash != right_hash or (require_fingerprints and not left_hash):
            raise ValueError(f"runs need matching {key} values")

    for key in ("top_k", "deep_k"):
        left_value, right_value = a["meta"].get(key), b["meta"].get(key)
        if left_value != right_value or (require_fingerprints and left_value is None):
            raise ValueError(f"runs need matching {key} values")


def _default_metric(key: str) -> bool:
    return key in HEADLINE_RANKING if "@" in key else True


def _paired_row(key: str, pairs: list[tuple[float, float]]) -> dict:
    xs, ys = zip(*pairs)
    diff, low, high = paired_bootstrap(xs, ys)
    return {
        "metric": key,
        "n": len(pairs),
        "a": sum(xs) / len(xs),
        "b": sum(ys) / len(ys),
        "diff": diff,
        "low": low,
        "high": high,
    }


def compare(a: dict, b: dict, wanted: list[str] | None = None) -> list[dict]:
    """One row per metric present in both runs, paired by question id."""
    _validate_pair(a, b)
    left, right = _metrics_by_id(a), _metrics_by_id(b)
    shared = sorted(left)
    keys = sorted(
        {key for ident in shared for key in left[ident].keys() & right[ident].keys()}
    )
    rows = []
    for key in keys:
        if wanted is not None and key not in wanted:
            continue
        if wanted is None and not _default_metric(key):
            continue
        left_ids = {i for i in shared if key in left[i]}
        right_ids = {i for i in shared if key in right[i]}
        if left_ids != right_ids:
            raise ValueError(f"metric {key!r} is missing for different questions")
        pairs = [(left[i][key], right[i][key]) for i in sorted(left_ids)]
        if pairs:
            rows.append(_paired_row(key, pairs))
    return rows


def quality_gate(a: dict, b: dict, judge: str | None = None) -> tuple[str, bool]:
    """CI comparison; return the Markdown report and whether any gate failed."""
    _validate_pair(a, b, require_fingerprints=True)
    left, right = _metrics_by_id(a), _metrics_by_id(b)
    all_ids = set(left)
    answerable = {record["id"] for record in a["records"] if record["answerable"]}
    unanswerable = all_ids - answerable
    gates = [(key, answerable, 0.03) for key in RETRIEVAL_GATE]
    variable_coverage = set()
    end_to_end = None
    if judge is not None:
        if not judge or any(
            not run["meta"].get("answers") or judge not in run["meta"].get("judges", [])
            for run in (a, b)
        ):
            raise ValueError(f"both runs must generate answers and use judge {judge!r}")
        correctness = f"judge:{judge}:correctness"
        end_to_end = f"judge:{judge}:end_to_end_correct"
        variable_coverage = {
            "citation_precision",
            "citation_recall",
            correctness,
            end_to_end,
        }
        # One question on the small unanswerable slice can move the rate by >10 points.
        false_answer_limit = max(0.10, 1 / len(unanswerable)) if unanswerable else 0.10
        gates += [
            ("answerability_correct", all_ids, 0.10),
            ("generation_failure", all_ids, 0.10),
            ("false_refusal", answerable, 0.10),
            ("false_answer", unanswerable, false_answer_limit),
            ("citation_precision", answerable, 0.10),
            ("citation_recall", answerable, 0.10),
            (correctness, answerable, 0.10),
            (end_to_end, answerable, 0.10),
        ]

    lines = [
        "| Metric | Baseline / candidate scored (eligible) | Paired | A | B | B − A | 95% CI | Max regression | Result |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    failed = False
    for key, eligible, limit in gates:
        left_ids = {i for i in all_ids if key in left[i]}
        right_ids = {i for i in all_ids if key in right[i]}
        paired_ids = left_ids & right_ids & eligible
        problems = []
        if not paired_ids:
            problems.append("no paired scores")
        if key in variable_coverage:
            if (left_ids | right_ids) - eligible:
                problems.append("scores on ineligible questions")
            missing = len(left_ids - right_ids)
            if missing > 0.10 * len(eligible):
                problems.append(f"lost {missing} baseline scores (>10% of eligible)")
            if key == end_to_end and len(eligible - right_ids) > 0.05 * len(eligible):
                problems.append("candidate judge coverage below 95%")
        elif left_ids != eligible or right_ids != eligible:
            problems.append("incomplete or unexpected coverage")

        pairs = [(left[i][key], right[i][key]) for i in sorted(paired_ids)]
        scores = "— | — | — | —"
        if not all(
            isinstance(run[i][key], (int, float)) and 0 <= run[i][key] <= 1
            for run, ids in ((left, left_ids), (right, right_ids))
            for i in ids
        ):
            problems.append("invalid score (expected a number between 0 and 1)")
        elif pairs:
            row = _paired_row(key, pairs)
            scores = (
                f"{row['a']:.3f} | {row['b']:.3f} | {row['diff']:+.3f} | "
                f"[{row['low']:+.3f}, {row['high']:+.3f}]"
            )
            regression = row["diff"] if key in ERROR_RATES else -row["diff"]
            if regression > limit + 1e-12:
                problems.append("regression exceeds limit")
        status = "PASS" if not problems else f"FAIL: {'; '.join(problems)}"
        failed |= bool(problems)
        lines.append(
            f"| {key} | {len(left_ids)} / {len(right_ids)} ({len(eligible)}) | "
            f"{len(paired_ids)} | {scores} | {limit:.3f} | {status} |"
        )
    if judge is not None:
        lines.append(
            "\nIncreases in false refusal, false answer and generation failure are regressions."
        )
    lines.append(f"\n**Quality gate: {'FAIL' if failed else 'PASS'}**")
    return "\n".join(lines), failed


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
        "--max-drop", type=float, help="allowed drop for --gate (default: 0.03)"
    )
    parser.add_argument("--ci", action="store_true", help="use the CI quality gate")
    parser.add_argument("--judge", help="also gate answers with this judge in CI mode")
    args = parser.parse_args(argv)
    if args.judge is not None and not args.ci:
        parser.error("--judge requires --ci")
    if args.ci and (args.gate or args.metrics is not None or args.max_drop is not None):
        parser.error("--ci cannot be combined with --metrics, --gate or --max-drop")

    try:
        a, b = _load(args.a), _load(args.b)
        if args.ci:
            report, failed = quality_gate(a, b, args.judge)
            print(report)
            if failed:
                sys.exit(1)
            return
        _validate_pair(a, b, require_fingerprints=bool(args.gate))
    except (KeyError, ValueError, OSError) as exc:
        if args.ci:
            sys.exit(f"**Quality gate: FAIL.** Cannot compare runs: {exc}")
        parser.error(str(exc))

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
    max_drop = 0.03 if args.max_drop is None else args.max_drop
    failed = [
        m for m in args.gate if m not in by_metric or by_metric[m]["diff"] < -max_drop
    ]
    if failed:
        print(f"\nREGRESSION (drop larger than {max_drop}): {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
