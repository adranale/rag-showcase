"""Bounded per-user storage sync worker, run as an Azure Container Apps Job."""

import sys
import time

from app import crypto, jobs, storage
from app.oauth import OAuthError
from connectors.base import ConnectorError
from connectors.chunking import PipelineChunker
from connectors.store import PostgresStore
from connectors.sync import sync

# The Azure execution limit is 60 minutes, including process startup. A single
# file or model call can overrun a soft limit; Azure remains the hard limit.
RUN_SECONDS = 45 * 60
INGEST_STOP_SECONDS = 35 * 60
INITIAL_EMBED_SECONDS = 20 * 60


def run_job(job: dict, conn, load_model, started: float) -> bool:
    from ingestion.embed import embed_pending, pending_count

    user_id = job["user_id"]
    heartbeat = lambda: jobs.heartbeat(conn, job["id"])
    stop_at = lambda seconds: time.monotonic() >= started + seconds
    try:
        row = conn.execute(
            "SELECT files_per_sync, status FROM users WHERE id = %s;", (user_id,)
        ).fetchone()
        conn.commit()
        if row is None or row[1] != "active":
            raise ConnectorError("This account is not enabled.")

        credentials = storage.load_credentials(user_id)
        if credentials is None or credentials.folder is None:
            raise ConnectorError("Connect Dropbox or Google Drive and choose a folder first.")

        embedded = 0
        if pending_count(conn) and not stop_at(INITIAL_EMBED_SECONDS):
            embedded += embed_pending(
                conn, load_model(), lambda: stop_at(INITIAL_EMBED_SECONDS), heartbeat
            )
        conn.commit()
        store = PostgresStore(user_id, conn)
        result = sync(
            storage.source_for(credentials), store, PipelineChunker(), max_files=row[0],
            should_stop=lambda: stop_at(INGEST_STOP_SECONDS), progress=heartbeat,
            mark_complete=False,
        )
        if pending_count(conn) and not stop_at(RUN_SECONDS):
            embedded += embed_pending(
                conn, load_model(), lambda: stop_at(RUN_SECONDS), heartbeat
            )
        remaining_chunks = pending_count(conn)
        conn.commit()
        summary = {
            "ingested": len(result.ingested),
            "skipped": len(result.skipped),
            "removed": len(result.removed),
            "failed": len(result.failed),
            "unsupported": len(result.unsupported),
            "embedded_chunks": embedded,
            "remaining": result.remaining,
            "remaining_chunks": remaining_chunks,
        }
        more = bool(result.remaining or remaining_chunks)
        if result.failed:
            message = "Some files failed. Start a new sync to retry."
        elif more:
            message = (
                f"Continuing automatically: {result.remaining} files and "
                f"{remaining_chunks} passages remain."
            )
        else:
            message = None
            if result.connection_id is not None:
                store.mark_synced(result.connection_id)
        final_status = jobs.finish(
            conn, job["id"], not result.failed, message, summary, more=more,
            made_progress=bool(result.attempted or embedded or result.removed),
        )
        return not result.failed and final_status != "failed"
    except (ConnectorError, OAuthError, crypto.CryptoError) as exc:
        conn.rollback()
        jobs.finish(conn, job["id"], False, str(exc) or type(exc).__name__, None)
    except Exception as exc:  # noqa: BLE001
        # Other exceptions can contain private document content.
        print(f"Job {job['id']} failed: {type(exc).__name__}", flush=True)
        conn.rollback()
        jobs.finish(conn, job["id"], False, f"Sync failed ({type(exc).__name__})", None)
    return False


def main() -> int:
    started = time.monotonic()
    embeddings = None

    def load_model():
        nonlocal embeddings
        if embeddings is None:
            from app.embeddings import load_embeddings

            embeddings = load_embeddings()
        return embeddings

    with jobs.claim_next() as (job, conn):
        if job is None:
            print("No queued sync job.", flush=True)
            return 0
        ok = run_job(job, conn, load_model, started)
    print(f"Sync job processed; failed: {int(not ok)}", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
