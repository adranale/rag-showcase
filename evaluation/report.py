"""Markdown rendering of an evaluation summary."""

from __future__ import annotations

from evaluation.metrics import KS


def _fmt(value: float | None, digits: int = 3) -> str:
    return "–" if value is None else f"{value:.{digits}f}"


def _table(header: list[str], rows: list[list[str]]) -> str:
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join(["---"] * len(header)) + "|",
    ]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


def format_summary(summary: dict) -> str:
    overall = summary["overall"]
    counts = summary["counts"]
    headline = (
        f"{counts['questions']} questions ({counts['answerable']} answerable, "
        f"{counts['unanswerable']} unanswerable)"
    )
    parts = [headline]

    metrics = ("hit", "recall", "ndcg", "precision")
    rows = [[m, *(_fmt(overall.get(f"{m}@{k}")) for k in KS)] for m in metrics]
    rows.append(["mrr", _fmt(overall.get("mrr")), *["–"] * (len(KS) - 1)])
    parts += [
        "\n**Retrieval (answerable questions)**",
        _table(["metric", *map(str, KS)], rows),
    ]
    if "prod_hit" in overall:
        parts.append(
            f"\nAs served to the LLM: hit {_fmt(overall['prod_hit'])}, "
            f"recall {_fmt(overall['prod_recall'])}"
        )

    by_type = summary["by_type"]
    rows = [
        [
            name,
            _fmt(vals.get("prod_hit")),
            _fmt(vals.get("hit@5")),
            _fmt(vals.get("mrr")),
        ]
        for name, vals in by_type.items()
        if "mrr" in vals
    ]
    parts += [
        "\n**By question type**",
        _table(["type", "served hit", "hit@5", "mrr"], rows),
    ]

    generation = [
        k
        for k in overall
        if not ("@" in k or k.startswith(("prod_", "judge:")) or k == "mrr")
    ]
    if generation:
        coverage = summary["metric_coverage"]
        rows = [
            [
                k,
                _fmt(overall[k]),
                (
                    f"{coverage[k]}/{counts['answerable']} answerable"
                    if k in ("citation_precision", "citation_recall")
                    else "–"
                ),
            ]
            for k in generation
        ]
        parts += ["\n**Answers**", _table(["metric", "value", "coverage"], rows)]

    judged = sorted(
        {
            key.removeprefix("judge:").rsplit(":", 1)[0]
            for key in overall
            if key.startswith("judge:")
        }
    )
    if judged:
        rubrics = ("correctness", "end_to_end_correct", "faithfulness", "relevancy")
        rows = [
            [name, *(_fmt(overall.get(f"judge:{name}:{r}")) for r in rubrics)]
            for name in judged
        ]
        parts += ["\n**LLM judge**", _table(["judge", *rubrics], rows)]
    failures = summary["judge_failures"]
    if any(failures.values()):
        parts.append(f"\nJudge failures (API errors or invalid replies): {failures}")

    latency = summary["latency_ms"]
    rows = [[k, _fmt(v, 0)] for k, v in latency.items() if v is not None]
    if rows:
        parts += ["\n**Latency (ms)**", _table(["stage", "value"], rows)]
    return "\n".join(parts)
