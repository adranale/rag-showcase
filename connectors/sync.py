from collections.abc import Callable
from dataclasses import dataclass, field

from connectors.base import (
    PermanentDocumentError,
    SourceConnector,
    failure_detail,
)
from connectors.chunking import Chunker
from connectors.store import DocumentStore


@dataclass
class SyncResult:
    ingested: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    removal_skipped: bool = False
    remaining: int = 0
    attempted: int = 0
    connection_id: int | None = None


def sync(
    connector: SourceConnector,
    store: DocumentStore,
    chunker: Chunker,
    max_files: int | None = None,
    should_stop: Callable[[], bool] | None = None,
    progress: Callable[[], None] | None = None,
    mark_complete: bool = True,
) -> SyncResult:
    """Make the database mirror the remote folder.

    A file is re-ingested only when its remote version changed (or a previous
    attempt failed), processing at most max_files per call when set. Unchanged
    files do not use the batch budget; retries follow new and changed files.
    Files that vanished remotely are tombstoned (chunks deleted,
    status 'removed'). Removal only happens after the remote listing completed
    successfully and was not empty, so an API error or a wrong folder never wipes
    the index. Logs never contain file names (they could be personal).
    """
    if max_files is not None and max_files <= 0:
        raise ValueError("max_files must be positive.")
    result = SyncResult()
    connection_id = store.ensure_connection(
        connector.provider, connector.account_identifier
    )
    result.connection_id = connection_id
    remote_files = {remote.file_id: remote for remote in connector.list_files()}
    known = store.documents(connection_id)

    pending = []
    for file_id, remote in remote_files.items():
        stored = known.get(file_id)
        if (
            stored
            and stored.version == remote.version
            and stored.status in ("pending", "indexed", "unsupported")
        ):
            result.skipped.append(file_id)
            continue
        pending.append(remote)

    pending.sort(
        key=lambda remote: bool(
            known.get(remote.file_id) and known[remote.file_id].status == "failed"
        )
    )
    batch = pending if max_files is None else pending[:max_files]
    attempted = 0
    for remote in batch:
        if should_stop and should_stop():
            break
        attempted += 1
        file_id = remote.file_id
        stored = known.get(file_id)
        try:
            document = chunker.chunk(remote.kind, connector.download(remote))
            if (
                stored
                and stored.status in ("pending", "indexed")
                and stored.content_hash == document.content_hash
            ):
                store.update_version(stored.id, remote.version)
                result.skipped.append(file_id)
                continue
            store.save(connection_id, remote, document)
            result.ingested.append(file_id)
        except Exception as exc:  # noqa: BLE001
            # Log only the error type, plus the message of our own error types:
            # other messages could contain document content.
            detail = failure_detail(exc)
            suffix = f" | {detail}" if detail else ""
            print(f"FAILED: <file>: {type(exc).__name__}{suffix}")
            if isinstance(exc, PermanentDocumentError):
                store.mark_failed(connection_id, remote, permanent=True)
                result.unsupported.append(file_id)
            else:
                store.mark_failed(connection_id, remote)
                result.failed.append(file_id)
        finally:
            if progress:
                progress()

    result.remaining = len(pending) - attempted
    result.attempted = attempted

    gone = [
        file_id
        for file_id, stored in known.items()
        if file_id not in remote_files and stored.status != "removed"
    ]
    if gone and not remote_files:
        # An empty listing is more likely a wrong folder or permissions problem.
        result.removal_skipped = True
    else:
        store.remove(connection_id, gone)
        result.removed = gone

    if mark_complete and not result.failed and not result.remaining:
        store.mark_synced(connection_id)
    return result
