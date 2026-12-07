"""Pure retention decisions. Callers pass the objects that are actually in R2."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from archiver.manifest import parse_time
from archiver.model import Entry


def _group(entry: Entry) -> tuple[str, str, str]:
    return (entry.repo, entry.workflow, entry.name)


def _live(entries: list[Entry]) -> list[Entry]:
    return [entry for entry in entries if entry.verified and not entry.pruned_from_r2]


def created_instant(created_at: str | None) -> datetime:
    """UTC instant for a GitHub timestamp. Missing or unparseable values are oldest."""
    if not created_at or not created_at.strip():
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        return parse_time(created_at)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def version_rank(run_id: int, created_at: str | None, artifact_id: int) -> tuple[int, datetime, int]:
    """Order a build within one artifact name.

    The greatest run id is newest. The same run id uses the artifact's
    created_at as a UTC instant, so `Z`, offsets, and fractional seconds for
    the same moment tie. A missing or unparseable timestamp is older than any
    real one. The artifact id breaks a remaining tie so the choice is stable.
    """
    return (int(run_id), created_instant(created_at), int(artifact_id))


def latest_ids(entries: list[Entry]) -> set[tuple[str, int]]:
    """Identity of the newest stored build in each repo + workflow + name group."""
    best: dict[tuple[str, str, str], Entry] = {}
    for entry in _live(entries):
        current = best.get(_group(entry))
        rank = version_rank(entry.run_id, entry.artifact_created_at, entry.artifact_id)
        if current is None or rank > version_rank(
            current.run_id, current.artifact_created_at, current.artifact_id
        ):
            best[_group(entry)] = entry
    return {(entry.repo, entry.artifact_id) for entry in best.values()}


def plan_age_prune(entries: list[Entry], now: datetime, retention_days: int) -> list[Entry]:
    """Drop stored objects older than `retention_days` when a newer one in the group remains.

    The latest object in a group is never selected, however old it is. An object
    copied exactly `retention_days` ago is kept; only strictly older objects go.
    """
    live = _live(entries)
    keep = latest_ids(live)
    limit = timedelta(days=retention_days)
    chosen: list[Entry] = []
    for entry in live:
        if (entry.repo, entry.artifact_id) in keep or not entry.copied_at:
            continue
        try:
            copied = parse_time(entry.copied_at)
        except ValueError:
            continue
        if now - copied > limit:
            chosen.append(entry)
    chosen.sort(key=lambda entry: (entry.copied_at or "", entry.run_id, entry.artifact_id))
    return chosen


@dataclass
class SizePlan:
    prune: list[Entry]
    occupied_bytes: int
    still_over: bool


def plan_size_prune(
    entries: list[Entry],
    *,
    total_bytes: int,
    sizes_by_key: dict[str, int],
    trigger: int,
    target: int,
) -> SizePlan:
    """When storage is over `trigger`, delete the oldest non-latest objects down to `target`.

    At exactly `trigger` nothing is deleted. Latest builds are never selected.
    `still_over` is true when the bucket is still above `target` after every
    safe candidate has been removed.
    """
    if total_bytes <= trigger:
        return SizePlan(prune=[], occupied_bytes=total_bytes, still_over=False)
    live = _live(entries)
    keep = latest_ids(live)
    candidates: list[Entry] = []
    for entry in live:
        if (entry.repo, entry.artifact_id) in keep or not entry.copied_at:
            continue
        try:
            parse_time(entry.copied_at)
        except ValueError:
            continue
        candidates.append(entry)
    candidates.sort(
        key=lambda entry: (parse_time(entry.copied_at or ""), entry.run_id, entry.artifact_id)
    )
    chosen: list[Entry] = []
    total = total_bytes
    for entry in candidates:
        if total <= target:
            break
        chosen.append(entry)
        total -= sizes_by_key.get(entry.r2_key, entry.size)
    return SizePlan(prune=chosen, occupied_bytes=total, still_over=total > target)
