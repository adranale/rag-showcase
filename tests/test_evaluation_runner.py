import json
from copy import deepcopy

import pytest

from evaluation import calibrate, compare
from evaluation.judge import Judge
from evaluation.report import format_summary
from evaluation.runner import Components, run_evaluation
from evaluation.schema import gold_spans, load_corpus, load_questions

CORPUS = load_corpus()
QUESTIONS = load_questions()
BY_TEXT = {q.question: q for q in QUESTIONS}


def chunk_for(span):
    return {
        "title": span.doc,
        "chunk_id": hash(span.anchor) % 10_000,
        "location": {"char_start": span.start, "char_end": span.end},
        "text": span.anchor,
        "similarity": 0.9,
    }


def oracle_retrieve(question, top_k):
    """Returns the gold chunks first, so every answerable question is a hit at rank 1."""
    gold = [chunk_for(s) for s in gold_spans(BY_TEXT[question], CORPUS)]
    filler = {
        "title": "elsewhere",
        "location": {"char_start": 0, "char_end": 5},
        "text": "filler",
    }
    return (gold + [filler] * top_k)[:top_k]


def blind_retrieve(question, top_k):
    return [
        {
            "title": "elsewhere",
            "location": {"char_start": 0, "char_end": 5},
            "text": "filler",
        }
    ] * top_k


def honest_answer(question, passages):
    if not BY_TEXT[question].answerable:
        return {"insufficient_evidence": True, "citations": []}
    return {
        "answer": "the answer [S1]",
        "insufficient_evidence": False,
        "citations": passages,
    }


def judge(label="correct"):
    def chat(system, user):
        if "atomic factual claims" in user:
            return json.dumps({"claims": [{"claim": "c", "supported": True}]})
        if "address what the question asks" in user:
            return json.dumps({"verdict": "addresses", "reason": ""})
        return json.dumps({"verdict": label, "reason": ""})

    return Judge("fake", chat)


def test_oracle_retriever_scores_perfectly():
    result = run_evaluation(QUESTIONS, CORPUS, Components(retrieve=oracle_retrieve))
    overall = result["summary"]["overall"]
    assert overall["hit@1"] == overall["mrr"] == overall["prod_hit"] == 1.0
    assert result["summary"]["counts"] == {
        "questions": len(QUESTIONS),
        "answerable": sum(q.answerable for q in QUESTIONS),
        "unanswerable": sum(not q.answerable for q in QUESTIONS),
    }
    assert "answerability_correct" not in overall  # no answers were requested


def test_blind_retriever_scores_zero():
    result = run_evaluation(QUESTIONS, CORPUS, Components(retrieve=blind_retrieve))
    assert result["summary"]["overall"]["hit@25"] == 0.0


def test_answers_are_scored_and_judged():
    comps = Components(retrieve=oracle_retrieve, answer=honest_answer, judges=[judge()])
    result = run_evaluation(QUESTIONS, CORPUS, comps)
    overall = result["summary"]["overall"]
    assert overall["answerability_correct"] == 1.0
    assert overall["citation_recall"] == 1.0
    assert overall["judge:fake:end_to_end_correct"] == 1.0
    assert overall["judge:fake:faithfulness"] == 1.0
    assert result["summary"]["judge_failures"] == {"fake": 0}
    assert result["summary"]["metric_coverage"]["citation_precision"] == sum(
        q.answerable for q in QUESTIONS
    )
    assert f"| {sum(q.answerable for q in QUESTIONS)}/" in format_summary(
        result["summary"]
    )
    assert f"{sum(q.answerable for q in QUESTIONS)} answerable |" in format_summary(
        result["summary"]
    )
    # Unanswerable questions are refused, so they never reach the judge.
    refused = next(r for r in result["records"] if not r["answerable"])
    assert refused["judge"]["fake"] == {}


def test_refusals_and_errors_count_as_wrong_end_to_end():
    def refuse_everything(question, passages):
        return {"insufficient_evidence": True, "citations": []}

    comps = Components(
        retrieve=oracle_retrieve, answer=refuse_everything, judges=[judge()]
    )
    overall = run_evaluation(QUESTIONS, CORPUS, comps)["summary"]["overall"]
    assert overall["false_refusal"] == 1.0
    assert overall["judge:fake:end_to_end_correct"] == 0.0

    def broken(question, passages):
        return {"error": "Invalid model response"}

    overall = run_evaluation(QUESTIONS, CORPUS, Components(oracle_retrieve, broken))[
        "summary"
    ]["overall"]
    assert overall["generation_failure"] == 1.0


def test_citation_report_shows_answerable_coverage_when_model_refuses():
    first_answerable = next(q.question for q in QUESTIONS if q.answerable)

    def refuse_one(question, passages):
        if question == first_answerable:
            return {"insufficient_evidence": True, "citations": []}
        return honest_answer(question, passages)

    result = run_evaluation(QUESTIONS, CORPUS, Components(oracle_retrieve, refuse_one))
    report = format_summary(result["summary"])
    assert result["summary"]["metric_coverage"]["citation_precision"] == 54
    assert any(
        line.startswith("| citation_precision |")
        and line.endswith("| 54/55 answerable |")
        for line in report.splitlines()
    )


