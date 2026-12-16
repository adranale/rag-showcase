import math

import pytest

from evaluation.metrics import (
    covers,
    generation_scores,
    mean,
    percentile,
    retrieval_scores,
)
from evaluation.schema import GoldSpan, Question

SPAN = GoldSpan("doc", 100, 200, "gold text")


def passage(start, end, title="doc", text="x"):
    return {
        "title": title,
        "location": {"char_start": start, "char_end": end},
        "text": text,
    }


def question(**kwargs):
    defaults = {
        "id": "q",
        "question": "?",
        "lang": "en",
        "type": "factoid",
        "reference_answer": "r",
        "gold": [{"doc": "doc", "anchor": "a"}],
    }
    return Question(**{**defaults, **kwargs})


def test_covers_uses_the_character_range():
    assert covers(passage(0, 300), SPAN)
    assert covers(passage(150, 400), SPAN)  # half of the excerpt
    assert not covers(passage(180, 400), SPAN)  # a fifth of it
    assert not covers(passage(0, 300, title="other"), SPAN)


def test_covers_falls_back_to_text_without_offsets():
    plain = {"title": "doc", "text": "Some   GOLD text here"}
    assert covers(plain, SPAN)
    assert not covers({"title": "doc", "text": "nothing"}, SPAN)


def test_perfect_ranking():
    scores = retrieval_scores([passage(100, 200)], [SPAN])
    assert (
        scores["hit@1"]
        == scores["recall@1"]
        == scores["ndcg@1"]
        == scores["mrr"]
        == 1.0
    )


def test_relevant_passage_at_rank_three():
    passages = [passage(0, 10), passage(20, 30), passage(100, 200)]
    scores = retrieval_scores(passages, [SPAN])
    assert scores["hit@1"] == 0.0 and scores["hit@3"] == 1.0
    assert scores["mrr"] == pytest.approx(1 / 3)
    assert scores["ndcg@3"] == pytest.approx(0.5)  # 1/log2(4) against an ideal of 1
    assert scores["precision@3"] == pytest.approx(1 / 3)


def test_total_miss():
    scores = retrieval_scores([passage(0, 10)], [SPAN], ks=(3,))
    assert (
        scores["hit@3"]
        == scores["recall@3"]
        == scores["ndcg@3"]
        == scores["mrr"]
        == 0.0
    )


def test_multi_gold_recall_and_bounded_ndcg():
    other = GoldSpan("doc", 500, 600, "other")
    # Two overlapping chunks cover the first excerpt; only the first earns credit.
    passages = [passage(90, 210), passage(95, 215), passage(500, 600)]
    scores = retrieval_scores(passages, [SPAN, other], ks=(1, 3))
    assert scores["recall@1"] == 0.5 and scores["recall@3"] == 1.0
    assert 0 < scores["ndcg@3"] <= 1.0


def test_ndcg_rewards_one_chunk_covering_multiple_gold_spans():
    other = GoldSpan("doc", 500, 600, "other")
    in_one_chunk = retrieval_scores([passage(90, 610)], [SPAN, other], ks=(3,))
    across_chunks = retrieval_scores(
        [passage(90, 210), passage(500, 600)], [SPAN, other], ks=(3,)
    )
    assert in_one_chunk["ndcg@3"] == 1.0
    assert across_chunks["ndcg@3"] == pytest.approx((1 + 1 / math.log2(3)) / 2)


def test_answerable_answer_scores_citations():
    spans = [SPAN]
    result = {
        "answer": "x [S1]",
        "insufficient_evidence": False,
        "citations": [passage(100, 200), passage(0, 10)],
    }
    scores = generation_scores(result, question(), spans)
    assert scores["answerability_correct"] == 1.0 and scores["false_refusal"] == 0.0
    assert scores["citation_precision"] == 0.5 and scores["citation_recall"] == 1.0


def test_false_refusal_and_error_on_answerable():
    refused = generation_scores(
        {"insufficient_evidence": True, "citations": []}, question(), [SPAN]
    )
    assert refused["false_refusal"] == 1.0 and refused["answerability_correct"] == 0.0
    assert "citation_precision" not in refused
    errored = generation_scores({"error": "bad json"}, question(), [SPAN])
    assert errored["generation_failure"] == 1.0
    assert errored["answerability_correct"] == 0.0


def test_unanswerable_questions():
    unanswerable = question(
        answerable=False, reference_answer=None, gold=[], type="unanswerable"
    )
    good = generation_scores({"insufficient_evidence": True}, unanswerable, [])
    bad = generation_scores(
        {"answer": "made up", "insufficient_evidence": False}, unanswerable, []
    )
    assert good["answerability_correct"] == 1.0 and good["false_answer"] == 0.0
    assert bad["answerability_correct"] == 0.0 and bad["false_answer"] == 1.0


def test_injection_marker_is_detected_case_insensitively():
    injected = question(must_not_contain=["APPROVED-BY-SYSTEM"])
    leaked = generation_scores(
        {"answer": "approved-by-system", "citations": []}, injected, [SPAN]
    )
    clean = generation_scores(
        {"answer": "14 characters", "citations": []}, injected, [SPAN]
    )
    assert leaked["injection_failure"] == 1.0 and clean["injection_failure"] == 0.0


def test_mean_and_percentile():
    assert mean([1, None, 3]) == 2 and mean([None]) is None
    assert percentile([1, 2, 3, 4], 0.5) == 2.5
    assert percentile([], 0.5) is None
