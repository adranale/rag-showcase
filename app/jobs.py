"""Sync job queue and recovery for per-user storage syncs."""

import logging
import os
from contextlib import contextmanager

import httpx
from psycopg.types.json import Jsonb

from app import azure_arm
from app.db import get_connection

logger = logging.getLogger(__name__)

STALE_AFTER = "10 minutes"
LEGACY_STALE_AFTER = "75 minutes"
MAX_INTERRUPTED_ATTEMPTS = 3
MAX_DISPATCH_ATTEMPTS = 3
MAX_NO_PROGRESS_ATTEMPTS = 3
_COLUMNS = "id, user_id, status, message, summary, requested_at, started_at, finished_at"
_LOCK = "hashtextextended('rag-sync:' || %s::text, 0)"
_STOP_GATE = "hashtextextended('rag-sync:postgres-stop', 0)"


def _as_dict(row) -> dict:
    keys = ("id", "user_id", "status", "message", "summary", "requested_at",
            "started_at", "finished_at")
    return dict(zip(keys, row, strict=True))


def recover_stale(user_id: int | None = None) -> None:
    """Requeue interrupted work only after its worker's database lock is gone."""
    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT id, user_id FROM sync_jobs
            WHERE status = 'running' AND (%s::bigint IS NULL OR user_id = %s)
              AND ((heartbeat_at IS NOT NULL AND heartbeat_at < now() - interval '{STALE_AFTER}')
                OR (heartbeat_at IS NULL AND started_at < now() - interval '{LEGACY_STALE_AFTER}'))
            FOR UPDATE SKIP LOCKED;
            """,
            (user_id, user_id),
        ).fetchall()
        for job_id, owner in rows:
            locked = conn.execute(
                f"SELECT pg_try_advisory_xact_lock({_LOCK});", (owner,)
            ).fetchone()[0]
            if not locked:
                continue
            conn.execute(
                """
                UPDATE sync_jobs SET
                    interrupted_attempts = interrupted_attempts + 1,
                    status = CASE WHEN interrupted_attempts + 1 >= %s
                                  THEN 'failed' ELSE 'queued' END,
                    message = CASE WHEN interrupted_attempts + 1 >= %s
                        THEN 'Sync was interrupted repeatedly. Start a new sync to retry.'
                        ELSE 'Sync was interrupted; waiting to resume.' END,
                    finished_at = CASE WHEN interrupted_attempts + 1 >= %s
                                       THEN now() ELSE NULL END,
                    dispatch_attempts = 0, dispatched_at = NULL
                WHERE id = %s AND status = 'running';
                """,
                (MAX_INTERRUPTED_ATTEMPTS, MAX_INTERRUPTED_ATTEMPTS,
                 MAX_INTERRUPTED_ATTEMPTS, job_id),
            )


def enqueue(user_id: int) -> tuple[dict, bool]:
    recover_stale(user_id)
    with get_connection() as conn:
        lock_stop_gate(conn, wait=False)
        server_id = os.getenv("POSTGRES_RESOURCE_ID")
        if server_id:
            try:
                state = azure_arm.server_state(server_id)
            except httpx.HTTPError as exc:
                raise RuntimeError("Could not check the database state.") from exc
            if state != "Ready":
                raise RuntimeError("The database is stopping or starting; retry shortly.")
        row = conn.execute(
            f"""
            INSERT INTO sync_jobs (user_id) VALUES (%s)
            ON CONFLICT (user_id) WHERE status IN ('queued', 'running') DO NOTHING
            RETURNING {_COLUMNS};
            """,
            (user_id,),
        ).fetchone()
        if row is not None:
            return _as_dict(row), True
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM sync_jobs "
            "WHERE user_id = %s AND status IN ('queued', 'running');",
            (user_id,),
        ).fetchone()
    if row is None:
        raise RuntimeError("The sync queue changed while the job was being created.")
    return _as_dict(row), False


def latest(user_id: int) -> dict | None:
    recover_stale(user_id)
    with get_connection() as conn:
        row = conn.execute(
            f"""
            SELECT {_COLUMNS},
                   status = 'running' AND COALESCE(heartbeat_at, started_at)
                       < now() - interval '{STALE_AFTER}'
            FROM sync_jobs WHERE user_id = %s ORDER BY id DESC LIMIT 1;
            """,
            (user_id,),
        ).fetchone()
    if row is None:
        return None
    job = _as_dict(row[:-1])
    if row[-1]:
        job["message"] = "No recent progress; the worker may still be processing."
    return job


@contextmanager
def claim_next():
    """Hold the user's advisory lock on the same connection used for all writes."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, user_id FROM sync_jobs WHERE status = 'queued' "
            "ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1;"
        ).fetchone()
        if row is None:
            yield None, None
            return
        job_id, user_id = row
        locked = conn.execute(
            f"SELECT pg_try_advisory_lock({_LOCK});", (user_id,)
        ).fetchone()[0]
        if not locked:
            conn.rollback()
            yield None, None
            return
        try:
            row = conn.execute(
                f"""
                UPDATE sync_jobs SET status = 'running', started_at = now(),
                    heartbeat_at = now(), dispatch_attempts = 0, message = NULL
                WHERE id = %s AND status = 'queued' RETURNING {_COLUMNS};
                """,
                (job_id,),
            ).fetchone()
            conn.execute("SELECT set_config('app.user_id', %s, false);", (str(user_id),))
            conn.commit()
            yield _as_dict(row), conn
        finally:
            # Closing the connection also releases the lock, including on failure.
            if not conn.closed:
                conn.rollback()
                conn.execute(f"SELECT pg_advisory_unlock({_LOCK});", (user_id,))
                conn.commit()


