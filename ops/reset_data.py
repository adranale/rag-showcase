"""Delete all indexed data and storage connections of every user (keeps the accounts).

    CONFIRM_RESET=DELETE-ALL-DATA python -m ops.reset_data

Uses the admin connection (DATABASE_URL, or ADMIN_DATABASE_URL), because row-level
security would only show one user's rows. Deleted: documents, chunks and folders
(source_connections), the Dropbox/Google Drive connections (storage_credentials),
OAuth states, sync jobs and chat counters. Kept: users and admin flags, the invite
link, access requests and the audit log. Users then connect their storage again and
sync. The connected apps stay authorized at Dropbox/Google until the user removes
them there or connects again. Run in Azure by the "Reset all data" workflow.
"""

import os
import sys

import psycopg

CONFIRMATION = "DELETE-ALL-DATA"
DATA_TABLES = (
    "chunks",
    "documents",
    "source_connections",
    "storage_credentials",
    "oauth_states",
    "sync_jobs",
    "chat_usage",
)


def reset(conn) -> dict[str, int]:
    """Empty the data tables in one transaction; returns the deleted row counts."""
    counts = {
        table: conn.execute(f"SELECT count(*) FROM {table};").fetchone()[0]
        for table in DATA_TABLES
    }
    conn.execute(f"TRUNCATE {', '.join(DATA_TABLES)} RESTART IDENTITY;")
    # The default local source of the sample-data loader (as in sql/001).
    conn.execute(
        "INSERT INTO source_connections (provider, account_identifier) "
        "VALUES ('local', 'sample-folder');"
    )
    conn.execute(
        "INSERT INTO audit_log (user_id, action, detail) VALUES (NULL, %s, %s);",
        (
            "all_data_reset",
            ", ".join(f"{table}={count}" for table, count in counts.items()),
        ),
    )
    return counts


def main() -> int:
    if os.getenv("CONFIRM_RESET") != CONFIRMATION:
        print(f"Refusing to run: set CONFIRM_RESET={CONFIRMATION}.", file=sys.stderr)
        return 1
    url = os.getenv("ADMIN_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not url:
        print("Set DATABASE_URL (admin connection).", file=sys.stderr)
        return 1
    with psycopg.connect(url) as conn:
        counts = reset(conn)
    # Counts only: never names, paths or content.
    for table, count in counts.items():
        print(f"Deleted {count} rows from {table}")
    print("All data deleted. Users can connect their storage again and sync.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
