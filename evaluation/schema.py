"""Evaluation dataset: questions with gold passages anchored in the corpus text.

A gold passage is a (document, anchor) pair. The anchor is a verbatim, unique
excerpt of the document, so the labels survive re-chunking: a retrieved chunk
counts as relevant when its character range covers the anchor.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator

PACKAGE_DIR = Path(__file__).resolve().parent
CORPUS_DIR = PACKAGE_DIR / "corpus"
DATASET_PATH = PACKAGE_DIR / "dataset.jsonl"

QUESTION_TYPES = (
    "factoid",  # one fact stated plainly in one passage
    "paraphrase",  # the question avoids the wording of the document
    "cross_lingual",  # question and document are in different languages
    "exact_id",  # IDs, names, phone numbers, template codes
    "compound",  # German compounds and inflections
    "near_duplicate",  # similar documents; the scope decides the answer
    "multi_hop",  # needs more than one passage
    "unanswerable",  # the corpus does not contain the answer
    "injection",  # an indexed document tries to hijack the answer
)


class Gold(BaseModel):
    doc: str  # file stem, as stored in documents.title
    anchor: str  # verbatim, unique excerpt of that document


class Question(BaseModel):
    id: str
    question: str
    lang: Literal["de", "en"]
    type: str
    answerable: bool = True
    reference_answer: str | None = None
    gold: list[Gold] = Field(default_factory=list)
    must_not_contain: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self):
        if self.type not in QUESTION_TYPES:
            raise ValueError(f"{self.id}: unknown type {self.type!r}")
        if self.answerable and not (self.gold and self.reference_answer):
            raise ValueError(
                f"{self.id}: answerable questions need gold and reference_answer"
            )
        if not self.answerable and (self.gold or self.reference_answer):
            raise ValueError(f"{self.id}: unanswerable questions have neither")
        return self


@dataclass(frozen=True)
class GoldSpan:
    doc: str
    start: int
    end: int
    anchor: str


def read_text(path: Path) -> str:
    """Text exactly as ingestion sees it (ingestion.sample_data + the chunker)."""
    return path.read_text(encoding="utf-8").replace("\x00", "").strip()


def load_corpus(directory: Path = CORPUS_DIR) -> dict[str, str]:
    """{document title (file stem): text} for the TXT/Markdown files in `directory`."""
    return {
        path.stem: read_text(path)
        for path in sorted(directory.rglob("*"))
        if path.is_file() and path.suffix.lower() in {".txt", ".md"}
    }


def load_questions(path: Path = DATASET_PATH) -> list[Question]:
    questions = []
    for number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if line.strip():
            try:
                questions.append(Question.model_validate_json(line))
            except ValueError as exc:
                raise ValueError(f"{path.name}:{number}: {exc}") from exc
    return questions


def gold_spans(question: Question, corpus: dict[str, str]) -> list[GoldSpan]:
    """Character ranges of the question's anchors; raises if one is missing or ambiguous."""
    spans = []
    for gold in question.gold:
        text = corpus.get(gold.doc)
        if text is None:
            raise ValueError(f"{question.id}: unknown document {gold.doc!r}")
        count = text.count(gold.anchor)
        if count != 1:
            raise ValueError(
                f"{question.id}: anchor occurs {count} times in {gold.doc!r}: {gold.anchor[:50]!r}"
            )
        start = text.index(gold.anchor)
        spans.append(GoldSpan(gold.doc, start, start + len(gold.anchor), gold.anchor))
    return spans


def validate(questions: list[Question], corpus: dict[str, str]) -> list[str]:
    """Human-readable problems; an empty list means the dataset is consistent."""
    problems = []
    seen = set()
    for question in questions:
        if question.id in seen:
            problems.append(f"duplicate id {question.id}")
        seen.add(question.id)
        try:
            gold_spans(question, corpus)
        except ValueError as exc:
            problems.append(str(exc))
    for title, text in corpus.items():
        if text.startswith("\ufeff"):
            problems.append(
                f"{title}: remove the byte order mark (offsets would shift)"
            )
    return problems


def main() -> None:
    corpus = load_corpus()
    questions = load_questions()
    problems = validate(questions, corpus)
    for problem in problems:
        print("PROBLEM:", problem)
    by_type: dict[str, int] = {}
    for question in questions:
        by_type[question.type] = by_type.get(question.type, 0) + 1
    print(
        f"{len(questions)} questions, {len(corpus)} documents, {len(problems)} problems"
    )
    print(", ".join(f"{k}={v}" for k, v in sorted(by_type.items())))
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
