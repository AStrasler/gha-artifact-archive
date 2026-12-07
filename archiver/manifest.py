"""Read and write the bucket indexes. Entries are kept; pruning sets a flag."""

from __future__ import annotations

from datetime import datetime, timezone

from archiver.config import Settings
from archiver.errors import ManifestError
from archiver.model import Entry

REQUIRED_ENTRY_FIELDS = (
    "repo",
    "workflow",
    "run_id",
    "run_number",
    "artifact_id",
    "name",
    "size",
    "github_digest",
    "r2_key",
    "verified",
    "copied_at",
    "deleted_from_github",
    "pruned_from_r2",
    "reason",
)

ROOT_INDEX_KEY = "index.json"


def parse_time(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def repo_index_key(repo: str) -> str:
    return f"{repo}/index.json"


def is_index_key(key: str) -> bool:
    return key == ROOT_INDEX_KEY or key.endswith("/index.json")


def load_entries(document: dict | None) -> list[Entry]:
    if document is None:
        return []
    version = document.get("schema_version", 1)
    if version != 1:
        raise ManifestError(
            f"unsupported index schema_version {version}; refusing to continue "
            "so existing archive history is preserved"
        )
    raw_entries = document.get("entries", None)
    if not isinstance(raw_entries, list):
        raise ManifestError(
            "index entries must be a list; refusing to continue so the manifest is not rewritten"
        )
    entries: list[Entry] = []
    for raw in raw_entries:
        if not isinstance(raw, dict):
            raise ManifestError("index entry is not an object; refusing to continue")
        missing = [field for field in REQUIRED_ENTRY_FIELDS if field not in raw]
        if missing:
            raise ManifestError(
                "index entry is missing fields: " + ", ".join(missing) + "; refusing to continue"
            )
        entries.append(Entry.from_dict(raw))
    return entries


def store_document(
    entries: list[Entry],
    *,
    updated_at: str,
    settings: Settings,
    last_run: dict | None,
) -> dict:
    ordered = sorted(entries, key=lambda entry: (entry.repo, entry.workflow, entry.run_id, entry.name, entry.artifact_id))
    document: dict = {
        "schema_version": 1,
        "updated_at": updated_at,
        "retention_days": settings.retention_days,
        "size_trigger_bytes": settings.size_trigger_bytes,
        "size_target_bytes": settings.size_target_bytes,
        "entries": [entry.to_dict() for entry in ordered],
    }
    if last_run is not None:
        document["last_run"] = last_run
    return document
