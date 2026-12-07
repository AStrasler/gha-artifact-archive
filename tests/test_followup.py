"""Delete guards and the copy budget that stops nightly refill."""

import pytest

from archiver.config import load_settings
from archiver.decide import latest_ids
from archiver.model import WorkflowRun
from archiver.pipeline import run_archive
from tests.fakes import FakeR2
from tests.test_decide import _entry as decide_entry
from tests.test_pipeline import NOW, REPO, _entry, _settings, _stored, _world, _seed


def test_android_release_artifacts_are_not_copied_or_deleted() -> None:
    github, payloads = _world(
        [(9, 500, 9, "android-unsigned-abc", b"tiny")],
        workflows={500: "android-release.yml"},
    )
    seeded = _stored(9, 500, 9, "android-unsigned-abc", b"tiny", copied_at=NOW)
    seeded.workflow = "android-release.yml"
    seeded.r2_key = f"{REPO}/android-release.yml/500/9-android-unsigned-abc.zip"
    r2 = FakeR2()
    _seed(r2, [seeded], payloads, _settings())

    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)

    assert report.copied == []
    assert github.deleted == []
    assert _entry(r2, 9)["verified"] is True
    assert _entry(r2, 9)["deleted_from_github"] is False
    assert _entry(r2, 9)["r2_key"] == seeded.r2_key


def test_fresh_android_release_artifact_is_not_archived() -> None:
    github, _payloads = _world(
        [(9, 500, 9, "android-unsigned-def", b"tiny")],
        workflows={500: "android-release.yml"},
    )
    r2 = FakeR2()
    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert report.copied == []
    assert github.downloads == []
    assert github.deleted == []
    assert _entry(r2, 9)["reason"] == "skipped_excluded_workflow"
    assert _entry(r2, 9)["deleted_from_github"] is False


@pytest.mark.parametrize(
    "status",
    [
        "in_progress",
        "queued",
        "waiting",
        "pending",
        "requested",
        "action_required",
        "failure",
        "cancelled",
        "not-a-real-status",
        "",
    ],
)
def test_unfinished_run_is_not_deleted(status: str) -> None:
    github, _payloads = _world([(11, 300, 7, "evidence", b"apk-bytes")])
    github.runs[(REPO, 300)].status = status
    r2 = FakeR2()
    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert report.copied == [11]
    assert github.deleted == []
    assert _entry(r2, 11)["deleted_from_github"] is False


def test_workflow_run_status_defaults_to_unknown() -> None:
    assert WorkflowRun(workflow="android-build.yml", run_number=1).status == ""


def test_completed_run_is_still_deleted() -> None:
    """Status `completed` is enough. Conclusion is not consulted, so a finished
    failure or cancellation is still deletable.
    """
    github, _payloads = _world([(11, 300, 7, "evidence", b"apk-bytes")])
    github.runs[(REPO, 300)].status = "completed"
    r2 = FakeR2()
    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert report.copied == [11]
    assert github.deleted == [11]


def test_delete_is_skipped_when_the_live_run_lookup_fails() -> None:
    github, _payloads = _world([(11, 300, 7, "evidence", b"apk-bytes")])
    github.fail_run_after = 1
    r2 = FakeR2()
    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert report.copied == [11]
    assert github.deleted == []
    assert report.ok is False
    assert any("lookup failed" in error for error in report.errors)


def test_above_prune_target_only_the_newest_name_is_copied() -> None:
    newest = b"N" * 200
    older = b"O" * 200
    github, payloads = _world(
        [
            (9, 100, 1, "evidence", older),
            (2, 300, 3, "evidence", newest),
            (4, 400, 4, "apk", b"A" * 50),
        ]
    )
    held = _stored(2, 300, 3, "evidence", newest, copied_at=NOW)
    r2 = FakeR2()
    _seed(r2, [held], payloads, _settings())
    report = run_archive(
        github,
        r2,
        _settings(size_target_bytes=100, size_trigger_bytes=10_000, size_hard_cap_bytes=10_000),
        NOW,
    )
    assert 9 not in report.copied
    assert report.copied == [4]
    assert report.skipped_budget == [9]
    assert _entry(r2, 9)["reason"] == "skipped_budget"
    assert _entry(r2, 9)["deleted_from_github"] is False
    assert f"{REPO}/android-build.yml/100/9-evidence.zip" not in r2.objects


def test_exclude_workflows_adds_to_the_builtin_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("EXCLUDE_WORKFLOWS", raising=False)
    assert load_settings().exclude_workflows == ("android-release.yml",)
    monkeypatch.setenv("EXCLUDE_WORKFLOWS", "foo.yml")
    assert load_settings().exclude_workflows == ("android-release.yml", "foo.yml")
    monkeypatch.setenv("EXCLUDE_WORKFLOWS", "nightly.yml, android-release.yml, nightly.yml")
    assert load_settings().exclude_workflows == ("android-release.yml", "nightly.yml")
    monkeypatch.setenv("EXCLUDE_WORKFLOWS", "   ")
    assert load_settings().exclude_workflows == ("android-release.yml",)


def test_custom_exclude_list_skips_that_workflow_only() -> None:
    github, _payloads = _world(
        [
            (11, 300, 7, "evidence", b"apk-bytes"),
            (12, 301, 8, "notes", b"tiny"),
        ],
        workflows={300: "android-build.yml", 301: "nightly.yml"},
    )
    r2 = FakeR2()
    report = run_archive(
        github,
        r2,
        _settings(delete_from_github=True, exclude_workflows=("nightly.yml",)),
        NOW,
    )
    assert report.copied == [11]
    assert github.deleted == [11]
    assert _entry(r2, 12)["reason"] == "skipped_excluded_workflow"
    assert 12 not in github.deleted


def test_same_run_id_newest_breaks_the_tie_with_created_at() -> None:
    later = decide_entry(1, 50)
    earlier = decide_entry(9, 50)
    later.artifact_created_at = "2026-11-02T00:00:00Z"
    earlier.artifact_created_at = "2026-11-01T00:00:00Z"
    assert latest_ids([later, earlier]) == {("AStrasler/WHOOP-Lens", 1)}


def test_equivalent_timestamps_tie_and_the_artifact_id_decides() -> None:
    low = decide_entry(1, 50)
    high = decide_entry(9, 50)
    low.artifact_created_at = "2026-11-01T00:00:00Z"
    high.artifact_created_at = "2026-11-01T01:00:00+01:00"
    assert latest_ids([low, high]) == {("AStrasler/WHOOP-Lens", 9)}


def test_greater_run_id_beats_a_later_timestamp_and_a_higher_artifact_id() -> None:
    old_run = decide_entry(9, 10)
    new_run = decide_entry(1, 20)
    old_run.artifact_created_at = "2026-12-01T00:00:00Z"
    new_run.artifact_created_at = "2026-11-01T00:00:00.000Z"
    assert latest_ids([old_run, new_run]) == {("AStrasler/WHOOP-Lens", 1)}