def heartbeat(conn, job_id: int) -> None:
    conn.execute(
        "UPDATE sync_jobs SET heartbeat_at = now() WHERE id = %s AND status = 'running';",
        (job_id,),
    )
    conn.commit()


def finish(conn, job_id: int, ok: bool, message: str | None, summary: dict | None,
           *, more: bool = False, made_progress: bool = True) -> str:
    status = "queued" if more and ok else "succeeded" if ok else "failed"
    stalled = status == "queued" and not made_progress
    row = conn.execute(
        """
        UPDATE sync_jobs SET
            status = CASE WHEN %s AND no_progress_attempts + 1 >= %s
                          THEN 'failed' ELSE %s END,
            message = CASE WHEN %s AND no_progress_attempts + 1 >= %s
                THEN 'Sync made no progress repeatedly. Start a new sync to retry.'
                ELSE %s END,
            summary = %s,
            finished_at = CASE WHEN %s AND no_progress_attempts + 1 >= %s
                               THEN now() WHEN %s = 'queued' THEN NULL ELSE now() END,
            interrupted_attempts = CASE WHEN %s = 'queued' AND %s THEN 0
                                        ELSE interrupted_attempts END,
            no_progress_attempts = CASE WHEN %s THEN no_progress_attempts + 1 ELSE 0 END,
            dispatch_attempts = 0, dispatched_at = NULL
        WHERE id = %s AND status = 'running' RETURNING status;
        """,
        (stalled, MAX_NO_PROGRESS_ATTEMPTS, status,
         stalled, MAX_NO_PROGRESS_ATTEMPTS, message,
         Jsonb(summary) if summary is not None else None,
         stalled, MAX_NO_PROGRESS_ATTEMPTS, status, status, made_progress, stalled, job_id),
    ).fetchone()
    if row is None:
        raise RuntimeError("The running sync job no longer exists.")
    conn.commit()
    return row[0]


def lock_stop_gate(conn, *, wait: bool = True) -> None:
    if wait:
        conn.execute(f"SELECT pg_advisory_xact_lock({_STOP_GATE});")
    elif not conn.execute(f"SELECT pg_try_advisory_xact_lock({_STOP_GATE});").fetchone()[0]:
        raise RuntimeError("The database is stopping; retry shortly.")


class SyncInProgress(Exception):
    pass


def lock_user_for_change(conn, user_id: int) -> None:
    locked = conn.execute(
        f"SELECT pg_try_advisory_xact_lock({_LOCK});", (user_id,)
    ).fetchone()[0]
    if not locked or conn.execute(
        "SELECT EXISTS (SELECT 1 FROM sync_jobs "
        "WHERE user_id = %s AND status IN ('queued', 'running'));",
        (user_id,),
    ).fetchone()[0]:
        raise SyncInProgress("Wait for the sync to finish before changing your storage.")


def dispatch() -> bool:
    """Trigger queued work; repeated trigger failures are visible and bounded."""
    recover_stale()
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, dispatch_attempts FROM sync_jobs
            WHERE status = 'queued'
              AND (dispatched_at IS NULL OR dispatched_at < now() - interval '8 minutes')
            ORDER BY id FOR UPDATE SKIP LOCKED;
            """
        ).fetchall()
        expired = [row[0] for row in rows if row[1] >= MAX_DISPATCH_ATTEMPTS]
        ready_ids = [row[0] for row in rows if row[1] < MAX_DISPATCH_ATTEMPTS]
        if expired:
            conn.execute(
                """
                UPDATE sync_jobs SET status = 'failed', finished_at = now(),
                    message = 'Could not start the sync worker. Start a new sync to retry.'
                WHERE id = ANY(%s) AND status = 'queued';
                """,
                (expired,),
            )
        ready = []
        if ready_ids:
            ready = conn.execute(
                """
                UPDATE sync_jobs SET dispatch_attempts = dispatch_attempts + 1,
                    dispatched_at = now(), message = 'Waiting for the sync worker.'
                WHERE id = ANY(%s) AND status = 'queued' RETURNING id, dispatched_at;
                """,
                (ready_ids,),
            ).fetchall()
    ok = not expired
    for job_id, dispatched_at in ready:
        if trigger_worker():
            continue
        ok = False
        with get_connection() as conn:
            conn.execute(
                """
                UPDATE sync_jobs SET
                    status = CASE WHEN dispatch_attempts >= %s
                                  THEN 'failed' ELSE status END,
                    message = CASE WHEN dispatch_attempts >= %s
                        THEN 'Could not start the sync worker. Start a new sync to retry.'
                        ELSE 'Could not start the sync worker; retrying shortly.' END,
                    finished_at = CASE WHEN dispatch_attempts >= %s
                                       THEN now() ELSE NULL END
                WHERE id = %s AND status = 'queued' AND dispatched_at = %s;
                """,
                (MAX_DISPATCH_ATTEMPTS, MAX_DISPATCH_ATTEMPTS,
                 MAX_DISPATCH_ATTEMPTS, job_id, dispatched_at),
            )
    return ok


def trigger_worker() -> bool:
    job_id = os.getenv("WORKER_JOB_RESOURCE_ID")
    if not job_id:
        logger.error("WORKER_JOB_RESOURCE_ID is not configured")
        return False
    try:
        azure_arm.start_job(job_id)
    except Exception:
        logger.exception("Could not start the sync worker job")
        return False
    return True