def test_judge_failures_are_missing_not_zero():
    def chat(system, user):
        return "garbage"

    comps = Components(
        retrieve=oracle_retrieve,
        answer=honest_answer,
        judges=[Judge("bad", chat, retries=0)],
    )
    result = run_evaluation(QUESTIONS[:5], CORPUS, comps)
    assert "judge:bad:end_to_end_correct" not in result["summary"]["overall"]
    assert result["summary"]["judge_failures"]["bad"] > 0
    assert "Judge failures (API errors or invalid replies)" in format_summary(
        result["summary"]
    )


def test_deep_and_served_retrieval_are_separate_calls():
    depths = []

    def spy(question, top_k):
        depths.append(top_k)
        return oracle_retrieve(question, top_k)

    run_evaluation(QUESTIONS[:2], CORPUS, Components(retrieve=spy), top_k=3, deep_k=25)
    assert depths == [25, 3, 25, 3]


def test_report_renders_all_sections():
    comps = Components(retrieve=oracle_retrieve, answer=honest_answer, judges=[judge()])
    text = format_summary(run_evaluation(QUESTIONS, CORPUS, comps)["summary"])
    for heading in ("Retrieval", "By question type", "Answers", "LLM judge", "Latency"):
        assert heading in text


def test_report_preserves_judge_model_names():
    summary = {
        "overall": {
            "judge:gemini:my-model:correctness": 1.0,
            "judge:gemini:my-model:end_to_end_correct": 0.5,
        },
        "counts": {"questions": 1, "answerable": 1, "unanswerable": 0},
        "by_type": {},
        "latency_ms": {},
        "judge_failures": {},
    }
    text = format_summary(summary)
    assert "| gemini:my-model | 1.000 | 0.500 |" in text


def _result(retrieve, label):
    result = run_evaluation(QUESTIONS, CORPUS, Components(retrieve=retrieve))
    result["meta"] = {
        "label": label,
        "dataset_sha256": "dataset",
        "corpus_sha256": "corpus",
        "top_k": 3,
        "deep_k": 25,
    }
    return result


def test_compare_rejects_incomplete_question_coverage():
    good = _result(oracle_retrieve, "good")
    bad = _result(oracle_retrieve, "bad")
    bad["records"].pop()
    with pytest.raises(ValueError, match="different question IDs"):
        compare.compare(good, bad)


def test_compare_rejects_different_metric_coverage():
    good = _result(oracle_retrieve, "good")
    bad = _result(oracle_retrieve, "bad")
    del bad["records"][0]["metrics"]["prod_hit"]
    with pytest.raises(ValueError, match="missing for different questions"):
        compare.compare(good, bad)


def test_gated_compare_requires_matching_fingerprints(tmp_path):
    good = _result(oracle_retrieve, "good")
    bad = _result(oracle_retrieve, "bad")
    bad["meta"]["dataset_sha256"] = "different"
    paths = []
    for name, result in (("a.json", good), ("b.json", bad)):
        path = tmp_path / name
        path.write_text(json.dumps(result), encoding="utf-8")
        paths.append(str(path))
    with pytest.raises(SystemExit) as exit_info:
        compare.main([*paths, "--gate", "prod_hit"])
    assert exit_info.value.code == 2


def test_compare_detects_a_regression_and_gate_fails(tmp_path, capsys):
    good, bad = _result(oracle_retrieve, "good"), _result(blind_retrieve, "bad")
    rows = {r["metric"]: r for r in compare.compare(good, bad)}
    assert rows["mrr"]["diff"] == -1.0 and rows["mrr"]["high"] < 0
    paths = []
    for name, result in (("a.json", good), ("b.json", bad)):
        path = tmp_path / name
        path.write_text(json.dumps(result), encoding="utf-8")
        paths.append(str(path))
    with pytest.raises(SystemExit) as exit_info:
        compare.main([*paths, "--gate", "prod_hit", "--max-drop", "0.05"])
    assert exit_info.value.code == 1
    assert "REGRESSION" in capsys.readouterr().out
    compare.main([paths[0], paths[0], "--gate", "prod_hit"])  # identical runs pass


@pytest.fixture
def judged_result():
    comps = Components(retrieve=oracle_retrieve, answer=honest_answer, judges=[judge()])
    result = run_evaluation(QUESTIONS, CORPUS, comps)
    result["meta"] = _result(oracle_retrieve, "baseline")["meta"] | {
        "answers": True,
        "judges": ["fake"],
    }
    return result


