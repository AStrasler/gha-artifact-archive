"""Regression tests for the PR review findings."""

from __future__ import annotations

import hashlib
from datetime import timedelta

import pytest

from archiver.config import MAX_HARD_CAP_BYTES, load_settings, parse_repos
from archiver.decide import plan_size_prune
from archiver.errors import ManifestError
from archiver.manifest import load_entries
from archiver.model import Entry
from archiver.pipeline import run_archive
from tests.fakes import FakeR2
from tests.test_pipeline import NOW, REPO, _entry, _seed, _settings, _stored, _world


def test_sanitized_names_and_suffix_names_do_not_overwrite_or_delete_the_owner() -> None:
    first = b"owned-by-10"
    second = b"id-8"
    third = b"id-5-must-not-clobber"
    github, payloads = _world(
        [
            (10, 100, 1, "bundle-5", first),
            (8, 100, 1, "a b", second),
            (5, 100, 1, "bundle", third),
            (4, 100, 1, "a_b", b"id-4"),
        ]
    )
    r2 = FakeR2()
    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)

    owned = f"{REPO}/android-build.yml/100/10-bundle-5.zip"
    assert r2.objects[owned] == first
    assert _entry(r2, 5)["r2_key"] != owned
    assert r2.objects[_entry(r2, 5)["r2_key"]] == third
    assert r2.objects[_entry(r2, 8)["r2_key"]] == second
    assert _entry(r2, 8)["r2_key"] != _entry(r2, 4)["r2_key"]
    assert _entry(r2, 10)["verified"] is True
    assert report.copied


def test_existing_key_owned_by_another_artifact_is_not_overwritten() -> None:
    payload = b"new-bytes"
    github, _payloads = _world([(5, 100, 1, "bundle", payload)])
    r2 = FakeR2()
    key = f"{REPO}/android-build.yml/100/5-bundle.zip"
    r2.put_bytes(key, b"original-owner", metadata={"artifact_id": "10"})
    r2.puts.clear()

    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)

    assert r2.objects[key] == b"original-owner"
    assert github.deleted == []
    assert 5 not in report.copied
    assert _entry(r2, 5)["reason"] == "key_collision"


def test_hard_cap_skips_a_unique_latest_build_and_leaves_it_on_github() -> None:
    github, _payloads = _world(
        [
            (1, 100, 1, "only-old-name", b"A" * 400),
            (2, 200, 2, "only-new-name", b"B" * 400),
        ]
    )
    r2 = FakeR2()
    report = run_archive(
        github,
        r2,
        _settings(delete_from_github=True, size_hard_cap_bytes=500, size_trigger_bytes=10_000),
        NOW,
    )
    assert report.copied == [2]
    assert report.skipped_cap == [1]
    assert github.deleted == [2]
    assert _entry(r2, 1)["reason"] == "skipped_cap"
    assert _entry(r2, 1)["deleted_from_github"] is False
    assert _entry(r2, 1)["verified"] is False


def test_hard_cap_cannot_be_configured_above_9_5_gb(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GH_ARTIFACTS_PAT",
        "R2_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET",
    ):
        monkeypatch.setenv(name, "present")
    monkeypatch.setenv("SIZE_HARD_CAP_BYTES", str(20_000_000_000))
    settings = load_settings()
    assert settings.size_hard_cap_bytes == MAX_HARD_CAP_BYTES
    clamped = _settings(size_hard_cap_bytes=20_000_000_000)
    report = run_archive(*_empty_clients(), clamped, NOW)
    assert report.errors == []
    assert clamped.size_hard_cap_bytes == MAX_HARD_CAP_BYTES


def test_manifest_write_failure_is_recorded_and_the_next_artifact_still_runs() -> None:
    github, _payloads = _world(
        [
            (1, 100, 1, "first", b"one"),
            (2, 200, 2, "second", b"two"),
        ]
    )
    r2 = FakeR2()
    r2.fail_json = True
    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert any("manifest" in error for error in report.errors)
    assert github.deleted == []
    assert any(key.endswith("1-first.zip") for key in r2.objects)
    assert any(key.endswith("2-second.zip") for key in r2.objects)


