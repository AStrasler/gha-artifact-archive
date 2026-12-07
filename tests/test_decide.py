"""Boundary tests for retention age and the R2 size guard."""

from datetime import datetime, timedelta, timezone

from archiver.decide import plan_age_prune, plan_size_prune
from archiver.model import Entry

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def _entry(
    artifact_id: int,
    run_id: int,
    *,
    name: str = "evidence",
    size: int = 100,
    copied_at: datetime | None = None,
    verified: bool = True,
    pruned: bool = False,
) -> Entry:
    when = copied_at or NOW
    return Entry(
        repo="AStrasler/WHOOP-Lens",
        workflow="android-build.yml",
        run_id=run_id,
        run_number=run_id,
        artifact_id=artifact_id,
        name=name,
        size=size,
        github_digest="sha256:" + "ab" * 32,
        r2_key=f"AStrasler/WHOOP-Lens/android-build.yml/{run_id}/{artifact_id}-{name}.zip",
        verified=verified,
        copied_at=when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        deleted_from_github=False,
        pruned_from_r2=pruned,
        reason="copied",
        sha256="ab" * 32,
        artifact_created_at=None,
    )


def test_age_prune_removes_only_non_latest_older_than_120_days() -> None:
    latest = _entry(3, 30, copied_at=NOW - timedelta(days=200))
    just_over = _entry(2, 20, copied_at=NOW - timedelta(days=120, seconds=1))
    exactly = _entry(1, 10, copied_at=NOW - timedelta(days=120))
    young = _entry(4, 5, name="apk", copied_at=NOW - timedelta(days=119))

    chosen = plan_age_prune([latest, just_over, exactly, young], NOW, retention_days=120)
    assert [entry.artifact_id for entry in chosen] == [2]


def test_age_prune_keeps_the_only_object_in_a_group_forever() -> None:
    only = _entry(1, 10, copied_at=NOW - timedelta(days=400))
    assert plan_age_prune([only], NOW, retention_days=120) == []


def test_size_prune_starts_only_above_the_trigger_and_stops_at_the_target() -> None:
    oldest = _entry(1, 10, size=400, copied_at=NOW - timedelta(days=3))
    middle = _entry(2, 20, size=300, copied_at=NOW - timedelta(days=2))
    latest = _entry(3, 30, size=250, copied_at=NOW - timedelta(days=1))
    sizes = {entry.r2_key: entry.size for entry in (oldest, middle, latest)}

    at_trigger = plan_size_prune(
        [oldest, middle, latest],
        total_bytes=850,
        sizes_by_key={oldest.r2_key: 300, middle.r2_key: 300, latest.r2_key: 250},
        trigger=850,
        target=800,
    )
    assert at_trigger.prune == []
    assert at_trigger.still_over is False

    over = plan_size_prune(
        [oldest, middle, latest],
        total_bytes=950,
        sizes_by_key=sizes,
        trigger=850,
        target=800,
    )
    assert [entry.artifact_id for entry in over.prune] == [1]
    assert over.occupied_bytes == 550
    assert over.still_over is False


def test_size_prune_never_deletes_the_latest_build_and_reports_the_remainder() -> None:
    latest = _entry(2, 20, size=900)
    older = _entry(1, 10, size=100, copied_at=NOW - timedelta(days=1))
    plan = plan_size_prune(
        [latest, older],
        total_bytes=1000,
        sizes_by_key={latest.r2_key: 900, older.r2_key: 100},
        trigger=850,
        target=800,
    )
    assert [entry.artifact_id for entry in plan.prune] == [1]
    assert plan.occupied_bytes == 900
    assert plan.still_over is True
