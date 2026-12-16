"""Run the evaluation against the real pipeline.

    python -m evaluation.run --user eval@example.test --out evaluation/results/baseline.json
    python -m evaluation.run --user eval@example.test --out out.json --no-answers   # free: no LLM
    python -m evaluation.run ... --judge gemini:gemini-3.5-flash-lite \\
        --judge openrouter:z-ai/glm-4.7-flash

See docs/evaluation.md for setting up the evaluation database.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from evaluation.judge import JudgeCache, build_judge
from evaluation.report import format_summary
from evaluation.runner import Components, run_evaluation
from evaluation.schema import (
    CORPUS_DIR,
    DATASET_PATH,
    load_corpus,
    load_questions,
    validate,
)


def _git_sha() -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m evaluation.run", description=__doc__
    )
    parser.add_argument(
        "--user", required=True, help="e-mail of the user owning the eval corpus"
    )
    parser.add_argument("--out", type=Path, required=True, help="result file (JSON)")
    parser.add_argument("--dataset", type=Path, default=DATASET_PATH)
    parser.add_argument("--corpus", type=Path, default=CORPUS_DIR)
    parser.add_argument(
        "--top-k", type=int, default=3, help="passages given to the LLM"
    )
    parser.add_argument(
        "--deep-k", type=int, default=25, help="depth for the recall@k curve"
    )
    parser.add_argument(
        "--no-answers", action="store_true", help="retrieval only, no LLM calls"
    )
    parser.add_argument(
        "--judge", action="append", default=[], metavar="PROVIDER:MODEL"
    )
    parser.add_argument("--types", nargs="*", help="only these question types")
    parser.add_argument("--limit", type=int, help="only the first N questions")
    parser.add_argument(
        "--label", default="", help="free-text name stored in the result"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.judge and args.no_answers:
        sys.exit("--judge needs answers; drop --no-answers.")

    corpus = load_corpus(args.corpus)
    questions = load_questions(args.dataset)
    problems = validate(questions, corpus)
    if problems:
        sys.exit("Dataset problems:\n  " + "\n  ".join(problems))
    if args.types:
        questions = [q for q in questions if q.type in args.types]
    if args.limit:
        questions = questions[: args.limit]

    from evaluation import pipeline

    retrieve, answer = pipeline.connect(args.user)
    cache = JudgeCache()
    comps = Components(
        retrieve=retrieve,
        answer=None if args.no_answers else answer,
        judges=[build_judge(spec, cache) for spec in args.judge],
    )

    def progress(number: int, total: int, record: dict) -> None:
        print(f"[{number}/{total}] {record['id']} {record['type']}", file=sys.stderr)

    result = run_evaluation(questions, corpus, comps, args.top_k, args.deep_k, progress)
    result["meta"] = {
        "label": args.label,
        "created": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_sha": _git_sha(),
        "top_k": args.top_k,
        "deep_k": args.deep_k,
        "questions": len(questions),
        "answers": not args.no_answers,
        "judges": args.judge,
        **pipeline.describe_configuration(),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(format_summary(result["summary"]))
    print(f"\nwritten to {args.out}")


if __name__ == "__main__":
    main()
