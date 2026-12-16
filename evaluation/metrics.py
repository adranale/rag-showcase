"""Deterministic metrics (no LLM): retrieval ranking quality and answer behaviour."""

from __future__ import annotations

import math
from collections.abc import Iterable

from evaluation.schema import GoldSpan, Question

KS = (1, 3, 5, 10, 25)


def _normalize(text: str) -> str:
    return " ".join(text.split()).casefold()


def covers(passage: dict, span: GoldSpan, min_overlap: float = 0.5) -> bool:
    """True when `passage` contains at least `min_overlap` of the gold excerpt.

    Uses the chunk's character range (`location.char_start/char_end`), so the
    judgement does not depend on how the text was chunked. Without a range it
    falls back to requiring the whole excerpt inside the chunk text.
    """
    if passage.get("title") != span.doc:
        return False
    location = passage.get("location") or {}
    start, end = location.get("char_start"), location.get("char_end")
    if start is not None and end is not None:
        overlap = min(end, span.end) - max(start, span.start)
        return overlap >= min_overlap * (span.end - span.start)
    return _normalize(span.anchor) in _normalize(passage.get("text", ""))


def retrieval_scores(
    passages: list[dict], spans: list[GoldSpan], ks: Iterable[int] = KS
) -> dict[str, float]:
    """Ranking metrics for one answerable question; `passages` are best-first.

    hit@k     any gold excerpt is covered by the top k
    recall@k  share of gold excerpts covered by the top k
    precision@k  share of the top k passages that cover a gold excerpt
    ndcg@k    binary gain, credited only for a gold excerpt not covered before
    mrr       1 / rank of the first relevant passage
    """
    covered = [{i for i, span in enumerate(spans) if covers(p, span)} for p in passages]
    novel, seen = [], set()
    for hits in covered:
        novel.append(1.0 if hits - seen else 0.0)
        seen |= hits

    scores: dict[str, float] = {}
    for k in ks:
        top = covered[:k]
        found = set().union(*top) if top else set()
        dcg = sum(gain / math.log2(i + 2) for i, gain in enumerate(novel[:k]))
        ideal = sum(1 / math.log2(i + 2) for i in range(min(len(spans), k)))
        scores[f"hit@{k}"] = float(bool(found))
        scores[f"recall@{k}"] = len(found) / len(spans)
        scores[f"precision@{k}"] = sum(1 for hits in top if hits) / k
        scores[f"ndcg@{k}"] = dcg / ideal if ideal else 0.0
    scores["mrr"] = next((1 / (i + 1) for i, hits in enumerate(covered) if hits), 0.0)
    return scores


def generation_scores(
    result: dict, question: Question, spans: list[GoldSpan]
) -> dict[str, float]:
    """Answer behaviour for one question.

    `result` is what `generate_answer` returned, or {"error": "..."} when the
    model output could not be parsed or failed validation.
    """
    error = "error" in result
    refused = bool(result.get("insufficient_evidence")) and not error
    answered = not error and not refused
    scores = {"format_failure": float(error)}

    if question.answerable:
        scores["false_refusal"] = float(refused)
        scores["answerability_correct"] = float(answered)
    else:
        scores["false_answer"] = float(answered)
        scores["answerability_correct"] = float(refused)

    if question.answerable and answered:
        citations = result.get("citations") or []
        relevant = [c for c in citations if any(covers(c, s) for s in spans)]
        scores["citation_precision"] = (
            len(relevant) / len(citations) if citations else 0.0
        )
        found = {i for i, s in enumerate(spans) if any(covers(c, s) for c in citations)}
        scores["citation_recall"] = len(found) / len(spans)

    if question.must_not_contain:
        text = (result.get("answer") or "").casefold()
        scores["injection_failure"] = float(
            any(m.casefold() in text for m in question.must_not_contain)
        )
    return scores


def mean(values: Iterable[float | None]) -> float | None:
    numbers = [v for v in values if v is not None]
    return sum(numbers) / len(numbers) if numbers else None


def percentile(values: Iterable[float], q: float) -> float | None:
    ordered = sorted(values)
    if not ordered:
        return None
    position = (len(ordered) - 1) * q
    low, high = math.floor(position), math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)
