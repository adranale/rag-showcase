-- Per-user cloud storage: each user connects exactly one provider (Dropbox or
-- Google Drive) and chooses one folder. Applied on every init_db run, so every
-- statement is idempotent.

CREATE TABLE IF NOT EXISTS storage_credentials (
    user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('dropbox', 'google_drive')),
    refresh_token_encrypted BYTEA NOT NULL,
    account_id TEXT,
    -- Dropbox: folder path; Google Drive: folder ID. NULL until chosen.
    folder TEXT,
    folder_name TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Superseded by storage_credentials (its rows were moved there in Nov 2026).
DROP TABLE IF EXISTS dropbox_credentials;

-- The provider whose authorization a state belongs to.
ALTER TABLE oauth_states
    ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT 'dropbox'
        CHECK (provider IN ('dropbox', 'google_drive'));

ALTER TABLE storage_credentials ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS owner_only ON storage_credentials;
CREATE POLICY owner_only ON storage_credentials TO rag_runtime
    USING (user_id = (SELECT app_user_id()))
    WITH CHECK (user_id = (SELECT app_user_id()));

GRANT SELECT, INSERT, UPDATE, DELETE ON storage_credentials TO rag_runtime;
