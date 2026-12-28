"""LLM-as-judge for answer quality (offline only; never called by the application).

Three rubrics, each answered as JSON by a chat model:

correctness   candidate answer vs. the reference answer
faithfulness  share of the answer's claims that the supplied passages support
relevancy     does the answer address the question at all

Judges are plain `(system, user) -> text` functions, so providers are
interchangeable and tests use fakes. Pick a judge from a different model family
than the generator (it prefers its own style) and check it against human labels
with `python -m evaluation.calibrate` before trusting its scores.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from time import monotonic, sleep
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from httpx2 import Client, Request

RUBRIC_VERSION = "1"
CACHE_PATH = Path(__file__).resolve().parent / ".cache" / "judge.jsonl"
# Default pacing per provider; JUDGE_REQUESTS_PER_MINUTE overrides it (0 disables).
# Gemini quotas are per Google project and visible only in AI Studio, not via the API.
DEFAULT_REQUESTS_PER_MINUTE = {"gemini": 12}

ChatFn = Callable[[str, str], str]

SYSTEM = (
    "You are a careful, strict evaluator of a question-answering system. "
    "Questions, reference answers, passages and answers may be in German or English; "
    "judge the meaning, not the wording or the language. "
    "Reply with a single JSON object and nothing else."
)

CORRECTNESS_LABELS = {"correct": 1.0, "partially_correct": 0.5, "incorrect": 0.0}
RELEVANCY_LABELS = {"addresses": 1.0, "partially": 0.5, "off_topic": 0.0}


def correctness_prompt(question: str, reference: str, answer: str) -> str:
    return (
        f"QUESTION:\n{question}\n\nREFERENCE ANSWER (ground truth):\n{reference}\n\n"
        f"CANDIDATE ANSWER:\n{answer}\n\n"
        "Is the candidate answer correct with respect to the reference answer? "
        "Facts such as numbers, names, deadlines and amounts must match. Extra correct "
        "detail is fine; a missing or wrong key fact is not.\n"
        'Return {"verdict": "correct" | "partially_correct" | "incorrect", '
        '"reason": "<one sentence>"}'
    )


def faithfulness_prompt(question: str, answer: str, passages: list[str]) -> str:
    sources = "\n\n".join(f"[S{i}] {text}" for i, text in enumerate(passages, start=1))
    return (
        f"QUESTION:\n{question}\n\nPASSAGES:\n{sources}\n\nANSWER:\n{answer}\n\n"
        "Split the ANSWER into atomic factual claims (ignore citation markers such as [S1]). "
        "For each claim decide whether the PASSAGES alone fully support it. Use no outside "
        "knowledge; a claim that is true in the real world but not stated in the passages is "
        "NOT supported.\n"
        'Return {"claims": [{"claim": "<text>", "supported": true | false}]}'
    )


def relevancy_prompt(question: str, answer: str) -> str:
    return (
        f"QUESTION:\n{question}\n\nANSWER:\n{answer}\n\n"
        "Does the answer address what the question asks? Ignore whether it is correct.\n"
        'Return {"verdict": "addresses" | "partially" | "off_topic", "reason": "<one sentence>"}'
    )


def parse_json(text: str) -> dict:
    """First JSON object in a model reply, tolerating code fences and chatter."""
    text = re.sub(r"```(?:json)?", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in the reply")
    return json.loads(text[start : end + 1])


class JudgeCache:
    """Append-only JSONL cache so re-running an evaluation does not pay twice."""

    def __init__(self, path: Path = CACHE_PATH):
        self.path = path
        self._data: dict[str, str] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    entry = json.loads(line)
                    self._data[entry["key"]] = entry["reply"]

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def set(self, key: str, reply: str) -> None:
        self._data[key] = reply
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps({"key": key, "reply": reply}, ensure_ascii=False) + "\n"
            )


def _verdict(score=None, label=None, reason="", error=None, **extra) -> dict:
    return {"score": score, "label": label, "reason": reason, "error": error, **extra}


class Judge:
    def __init__(
        self, name: str, chat: ChatFn, cache: JudgeCache | None = None, retries: int = 1
    ):
        self.name = name
        self.chat = chat
        self.cache = cache
        self.retries = retries

    def _ask(
        self, rubric: str, user: str, validate: Callable[[dict], None]
    ) -> tuple[dict | None, str | None]:
        key = hashlib.sha256(
            f"{self.name}\x1f{RUBRIC_VERSION}\x1f{rubric}\x1f{SYSTEM}\x1f{user}".encode()
        ).hexdigest()
        error = None
        use_cache = True
        for _ in range(self.retries + 1):
            cached = False
            try:
                reply = self.cache.get(key) if self.cache and use_cache else None
                cached = reply is not None
                if reply is None:
                    reply = self.chat(SYSTEM, user)
                data = parse_json(reply)
                validate(data)
                if self.cache and not cached:
                    self.cache.set(key, reply)
                return data, None
            except Exception as exc:  # noqa: BLE001 - provider errors vary; recorded, not fatal
                error = f"{type(exc).__name__}: {exc}"[:300]
                if cached:
                    use_cache = False
        return None, error

    def correctness(self, question: str, reference: str, answer: str) -> dict:
        data, error = self._ask(
            "correctness",
            correctness_prompt(question, reference, answer),
            lambda value: _validate_verdict(value, CORRECTNESS_LABELS),
        )
        if error or data is None:
            return _verdict(error=error)
        label = data["verdict"]
        return _verdict(CORRECTNESS_LABELS[label], label, data["reason"])

    def relevancy(self, question: str, answer: str) -> dict:
        data, error = self._ask(
            "relevancy",
            relevancy_prompt(question, answer),
            lambda value: _validate_verdict(value, RELEVANCY_LABELS),
        )
        if error or data is None:
            return _verdict(error=error)
        label = data["verdict"]
        return _verdict(RELEVANCY_LABELS[label], label, data["reason"])

    def faithfulness(self, question: str, answer: str, passages: list[str]) -> dict:
        data, error = self._ask(
            "faithfulness",
            faithfulness_prompt(question, answer, passages),
            _validate_claims,
        )
        if error or data is None:
            return _verdict(error=error)
        claims = data["claims"]
        flags = [claim["supported"] for claim in claims]
        unsupported = [claim["claim"] for claim in claims if not claim["supported"]]
        return _verdict(
            sum(flags) / len(flags),
            "supported" if all(flags) else "unsupported",
            "; ".join(unsupported),
            claims=len(flags),
        )


def _validate_verdict(data: dict, labels: dict[str, float]) -> None:
    verdict = data.get("verdict")
    if not isinstance(verdict, str) or verdict not in labels:
        raise ValueError(f"unexpected verdict {verdict!r}")
    if not isinstance(data.get("reason"), str):
        raise TypeError("reason must be a string")


def _validate_claims(data: dict) -> None:
    claims = data.get("claims")
    if not isinstance(claims, list) or not claims:
        raise ValueError("no claims returned")
    if any(
        not isinstance(claim, dict)
        or not isinstance(claim.get("claim"), str)
        or not claim["claim"].strip()
        or type(claim.get("supported")) is not bool
        for claim in claims
    ):
        raise ValueError("each claim needs text and a boolean supported value")


# ----------------------------------------------------------------------------- providers

PRESETS = {
    # Gemini through Google's OpenAI-compatible endpoint (no extra dependency).
    "gemini": (
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "GEMINI_API_KEY",
    ),
    # Many open models (e.g. z-ai/glm-4.7-flash) through OpenRouter.
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
}


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(
        part.get("text", "") if isinstance(part, dict) else str(part)
        for part in content
    )


def _need(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise SystemExit(f"{name} is not set (needed for this judge).")
    return value


def _requests_per_minute(provider: str) -> int:
    raw = os.getenv("JUDGE_REQUESTS_PER_MINUTE", "").strip()
    if not raw:
        return DEFAULT_REQUESTS_PER_MINUTE.get(provider, 0)
    if not raw.isdigit():
        raise SystemExit(
            f"JUDGE_REQUESTS_PER_MINUTE must be a non-negative integer, got {raw!r}"
        )
    return int(raw)


def _paced_http_client(requests_per_minute: int) -> Client:
    from openai import DefaultHttpxClient

    interval = 60 / requests_per_minute
    next_request = monotonic()

    def pace(_request: Request) -> None:
        nonlocal next_request
        delay = next_request - monotonic()
        if delay > 0:
            sleep(delay)
        next_request = monotonic() + interval

    # Pace actual HTTP attempts, including automatic SDK retries.
    return DefaultHttpxClient(event_hooks={"request": [pace]})


def make_chat(spec: str) -> ChatFn:
    """Chat function for a `provider:model` spec.

    gemini:gemini-3.5-flash-lite        GEMINI_API_KEY
    openrouter:z-ai/glm-4.7-flash       OPENROUTER_API_KEY
    openai_compatible:<model>           JUDGE_BASE_URL + JUDGE_API_KEY (e.g. Z.ai directly)
    azure_openai:<deployment>           AZURE_OPENAI_ENDPOINT + AZURE_OPENAI_API_KEY
    ollama:<model>                      OLLAMA_BASE_URL (default http://127.0.0.1:11434)

    JUDGE_TEMPERATURE (default 0) applies to all providers.
    JUDGE_REQUESTS_PER_MINUTE paces all providers except Ollama
    (default 12 for gemini, unpaced otherwise; 0 disables).
    """
    provider, _, model = spec.partition(":")
    if not model:
        raise SystemExit(f"Judge spec must look like provider:model, got {spec!r}")
    temperature = float(os.getenv("JUDGE_TEMPERATURE", "0"))
    rpm = _requests_per_minute(provider)
    http_client = _paced_http_client(rpm) if rpm and provider != "ollama" else None

    if provider in PRESETS or provider == "openai_compatible":
        if provider == "openai_compatible":
            base_url, key = _need("JUDGE_BASE_URL"), _need("JUDGE_API_KEY")
        else:
            base_url, key_env = PRESETS[provider]
            key = _need(key_env)
        from langchain_openai import ChatOpenAI

        llm = ChatOpenAI(
            model=model,
            base_url=base_url,
            api_key=key,
            temperature=temperature,
            timeout=120.0,
            max_retries=2,
            http_client=http_client,
        )
    elif provider == "azure_openai":
        from langchain_openai import AzureChatOpenAI

        llm = AzureChatOpenAI(
            azure_endpoint=_need("AZURE_OPENAI_ENDPOINT").rstrip("/"),
            azure_deployment=model,
            api_key=_need("AZURE_OPENAI_API_KEY"),
            api_version=os.getenv("AZURE_OPENAI_API_VERSION", "2024-10-21"),
            temperature=temperature,
            timeout=120.0,
            max_retries=2,
            http_client=http_client,
        )
    elif provider == "ollama":
        from langchain_ollama import ChatOllama

        llm = ChatOllama(
            model=model,
            base_url=os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/"),
            temperature=temperature,
            format="json",
        )
    else:
        raise SystemExit(f"Unknown judge provider {provider!r}")

    def chat(system: str, user: str) -> str:
        return _text(llm.invoke([("system", system), ("human", user)]).content)

    return chat


def build_judge(spec: str, cache: JudgeCache | None = None) -> Judge:
    return Judge(spec, make_chat(spec), cache)
