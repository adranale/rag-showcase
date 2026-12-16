"""Load the TXT/Markdown sample documents from data/sample (local development).

    python -m ops.init_db
    python -m ingestion.sample_data
    python -m ingestion.embed

With `OWNER_EMAIL` set (an existing user, e.g. created by ops.init_db) the documents
belong to that user; otherwise they have no owner and no signed-in user sees them.
"""

import hashlib
import os
from pathlib import Path

from psycopg.types.json import Jsonb

from app.db import get_connection
from connectors.chunking import PipelineChunker

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# SAMPLE_DATA_DIR lets the evaluation load its own corpus (docs/evaluation.md).
SAMPLE_FOLDER = Path(
    os.environ.get("SAMPLE_DATA_DIR") or PROJECT_ROOT / "data" / "sample"
).resolve()


def ingest_file(path: Path, chunker: PipelineChunker):
    text = path.read_text(encoding="utf-8").strip()

    if not text:
        raise ValueError(f"Document is empty: {path.name}")

    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    external_file_id = path.relative_to(SAMPLE_FOLDER).as_posix()

    document = chunker.chunk("text", text.encode("utf-8"))

    with get_connection() as conn:
        source = conn.execute(
            """
            SELECT id
            FROM source_connections
            WHERE provider = 'local'
              AND account_identifier = 'sample-folder';
            """
        ).fetchone()

        if source is None:
            raise RuntimeError("Local source missing. Run python -m ops.init_db first.")

        connection_id = source[0]
        if os.getenv("OWNER_EMAIL"):
            owner = conn.execute(
                "SELECT id FROM users WHERE lower(email) = lower(%s);",
                (os.environ["OWNER_EMAIL"].strip(),),
            ).fetchone()
            if owner is None:
                raise RuntimeError(
                    "OWNER_EMAIL is not a user. Run python -m ops.init_db first."
                )
            # New documents and chunks inherit the owner of the source (sql/005
            # triggers); rows loaded before OWNER_EMAIL was set are updated here.
            conn.execute(
                "UPDATE source_connections SET user_id = %s WHERE id = %s;",
                (owner[0], connection_id),
            )
            conn.execute(
                "UPDATE documents SET user_id = %s WHERE connection_id = %s;",
                (owner[0], connection_id),
            )
            conn.execute(
                """
                UPDATE chunks SET user_id = %s
                WHERE document_id IN (SELECT id FROM documents WHERE connection_id = %s);
                """,
                (owner[0], connection_id),
            )

        existing = conn.execute(
            """
            SELECT id, content_hash
            FROM documents
            WHERE connection_id = %s AND external_file_id = %s;
            """,
            (connection_id, external_file_id),
        ).fetchone()

        if existing and existing[1] == content_hash:
            print(f"Unchanged, skipped: {external_file_id}")
            return

        document_id = conn.execute(
            """
            INSERT INTO documents (
                connection_id,
                external_file_id,
                title,
                mime_type,
                content_hash,
                ingestion_status,
                indexed_at
            )
            VALUES (%s, %s, %s, %s, %s, 'pending', NULL)
            ON CONFLICT (connection_id, external_file_id)
            DO UPDATE SET
                title = EXCLUDED.title,
                mime_type = EXCLUDED.mime_type,
                content_hash = EXCLUDED.content_hash,
                ingestion_status = 'pending',
                indexed_at = NULL
            RETURNING id;
            """,
            (
                connection_id,
                external_file_id,
                path.stem,
                "text/plain",
                content_hash,
            ),
        ).fetchone()[0]

        conn.execute(
            "DELETE FROM chunks WHERE document_id = %s;",
            (document_id,),
        )

        for number, chunk in enumerate(document.chunks):
            conn.execute(
                """
                INSERT INTO chunks (
                    document_id,
                    chunk_number,
                    text,
                    location_metadata,
                    chunking_version
                )
                VALUES (%s, %s, %s, %s, %s);
                """,
                (
                    document_id,
                    number,
                    chunk["text"],
                    Jsonb(chunk["location_metadata"]),
                    document.chunking_version,
                ),
            )

    print(
        f"Stored: {external_file_id} | "
        f"document_id={document_id} | chunks={len(document.chunks)}"
    )


def main():
    if not SAMPLE_FOLDER.is_dir():
        raise SystemExit(f"Sample folder does not exist: {SAMPLE_FOLDER}")

    files = sorted(
        path
        for path in SAMPLE_FOLDER.rglob("*")
        if path.is_file() and path.suffix.lower() in {".txt", ".md"}
    )

    if not files:
        print("No TXT or Markdown documents found.")
        return

    chunker = PipelineChunker(ocr=None)
    failures = []

    for path in files:
        try:
            ingest_file(path, chunker)
        except Exception as exc:  # noqa: BLE001 - continue after a per-file failure
            failures.append(path.name)
            print(f"FAILED: {path.name}: {exc}")

    print(f"\nProcessed {len(files)} files; {len(failures)} failed.")

    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