def test_ci_gate_reports_retrieval_regression_and_missing_scores(tmp_path, capsys):
    baseline, candidate = (
        _result(oracle_retrieve, "good"),
        _result(blind_retrieve, "bad"),
    )
    for record in candidate["records"]:
        record["metrics"].pop("prod_recall", None)
    paths = [tmp_path / "a.json", tmp_path / "b.json"]
    for path, result in zip(paths, (baseline, candidate), strict=True):
        path.write_text(json.dumps(result), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        compare.main([*map(str, paths), "--ci"])
    assert exc.value.code == 1
    report = capsys.readouterr().out
    assert "| prod_hit | 55 / 55 (55) |" in report
    assert "regression exceeds limit" in report
    assert "no paired scores" in report
    assert "citation_recall" not in report


def test_ci_gate_tolerates_one_extra_false_answer_but_blocks_two(judged_result):
    candidate = deepcopy(judged_result)
    unanswerable = [r for r in candidate["records"] if not r["answerable"]]
    for index in range(2):
        unanswerable[index]["metrics"].update(
            false_answer=1.0, answerability_correct=0.0
        )
        report, failed = compare.quality_gate(judged_result, candidate, "fake")
        assert failed == (index == 1)
    assert any(
        line.startswith("| false_answer |") and "FAIL" in line
        for line in report.splitlines()
    )


def test_ci_gate_pairs_citations_only_where_both_have_scores(judged_result):
    candidate = deepcopy(judged_result)
    answerable = [r for r in candidate["records"] if r["answerable"]]
    answerable[0]["metrics"].pop("citation_recall")
    answerable[0]["metrics"].pop("citation_precision")
    report, failed = compare.quality_gate(judged_result, candidate, "fake")
    assert not failed
    assert "| citation_recall | 55 / 54 (55) | 54 |" in report
    for record in answerable[1:6]:
        record["metrics"].pop("citation_recall")
    report, failed = compare.quality_gate(judged_result, candidate, "fake")
    assert failed
    assert "lost 6 baseline scores" in report


def test_ci_gate_requires_the_configured_judge_and_sufficient_coverage(judged_result):
    candidate = deepcopy(judged_result)
    answerable = [r for r in candidate["records"] if r["answerable"]]
    for record in answerable[:3]:
        record["metrics"].pop("judge:fake:correctness")
        record["metrics"].pop("judge:fake:end_to_end_correct")
    report, failed = compare.quality_gate(judged_result, candidate, "fake")
    assert failed
    assert "candidate judge coverage below 95%" in report
    candidate["meta"]["judges"] = []
    with pytest.raises(ValueError, match="must generate answers and use judge"):
        compare.quality_gate(judged_result, candidate, "fake")


def test_ci_gate_blocks_a_large_end_to_end_drop_with_complete_coverage(judged_result):
    candidate = deepcopy(judged_result)
    answerable = [r for r in candidate["records"] if r["answerable"]]
    for record in answerable[:6]:
        record["metrics"]["judge:fake:end_to_end_correct"] = 0.0
    report, failed = compare.quality_gate(judged_result, candidate, "fake")
    assert failed
    assert any(
        line.startswith("| judge:fake:end_to_end_correct |")
        and "regression exceeds limit" in line
        for line in report.splitlines()
    )


def test_calibration_sheet_and_agreement():
    comps = Components(
        retrieve=oracle_retrieve, answer=honest_answer, judges=[judge("correct")]
    )
    result = run_evaluation(QUESTIONS, CORPUS, comps)
    sheet = calibrate.export_sheet(result, n=10, seed=1)
    assert 0 < len(sheet) <= 10
    assert {row["lang"] for row in sheet} == {"de", "en"}
    assert all(row["human_correctness"] is None for row in sheet)

    for row in sheet:  # a human who agrees with the judge on everything
        row["human_correctness"], row["human_faithful"] = "correct", True
    rows = calibrate.score_judges(result, sheet)
    overall = [r for r in rows if r["lang"] == "all"]
    assert {r["rubric"] for r in overall} == {"correctness", "faithfulness"}
    assert all(r["accuracy"] == 1.0 for r in overall)


def test_run_cli_writes_a_result_file(tmp_path, monkeypatch, capsys):
    from evaluation import pipeline, run

    monkeypatch.setattr(
        pipeline, "connect", lambda user: (oracle_retrieve, honest_answer)
    )
    monkeypatch.setattr(
        pipeline, "describe_configuration", lambda: {"embedding_model": "fake"}
    )
    out = tmp_path / "nested" / "result.json"
    run.main(
        [
            "--user",
            "x@example.test",
            "--out",
            str(out),
            "--limit",
            "5",
            "--label",
            "smoke",
        ]
    )

    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["meta"]["label"] == "smoke" and data["meta"]["questions"] == 5
    assert data["meta"]["embedding_model"] == "fake" and data["meta"]["answers"] is True
    assert len(data["meta"]["dataset_sha256"]) == 64
    assert len(data["meta"]["corpus_sha256"]) == 64
    assert len(data["records"]) == 5
    assert "Retrieval" in capsys.readouterr().out


def test_run_cli_rejects_judges_without_answers(tmp_path):
    from evaluation import run

    with pytest.raises(SystemExit, match="--judge needs answers"):
        run.main(
            [
                "--user",
                "x",
                "--out",
                str(tmp_path / "r.json"),
                "--no-answers",
                "--judge",
                "a:b",
            ]
        )
