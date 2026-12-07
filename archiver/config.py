"""Run settings and the secret preflight. Values are read, never printed."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

REQUIRED_SECRETS = (
    "GH_ARTIFACTS_PAT",
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
)

# Cloudflare bills R2 storage in decimal gigabytes (1 GB = 1e9 bytes).
# The free tier is 10 GB. Pruning starts above 8.5 GB and stops at 8.0 GB.
DECIMAL_GB = 1_000_000_000
DEFAULT_SIZE_TRIGGER_BYTES = 8_500_000_000
DEFAULT_SIZE_TARGET_BYTES = 8_000_000_000
# Absolute ceiling. Configurable downward, never above the free-tier guard.
MAX_HARD_CAP_BYTES = 9_500_000_000
DEFAULT_HARD_CAP_BYTES = MAX_HARD_CAP_BYTES
DEFAULT_RETENTION_DAYS = 120
DEFAULT_MAX_RUNTIME_SECONDS = 5 * 60 * 60
# Workflow files whose artifacts stay on GitHub. android-release.yml is small,
# expires in about two days, and is downloaded again by sign-and-publish.
DEFAULT_EXCLUDE_WORKFLOWS = ("android-release.yml",)
ALLOWED_REPOS = (
    "AStrasler/WHOOP-Lens",
    "AStrasler/Raven",
    "AStrasler/HomeHub-tvOS",
)
_REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


@dataclass
class Settings:
    repos: list[str]
    delete_from_github: bool = False
    dry_run: bool = False
    max_artifacts: int = 0
    retention_days: int = DEFAULT_RETENTION_DAYS
    size_trigger_bytes: int = DEFAULT_SIZE_TRIGGER_BYTES
    size_target_bytes: int = DEFAULT_SIZE_TARGET_BYTES
    size_hard_cap_bytes: int = DEFAULT_HARD_CAP_BYTES
    exclude_workflows: tuple[str, ...] = DEFAULT_EXCLUDE_WORKFLOWS
    deadline: datetime | None = None


def missing_secret_names() -> list[str]:
    missing: list[str] = []
    for name in REQUIRED_SECRETS:
        if not os.environ.get(name, "").strip():
            missing.append(name)
    return missing


def format_missing_secrets(missing: list[str]) -> str:
    return (
        "error: missing required secrets: "
        + ", ".join(missing)
        + "\nCreate the R2 bucket and set repository secrets "
        "GH_ARTIFACTS_PAT, R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, and R2_BUCKET. "
        "No artifacts were copied or deleted."
    )


def ensure_secrets() -> None:
    missing = missing_secret_names()
    if missing:
        print(format_missing_secrets(missing), file=sys.stderr)
        raise SystemExit(1)


def parse_repos(text: str) -> list[str]:
    """Parse owner/name entries. Every name must be on the allowed list."""
    repos: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        for piece in line.split(","):
            name = piece.strip()
            if not name:
                continue
            if _REPO_NAME.fullmatch(name) is None or ".." in name:
                raise ValueError(f"invalid repository {name!r}; expected owner/name")
            if name not in ALLOWED_REPOS:
                raise ValueError(f"repository {name} is not in the allowed list")
            if name not in repos:
                repos.append(name)
    return repos


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw.strip())


def load_settings() -> Settings:
    override = os.environ.get("ARCHIVE_REPOS", "")
    if override.strip():
        repos = parse_repos(override)
    else:
        path = Path(os.environ.get("ARCHIVE_REPOS_FILE", "config/repos.txt"))
        try:
            repos = parse_repos(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            repos = []
    runtime = env_int("MAX_RUNTIME_SECONDS", DEFAULT_MAX_RUNTIME_SECONDS)
    deadline = None
    if runtime > 0:
        deadline = datetime.now(timezone.utc) + timedelta(seconds=runtime)
    retention_days = env_int("RETENTION_DAYS", DEFAULT_RETENTION_DAYS)
    size_trigger_bytes = env_int("SIZE_TRIGGER_BYTES", DEFAULT_SIZE_TRIGGER_BYTES)
    size_target_bytes = env_int("SIZE_TARGET_BYTES", DEFAULT_SIZE_TARGET_BYTES)
    size_hard_cap_bytes = min(
        env_int("SIZE_HARD_CAP_BYTES", DEFAULT_HARD_CAP_BYTES),
        MAX_HARD_CAP_BYTES,
    )
    max_artifacts = env_int("MAX_ARTIFACTS", 0)
    exclude_workflows = _exclude_workflows()
    _reject_negative(
        RETENTION_DAYS=retention_days,
        SIZE_TRIGGER_BYTES=size_trigger_bytes,
        SIZE_TARGET_BYTES=size_target_bytes,
        SIZE_HARD_CAP_BYTES=size_hard_cap_bytes,
        MAX_ARTIFACTS=max_artifacts,
    )
    return Settings(
        repos=repos,
        delete_from_github=env_bool("DELETE_FROM_GITHUB", False),
        dry_run=env_bool("DRY_RUN", False),
        max_artifacts=max_artifacts,
        retention_days=retention_days,
        size_trigger_bytes=size_trigger_bytes,
        size_target_bytes=size_target_bytes,
        size_hard_cap_bytes=size_hard_cap_bytes,
        exclude_workflows=exclude_workflows,
        deadline=deadline,
    )


def _exclude_workflows() -> tuple[str, ...]:
    """Built-in exclusions always apply. EXCLUDE_WORKFLOWS only adds names."""
    names = list(DEFAULT_EXCLUDE_WORKFLOWS)
    raw = os.environ.get("EXCLUDE_WORKFLOWS") or ""
    for part in raw.split(","):
        name = part.strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _reject_negative(**values: int) -> None:
    negative = [name for name, value in values.items() if value < 0]
    if negative:
        raise ValueError(
            "these settings must be zero or positive: " + ", ".join(negative)
        )
