import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from connectors.base import ConnectorError, RemoteFile
from connectors.chunking import ChunkedDocument
from connectors.dropbox_source import DropboxSource
from connectors.gdrive_source import GoogleDriveSource
from connectors.store import StoredDocument
from connectors.sync import sync


def make_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_dropbox_lists_filters_and_paginates():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok"})
        assert request.headers["Authorization"] == "Bearer tok"
        if request.url.path == "/2/files/list_folder":
            assert json.loads(request.content)["path"] == "/docs"
            return httpx.Response(
                200,
                json={
                    "entries": [
                        {".tag": "folder", "name": "sub", "id": "id:f"},
                        {
                            ".tag": "file",
                            "name": "a.md",
                            "id": "id:a",
                            "rev": "r1",
                            "size": 10,
                            "path_display": "/docs/a.md",
                        },
                        {".tag": "file", "name": "x.png", "id": "id:x", "rev": "r"},
                    ],
                    "has_more": True,
                    "cursor": "c1",
                },
            )
        assert json.loads(request.content) == {"cursor": "c1"}
        return httpx.Response(
            200,
            json={
                "entries": [
                    {".tag": "file", "name": "b.PDF", "id": "id:b", "rev": "r2"}
                ],
                "has_more": False,
                "cursor": "c2",
            },
        )

    source = DropboxSource("docs/", "key", "secret", "refresh", make_client(handler))
    files = list(source.list_files())

    assert [(f.file_id, f.kind, f.version) for f in files] == [
        ("id:a", "text", "r1"),
        ("id:b", "pdf", "r2"),
    ]
    assert source.account_identifier == "/docs"
    assert calls.count("/oauth2/token") == 1


def test_dropbox_download_uses_id_and_refreshes_expired_token():
    tokens = iter(["old", "new"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": next(tokens)})
        if request.headers["Authorization"] == "Bearer old":
            return httpx.Response(401)
        assert json.loads(request.headers["Dropbox-API-Arg"]) == {"path": "id:a"}
        return httpx.Response(200, content=b"hello")

    source = DropboxSource("/", "k", "s", "r", make_client(handler))
    remote = RemoteFile("id:a", "a.txt", "r1", "text", "text/plain")

    assert source.download(remote) == b"hello"


def test_dropbox_errors_do_not_leak_secrets():
    source = DropboxSource(
        "/",
        "k",
        "s",
        "super-secret-refresh",
        make_client(lambda r: httpx.Response(400)),
    )
    with pytest.raises(ConnectorError) as error:
        list(source.list_files())
    assert "super-secret-refresh" not in str(error.value)


def test_gdrive_lists_recursively_and_exports_docs():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer tok"
        path = request.url.path
        if path == "/drive/v3/files":
            query = request.url.params["q"]
            if "'root1' in parents" in query:
                return httpx.Response(
                    200,
                    json={
                        "files": [
                            {
                                "id": "sub",
                                "name": "sub",
                                "mimeType": "application/vnd.google-apps.folder",
                            },
                            {
                                "id": "f1",
                                "name": "notes.txt",
                                "mimeType": "text/plain",
                                "md5Checksum": "abc",
                                "size": "5",
                            },
                            {
                                "id": "f2",
                                "name": "sheet.xls",
                                "mimeType": "application/x",
                                "md5Checksum": "z",
                            },
                        ]
                    },
                )
            assert "'sub' in parents" in query
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "id": "d1",
                            "name": "Policy",
                            "mimeType": "application/vnd.google-apps.document",
                            "version": "7",
                        }
                    ]
                },
            )
        if path == "/drive/v3/files/d1/export":
            assert request.url.params["mimeType"] == "text/plain"
            return httpx.Response(200, content=b"exported")
        assert path == "/drive/v3/files/f1" and request.url.params["alt"] == "media"
        return httpx.Response(200, content=b"raw")

    source = GoogleDriveSource("root1", lambda: "tok", make_client(handler))
    files = {f.file_id: f for f in source.list_files()}

    assert set(files) == {"f1", "d1"}
    assert files["f1"].version == "abc"
    assert files["d1"].version == "7" and files["d1"].export_mime == "text/plain"
    assert source.download(files["d1"]) == b"exported"
    assert source.download(files["f1"]) == b"raw"


def test_gdrive_rejects_folder_that_is_not_an_id():
    with pytest.raises(ConnectorError):
        GoogleDriveSource("x' or '1'='1", lambda: "tok")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1AbC_d-E", "1AbC_d-E"),
        ("https://drive.google.com/drive/folders/1AbC_d-E?usp=sharing", "1AbC_d-E"),
        ("https://drive.google.com/drive/u/1/folders/1AbC_d-E", "1AbC_d-E"),
        ("https://drive.google.com/open?id=1AbC_d-E", "1AbC_d-E"),
        ("https://evil.example/drive/folders/1AbC_d-E", None),
        ("/Documents/notes", None),
        ("", None),
    ],
)
def test_gdrive_folder_link_parsing(value, expected):
    from connectors.gdrive_source import parse_folder_id

    assert parse_folder_id(value) == expected


