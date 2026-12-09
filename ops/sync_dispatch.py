"""Scheduled recovery and dispatch without waking an idle PostgreSQL server."""

import os
import sys

from app import azure_arm, jobs


def main() -> int:
    try:
        server_id = os.environ["SYNC_POSTGRES_RESOURCE_ID"]
        state = azure_arm.server_state(server_id)
        if state != "Ready":
            print(f"PostgreSQL state is {state}; dispatch skipped.")
            return 0
        if not jobs.dispatch():
            print("Sync dispatch failed or exhausted retries.", file=sys.stderr)
            return 1
        print("Sync dispatch checked.")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"Sync dispatch failed: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
