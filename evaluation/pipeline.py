"""Wiring of the evaluation to the real application code.

Needs PostgreSQL with the evaluation corpus loaded and the embedding model;
answers additionally need the configured LLM (GENERATION_PROVIDER). The runner
itself stays free of these dependencies.
"""

from __future__ import annotations

import os

from evaluation.runner import Answer, Retrieve


def connect(user_email: str) -> tuple[Retrieve, Answer]:
    """(retrieve, answer) functions that call the application's own code."""
    from app.db import get_connection
    from app.embeddings import load_embeddings
    from app.generation import GenerationError, generate_answer
    from app.search import search_documents

    with get_connection() as conn:
        row = conn.execute(
            "SELECT id FROM users WHERE lower(email) = lower(%s);",
            (user_email.strip(),),
        ).fetchone()
    if row is None:
        raise SystemExit(
            f"No user {user_email!r}. Create it with: OWNER_EMAIL={user_email} python -m ops.init_db"
        )
    user_id = row[0]
    embeddings = load_embeddings()

    def retrieve(question: str, top_k: int) -> list[dict]:
        return search_documents(embeddings, question, top_k, user_id=user_id)

    def answer(question: str, passages: list[dict]) -> dict:
        try:
            return generate_answer(question, passages)
        except GenerationError as exc:
            return {"error": str(exc)}

    return retrieve, answer


def describe_configuration() -> dict:
    """Settings that influence the scores, stored with every result file."""
    from app import search
    from app.config import MODEL_NAME

    return {
        "embedding_model": MODEL_NAME,
        "rrf_k": search.RRF_K,
        "candidates_min": search.CANDIDATES_MIN,
        "title_weight": search.TITLE_WEIGHT,
        "title_chunks": search.TITLE_CHUNKS,
        "generation_provider": os.getenv("GENERATION_PROVIDER", "ollama"),
    }