def test_orphan_objects_are_counted_and_not_deleted() -> None:
    github, _payloads = _world([(1, 100, 1, "build", b"abcdef")])
    r2 = FakeR2()
    r2.put_bytes("orphan.bin", b"12345")
    r2.puts.clear()
    report = run_archive(
        github,
        r2,
        _settings(size_hard_cap_bytes=8, size_trigger_bytes=10_000),
        NOW,
    )
    assert r2.objects["orphan.bin"] == b"12345"
    assert "orphan.bin" in report.orphans
    assert report.skipped_cap == [1]
    assert github.deleted == []
    assert report.occupied_bytes == 5


def test_failed_prune_delete_keeps_the_bytes_in_the_total() -> None:
    old = b"O" * 400
    new = b"N" * 400
    github, payloads = _world(
        [
            (1, 100, 1, "evidence", old),
            (2, 200, 2, "evidence", new),
        ]
    )
    settings = _settings(size_trigger_bytes=500, size_target_bytes=400, delete_from_github=False)
    entries = [
        _stored(1, 100, 1, "evidence", old, copied_at=NOW - timedelta(days=2)),
        _stored(2, 200, 2, "evidence", new, copied_at=NOW - timedelta(days=1)),
    ]
    r2 = FakeR2()
    _seed(r2, entries, payloads, settings)
    r2.fail_deletes.add(entries[0].r2_key)
    report = run_archive(github, r2, settings, NOW)
    assert entries[0].r2_key in r2.objects
    assert entries[0].r2_key not in report.pruned_size
    assert report.occupied_bytes == len(old) + len(new)


def test_recopy_adds_only_the_size_difference() -> None:
    github, _payloads = _world([(11, 300, 7, "evidence", b"1234567890")])
    r2 = FakeR2()
    key = f"{REPO}/android-build.yml/300/11-evidence.zip"
    r2.put_bytes(key, b"1234", metadata={"artifact_id": "11"})
    r2.puts.clear()
    report = run_archive(github, r2, _settings(), NOW)
    assert report.occupied_bytes == 10
    assert r2.objects[key] == b"1234567890"


def test_size_prune_skips_an_unparseable_timestamp() -> None:
    bad = _stored(1, 100, 1, "evidence", b"old", copied_at=NOW)
    bad.copied_at = "not-a-timestamp"
    latest = _stored(2, 200, 2, "evidence", b"new", copied_at=NOW)
    plan = plan_size_prune(
        [bad, latest],
        total_bytes=bad.size + latest.size,
        sizes_by_key={bad.r2_key: bad.size, latest.r2_key: latest.size},
        trigger=1,
        target=0,
    )
    assert bad not in plan.prune
    assert latest not in plan.prune


def test_unsafe_names_are_skipped_without_stopping_the_run() -> None:
    github, _payloads = _world(
        [
            (1, 100, 1, "coverage..json", b"bad"),
            (2, 100, 1, "_", b"also-bad"),
            (3, 200, 2, "fine", b"good"),
        ]
    )
    r2 = FakeR2()
    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert report.copied == [3]
    assert github.deleted == [3]
    assert _entry(r2, 1)["reason"] == "unsafe_name"
    assert _entry(r2, 2)["reason"] == "unsafe_name"
    assert _entry(r2, 1)["deleted_from_github"] is False


def test_negative_settings_and_unknown_repos_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RETENTION_DAYS", "-1")
    with pytest.raises(ValueError, match="RETENTION_DAYS"):
        load_settings()
    monkeypatch.setenv("RETENTION_DAYS", "120")
    monkeypatch.setenv("SIZE_TRIGGER_BYTES", "-5")
    with pytest.raises(ValueError, match="SIZE_TRIGGER_BYTES"):
        load_settings()
    with pytest.raises(ValueError, match="owner/name"):
        parse_repos("not-a-repo")
    with pytest.raises(ValueError, match="allowed"):
        parse_repos("AStrasler/NotThisRepo")
    assert parse_repos("AStrasler/Raven, AStrasler/WHOOP-Lens") == [
        "AStrasler/Raven",
        "AStrasler/WHOOP-Lens",
    ]


