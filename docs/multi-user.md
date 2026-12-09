# Multi-user mode

Invited users sign in with a Microsoft account, connect **their own Dropbox or Google Drive** (one provider and one folder per user) and query **only their own documents**. Running on the Azure test deployment. Deployment: see [deployment.md](deployment.md#upgrade-to-multi-user-mode).

## How it works

- **Isolation:** every row of `source_connections`, `documents`, `chunks`, `storage_credentials`, `sync_jobs`, `chat_usage` carries `user_id`; PostgreSQL row-level security (policy `owner_only`) filters by the session setting `app.user_id`, and queries additionally filter on `user_id`. The API and worker must connect as the non-owner role `rag_runtime` (RLS does not apply to the table owner / admin). Migrations: `sql/005_multi_user.sql`, `sql/007_storage_providers.sql`.
- **Login:** Streamlit `st.login("microsoft")`; the UI signs the claims (`oid`, `tid`, `email`) into a 5-minute token (`USER_TOKEN_SECRET`, 32+ chars, shared by UI and API). The API accepts only invited, `active` users. Personal accounts are bound by e-mail on first login; work accounts must be invited with `--tid/--oid` (the e-mail claim is not trusted).
- **Invite link and access requests:** admins (`users.is_admin`; `OWNER_EMAIL` becomes admin in `ops/init_db.py`, others via `python -m ops.manage_users admin <email>`) see an **Admin** page with one shared invite link (`<ui>/?invite=<code>`, regenerate to invalidate it), the open requests (approve/refuse) and the user list (enable/disable). Whoever opens the link signs in with Microsoft and sends a request with an optional message; the code survives the sign-in redirect in a 1-hour cookie (or can be pasted). Approval creates an `active` user bound to that exact Microsoft identity (tenant + object ID). Refused people can ask again after 7 days; at most 50 requests can be open. With Azure Communication Services configured (`ACS_EMAIL_CONNECTION_STRING`, `ACS_EMAIL_SENDER`, `UI_BASE_URL`), every admin gets an e-mail per new request (name, address, message, link). The runtime role has no access to the request table: everything goes through `SECURITY DEFINER` functions (`sql/006_access_requests.sql`) that check the caller's admin flag via `app.user_id`, the same trust boundary as row-level security.
- **Storage (`app/storage.py`):** per-user OAuth with PKCE to **Dropbox** (`app/dropbox_oauth.py`, scopes `files.metadata.read` and `files.content.read`) or **Google Drive** (`app/gdrive_oauth.py`, scopes `drive.readonly` plus `openid email` to show the connected account; `access_type=offline`, `prompt=consent`). One `storage_credentials` row per user holds the provider, the refresh token (encrypted with Fernet, `TOKEN_ENCRYPTION_KEY`; comma-separated keys allow rotation), the folder (Dropbox path, or the Drive folder ID taken from a pasted folder link) and its name. Both providers redirect to the public UI root (`DROPBOX_REDIRECT_URI`, `GOOGLE_REDIRECT_URI`); the OAuth state records the provider, so the UI has one callback.
- **One folder:** changing the folder or connecting the other provider deletes the documents of the previous choice. The API only does it with `confirm_delete` (otherwise `409` with the number of documents) and the UI asks first. Reconnecting the same provider keeps the folder; local sample data is never deleted. Storage changes and document deletion are blocked while a sync is queued or running.
- **Sync:** `POST /sync` queues one open job per user. The API starts `rag-sync`; a scheduled dispatcher recovers interrupted work and starts further bounded runs automatically. `files_per_sync` (default 2000) limits new, changed or retryable files per run; unchanged files do not count. The complete remote listing is always used for removal detection. Repeated interruptions, worker-start failures or runs without progress stop after three attempts; file errors stop the sync and can be retried manually. The UI distinguishes searchable and pending passages and unsupported and failed files. Logs contain counts and error types, never paths or text.
- **Audit:** `audit_log` records storage connect/disconnect (with the provider), folder changes that deleted documents, document deletion, access requests and admin decisions, user enable/disable and invite-link changes (logins and syncs are not audited yet).

## API

- `GET /health` — basic service health check
- `GET /ready` — checks database availability and the pgvector extension
- `POST /search`, `POST /chat` — user-scoped retrieval / cited answers (need a signed user token)
- `GET /me`, `POST /storage/{dropbox|google_drive}/authorize`, `POST /storage/callback`, `PUT /storage/folder`, `DELETE /storage`, `POST /sync`, `DELETE /me/documents` — per-user storage connection, folder and sync; `GET /me` also reports the configured providers, index statistics and the indexed folders (including data imported before sign-in existed, which has no stored credentials)
- `GET /documents/{id}/chunks` — passages of one of your documents in reading order (the UI's "View passages in context" dialog highlights the ones cited in an answer)
- `GET /access-request`, `POST /access-request` — status of / send an access request with the invite code (signed-in Microsoft identity, no account needed)
- `GET /admin/requests`, `POST /admin/requests/{id}/approve|refuse`, `GET /admin/users`, `PUT /admin/users/{id}/status`, `GET /admin/invite`, `POST /admin/invite` (new code) — admins only

When `API_KEY` is set, the user endpoints also require the `X-API-Key` header (the UI sends it).

## Local setup

```powershell
# .env: DATABASE_URL (runtime role), ADMIN_DATABASE_URL (owner), USER_TOKEN_SECRET, TOKEN_ENCRYPTION_KEY,
#       DROPBOX_APP_KEY, DROPBOX_APP_SECRET, DROPBOX_REDIRECT_URI, AUTH_REDIRECT_URI, AUTH_COOKIE_SECRET, MS_CLIENT_ID, MS_CLIENT_SECRET,
#       optional GOOGLE_OAUTH_CLIENT_ID, GOOGLE_OAUTH_CLIENT_SECRET, GOOGLE_REDIRECT_URI (Google Drive)
python -c "from app.crypto import generate_key; print(generate_key())"     # TOKEN_ENCRYPTION_KEY
$env:OWNER_EMAIL = 'you@example.org'; python -m ops.init_db                 # migrate; this account becomes admin
$env:RUNTIME_DB_PASSWORD = '<24+ chars>'; python -m ops.setup_runtime_role  # login password for rag_runtime
python -m ops.manage_users invite friend@outlook.com                        # personal account
python -m ops.manage_users invite colleague@corp.com --tid <tenant-id> --oid <object-id>
python -m ops.manage_users list                                             # also: enable|disable <email>, quota <email> --chats-per-day N --files-per-sync N
python -m ops.manage_users admin you@outlook.com                            # admin page (invite link, requests); unadmin <email> removes it
python -m ingestion.sync_worker                                             # process queued sync jobs
python -m ui.start                                                          # UI with Microsoft login (needs the auth variables)
```

Register an **Entra app** (redirect URI `<ui-url>/oauth2callback`, web platform, accounts: personal Microsoft accounts) and a **Dropbox app** (scopes above, redirect URI = UI root). `MS_TENANT` defaults to `consumers`. For Google Drive see below.

## Google Drive setup

1. In the [Google Cloud console](https://console.cloud.google.com/) create a project and enable the **Google Drive API**.
2. **Google Auth Platform → Branding / Audience:** user type **External**; app name, support e-mail and contact address. **Data access:** add the scopes `openid`, `.../auth/userinfo.email` and `.../auth/drive.readonly`.
3. **Clients → Create client:** type *Web application*, authorized redirect URI `https://<ui-fqdn>/` (and `http://localhost:8501/` for local use). Set `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` (environment `production-deployment` secrets for the workflow) and run **Azure multi-user setup**; it sets `GOOGLE_REDIRECT_URI` itself.
4. **Publishing status** (Audience page): `drive.readonly` is a *restricted* scope.
   - *Testing*: only the Google accounts listed as test users (max. 100) can connect, and Google lets their refresh tokens **expire after 7 days**, so users have to reconnect weekly.
   - *In production* without verification: anyone can connect, but Google shows "Google hasn't verified this app" (users continue via *Advanced*), and at most **100 users** can ever connect. Check in the console that Google does not block the unverified app for this scope.
   - Without the warning or for more users: Google's app verification plus an annual third-party security assessment (CASA).

## Limitations (read before inviting people)

- **Work/school accounts:** Streamlit's login fails for the `common`/`organizations` endpoints (templated issuer, streamlit/streamlit#11391). Only personal Microsoft accounts work until that is solved; the allowlist logic for work accounts is in place.
- **The operator can still read data.** Database administrators (Azure admin credentials) bypass RLS, the app owner can grant themselves access, and embeddings can be inverted. The baseline reduces exposure (runtime role without admin rights, encrypted tokens, audit log, no content in logs) but is not a technical guarantee. Tell users this.
- **Google Drive:** see the publishing status above (unverified app warning, 100-user cap; Testing mode needs a weekly reconnect). Native Google Docs are exported as text; Google Sheets, Slides, Forms and shortcuts are skipped. Other users' folders cannot be added: the Drive API only shows folders the signed-in Google account can read.
- Key Vault is not used yet (env key; `app/crypto.py` is the swap point). Dropbox apps in development mode may cap the number of linked users; check before inviting. OCR budget is per job, not per day. No connection pool; retrieval is serialised.
