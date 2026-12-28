"""Check an LLM judge against your own labels before trusting its scores.

    # 1. sample answers from a result file and write a labelling sheet
    python -m evaluation.calibrate export results.json --out evaluation/labels/sheet.jsonl
    # 2. fill in human_correctness / human_faithful in the sheet (see docs/evaluation.md)
    # 3. compare every judge in the result file with your labels
    python -m evaluation.calibrate score results.json evaluation/labels/sheet.jsonl

Reports accuracy and Cohen's kappa per judge, overall and per language. As a
rule of thumb, kappa below ~0.6 means the judge is not reliable enough to
decide between two configurations.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

from evaluation.stats import accuracy, cohens_kappa

CORRECTNESS = ("correct", "partially_correct", "incorrect")


def export_sheet(result: dict, n: int, seed: int) -> list[dict]:
    """Answered, answerable questions, balanced between languages, in random order."""
    eligible = [
        r
        for r in result["records"]
        if r["answerable"]
        and r.get("result")
        and r["result"].get("answer")
        and not r["result"].get("error")
        and not r["result"].get("insufficient_evidence")
    ]
    rng = random.Random(seed)
    rng.shuffle(eligible)
    langs = sorted({r["lang"] for r in eligible})
    picked, per_lang = [], max(1, n // max(1, len(langs)))
    for lang in langs:
        picked += [r for r in eligible if r["lang"] == lang][:per_lang]
    rng.shuffle(picked)
    return [
        {
            "id": r["id"],
            "lang": r["lang"],
            "question": r["question"],
            "reference_answer": r["reference_answer"],
            "answer": r["result"]["answer"],
            "passages": [p["text"] for p in r["retrieved"]],
            "human_correctness": None,  # correct | partially_correct | incorrect
            "human_faithful": None,  # true if every claim is supported by the passages
        }
        for r in picked
    ]


def score_judges(result: dict, labels: list[dict]) -> list[dict]:
    by_id = {r["id"]: r for r in result["records"]}
    rows = []
    judges = sorted({name for r in result["records"] for name in r.get("judge", {})})
    for judge in judges:
        for rubric, field, convert in (
            ("correctness", "human_correctness", lambda v: v),
            (
                "faithfulness",
                "human_faithful",
                lambda v: "supported" if v else "unsupported",
            ),
        ):
            for lang in (None, *sorted({label["lang"] for label in labels})):
                human, machine = [], []
                for label in labels:
                    if label.get(field) is None or (lang and label["lang"] != lang):
                        continue
                    verdict = (
                        by_id.get(label["id"], {})
                        .get("judge", {})
                        .get(judge, {})
                        .get(rubric)
                    )
                    if not verdict or verdict["label"] is None:
                        continue
                    human.append(convert(label[field]))
                    machine.append(verdict["label"])
                if human:
                    rows.append(
                        {
                            "judge": judge,
                            "rubric": rubric,
                            "lang": lang or "all",
                            "n": len(human),
                            "accuracy": accuracy(human, machine),
                            "kappa": cohens_kappa(human, machine),
                        }
                    )
    return rows


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m evaluation.calibrate", description=__doc__
    )
    sub = parser.add_subparsers(dest="command", required=True)
    export = sub.add_parser("export")
    export.add_argument("results", type=Path)
    export.add_argument("--out", type=Path, required=True)
    export.add_argument("--n", type=int, default=30)
    export.add_argument("--seed", type=int, default=0)
    score = sub.add_parser("score")
    score.add_argument("results", type=Path)
    score.add_argument("labels", type=Path)
    args = parser.parse_args(argv)

    result = json.loads(args.results.read_text(encoding="utf-8"))
    if args.command == "export":
        sheet = export_sheet(result, args.n, args.seed)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in sheet),
            encoding="utf-8",
        )
        print(
            f"{len(sheet)} answers written to {args.out}; fill in the two human_* fields."
        )
        return

    labels = [
        json.loads(x)
        for x in args.labels.read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    rows = score_judges(result, labels)
    if not rows:
        sys.exit(
            "No overlap between labels and judge verdicts (labels filled in? judges run?)."
        )
    print("| judge | rubric | lang | n | accuracy | kappa |\n|---|---|---|---|---|---|")
    for row in rows:
        kappa = "–" if row["kappa"] is None else f"{row['kappa']:.2f}"
        print(
            f"| {row['judge']} | {row['rubric']} | {row['lang']} | {row['n']} | "
            f"{row['accuracy']:.2f} | {kappa} |"
        )


if __name__ == "__main__":
    main()