def test_missing_entries_and_string_booleans_abort_without_rewrite() -> None:
    with pytest.raises(ManifestError, match="entries"):
        load_entries({"schema_version": 1})
    with pytest.raises(ManifestError, match="entries"):
        load_entries({"schema_version": 1, "entries": None})
    payload = b"keep"
    github, payloads = _world([(11, 300, 7, "evidence", payload)])
    entry = _stored(11, 300, 7, "evidence", payload, copied_at=NOW)
    r2 = FakeR2()
    _seed(r2, [entry], payloads, _settings())
    document = r2.get_json("index.json")
    assert document is not None
    document.pop("entries")
    r2.objects["index.json"] = __import__("json").dumps(document).encode()
    before = dict(r2.objects)
    r2.puts.clear()
    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert report.ok is False
    assert github.deleted == []
    assert r2.puts == []
    assert r2.objects["index.json"] == before["index.json"]
    broken = dict(entry.to_dict())
    broken["verified"] = "false"
    with pytest.raises(ManifestError, match="boolean"):
        Entry.from_dict(broken)


def test_delete_phase_ignores_repos_outside_the_run_filter() -> None:
    payload = b"raven"
    github, payloads = _world([(11, 300, 7, "evidence", b"lens")])
    raven = _stored(11, 300, 7, "evidence", payload, copied_at=NOW)
    raven.repo = "AStrasler/Raven"
    raven.r2_key = f"AStrasler/Raven/android-build.yml/300/11-evidence.zip"
    lens = _stored(11, 300, 7, "evidence", b"lens", copied_at=NOW)
    r2 = FakeR2()
    settings = _settings(delete_from_github=True)
    _seed(r2, [lens, raven], {11: b"lens"}, settings)
    r2.put_bytes(raven.r2_key, payload)
    r2.puts.clear()
    report = run_archive(github, r2, settings, NOW)
    assert github.deleted == [11]
    assert report.deleted == [11]
    stored = r2.get_json("index.json")
    assert stored is not None
    raven_row = next(row for row in stored["entries"] if row["repo"] == "AStrasler/Raven")
    assert raven_row["deleted_from_github"] is False


def test_later_delete_rehashes_r2_and_requires_the_same_github_digest() -> None:
    payload = b"review-then-delete"
    github, _payloads = _world([(11, 300, 7, "evidence", payload)])
    r2 = FakeR2()
    run_archive(github, r2, _settings(delete_from_github=False), NOW)
    r2.corrupt_reads = True
    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert github.deleted == []
    assert report.deleted == []
    assert any("hash does not match" in error for error in report.errors)

    r2.corrupt_reads = False
    github.artifacts[0].digest = "sha256:" + "ab" * 32
    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert github.deleted == []
    assert report.deleted == []


def test_expired_artifacts_are_not_counted_as_deleted() -> None:
    payload = b"still-here"
    github, _payloads = _world([(11, 300, 7, "evidence", payload)])
    r2 = FakeR2()
    run_archive(github, r2, _settings(delete_from_github=False), NOW)
    github.artifacts[0].expired = True
    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert report.deleted == []
    assert github.deleted == []
    assert report.skipped_expired == [11]
    assert _entry(r2, 11)["deleted_from_github"] is False


def test_blank_and_non_sha256_digests_keep_the_github_artifact() -> None:
    github, _payloads = _world([(11, 300, 7, "evidence", b"zip")], digest="")
    r2 = FakeR2()
    run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert github.deleted == []
    assert _entry(r2, 11)["reason"] == "unrecognized_digest"
    github, _payloads = _world([(12, 300, 7, "other", b"zip")], digest="sha512:" + "ab" * 32)
    r2 = FakeR2()
    run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert github.deleted == []
    assert _entry(r2, 12)["reason"] == "unrecognized_digest"


def test_dispatch_repo_override_must_be_in_the_allowed_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCHIVE_REPOS", "AStrasler/HomeHub-tvOS")
    assert load_settings().repos == ["AStrasler/HomeHub-tvOS"]
    monkeypatch.setenv("ARCHIVE_REPOS", "AStrasler/WHOOP-Lens, Somebody/Else")
    with pytest.raises(ValueError, match="allowed"):
        load_settings()


