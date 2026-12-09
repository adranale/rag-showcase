from collections.abc import Callable

from pgvector import Vector
from pgvector.psycopg import register_vector

from app.config import EMBEDDING_DIMENSION, MODEL_NAME
from app.db import get_connection
from app.embeddings import ModelEmbeddings, load_embeddings

SLICE_SIZE = 32


def main():
    print(f"Loading model: {MODEL_NAME}")
    embeddings = load_embeddings()

    dimension = embeddings.dimension
    print(f"Embedding dimension: {dimension}")
    print(f"Maximum input length: {embeddings.max_seq_length} tokens")

    with get_connection() as conn:
        # The columns are created by sql/005_multi_user.sql (vector(384)).
        if dimension != EMBEDDING_DIMENSION:
            raise SystemExit(
                f"Model dimension {dimension} does not match the schema "
                f"(vector({EMBEDDING_DIMENSION})); update sql/ first."
            )

        embed_pending(conn, embeddings)


def pending_count(conn) -> int:
    return conn.execute(
        """
        SELECT count(*) FROM chunks AS c JOIN documents AS d ON d.id = c.document_id
        WHERE d.ingestion_status IN ('pending', 'indexed')
          AND (c.embedding IS NULL OR c.embedding_model IS DISTINCT FROM %s);
        """,
        (MODEL_NAME,),
    ).fetchone()[0]


def embed_pending(
    conn,
    embeddings: ModelEmbeddings,
    should_stop: Callable[[], bool] | None = None,
    progress: Callable[[], None] | None = None,
) -> int:
    """Commit bounded slices; only complete documents become searchable."""
    register_vector(conn)
    total = 0
    while not should_stop or not should_stop():
        part = conn.execute(
            """
            SELECT c.id, c.document_id, c.text
            FROM chunks AS c JOIN documents AS d ON d.id = c.document_id
            WHERE d.ingestion_status IN ('pending', 'indexed')
              AND (c.embedding IS NULL OR c.embedding_model IS DISTINCT FROM %s)
            ORDER BY c.id LIMIT %s;
            """,
            (MODEL_NAME, SLICE_SIZE),
        ).fetchall()
        if not part:
            mark_indexed(conn)
            conn.commit()
            break
        for chunk_id, _, text in part:
            tokens = embeddings.token_count(text)
            if tokens > embeddings.max_seq_length:
                raise ValueError(
                    f"Chunk {chunk_id} has {tokens} tokens. "
                    f"The model limit is {embeddings.max_seq_length}. "
                    "Split this chunk before embedding."
                )
        vectors = embeddings.embed_documents([text for _, _, text in part])
        if len(vectors) != len(part):
            raise ValueError("The embedding model returned an unexpected number of vectors.")
        for (chunk_id, _, _), vector in zip(part, vectors, strict=True):
            conn.execute(
                """
                UPDATE chunks
                SET embedding = %s,
                    embedding_model = %s
                WHERE id = %s;
                """,
                (Vector(vector), MODEL_NAME, chunk_id),
            )
        mark_indexed(conn, [document_id for _, document_id, _ in part])
        conn.commit()
        total += len(part)
        if progress:
            progress()

    print(f"Saved embeddings for {total} chunks.", flush=True)
    return total


def mark_indexed(conn, document_ids: list[int] | None = None) -> None:
    conn.execute(
        """
        UPDATE documents AS d
        SET ingestion_status = 'indexed',
            indexed_at = now()
        WHERE d.ingestion_status = 'pending'
        AND (%s::bigint[] IS NULL OR d.id = ANY(%s::bigint[]))
        AND EXISTS (
            SELECT 1
            FROM chunks AS c
            WHERE c.document_id = d.id
        )
        AND NOT EXISTS (
            SELECT 1
            FROM chunks AS c
            WHERE c.document_id = d.id
              AND (
                  c.embedding IS NULL
                  OR c.embedding_model IS DISTINCT FROM %s
              )
        );
        """,
        (document_ids, document_ids, MODEL_NAME),
    )


if __name__ == "__main__":
    main()