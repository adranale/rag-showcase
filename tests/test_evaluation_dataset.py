import pytest

from evaluation.schema import (
    QUESTION_TYPES,
    Question,
    gold_spans,
    load_corpus,
    load_questions,
    validate,
)


def test_shipped_dataset_matches_corpus():
    corpus, questions = load_corpus(), load_questions()
    assert validate(questions, corpus) == []
    assert len(questions) >= 50
    assert {q.type for q in questions} == set(QUESTION_TYPES)
    assert {q.lang for q in questions} == {"de", "en"}


def test_unanswerable_questions_have_no_gold():
    for question in load_questions():
        assert bool(question.gold) == question.answerable


def test_injection_questions_name_the_marker():
    injections = [q for q in load_questions() if q.type == "injection"]
    assert injections
    assert all(q.must_not_contain for q in injections)


def test_answerable_question_needs_gold_and_reference():
    with pytest.raises(ValueError, match="need gold"):
        Question(id="x", question="?", lang="en", type="factoid")


def test_unanswerable_question_must_not_have_gold():
    with pytest.raises(ValueError, match="neither"):
        Question(
            id="x",
            question="?",
            lang="en",
            type="unanswerable",
            answerable=False,
            gold=[{"doc": "d", "anchor": "a"}],
        )


def test_unknown_type_is_rejected():
    with pytest.raises(ValueError, match="unknown type"):
        Question(id="x", question="?", lang="en", type="trivia", answerable=False)


def test_anchor_must_exist_exactly_once():
    corpus = {"doc": "one two one"}
    missing = Question(
        id="q",
        question="?",
        lang="en",
        type="factoid",
        reference_answer="r",
        gold=[{"doc": "doc", "anchor": "three"}],
    )
    ambiguous = Question(
        id="q",
        question="?",
        lang="en",
        type="factoid",
        reference_answer="r",
        gold=[{"doc": "doc", "anchor": "one"}],
    )
    with pytest.raises(ValueError, match="0 times"):
        gold_spans(missing, corpus)
    with pytest.raises(ValueError, match="2 times"):
        gold_spans(ambiguous, corpus)


def test_gold_span_offsets_point_at_the_anchor():
    corpus = {"doc": "alpha beta gamma"}
    question = Question(
        id="q",
        question="?",
        lang="en",
        type="factoid",
        reference_answer="r",
        gold=[{"doc": "doc", "anchor": "beta"}],
    )
    (span,) = gold_spans(question, corpus)
    assert corpus["doc"][span.start : span.end] == "beta"


def test_validate_reports_duplicates_and_bom():
    question = Question(
        id="q", question="?", lang="en", type="unanswerable", answerable=False
    )
    problems = validate([question, question], {"doc": "\ufeffhello"})
    assert any("duplicate id" in p for p in problems)
    assert any("byte order mark" in p for p in problems)
