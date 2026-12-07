"""Command line entry. Secrets are checked before any client is constructed."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

from archiver.config import ensure_secrets, load_settings


def main(argv: list[str] | None = None) -> int:
    del argv
    ensure_secrets()
    try:
        settings = load_settings()
    except ValueError as error:
        print(f"error: {error}. No artifacts were copied or deleted.", file=sys.stderr)
        return 1
    if not settings.repos:
        print(
            "error: no source repositories configured. No artifacts were copied or deleted.",
            file=sys.stderr,
        )
        return 1
    from archiver.github_api import GitHubApi
    from archiver.pipeline import run_archive
    from archiver.r2_api import r2_store_from_env

    try:
        r2 = r2_store_from_env()
    except Exception:
        print(
            "error: could not configure the R2 client. No artifacts were copied or deleted.",
            file=sys.stderr,
        )
        return 1
    report = run_archive(
        GitHubApi(os.environ["GH_ARTIFACTS_PAT"].strip()),
        r2,
        settings,
        datetime.now(timezone.utc),
    )
    if report.still_over:
        print(
            f"::warning::R2 still holds {report.occupied_bytes} bytes after pruning; "
            "only latest builds remain, so nothing else was deleted.",
            file=sys.stderr,
        )
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
