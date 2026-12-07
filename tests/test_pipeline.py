"""Verify-then-delete and both prune rules against mocked GitHub and R2."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from archiver.config import Settings
from archiver.manifest import REQUIRED_ENTRY_FIELDS, load_entries, store_document
from archiver.model import Entry, GitHubArtifact, WorkflowRun
from archiver.pipeline import run_archive
from tests.fakes import FakeGitHub, FakeR2

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
REPO = "AStrasler/WHOOP-Lens"
WORKFLOW = "android-build.yml"


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "repos": [REPO],
        "delete_from_github": False,
        "dry_run": False,
        "max_artifacts": 0,
        "retention_days": 120,
        "size_trigger_bytes": 10_000,
        "size_target_bytes": 8_000,
        "deadline": None,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def _world(
    specs: list[tuple[int, int, int, str, bytes]],
    *,
    digest: str | None | bool = True,
    expired_ids: set[int] | None = None,
    workflows: dict[int, str] | None = None,
) -> tuple[FakeGitHub, dict[int, bytes]]:
    """specs are (artifact_id, run_id, run_number, name, payload)."""
    expired_ids = expired_ids or set()
    workflows = workflows or {}
    artifacts: list[GitHubArtifact] = []
    payloads: dict[int, bytes] = {}
    runs: dict[tuple[str, int], WorkflowRun] = {}
    for artifact_id, run_id, run_number, name, payload in specs:
        if digest is True:
            github_digest: str | None = "sha256:" + hashlib.sha256(payload).hexdigest()
        else:
            github_digest = digest
        artifacts.append(
            GitHubArtifact(
                repo=REPO,
                artifact_id=artifact_id,
                name=name,
                size=len(payload),
                expired=artifact_id in expired_ids,
                digest=github_digest,
                created_at="2026-11-16T06:53:45Z",
                expires_at="2027-02-14T06:51:46Z",
                run_id=run_id,
                workflow=workflows.get(run_id, WORKFLOW),
                run_number=run_number,
            )
        )
        payloads[artifact_id] = payload
        runs[(REPO, run_id)] = WorkflowRun(
            workflow=workflows.get(run_id, WORKFLOW),
            run_number=run_number,
        )
    return FakeGitHub(artifacts, payloads, runs), payloads


def _index_entries(r2: FakeR2) -> list[dict]:
    document = r2.get_json("index.json")
    assert document is not None
    return document["entries"]


def _entry(r2: FakeR2, artifact_id: int) -> dict:
    matches = [entry for entry in _index_entries(r2) if entry["artifact_id"] == artifact_id]
    assert len(matches) == 1
    return matches[0]


def test_verify_then_delete_removes_github_only_after_r2_round_trip() -> None:
    payload = b"apk-bytes-that-must-round-trip"
    github, _payloads = _world([(11, 300, 7, "app-debug", payload)])
    r2 = FakeR2()

    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)

    key = f"{REPO}/{WORKFLOW}/300/11-app-debug.zip"
    assert github.downloads == [11]
    assert r2.puts == [key]
    assert github.deleted == [11]
    assert r2.objects[key] == payload
    stored = _entry(r2, 11)
    assert stored["verified"] is True
    assert stored["deleted_from_github"] is True
    assert stored["pruned_from_r2"] is False
    assert stored["reason"] == "copied_and_deleted"
    assert stored["github_digest"] == "sha256:" + hashlib.sha256(payload).hexdigest()
    assert stored["r2_key"] == key
    assert stored["size"] == len(payload)
    for field in REQUIRED_ENTRY_FIELDS:
        assert field in stored
    repo_index = r2.get_json(f"{REPO}/index.json")
    assert repo_index is not None
    assert [entry["artifact_id"] for entry in repo_index["entries"]] == [11]
    assert report.ok
    assert report.copied == [11]
    assert report.deleted == [11]


def test_copy_without_delete_keeps_the_github_artifact() -> None:
    payload = b"evidence-zip"
    github, _payloads = _world([(11, 300, 7, "evidence", payload)])
    r2 = FakeR2()

    run_archive(github, r2, _settings(delete_from_github=False), NOW)

    assert github.deleted == []
    stored = _entry(r2, 11)
    assert stored["verified"] is True
    assert stored["deleted_from_github"] is False
    assert stored["reason"] == "copied"
    assert r2.objects[stored["r2_key"]] == payload


def test_digest_mismatch_keeps_github_and_does_not_keep_an_r2_object() -> None:
    payload = b"real-zip"
    github, _payloads = _world(
        [(11, 300, 7, "evidence", payload)],
        digest="sha256:" + "0" * 64,
    )
    r2 = FakeR2()

    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)

    assert github.deleted == []
    assert all(not key.endswith(".zip") or key.endswith("index.json") for key in r2.objects)
    assert r2.deletes == []
    stored = _entry(r2, 11)
    assert stored["verified"] is False
    assert stored["deleted_from_github"] is False
    assert stored["reason"] == "github_digest_mismatch"
    assert report.ok is False


def test_missing_digest_falls_back_to_the_local_hash_and_still_round_trips() -> None:
    payload = b"no-digest-from-github"
    github, _payloads = _world([(11, 300, 7, "evidence", payload)], digest=None)
    r2 = FakeR2()

    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)

    stored = _entry(r2, 11)
    assert stored["verified"] is True
    assert stored["github_digest"] is None
    assert stored["sha256"] == hashlib.sha256(payload).hexdigest()
    assert github.deleted == [11]
    assert report.ok


def test_head_size_mismatch_deletes_the_bad_upload_and_keeps_github() -> None:
    payload = b"size-check"
    github, _payloads = _world([(11, 300, 7, "evidence", payload)])
    r2 = FakeR2()
    r2.head_extra = 5

    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)

    assert github.deleted == []
    assert not any(key.endswith("evidence.zip") for key in r2.objects)
    assert r2.deletes
    assert _entry(r2, 11)["reason"] == "r2_size_mismatch"
    assert report.ok is False


def test_r2_rehash_mismatch_deletes_the_bad_upload_and_keeps_github() -> None:
    payload = b"rehash-me"
    github, _payloads = _world([(11, 300, 7, "evidence", payload)])
    r2 = FakeR2()
    r2.corrupt_reads = True

    run_archive(github, r2, _settings(delete_from_github=True), NOW)

    assert github.deleted == []
    assert not any(key.endswith("evidence.zip") for key in r2.objects)
    assert _entry(r2, 11)["reason"] == "r2_hash_mismatch"


def test_already_verified_object_is_not_downloaded_again() -> None:
    payload = b"already-there"
    github, _payloads = _world([(11, 300, 7, "evidence", payload)])
    r2 = FakeR2()
    run_archive(github, r2, _settings(delete_from_github=False), NOW)
    github.downloads.clear()
    r2.puts.clear()

    run_archive(github, r2, _settings(delete_from_github=False), NOW)

    assert github.downloads == []
    assert r2.puts == []
    assert github.deleted == []


def test_enabling_deletes_later_removes_verified_objects_without_redownload() -> None:
    payload = b"review-then-delete"
    github, _payloads = _world([(11, 300, 7, "evidence", payload)])
    r2 = FakeR2()
    run_archive(github, r2, _settings(delete_from_github=False), NOW)
    github.downloads.clear()

    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)

    assert github.downloads == []
    assert github.deleted == [11]
    assert _entry(r2, 11)["deleted_from_github"] is True
    assert _entry(r2, 11)["reason"] == "copied_and_deleted"
    assert report.deleted == [11]


def test_expired_artifacts_are_skipped() -> None:
    payload = b"expired"
    github, _payloads = _world([(11, 300, 7, "evidence", payload)], expired_ids={11})
    r2 = FakeR2()

    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)

    assert github.downloads == []
    assert github.deleted == []
    assert _index_entries(r2) == []
    repo_index = r2.get_json(f"{REPO}/index.json")
    assert repo_index is not None
    assert repo_index["entries"] == []
    assert report.skipped_expired == [11]


def test_older_artifact_that_would_exceed_the_cap_is_skipped_and_kept_on_github() -> None:
    newest = b"N" * 400
    middle = b"M" * 400
    oldest = b"O" * 400
    github, _payloads = _world(
        [
            (1, 100, 1, "evidence", oldest),
            (2, 200, 2, "evidence", middle),
            (3, 300, 3, "evidence", newest),
        ]
    )
    r2 = FakeR2()

    report = run_archive(
        github,
        r2,
        _settings(delete_from_github=True, size_trigger_bytes=900, size_target_bytes=700),
        NOW,
    )

    assert report.copied == [3, 2]
    assert report.skipped_over_cap == [1]
    assert set(github.deleted) == {3, 2}
    assert 1 not in github.deleted
    skipped = _entry(r2, 1)
    assert skipped["verified"] is False
    assert skipped["deleted_from_github"] is False
    assert skipped["pruned_from_r2"] is False
    assert skipped["reason"] == "skipped_over_cap"
    assert f"{REPO}/{WORKFLOW}/100/1-evidence.zip" not in r2.objects


def test_latest_build_is_still_copied_when_an_older_one_is_skipped() -> None:
    github, _payloads = _world(
        [
            (1, 100, 1, "evidence", b"O" * 800),
            (2, 200, 2, "evidence", b"N" * 200),
        ]
    )
    r2 = FakeR2()

    report = run_archive(
        github,
        r2,
        _settings(size_trigger_bytes=500, size_target_bytes=400),
        NOW,
    )

    assert report.copied == [2]
    assert report.skipped_over_cap == [1]
    assert _entry(r2, 2)["verified"] is True
    assert github.deleted == []


def test_age_prune_deletes_old_r2_objects_only_when_a_newer_one_exists() -> None:
    old_payload = b"old-build"
    new_payload = b"new-build"
    github, payloads = _world(
        [
            (1, 100, 1, "evidence", old_payload),
            (2, 200, 2, "evidence", new_payload),
        ]
    )
    r2 = FakeR2()
    settings = _settings(delete_from_github=False)
    entries = [
        _stored(1, 100, 1, "evidence", old_payload, copied_at=NOW - timedelta(days=200)),
        _stored(2, 200, 2, "evidence", new_payload, copied_at=NOW - timedelta(days=1)),
    ]
    _seed(r2, entries, payloads, settings)

    report = run_archive(github, r2, settings, NOW)

    old_key = entries[0].r2_key
    new_key = entries[1].r2_key
    assert old_key not in r2.objects
    assert r2.objects[new_key] == new_payload
    assert report.pruned_age == [old_key]
    aged = _entry(r2, 1)
    assert aged["pruned_from_r2"] is True
    assert aged["reason"] == "pruned_retention_120d"
    assert aged["deleted_from_github"] is False
    assert github.deleted == []
    kept = _entry(r2, 2)
    assert kept["pruned_from_r2"] is False


def test_size_prune_drops_oldest_non_latest_until_target_and_stops_on_latests() -> None:
    # Two older evidence builds can go. The newest evidence build, and the only
    # apk build, stay even though together they remain over the target.
    big = b"B" * 900
    old = b"O" * 200
    mid = b"M" * 200
    newest = b"N" * 200
    github, payloads = _world(
        [
            (1, 100, 1, "evidence", old),
            (2, 200, 2, "evidence", mid),
            (3, 300, 3, "evidence", newest),
            (4, 300, 3, "apk", big),
        ]
    )
    settings = _settings(
        delete_from_github=True,
        size_trigger_bytes=1_000,
        size_target_bytes=800,
    )
    entries = [
        _stored(1, 100, 1, "evidence", old, copied_at=NOW - timedelta(days=3)),
        _stored(2, 200, 2, "evidence", mid, copied_at=NOW - timedelta(days=2)),
        _stored(3, 300, 3, "evidence", newest, copied_at=NOW - timedelta(days=1)),
        _stored(4, 300, 3, "apk", big, copied_at=NOW - timedelta(days=1)),
    ]
    r2 = FakeR2()
    _seed(r2, entries, payloads, settings)

    report = run_archive(github, r2, settings, NOW)

    assert entries[0].r2_key not in r2.objects
    assert entries[1].r2_key not in r2.objects
    assert r2.objects[entries[2].r2_key] == newest
    assert r2.objects[entries[3].r2_key] == big
    assert report.pruned_size == [entries[0].r2_key, entries[1].r2_key]
    assert _entry(r2, 1)["reason"] == "pruned_size_guard"
    assert _entry(r2, 2)["reason"] == "pruned_size_guard"
    assert _entry(r2, 3)["pruned_from_r2"] is False
    assert _entry(r2, 4)["pruned_from_r2"] is False
    # Pruned objects no longer exist in R2, so their GitHub copies stay.
    # Latest builds are still in R2 and can be deleted.
    assert set(github.deleted) == {3, 4}
    assert report.still_over is True
    assert report.occupied_bytes == len(newest) + len(big)


def test_size_prune_does_not_delete_the_github_copy_of_an_object_it_just_removed() -> None:
    previous = b"P" * 400
    newest = b"N" * 400
    github, payloads = _world(
        [
            (1, 100, 1, "evidence", previous),
            (2, 200, 2, "evidence", newest),
        ]
    )
    settings = _settings(
        delete_from_github=True,
        size_trigger_bytes=500,
        size_target_bytes=400,
    )
    # Only the previous build is in R2. Copying the newer one pushes the bucket
    # over the trigger, so the previous object is pruned afterward.
    seeded = [_stored(1, 100, 1, "evidence", previous, copied_at=NOW - timedelta(days=2))]
    r2 = FakeR2()
    _seed(r2, seeded, payloads, settings)

    report = run_archive(github, r2, settings, NOW)

    assert report.copied == [2]
    assert seeded[0].r2_key not in r2.objects
    assert report.pruned_size == [seeded[0].r2_key]
    assert 1 not in github.deleted
    assert github.deleted == [2]
    assert _entry(r2, 1)["deleted_from_github"] is False
    assert _entry(r2, 1)["pruned_from_r2"] is True


def test_dry_run_plans_without_uploading_pruning_or_deleting() -> None:
    old_payload = b"old"
    new_payload = b"new"
    fresh_payload = b"fresh"
    github, payloads = _world(
        [
            (1, 100, 1, "evidence", old_payload),
            (2, 200, 2, "evidence", new_payload),
            (3, 300, 3, "evidence", fresh_payload),
        ]
    )
    settings = _settings(delete_from_github=True, dry_run=True)
    seeded = [
        _stored(1, 100, 1, "evidence", old_payload, copied_at=NOW - timedelta(days=200)),
        _stored(2, 200, 2, "evidence", new_payload, copied_at=NOW - timedelta(days=1)),
    ]
    r2 = FakeR2()
    _seed(r2, seeded, payloads, settings)
    before = dict(r2.objects)

    report = run_archive(github, r2, settings, NOW)

    assert r2.objects == before
    assert r2.puts == []
    assert r2.deletes == []
    assert github.downloads == []
    assert github.deleted == []
    assert report.pruned_age == [seeded[0].r2_key]
    assert report.copied == [3]
    assert set(report.deleted) == {2, 3}
    assert report.dry_run is True


def test_missing_bucket_fails_before_any_delete() -> None:
    payload = b"untouched"
    github, _payloads = _world([(11, 300, 7, "evidence", payload)])
    r2 = FakeR2()
    r2.bucket_ok = False

    report = run_archive(github, r2, _settings(delete_from_github=True), NOW)

    assert report.ok is False
    assert github.deleted == []
    assert github.downloads == []
    assert r2.objects == {}
    assert any("R2 bucket is missing" in error for error in report.errors)


def test_finished_prune_is_reconciled_when_the_object_delete_was_interrupted() -> None:
    payload = b"ghost"
    github, payloads = _world([(1, 100, 1, "evidence", payload)])
    entry = _stored(1, 100, 1, "evidence", payload, copied_at=NOW - timedelta(days=1))
    entry.pruned_from_r2 = True
    entry.reason = "pruned_size_guard"
    r2 = FakeR2()
    _seed(r2, [entry], payloads, _settings())
    r2.put_bytes(entry.r2_key, payload)
    r2.puts.clear()

    run_archive(github, r2, _settings(delete_from_github=True), NOW)

    assert entry.r2_key not in r2.objects
    assert github.deleted == []


def _stored(
    artifact_id: int,
    run_id: int,
    run_number: int,
    name: str,
    payload: bytes,
    *,
    copied_at: datetime,
) -> Entry:
    return Entry(
        repo=REPO,
        workflow=WORKFLOW,
        run_id=run_id,
        run_number=run_number,
        artifact_id=artifact_id,
        name=name,
        size=len(payload),
        github_digest="sha256:" + hashlib.sha256(payload).hexdigest(),
        r2_key=f"{REPO}/{WORKFLOW}/{run_id}/{artifact_id}-{name}.zip",
        verified=True,
        copied_at=copied_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        deleted_from_github=False,
        pruned_from_r2=False,
        reason="copied",
        sha256=hashlib.sha256(payload).hexdigest(),
        artifact_created_at="2026-11-16T06:53:45Z",
    )


def _seed(r2: FakeR2, entries: list[Entry], payloads: dict[int, bytes], settings: Settings) -> None:
    r2.put_json(
        "index.json",
        store_document(entries, updated_at="2026-12-01T00:00:00Z", settings=settings, last_run=None),
    )
    for entry in entries:
        if not entry.pruned_from_r2:
            r2.put_bytes(entry.r2_key, payloads[entry.artifact_id])
    # Seeding the manifest uses put_bytes; tests that assert puts should ignore these.
    r2.puts.clear()
    r2.deletes.clear()


def test_loaded_manifest_preserves_required_fields() -> None:
    payload = b"round"
    entry = _stored(11, 300, 7, "evidence", payload, copied_at=NOW)
    document = store_document([entry], updated_at="2026-12-07T00:00:00Z", settings=_settings(), last_run=None)
    loaded = load_entries(document)
    raw = loaded[0].to_dict()
    for field in REQUIRED_ENTRY_FIELDS:
        assert raw[field] == entry.to_dict()[field]