def test_two_workflows_with_the_same_artifact_name_stay_separate_groups() -> None:
    github, _payloads = _world(
        [
            (1, 100, 1, "apk", b"build-apk"),
            (2, 200, 2, "apk", b"widget-apk"),
        ],
        workflows={100: "android-build.yml", 200: "android-widget-fit.yml"},
    )
    assert github.artifacts[0].workflow is None
    assert github.artifacts[1].workflow is None
    r2 = FakeR2()
    run_archive(github, r2, _settings(delete_from_github=False), NOW)

    older = _entry(r2, 1)
    newer = _entry(r2, 2)
    assert older["workflow"] == "android-build.yml"
    assert newer["workflow"] == "android-widget-fit.yml"
    assert "unknown-workflow" not in older["r2_key"]
    assert "unknown-workflow" not in newer["r2_key"]
    assert older["run_number"] == 1
    assert newer["run_number"] == 2
    document = r2.get_json("index.json")
    assert document is not None
    for row in document["entries"]:
        if row["artifact_id"] == 1:
            row["copied_at"] = (NOW - timedelta(days=130)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r2.put_json("index.json", document)

    report = run_archive(github, r2, _settings(delete_from_github=False), NOW)

    assert report.pruned_age == []
    assert older["r2_key"] in r2.objects
    assert newer["r2_key"] in r2.objects
    assert _entry(r2, 1)["pruned_from_r2"] is False


def test_failed_workflow_lookup_skips_the_artifact_and_leaves_it_on_github() -> None:
    github, _payloads = _world([(11, 300, 7, "evidence", b"zip")])
    github.runs.clear()
    r2 = FakeR2()
    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert report.copied == []
    assert github.deleted == []
    stored = _entry(r2, 11)
    assert report.ok is False
    assert stored["reason"] == "workflow_unknown"
    assert stored["verified"] is False
    assert "unknown-workflow" not in stored["r2_key"]
    assert stored["deleted_from_github"] is False


def test_failed_lookup_does_not_overwrite_a_verified_manifest_row() -> None:
    payload = b"already-verified"
    github, _payloads = _world([(11, 300, 7, "evidence", payload)])
    r2 = FakeR2()
    first = run_archive(github, r2, _settings(delete_from_github=False), NOW)
    assert first.ok
    original = dict(_entry(r2, 11))
    assert original["verified"] is True
    assert original["r2_key"]
    github.runs.pop((REPO, 300))
    other, other_payloads = _world([(12, 400, 8, "other", b"still-copied")])
    github.artifacts.extend(other.artifacts)
    github.runs.update(other.runs)
    github.payloads.update(other_payloads)

    second = run_archive(github, r2, _settings(delete_from_github=True), NOW)

    assert second.ok is False
    assert any("workflow lookup failed" in error for error in second.errors)
    kept = _entry(r2, 11)
    assert kept["verified"] is True
    assert kept["workflow"] == original["workflow"]
    assert kept["r2_key"] == original["r2_key"]
    assert kept["reason"] == original["reason"]
    repo_index = r2.get_json(f"{REPO}/index.json")
    assert repo_index is not None
    repo_row = next(row for row in repo_index["entries"] if row["artifact_id"] == 11)
    assert repo_row["verified"] is True
    assert repo_row["r2_key"] == original["r2_key"]
    assert _entry(r2, 12)["verified"] is True
    assert 11 not in github.deleted


def test_workflow_lookup_is_cached_for_artifacts_in_the_same_run() -> None:
    github, _payloads = _world(
        [
            (1, 300, 7, "apk", b"a"),
            (2, 300, 7, "evidence", b"b"),
        ]
    )
    r2 = FakeR2()
    run_archive(github, r2, _settings(), NOW)
    assert github.run_lookups == [(REPO, 300)]


def test_replacing_an_existing_object_does_not_double_count_the_cap() -> None:
    github, _payloads = _world([(11, 300, 7, "evidence", b"N" * 450)])
    r2 = FakeR2()
    key = f"{REPO}/android-build.yml/300/11-evidence.zip"
    r2.put_bytes(key, b"O" * 400, metadata={"artifact_id": "11"})
    report = run_archive(github, r2, _settings(size_hard_cap_bytes=500), NOW)
    assert report.copied == [11]
    assert report.skipped_cap == []
    assert len(r2.objects[key]) == 450


def test_failed_recopy_does_not_delete_the_preexisting_object() -> None:
    github, _payloads = _world([(11, 300, 7, "evidence", b"new-bytes")])
    r2 = FakeR2()
    key = f"{REPO}/android-build.yml/300/11-evidence.zip"
    r2.put_bytes(key, b"good-copy", metadata={"artifact_id": "11"})
    r2.corrupt_reads = True
    r2.puts.clear()
    r2.deletes.clear()
    run_archive(github, r2, _settings(delete_from_github=True), NOW)
    assert key not in r2.deletes
    assert key in r2.objects
    assert github.deleted == []


def _empty_clients() -> tuple[object, FakeR2]:
    github, _payloads = _world([])
    return github, FakeR2()
