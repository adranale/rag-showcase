import json

import httpx2
import pytest

from evaluation import judge as judge_module
from evaluation.judge import Judge, JudgeCache, make_chat, parse_json


def reply(**data):
    return json.dumps(data)


def test_parse_json_tolerates_fences_and_chatter():
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json('Sure! {"a": {"b": 2}} Hope that helps.') == {"a": {"b": 2}}
    with pytest.raises(ValueError):
        parse_json("no json here")
    # A top-level list is rejected even though it parses.
    with pytest.raises(ValueError):
        parse_json("[1, 2]")


def test_correctness_maps_labels_to_scores():
    judge = Judge(
        "fake", lambda s, u: reply(verdict="partially_correct", reason="close")
    )
    verdict = judge.correctness("q", "ref", "ans")
    assert verdict["score"] == 0.5 and verdict["label"] == "partially_correct"
    assert verdict["error"] is None


def test_unexpected_verdict_is_a_judge_failure_not_a_score():
    judge = Judge("fake", lambda s, u: reply(verdict="maybe"))
    verdict = judge.correctness("q", "ref", "ans")
    assert verdict["score"] is None and "unexpected verdict" in verdict["error"]


def test_faithfulness_is_the_share_of_supported_claims():
    claims = [
        {"claim": "a", "supported": True},
        {"claim": "b", "supported": True},
        {"claim": "c", "supported": False},
        {"claim": "d", "supported": True},
    ]
    judge = Judge("fake", lambda s, u: reply(claims=claims))
    verdict = judge.faithfulness("q", "answer", ["passage"])
    assert verdict["score"] == 0.75 and verdict["label"] == "unsupported"
    assert verdict["reason"] == "c" and verdict["claims"] == 4


def test_faithfulness_requires_boolean_supported_values():
    judge = Judge(
        "fake",
        lambda s, u: reply(claims=[{"claim": "a", "supported": "false"}]),
        retries=0,
    )
    verdict = judge.faithfulness("q", "a", ["p"])
    assert verdict["score"] is None
    assert "boolean supported value" in verdict["error"]


def test_faithfulness_label_supported_when_all_claims_hold():
    judge = Judge(
        "fake", lambda s, u: reply(claims=[{"claim": "a", "supported": True}])
    )
    assert judge.faithfulness("q", "a", ["p"])["label"] == "supported"


def test_faithfulness_prompt_numbers_the_passages():
    seen = []
    judge = Judge(
        "fake",
        lambda s, u: (
            seen.append(u) or reply(claims=[{"claim": "x", "supported": True}])
        ),
    )
    judge.faithfulness("q", "a", ["first", "second"])
    assert "[S1] first" in seen[0] and "[S2] second" in seen[0]


def test_unparsable_reply_is_retried_once_then_recorded():
    calls = []

    def chat(system, user):
        calls.append(1)
        return "not json"

    verdict = Judge("fake", chat, retries=1).relevancy("q", "a")
    assert len(calls) == 2
    assert verdict["score"] is None and verdict["error"]


def test_provider_exceptions_do_not_abort_the_run():
    def chat(system, user):
        raise TimeoutError("slow")

    verdict = Judge("fake", chat, retries=0).relevancy("q", "a")
    assert verdict["score"] is None and "TimeoutError" in verdict["error"]


def test_cache_avoids_a_second_call(tmp_path):
    calls = []

    def chat(system, user):
        calls.append(1)
        return reply(verdict="correct", reason="")

    cache = JudgeCache(tmp_path / "cache.jsonl")
    Judge("fake", chat, cache).correctness("q", "r", "a")
    again = Judge(
        "fake", chat, JudgeCache(tmp_path / "cache.jsonl")
    )  # reloaded from disk
    assert again.correctness("q", "r", "a")["score"] == 1.0
    assert len(calls) == 1
    # A different judge name or input is a different cache entry.
    Judge("other", chat, cache).correctness("q", "r", "a")
    Judge("fake", chat, cache).correctness("q", "r", "different")
    assert len(calls) == 3


def test_invalid_reply_is_not_cached_and_can_be_retried(tmp_path):
    cache_path = tmp_path / "cache.jsonl"
    cache = JudgeCache(cache_path)
    judge = Judge("fake", lambda s, u: reply(verdict="maybe", reason=""), cache)
    judge.correctness("q", "r", "a")

    calls = []

    def corrected(system, user):
        calls.append(1)
        return reply(verdict="correct", reason="")

    verdict = Judge("fake", corrected, JudgeCache(cache_path)).correctness(
        "q", "r", "a"
    )
    assert verdict["score"] == 1.0
    assert len(calls) == 1


def test_make_chat_validates_the_spec(monkeypatch):
    with pytest.raises(SystemExit, match="provider:model"):
        make_chat("gemini")
    with pytest.raises(SystemExit, match="Unknown judge provider"):
        make_chat("nope:model")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="GEMINI_API_KEY"):
        make_chat("gemini:gemini-3.5-flash-lite")


def _paced_attempts(monkeypatch, tmp_path, rpm):
    now = 0.0
    attempts = []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def respond(_transport, _request):
        attempts.append(now)
        if len(attempts) == 1:
            return httpx2.Response(429, headers={"Retry-After": "0.001"})
        content = (
            "not json"
            if len(attempts) == 2
            else reply(verdict="correct", reason="matches the reference")
        )
        return httpx2.Response(
            200,
            json={
                "id": "judge-reply",
                "object": "chat.completion",
                "created": 0,
                "model": "gemini-3.5-flash-lite",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": content},
                    }
                ],
            },
        )

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    if rpm is None:
        monkeypatch.delenv("JUDGE_REQUESTS_PER_MINUTE", raising=False)
    else:
        monkeypatch.setenv("JUDGE_REQUESTS_PER_MINUTE", rpm)
    monkeypatch.setattr(judge_module, "monotonic", lambda: now)
    monkeypatch.setattr(judge_module, "sleep", sleep)
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", respond)
    spec = "gemini:gemini-3.5-flash-lite"
    judge = Judge(spec, make_chat(spec), JudgeCache(tmp_path / "judge.jsonl"))
    assert judge.correctness("q", "ref", "ans")["score"] == 1.0
    assert judge.correctness("q", "ref", "ans")["score"] == 1.0
    return attempts


def test_gemini_paces_api_and_invalid_reply_retries(monkeypatch, tmp_path):
    assert _paced_attempts(monkeypatch, tmp_path, "12") == [0.0, 5.0, 10.0]


@pytest.mark.parametrize("rpm", [None, "", "0"])
def test_requests_are_unpaced_without_a_limit(monkeypatch, tmp_path, rpm):
    assert _paced_attempts(monkeypatch, tmp_path, rpm) == [0.0, 0.0, 0.0]


def test_requests_per_minute_can_be_overridden(monkeypatch, tmp_path):
    assert _paced_attempts(monkeypatch, tmp_path, "30") == [0.0, 2.0, 4.0]


def test_invalid_requests_per_minute_is_rejected(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("JUDGE_REQUESTS_PER_MINUTE", "fast")
    with pytest.raises(SystemExit, match="non-negative integer"):
        make_chat("gemini:gemini-3.5-flash-lite")
