"""Runs the evaluation: retrieval, optional answers, optional judges.

The runner only talks to injected callables, so it is tested with fakes and the
same code evaluates the real pipeline (`evaluation.pipeline`).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from evaluation.judge import Judge
from evaluation.metrics import generation_scores, mean, percentile, retrieval_scores
from evaluation.schema import Question, gold_spans

Retrieve = Callable[[str, int], list[dict]]  # (question, top_k) -> passages, best first
Answer = Callable[
    [str, list[dict]], dict
]  # (question, passages) -> generate_answer result


@dataclass
class Components:
    retrieve: Retrieve
    answer: Answer | None = None
    judges: list[Judge] = field(default_factory=list)


def _ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000


def _brief(passage: dict) -> dict:
    keys = ("title", "chunk_id", "location", "similarity", "rerank_score", "text")
    return {key: passage[key] for key in keys if key in passage}


def _judge_question(
    judge: Judge, question: Question, result: dict, passages: list[dict]
):
    """(verdicts per rubric, flat per-question metrics) for one answered question."""
    answer = result["answer"]
    verdicts = {}
    if question.answerable:
        verdicts["correctness"] = judge.correctness(
            question.question, question.reference_answer, answer
        )
    verdicts["faithfulness"] = judge.faithfulness(
        question.question, answer, [p["text"] for p in passages]
    )
    verdicts["relevancy"] = judge.relevancy(question.question, answer)
    metrics = {
        f"judge:{judge.name}:{rubric}": verdict["score"]
        for rubric, verdict in verdicts.items()
        if verdict["score"] is not None
    }
    return verdicts, metrics


def evaluate_question(
    question: Question,
    corpus: dict[str, str],
    comps: Components,
    top_k: int,
    deep_k: int,
) -> dict:
    spans = gold_spans(question, corpus)
    metrics: dict[str, float] = {}
    record = {
        "id": question.id,
        "type": question.type,
        "lang": question.lang,
        "question": question.question,
        "answerable": question.answerable,
        "reference_answer": question.reference_answer,
        "timing": {},
    }

    # Deep list for ranking metrics (recall@k curve) ...
    start = time.perf_counter()
    deep = comps.retrieve(question.question, deep_k)
    record["timing"]["deep_retrieval_ms"] = _ms(start)
    # ... and the exact call the application makes, which is what the LLM sees.
    if top_k == deep_k:
        passages, record["timing"]["retrieval_ms"] = (
            deep,
            record["timing"]["deep_retrieval_ms"],
        )
    else:
        start = time.perf_counter()
        passages = comps.retrieve(question.question, top_k)
        record["timing"]["retrieval_ms"] = _ms(start)
    record["retrieved"] = [_brief(p) for p in passages]

    if question.answerable:
        metrics.update(retrieval_scores(deep, spans))
        served = retrieval_scores(passages, spans, ks=(top_k,))
        metrics["prod_hit"] = served[f"hit@{top_k}"]
        metrics["prod_recall"] = served[f"recall@{top_k}"]

    if comps.answer is not None:
        start = time.perf_counter()
        result = comps.answer(question.question, passages)
        record["timing"]["generation_ms"] = _ms(start)
        metrics.update(generation_scores(result, question, spans))
        record["result"] = {
            "answer": result.get("answer"),
            "insufficient_evidence": result.get("insufficient_evidence"),
            "error": result.get("error"),
            "citations": [_brief(c) for c in result.get("citations") or []],
        }
        answered = "error" not in result and not result.get("insufficient_evidence")
        record["judge"] = {}
        for judge in comps.judges:
            verdicts, judged = (
                ({}, {})
                if not answered
                else _judge_question(judge, question, result, passages)
            )
            record["judge"][judge.name] = verdicts
            metrics.update(judged)
            if question.answerable:
                # Refusals and errors count as wrong; judge failures count as missing.
                correct = verdicts.get("correctness", {}).get("score")
                if not answered:
                    metrics[f"judge:{judge.name}:end_to_end_correct"] = 0.0
                elif correct is not None:
                    metrics[f"judge:{judge.name}:end_to_end_correct"] = correct

    record["metrics"] = metrics
    return record


def _aggregate(records: list[dict]) -> dict[str, float | None]:
    keys = sorted({key for record in records for key in record["metrics"]})
    return {key: mean(r["metrics"].get(key) for r in records) for key in keys}


def summarize(records: list[dict]) -> dict:
    def group(field_name: str) -> dict:
        names = sorted({r[field_name] for r in records})
        return {
            n: _aggregate([r for r in records if r[field_name] == n]) for n in names
        }

    def timings(key: str) -> list[float]:
        return [r["timing"][key] for r in records if key in r["timing"]]

    failures: dict[str, int] = {}
    for record in records:
        for name, verdicts in record.get("judge", {}).items():
            failures[name] = failures.get(name, 0) + sum(
                1 for v in verdicts.values() if v["error"]
            )

    answerable = sum(1 for r in records if r["answerable"])
    metric_keys = {key for record in records for key in record["metrics"]}
    return {
        "counts": {
            "questions": len(records),
            "answerable": answerable,
            "unanswerable": len(records) - answerable,
        },
        "overall": _aggregate(records),
        "metric_coverage": {
            key: sum(key in record["metrics"] for record in records)
            for key in metric_keys
        },
        "by_type": group("type"),
        "by_lang": group("lang"),
        "latency_ms": {
            f"{stage}_p{int(q * 100)}": percentile(timings(f"{stage}_ms"), q)
            for stage in ("retrieval", "generation")
            for q in (0.5, 0.95)
        },
        "judge_failures": failures,
    }


def run_evaluation(
    questions: list[Question],
    corpus: dict[str, str],
    comps: Components,
    top_k: int = 3,
    deep_k: int = 25,
    on_progress: Callable[[int, int, dict], None] | None = None,
) -> dict:
    records = []
    for number, question in enumerate(questions, start=1):
        record = evaluate_question(question, corpus, comps, top_k, deep_k)
        records.append(record)
        if on_progress:
            on_progress(number, len(questions), record)
    return {"records": records, "summary": summarize(records)}