def test_gdrive_check_folder_returns_name_only_for_readable_folders():
    items = {
        "folder": {"mimeType": "application/vnd.google-apps.folder", "name": "Notes"},
        "trashed": {"mimeType": "application/vnd.google-apps.folder", "trashed": True},
        "file": {"mimeType": "text/plain", "name": "a.txt"},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        item_id = request.url.path.rsplit("/", 1)[1]
        if item_id == "broken":
            return httpx.Response(500)
        if item_id not in items:
            return httpx.Response(404)
        return httpx.Response(200, json=items[item_id])

    def check(folder):
        return GoogleDriveSource(folder, lambda: "tok", make_client(handler)).check_folder()

    assert check("folder") == "Notes"
    assert check("trashed") is None and check("file") is None and check("missing") is None
    with pytest.raises(ConnectorError):
        check("broken")


def test_gdrive_refreshes_an_expired_access_token():
    tokens = iter(["old", "new"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            assert request.content and b"refresh_token=R" in request.content
            return httpx.Response(200, json={"access_token": next(tokens)})
        if request.headers["Authorization"] == "Bearer old":
            return httpx.Response(401)
        return httpx.Response(200, json={"files": []})

    source = GoogleDriveSource.for_user("root1", "cid", "sec", "R", make_client(handler))
    assert list(source.list_files()) == []




class FakeConnector:
    provider = "dropbox"
    account_identifier = "/docs"

    def __init__(self, files: list[RemoteFile], fail_ids=()):
        self.files = files
        self.fail_ids = set(fail_ids)
        self.downloads: list[str] = []

    def list_files(self):
        yield from self.files

    def download(self, remote: RemoteFile) -> bytes:
        self.downloads.append(remote.file_id)
        if remote.file_id in self.fail_ids:
            raise ConnectorError("boom")
        return remote.version.encode()


class FakeChunker:
    def chunk(self, kind: str, data: bytes) -> ChunkedDocument:
        return ChunkedDocument(data.decode()[:1], "v-test", [{"text": "t"}])


class MemoryStore:
    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.synced = 0

    def ensure_connection(self, provider, account_identifier):
        return 1

    def documents(self, connection_id):
        return {
            ext: StoredDocument(i, d["version"], d["hash"], d["status"])
            for i, (ext, d) in enumerate(self.docs.items())
        }

    def save(self, connection_id, remote, document):
        self.docs[remote.file_id] = {
            "version": remote.version,
            "hash": document.content_hash,
            "status": "pending",
        }

    def update_version(self, document_id, version):
        list(self.docs.values())[document_id]["version"] = version

    def mark_failed(self, connection_id, remote, permanent=False):
        doc = self.docs.setdefault(remote.file_id, {"version": None, "hash": None})
        doc["status"] = "unsupported" if permanent else "failed"
        if permanent:
            doc["version"] = remote.version

    def remove(self, connection_id, external_ids):
        for ext in external_ids:
            self.docs[ext]["status"] = "removed"

    def mark_synced(self, connection_id):
        self.synced += 1


def remote(file_id: str, version: str) -> RemoteFile:
    return RemoteFile(file_id, f"{file_id}.txt", version, "text", "text/plain")


def test_sync_ingests_then_skips_unchanged_and_reingests_changed():
    store = MemoryStore()
    first = FakeConnector([remote("a", "1"), remote("b", "2")])
    result = sync(first, store, FakeChunker())
    assert sorted(result.ingested) == ["a", "b"]

    second = FakeConnector([remote("a", "1"), remote("b", "9")])
    result = sync(second, store, FakeChunker())

    assert result.ingested == ["b"] and result.skipped == ["a"]
    assert second.downloads == ["b"]
    assert store.synced == 2


def test_sync_skips_reingest_when_only_version_changed():
    store = MemoryStore()
    sync(FakeConnector([remote("a", "1")]), store, FakeChunker())

    class SameContent(FakeChunker):
        def chunk(self, kind, data):
            return ChunkedDocument("1", "v-test", [{"text": "t"}])

    result = sync(FakeConnector([remote("a", "5")]), store, SameContent())

    assert result.skipped == ["a"] and result.ingested == []
    assert store.docs["a"]["version"] == "5"


@pytest.mark.parametrize("provider", ["dropbox", "google_drive"])
def test_sync_batches_continue_without_removing_deferred_files(provider):
    store = MemoryStore()
    sync(
        FakeConnector([remote("gone", "1"), remote("c", "1")]),
        store,
        FakeChunker(),
    )
    store.synced = 0
    connector = FakeConnector(
        [remote("a", "1"), remote("b", "2"), remote("c", "3")]
    )
    connector.provider = provider

    first = sync(connector, store, FakeChunker(), max_files=2)

    assert first.ingested == ["a", "b"] and first.remaining == 1
    assert first.removed == ["gone"]
    assert store.docs["c"]["status"] == "pending"
    assert store.docs["c"]["version"] == "1" and store.synced == 0

    second = sync(connector, store, FakeChunker(), max_files=2)

    assert second.ingested == ["c"] and second.remaining == 0
    assert second.skipped == ["a", "b"] and second.removed == []
    assert connector.downloads == ["a", "b", "c"] and store.synced == 1


def test_sync_batches_prioritize_unattempted_files_over_failures():
    store = MemoryStore()
    connector = FakeConnector(
        [remote("a", "1"), remote("b", "2"), remote("c", "3")],
        fail_ids={"a"},
    )
    first = sync(connector, store, FakeChunker(), max_files=1)
    second = sync(connector, store, FakeChunker(), max_files=1)
    third = sync(connector, store, FakeChunker(), max_files=1)

    assert first.failed == ["a"] and first.remaining == 2
    assert second.ingested == ["b"] and second.remaining == 2
    assert third.ingested == ["c"] and third.remaining == 1
    assert connector.downloads == ["a", "b", "c"]

    connector.fail_ids.clear()
    retry = sync(connector, store, FakeChunker(), max_files=1)
    assert retry.ingested == ["a"] and retry.remaining == 0


def test_sync_batch_counts_same_content_updates_and_permanent_failures():
    from connectors.base import PermanentDocumentError

    class Unreadable(FakeChunker):
        def chunk(self, kind, data):
            raise PermanentDocumentError("No text.")

    store = MemoryStore()
    sync(FakeConnector([remote("a", "1")]), store, FakeChunker())
    connector = FakeConnector([remote("a", "12"), remote("b", "2")])
    first = sync(connector, store, FakeChunker(), max_files=1)
    assert first.skipped == ["a"] and first.remaining == 1
    assert connector.downloads == ["a"]

    second = sync(connector, store, Unreadable(), max_files=1)
    assert second.unsupported == ["b"] and second.remaining == 0
    again = sync(connector, store, Unreadable(), max_files=1)
    assert again.skipped == ["a", "b"] and again.remaining == 0
    assert connector.downloads == ["a", "b"]


@pytest.mark.parametrize("fail_ids", [(), ("a",)])
def test_worker_continues_batches_and_stops_on_errors(monkeypatch, fail_ids):
    from ingestion import embed, sync_worker

    store = MemoryStore()
    connector = FakeConnector(
        [remote("a", "1"), remote("b", "2"), remote("c", "3")],
        fail_ids=fail_ids,
    )
    connection = Mock()
    connection.execute.return_value.fetchone.return_value = (2, "active")
    monkeypatch.setattr(
        sync_worker.storage,
        "load_credentials",
        lambda user_id: SimpleNamespace(folder="/docs"),
    )
    monkeypatch.setattr(sync_worker.storage, "source_for", lambda credentials: connector)
    monkeypatch.setattr(sync_worker, "PostgresStore", lambda user_id, conn: store)
    monkeypatch.setattr(sync_worker, "PipelineChunker", FakeChunker)
    monkeypatch.setattr(embed, "pending_count", lambda conn: 0)
    finish = Mock()
    monkeypatch.setattr(sync_worker.jobs, "finish", finish)
    monkeypatch.setattr(sync_worker.jobs, "heartbeat", lambda *args: None)
    job = {"id": 8, "user_id": 1}
    load_model = Mock()

    assert sync_worker.run_job(job, connection, load_model, time.monotonic()) is (not fail_ids)
    _, job_id, ok, message, summary = finish.call_args.args
    assert job_id == 8 and ok is (not fail_ids)
    assert summary["remaining"] == 1 and summary["embedded_chunks"] == 0
    assert summary["ingested"] == 2 - len(fail_ids)
    assert summary["failed"] == len(fail_ids)
    assert ("Some files failed" in message) is bool(fail_ids)
    if not fail_ids:
        assert "Continuing automatically" in message
    assert finish.call_args.kwargs["more"]

    connector.fail_ids.clear()
    assert sync_worker.run_job(job, connection, load_model, time.monotonic())
    _, _, ok, message, summary = finish.call_args.args
    assert ok and message is None and summary["remaining"] == 0
    assert len(store.docs) == 3 and store.synced == 1


def test_sync_stops_at_boundary_without_removing_deferred_files():
    store = MemoryStore()
    connector = FakeConnector([remote("a", "1"), remote("b", "1")])
    stop = iter((False, True))
    result = sync(connector, store, FakeChunker(), should_stop=lambda: next(stop))
    assert result.ingested == ["a"] and result.remaining == 1
    assert result.removed == [] and store.synced == 0


def test_sync_marks_removed_files():
    store = MemoryStore()
    sync(FakeConnector([remote("a", "1"), remote("b", "2")]), store, FakeChunker())

    result = sync(FakeConnector([remote("a", "1")]), store, FakeChunker())
    assert result.removed == ["b"] and store.docs["b"]["status"] == "removed"

    # an already removed file is not reported again
    assert sync(FakeConnector([remote("a", "1")]), store, FakeChunker()).removed == []


def test_sync_refuses_mass_removal_on_empty_listing():
    store = MemoryStore()
    sync(FakeConnector([remote("a", "1")]), store, FakeChunker())

    result = sync(FakeConnector([]), store, FakeChunker())

    assert result.removal_skipped and result.removed == []
    assert store.docs["a"]["status"] == "pending"


def test_sync_failure_is_recorded_retried_and_not_marked_synced():
    store = MemoryStore()
    result = sync(
        FakeConnector([remote("a", "1")], fail_ids={"a"}), store, FakeChunker()
    )

    assert result.failed == ["a"] and store.synced == 0
    assert store.docs["a"]["status"] == "failed"

    retry = sync(FakeConnector([remote("a", "1")]), store, FakeChunker())
    assert retry.ingested == ["a"]


def test_permanent_failure_is_not_retried_until_the_file_changes():
    from connectors.base import PermanentDocumentError

    class Unreadable(FakeChunker):
        def chunk(self, kind, data):
            raise PermanentDocumentError("OCR found no text.")

    store = MemoryStore()
    first = sync(FakeConnector([remote("a", "1")]), store, Unreadable())
    assert first.unsupported == ["a"] and first.failed == []
    assert store.synced == 1 and store.docs["a"]["status"] == "unsupported"

    again = FakeConnector([remote("a", "1")])
    result = sync(again, store, Unreadable())
    assert result.skipped == ["a"] and again.downloads == []

    changed = sync(FakeConnector([remote("a", "2")]), store, FakeChunker())
    assert changed.ingested == ["a"]


def test_listing_error_does_not_remove_anything():
    store = MemoryStore()
    sync(FakeConnector([remote("a", "1")]), store, FakeChunker())

    class Broken(FakeConnector):
        def list_files(self):
            yield remote("new", "2")
            raise ConnectorError("api down")

    with pytest.raises(ConnectorError):
        sync(Broken([]), store, FakeChunker(), max_files=1)
    assert list(store.docs) == ["a"] and store.docs["a"]["status"] == "pending"


def test_failed_log_line_never_contains_the_file_path(capsys):
    dropbox = RemoteFile(
        "a",
        "a.txt",
        "1",
        "text",
        "text/plain",
        url="https://www.dropbox.com/home/Unterlagen/Steuer/a.txt",
    )
    sync(FakeConnector([dropbox], fail_ids={"a"}), MemoryStore(), FakeChunker())

    out = capsys.readouterr().out
    assert "FAILED: <file>: ConnectorError | boom" in out and "Unterlagen" not in out



def test_splitter_chunks_fit_the_model_and_carry_exact_offsets():
    from connectors.chunking import PipelineChunker

    chunker = PipelineChunker(ocr=None)
    paragraph = (
        "Reisekosten werden nur mit Beleg und vorheriger Genehmigung erstattet. "
        "Volunteers must keep receipts for travel, meals and lodging. "
    )
    text = "\n\n".join(paragraph * (n % 5 + 1) for n in range(12))
    text += "\n\n" + "Kontonummer" * 120  # one long word: needs a hard split

    result = chunker.chunk("text", text.encode("utf-8"))

    assert result.chunking_version == "lc-recursive-v1-text"
    stripped = text.strip()
    for chunk in result.chunks:
        location = chunk["location_metadata"]
        assert stripped[location["char_start"] : location["char_end"]] == chunk["text"]
        assert chunker._token_count(chunk["text"]) <= chunker._model_limit
    # Paragraph breaks are preferred: no chunk starts in the middle of a word.
    assert all(
        location["char_start"] == 0 or not stripped[location["char_start"] - 1].isalnum()
        for location in (chunk["location_metadata"] for chunk in result.chunks[:5])
    )
