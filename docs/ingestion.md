# Document ingestion

Users index their own Dropbox or Google Drive folder from the UI (**My documents** → *Sync now*). The API queues a job, and the sync worker (`ingestion/sync_worker.py`, the Container Apps Job `rag-sync`) syncs and embeds the files for that user; see [multi-user.md](multi-user.md) for login, isolation and quotas.

## Pipeline

1. **List** the complete folder recursively through the user's connector: `connectors/dropbox_source.py` (read-only scopes `files.metadata.read` and `files.content.read`) or `connectors/gdrive_source.py` (scope `drive.readonly`; the access token is refreshed when it expires during a long run). The complete listing is required to detect removals safely, even when ingestion is batched.
2. **Download and extract** up to the user's `files_per_sync` batch limit (default 2000) of new, changed or retryable files per worker run (`connectors/sync.py`, `connectors/extract.py`, `connectors/ocr.py`). Unchanged pending, indexed and unsupported files do not count; version-only updates with identical content and failed attempts do count. New and changed files take priority over previously failed files. Runs also yield at a time budget; remaining work continues automatically. Transient file failures stop the sync and can be retried with *Sync now*.
3. **Chunk** the text with LangChain's `RecursiveCharacterTextSplitter` (`connectors/chunking.py`): lengths are counted with the embedding model's tokenizer (max. 126 content tokens, 16 tokens overlap) and breaks prefer paragraphs, then lines, then words. Short paragraphs are merged into one chunk. Each chunk records its character range (and page/sheet/slide); a chunk that still exceeds the model limit is re-split exactly by token windows.
4. **Store** documents and chunks for that user (`connectors/store.py`), then **embed** chunks in committed slices (`ingestion/embed.py`). Existing pending embeddings get time before new ingestion. A document becomes searchable only when all its chunks have current embeddings; the folder is fully synced only after both files and embeddings are complete.

Logs contain counts and error types only, never file names or text.

## Supported files

TXT, Markdown, PDF, Word (`.docx`), Excel (`.xlsx`) and PowerPoint (`.pptx`), plus native Google Docs (exported as text; Google Sheets, Slides, Forms and shortcuts are skipped). Legacy `.doc`/`.xls`/`.ppt`, other types and files over 25 MB are skipped. Excel is read per sheet (cell values, first 5000 rows per sheet; formulas show their last cached value), PowerPoint per slide including tables and speaker notes. Text files that are not UTF-8 are read as Windows-1252; NUL characters are removed. With **OCR enabled** (below), image files (`.png`, `.jpg`/`.jpeg`, `.tif`/`.tiff`, `.bmp`, `.heif`) and PDFs without a text layer are read as well.

**OCR with Azure Document Intelligence (optional, billable):** set `DOCINTEL_ENDPOINT` (https URL) and `DOCINTEL_KEY` of an Azure AI Document Intelligence resource for the worker (`deploy/azure-multiuser.ps1` passes them to `rag-sync`; create the resource yourself, e.g. `az cognitiveservices account create --kind FormRecognizer --sku <sku> ...`, and check the SKU's page/size limits and current pricing). Without both variables OCR is off: images are ignored and scanned PDFs fail. Only PDFs without any extractable text and images are sent to the service (prebuilt-read model), never text-layer PDFs or Office files. Every OCR page is billed, so `DOCINTEL_MAX_PAGES` (default 1000 pages per run, `0` = unlimited) caps a run: files beyond the budget fail and need a new sync to retry. Automatic continuation may run several batches and incur charges beyond one run's budget. Images whose smaller side is under `DOCINTEL_MIN_IMAGE_PIXELS` (default 100, `0` = off) are rejected as "too small" without calling the service; this filters icons and logos.

## Change tracking

Each folder is one `source_connections` row. Per file, `documents` stores the remote file ID (`external_file_id`), the remote revision (`source_version`: Dropbox `rev`, Drive `md5Checksum`, or `version` for Google Docs), a content hash and `ingestion_status`.

- A sync downloads and re-chunks only files whose revision changed or whose last attempt `failed`; if the revision changed but the extracted content did not, only the revision is updated.
- Files that vanished remotely are **tombstoned**: their chunks are deleted (search never returns them) and the row stays with `ingestion_status = 'removed'` and `removed_at`; a file that reappears is re-ingested. Removals are applied only after the listing succeeded and are skipped when the listing is empty (likely a wrong folder or permissions).
- Files that fail with a transient error are marked `failed` (hidden from search) and retried on the next sync.
- Files that can never be processed (no text, encrypted, empty, too small for OCR) get status `unsupported` and are skipped, without download or OCR, until their revision changes.
- Chunks store a `chunking_version` (`lc-recursive-v1-*`) and an `embedding_model`; search only uses chunks of the current model (`app/config.py`). After changing the model run `python -m ingestion.embed`. After changing the chunking, existing documents keep their chunks until the file changes; run the **Reset all data** workflow and sync again to re-index everything.

## Sample data (local development)

```powershell
docker compose up -d db
python -m ops.init_db             # applies sql/*.sql in name order (incl. CREATE EXTENSION vector)
python -m ingestion.sample_data   # TXT/Markdown from data/sample/
python -m ingestion.embed         # embeds new or changed chunks (downloads the model on first run)
```

Set `OWNER_EMAIL` (an account created by `ops.init_db`) so the sample documents belong to that user; without it they have no owner and no signed-in user sees them.
