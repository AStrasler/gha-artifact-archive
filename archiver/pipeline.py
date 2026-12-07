"""Copy Actions artifacts to R2, verify them, then optionally delete the GitHub copy.

A GitHub artifact is deleted only after the zip is stored in R2, HeadObject
reports the same size, and a fresh download from R2 hashes to the same SHA-256.
Pruning an R2 object in the same run keeps the GitHub artifact, so a build is
never removed from both places at once.

GitHub access goes through the artifact client, which refuses releases, tags,
packages, and caches.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

from archiver.config import MAX_HARD_CAP_BYTES, Settings
from archiver.decide import plan_age_prune, plan_size_prune, version_rank
from archiver.errors import BucketUnavailable, ManifestError
from archiver.hashing import check_digest, sha256_hex
from archiver.keys import UnsafeName, object_key
from archiver.manifest import (
    ROOT_INDEX_KEY,
    format_time,
    is_index_key,
    load_entries,
    parse_time,
    repo_index_key,
    store_document,
)
from archiver.model import Entry, GitHubArtifact


@dataclass
class Report:
    copied: list[int] = field(default_factory=list)
    deleted: list[int] = field(default_factory=list)
    skipped_over_cap: list[int] = field(default_factory=list)
    skipped_budget: list[int] = field(default_factory=list)
    skipped_cap: list[int] = field(default_factory=list)
    skipped_verified: list[int] = field(default_factory=list)
    skipped_expired: list[int] = field(default_factory=list)
    orphans: list[str] = field(default_factory=list)
    mismatches: list[tuple[int, str]] = field(default_factory=list)
    pruned_age: list[str] = field(default_factory=list)
    pruned_size: list[str] = field(default_factory=list)
    still_over: bool = False
    occupied_bytes: int = 0
    errors: list[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def ok(self) -> bool:
        return not self.mismatches and not self.errors


def run_archive(github: object, r2: object, settings: Settings, now: datetime) -> Report:
    return _Run(github, r2, settings, now).execute()


class _Run:
    def __init__(self, github: object, r2: object, settings: Settings, now: datetime) -> None:
        self.github = github
        self.r2 = r2
        self.settings = settings
        self.now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        self.report = Report(dry_run=settings.dry_run)
        self.entries: list[Entry] = []
        self.listed_sizes: dict[str, int] = {}
        self.total = 0
        self.used: dict[str, int] = {}
        self.resolved: list[GitHubArtifact] = []
        self.copies_started = 0

    def execute(self) -> Report:
        if not self.settings.repos:
            self.report.errors.append("no source repositories configured")
            return self.report
        if self.settings.size_hard_cap_bytes > MAX_HARD_CAP_BYTES:
            self.settings.size_hard_cap_bytes = MAX_HARD_CAP_BYTES
        if (
            self.settings.retention_days < 0
            or self.settings.size_trigger_bytes < 0
            or self.settings.size_target_bytes < 0
            or self.settings.size_hard_cap_bytes < 0
            or self.settings.max_artifacts < 0
        ):
            self.report.errors.append("retention and size settings must be zero or positive")
            return self.report
        if not self._open_bucket():
            return self.report
        self._resolve_github()
        self._copy_pending()
        self._apply_size_prune()
        self._delete_verified_from_github()
        self.report.occupied_bytes = self.total
        if not self.settings.dry_run:
            self._persist()
        self._log_summary()
        return self.report

    def _open_bucket(self) -> bool:
        try:
            self.r2.head_bucket()  # type: ignore[attr-defined]
        except BucketUnavailable as error:
            self.report.errors.append(str(error))
            return False
        except Exception:
            self.report.errors.append("R2 bucket check failed")
            return False
        try:
            self.entries = load_entries(self.r2.get_json(ROOT_INDEX_KEY))  # type: ignore[attr-defined]
        except ManifestError as error:
            self.report.errors.append(str(error))
            return False
        except Exception:
            self.report.errors.append("index.json could not be read; refusing to continue")
            return False
        try:
            listed = self.r2.list_objects()  # type: ignore[attr-defined]
        except Exception:
            self.report.errors.append("could not list the R2 bucket; refusing to copy or delete")
            return False
        self.listed_sizes = {
            item.key: item.size for item in listed if not is_index_key(item.key)
        }
        self.total = sum(self.listed_sizes.values())
        known = {entry.r2_key for entry in self.entries}
        self.report.orphans = sorted(key for key in self.listed_sizes if key not in known)
        for key in self.report.orphans:
            print(f"archive: orphan {key} ({self.listed_sizes[key]} bytes); left in place")
        for entry in self.entries:
            self.used.setdefault(entry.r2_key, entry.artifact_id)
        self._reconcile_interrupted_prunes()
        self._apply_age_prune()
        self._apply_size_prune()
        return True

    def _reconcile_interrupted_prunes(self) -> None:
        """Finish an object delete that was marked in the manifest but did not complete."""
        if self.settings.dry_run:
            return
        for entry in self.entries:
            if not entry.pruned_from_r2 or entry.r2_key not in self.listed_sizes:
                continue
            try:
                self.r2.delete(entry.r2_key)  # type: ignore[attr-defined]
            except Exception:
                self.report.errors.append(f"could not finish pruning {entry.r2_key}")
                continue
            self.total -= self.listed_sizes.pop(entry.r2_key)

    def _stored(self) -> list[Entry]:
        return [
            entry
            for entry in self.entries
            if entry.verified and not entry.pruned_from_r2 and entry.r2_key in self.listed_sizes
        ]

    def _apply_age_prune(self) -> None:
        chosen = plan_age_prune(
            self._stored(),
            self.now,
            self.settings.retention_days,
        )
        reason = f"pruned_retention_{self.settings.retention_days}d"
        self._apply_prunes(chosen, reason, self.report.pruned_age)

    def _apply_size_prune(self) -> None:
        stored = self._stored()
        sizes = {entry.r2_key: self.listed_sizes[entry.r2_key] for entry in stored}
        plan = plan_size_prune(
            stored,
            total_bytes=self.total,
            sizes_by_key=sizes,
            trigger=self.settings.size_trigger_bytes,
            target=self.settings.size_target_bytes,
        )
        self._apply_prunes(plan.prune, "pruned_size_guard", self.report.pruned_size)
        self.report.still_over = plan.still_over

    def _apply_prunes(self, chosen: list[Entry], reason: str, bucket: list[str]) -> None:
        if not chosen:
            return
        for entry in chosen:
            entry.pruned_from_r2 = True
            entry.reason = reason
            if self.settings.dry_run:
                bucket.append(entry.r2_key)
                print(f"archive: prune {entry.r2_key} {reason}")
                if entry.r2_key in self.listed_sizes:
                    self.total -= self.listed_sizes.pop(entry.r2_key)
                continue
            # Record the decision before deleting the object. A crash in
            # between is finished by reconciliation on the next run.
            self._persist()
            try:
                self.r2.delete(entry.r2_key)  # type: ignore[attr-defined]
            except Exception:
                self.report.errors.append(f"could not delete pruned object {entry.r2_key}")
                continue
            bucket.append(entry.r2_key)
            print(f"archive: prune {entry.r2_key} {reason}")
            if entry.r2_key in self.listed_sizes:
                self.total -= self.listed_sizes.pop(entry.r2_key)
        if not self.settings.dry_run:
            self._persist()

    def _resolve_github(self) -> None:
        pending: list[GitHubArtifact] = []
        for repo in self.settings.repos:
            try:
                found = self.github.list_artifacts(repo)  # type: ignore[attr-defined]
            except Exception:
                self.report.errors.append(f"could not list artifacts for {repo}")
                continue
            for artifact in found:
                if _is_expired(artifact, self.now):
                    self.report.skipped_expired.append(artifact.artifact_id)
                    continue
                pending.append(artifact)
        runs: dict[tuple[str, int], object | None] = {}
        for artifact in pending:
            if artifact.run_id <= 0:
                self._mark_workflow_unknown(artifact)
                continue
            cache_key = (artifact.repo, artifact.run_id)
            if cache_key not in runs:
                try:
                    runs[cache_key] = self.github.get_workflow_run(artifact.repo, artifact.run_id)  # type: ignore[attr-defined]
                except Exception:
                    runs[cache_key] = None
            run = runs[cache_key]
            workflow = getattr(run, "workflow", None) if run is not None else None
            if not workflow:
                self._mark_workflow_unknown(artifact)
                continue
            artifact.workflow = workflow
            artifact.run_number = getattr(run, "run_number", None)
            self.resolved.append(artifact)
        self.resolved.sort(
            key=lambda item: version_rank(item.run_id, item.created_at, item.artifact_id),
            reverse=True,
        )

    def _copy_pending(self) -> None:
        for artifact in self.resolved:
            if self._budget_exhausted():
                print("archive: time budget reached; remaining artifacts wait for the next run")
                break
            try:
                self._copy_artifact(artifact)
            except Exception:
                self.report.errors.append(
                    f"{artifact.repo} artifact {artifact.artifact_id} failed; continuing"
                )

    def _copy_artifact(self, artifact: GitHubArtifact) -> None:
        existing = self._find(artifact)
        if existing is not None and existing.pruned_from_r2:
            print(f"archive: skip {artifact.artifact_id} pruned")
            return
        if (
            existing is not None
            and existing.verified
            and existing.r2_key in self.listed_sizes
        ):
            self.report.skipped_verified.append(artifact.artifact_id)
            return
        if (
            existing is not None
            and existing.verified
            and existing.deleted_from_github
            and existing.r2_key not in self.listed_sizes
        ):
            self.report.errors.append(
                f"verified object missing for {artifact.repo} artifact {artifact.artifact_id}"
            )
            return
        workflow = artifact.workflow or ""
        if not workflow:
            self._mark_workflow_unknown(artifact)
            return
        if workflow in self.settings.exclude_workflows:
            key = self._reserve_key(artifact, workflow) or ""
            self._skip(artifact, workflow, key, "skipped_excluded_workflow", None)
            return
        key = self._reserve_key(artifact, workflow)
        if key is None:
            return
        projected = self.total - self.listed_sizes.get(key, 0) + artifact.size
        if projected > self.settings.size_hard_cap_bytes:
            self._skip(artifact, workflow, key, "skipped_cap", self.report.skipped_cap)
            return
        if self._over_cap(artifact, workflow, projected):
            self._skip(artifact, workflow, key, "skipped_over_cap", self.report.skipped_over_cap)
            return
        if self.total > self.settings.size_target_bytes and not self._is_newest(artifact):
            self._skip(artifact, workflow, key, "skipped_budget", self.report.skipped_budget)
            return
        if self._foreign_key(key, artifact.artifact_id):
            self.report.errors.append(
                f"refusing to overwrite {key}; it belongs to a different artifact"
            )
            self._skip(artifact, workflow, key, "key_collision", None)
            return
        if self.settings.max_artifacts and self.copies_started >= self.settings.max_artifacts:
            return
        self.copies_started += 1
        if self.settings.dry_run:
            entry = self._entry(
                artifact,
                workflow,
                key,
                verified=True,
                reason="copied",
                copied_at=format_time(self.now),
            )
            self._upsert(entry)
            previous = self.listed_sizes.get(key, 0)
            self.listed_sizes[key] = artifact.size
            self.total += artifact.size - previous
            self.report.copied.append(artifact.artifact_id)
            print(f"archive: copy {artifact.repo} {artifact.artifact_id} {key}")
            return
        self._copy_one(artifact, workflow, key)

    def _reserve_key(self, artifact: GitHubArtifact, workflow: str) -> str | None:
        try:
            return object_key(
                artifact.repo,
                workflow,
                artifact.run_id,
                artifact.name,
                self.used,
                artifact.artifact_id,
            )
        except UnsafeName:
            self._upsert(
                self._entry(artifact, workflow, "", verified=False, reason="unsafe_name")
            )
            print(f"archive: skip {artifact.artifact_id} unsafe_name")
            if not self.settings.dry_run:
                self._persist()
            return None

    def _skip(
        self,
        artifact: GitHubArtifact,
        workflow: str,
        key: str,
        reason: str,
        bucket: list[int] | None,
    ) -> None:
        self._upsert(self._entry(artifact, workflow, key, verified=False, reason=reason))
        if bucket is not None:
            bucket.append(artifact.artifact_id)
        print(f"archive: skip {artifact.artifact_id} {reason}")
        if not self.settings.dry_run:
            self._persist()

    def _copy_one(self, artifact: GitHubArtifact, workflow: str, key: str) -> None:
        try:
            data = self.github.download_zip(artifact.repo, artifact.artifact_id)  # type: ignore[attr-defined]
        except Exception:
            self.report.errors.append(
                f"download failed for {artifact.repo} artifact {artifact.artifact_id}"
            )
            return
        if len(data) != artifact.size:
            self._record_mismatch(artifact, workflow, key, "github_size_mismatch", sha256_hex(data))
            return
        local_hex, digest_problem = check_digest(data, artifact.digest)
        if digest_problem:
            self._record_mismatch(artifact, workflow, key, digest_problem, local_hex)
            return
        payload_size = len(data)
        previous = self.listed_sizes.get(key, 0)
        created = key not in self.listed_sizes
        try:
            self.r2.put_bytes(  # type: ignore[attr-defined]
                key,
                data,
                metadata={"artifact_id": str(artifact.artifact_id)},
            )
        except Exception:
            self.report.errors.append(
                f"upload failed for {artifact.repo} artifact {artifact.artifact_id}"
            )
            return
        del data
        self.listed_sizes[key] = payload_size
        self.total += payload_size - previous
        try:
            remote_size = self.r2.head_size(key)  # type: ignore[attr-defined]
            remote = b""
            size_ok = remote_size == payload_size
            if size_ok:
                remote = self.r2.get_bytes(key)  # type: ignore[attr-defined]
        except Exception:
            self._rollback_upload(key, created=created)
            self._record_mismatch(artifact, workflow, key, "r2_size_mismatch", local_hex)
            return
        if not size_ok:
            self._rollback_upload(key, created=created)
            self._record_mismatch(artifact, workflow, key, "r2_size_mismatch", local_hex)
            return
        if sha256_hex(remote) != local_hex or len(remote) != payload_size:
            self._rollback_upload(key, created=created)
            self._record_mismatch(artifact, workflow, key, "r2_hash_mismatch", local_hex)
            return
        del remote
        self._upsert(
            self._entry(
                artifact,
                workflow,
                key,
                verified=True,
                reason="copied",
                sha256=local_hex,
                size=payload_size,
                copied_at=format_time(self.now),
            )
        )
        self.report.copied.append(artifact.artifact_id)
        print(f"archive: copy {artifact.repo} {artifact.artifact_id} {key}")
        if not self._persist():
            failed = self._find(artifact)
            if failed is not None:
                failed.verified = False
                failed.reason = "manifest_write_failed"
            self.report.copied.remove(artifact.artifact_id)

    def _delete_verified_from_github(self) -> None:
        if not self.settings.delete_from_github:
            return
        allowed = set(self.settings.repos)
        listed = {(item.repo, item.artifact_id): item for item in self.resolved}
        live = [
            entry
            for entry in self.entries
            if entry.repo in allowed
            and entry.verified
            and not entry.pruned_from_r2
            and not entry.deleted_from_github
            and entry.r2_key in self.listed_sizes
        ]
        live.sort(key=lambda entry: (entry.run_id, entry.artifact_id), reverse=True)
        for entry in live:
            current = listed.get((entry.repo, entry.artifact_id))
            if current is None or (current.digest or None) != (entry.github_digest or None):
                continue
            if not self._r2_hash_matches(entry):
                continue
            if not self._delete_allowed(entry):
                continue
            if self.settings.dry_run:
                self.report.deleted.append(entry.artifact_id)
                print(f"archive: delete {entry.repo} {entry.artifact_id}")
                continue
            try:
                self.github.delete_artifact(entry.repo, entry.artifact_id)  # type: ignore[attr-defined]
            except Exception:
                entry.reason = "delete_failed"
                self.report.errors.append(
                    f"GitHub delete failed for {entry.repo} artifact {entry.artifact_id}"
                )
                self._persist()
                continue
            entry.deleted_from_github = True
            entry.reason = "copied_and_deleted"
            self.report.deleted.append(entry.artifact_id)
            print(f"archive: delete {entry.repo} {entry.artifact_id}")
            self._persist()

    def _r2_hash_matches(self, entry: Entry) -> bool:
        """Re-read the object and compare it with the SHA-256 recorded at copy time.

        A dry-run plan for a copy that was not uploaded has no bytes to read.
        """
        if self.settings.dry_run and entry.sha256 is None:
            return True
        try:
            remote = self.r2.get_bytes(entry.r2_key)  # type: ignore[attr-defined]
        except Exception:
            self.report.errors.append(
                f"refusing to delete GitHub artifact {entry.artifact_id}; R2 read failed"
            )
            return False
        if not entry.sha256 or sha256_hex(remote) != entry.sha256:
            self.report.errors.append(
                f"refusing to delete GitHub artifact {entry.artifact_id}; R2 hash does not match"
            )
            return False
        return True

    def _over_cap(self, artifact: GitHubArtifact, workflow: str, projected: int) -> bool:
        if projected <= self.settings.size_trigger_bytes:
            return False
        mine = version_rank(artifact.run_id, artifact.created_at, artifact.artifact_id)
        for other in self.resolved:
            if (
                other.artifact_id != artifact.artifact_id
                and other.repo == artifact.repo
                and other.workflow == workflow
                and other.name == artifact.name
                and version_rank(other.run_id, other.created_at, other.artifact_id) > mine
            ):
                return True
        for entry in self._stored():
            if (
                entry.repo == artifact.repo
                and entry.workflow == workflow
                and entry.name == artifact.name
                and version_rank(entry.run_id, entry.artifact_created_at, entry.artifact_id) > mine
            ):
                return True
        return False

    def _is_newest(self, artifact: GitHubArtifact) -> bool:
        """True when no other build of this repo, workflow, and name is newer."""
        workflow = artifact.workflow or ""
        mine = version_rank(artifact.run_id, artifact.created_at, artifact.artifact_id)
        for other in self.resolved:
            if other.artifact_id == artifact.artifact_id:
                continue
            if other.repo != artifact.repo or other.workflow != workflow or other.name != artifact.name:
                continue
            if version_rank(other.run_id, other.created_at, other.artifact_id) > mine:
                return False
        for entry in self._stored():
            if entry.repo != artifact.repo or entry.workflow != workflow or entry.name != artifact.name:
                continue
            if version_rank(entry.run_id, entry.artifact_created_at, entry.artifact_id) > mine:
                return False
        return True

    def _delete_allowed(self, entry: Entry) -> bool:
        """Re-check the live run before removing a GitHub artifact.

        Excluded workflows stay on GitHub. A run that is not completed, or a
        status lookup that fails, is skipped rather than deleted.
        """
        if entry.workflow in self.settings.exclude_workflows:
            print(f"archive: keep {entry.artifact_id} excluded workflow {entry.workflow}")
            return False
        try:
            live = self.github.get_workflow_run(entry.repo, entry.run_id)  # type: ignore[attr-defined]
        except Exception:
            self.report.errors.append(
                f"refusing to delete GitHub artifact {entry.artifact_id}; workflow run lookup failed"
            )
            return False
        if live.workflow in self.settings.exclude_workflows:
            print(f"archive: keep {entry.artifact_id} excluded workflow {live.workflow}")
            return False
        if (live.status or "").lower() != "completed":
            print(f"archive: keep {entry.artifact_id} run status {live.status or 'unknown'}")
            return False
        return True

    def _budget_exhausted(self) -> bool:
        deadline = self.settings.deadline
        return deadline is not None and datetime.now(timezone.utc) >= deadline

    def _mark_workflow_unknown(self, artifact: GitHubArtifact) -> None:
        """Skip an artifact whose workflow file could not be read.

        An existing manifest row is left unchanged. A failed lookup is a run
        error, and other artifacts are still processed.
        """
        self.report.errors.append(
            f"workflow lookup failed for {artifact.repo} artifact {artifact.artifact_id}"
        )
        print(f"archive: skip {artifact.artifact_id} workflow_unknown")
        if self._find(artifact) is not None:
            return
        self._upsert(
            self._entry(
                artifact,
                "",
                "",
                verified=False,
                reason="workflow_unknown",
            )
        )
        if not self.settings.dry_run:
            self._persist()

    def _rollback_upload(self, key: str, *, created: bool) -> None:
        """Remove a bad upload only when this run created the key.

        A re-copy that fails verification must not delete the object that was
        already in the bucket.
        """
        if not created:
            return
        try:
            self.r2.delete(key)  # type: ignore[attr-defined]
        except Exception:
            self.report.errors.append(f"could not remove failed upload {key}")
            return
        if key in self.listed_sizes:
            self.total -= self.listed_sizes.pop(key)

    def _record_mismatch(
        self,
        artifact: GitHubArtifact,
        workflow: str,
        key: str,
        reason: str,
        digest: str,
    ) -> None:
        self._upsert(
            self._entry(
                artifact,
                workflow,
                key,
                verified=False,
                reason=reason,
                sha256=digest,
            )
        )
        self.report.mismatches.append((artifact.artifact_id, reason))
        if not self.settings.dry_run:
            self._persist()

    def _entry(
        self,
        artifact: GitHubArtifact,
        workflow: str,
        key: str,
        *,
        verified: bool,
        reason: str,
        sha256: str | None = None,
        size: int | None = None,
        copied_at: str | None = None,
    ) -> Entry:
        return Entry(
            repo=artifact.repo,
            workflow=workflow,
            run_id=artifact.run_id,
            run_number=artifact.run_number,
            artifact_id=artifact.artifact_id,
            name=artifact.name,
            size=artifact.size if size is None else size,
            github_digest=artifact.digest,
            r2_key=key,
            verified=verified,
            copied_at=copied_at,
            deleted_from_github=False,
            pruned_from_r2=False,
            reason=reason,
            sha256=sha256,
            artifact_created_at=artifact.created_at,
        )

    def _find(self, artifact: GitHubArtifact) -> Entry | None:
        for entry in self.entries:
            if entry.repo == artifact.repo and entry.artifact_id == artifact.artifact_id:
                return entry
        return None

    def _upsert(self, entry: Entry) -> None:
        for index, existing in enumerate(self.entries):
            if existing.repo == entry.repo and existing.artifact_id == entry.artifact_id:
                self.entries[index] = entry
                return
        self.entries.append(entry)

    def _foreign_key(self, key: str, artifact_id: int) -> bool:
        for entry in self.entries:
            if (
                entry.r2_key == key
                and entry.artifact_id != artifact_id
                and entry.verified
                and not entry.pruned_from_r2
            ):
                return True
        if key not in self.listed_sizes:
            return False
        for entry in self.entries:
            if entry.r2_key == key and entry.artifact_id == artifact_id:
                return False
        if self.settings.dry_run:
            return True
        try:
            metadata = self.r2.head_metadata(key)  # type: ignore[attr-defined]
        except Exception:
            return True
        owner = (metadata or {}).get("artifact_id")
        if owner is None:
            return True
        return str(owner) != str(artifact_id)

    def _persist(self) -> bool:
        if self.settings.dry_run:
            return True
        try:
            self._write_indexes()
        except Exception:
            self.report.errors.append("could not write the manifest; continuing")
            return False
        return True

    def _write_indexes(self) -> None:
        updated = format_time(self.now)
        last_run = {
            "copied": len(self.report.copied),
            "deleted": len(self.report.deleted),
            "skipped_over_cap": len(self.report.skipped_over_cap),
            "skipped_budget": len(self.report.skipped_budget),
            "skipped_cap": len(self.report.skipped_cap),
            "orphans": len(self.report.orphans),
            "skipped_expired": len(self.report.skipped_expired),
            "mismatches": len(self.report.mismatches),
            "pruned_age": len(self.report.pruned_age),
            "pruned_size": len(self.report.pruned_size),
            "still_over": self.report.still_over,
            "occupied_bytes": self.total,
            "delete_from_github": self.settings.delete_from_github,
            "dry_run": False,
        }
        root = store_document(self.entries, updated_at=updated, settings=self.settings, last_run=last_run)
        self.r2.put_json(ROOT_INDEX_KEY, root)  # type: ignore[attr-defined]
        grouped: dict[str, list[Entry]] = defaultdict(list)
        for entry in self.entries:
            grouped[entry.repo].append(entry)
        repos = list(self.settings.repos)
        for repo in grouped:
            if repo not in repos:
                repos.append(repo)
        for repo in repos:
            document = store_document(
                grouped.get(repo, []),
                updated_at=updated,
                settings=self.settings,
                last_run=last_run,
            )
            self.r2.put_json(repo_index_key(repo), document)  # type: ignore[attr-defined]

    def _log_summary(self) -> None:
        print(
            "archive: "
            f"copied={len(self.report.copied)} "
            f"deleted={len(self.report.deleted)} "
            f"skipped_verified={len(self.report.skipped_verified)} "
            f"skipped_expired={len(self.report.skipped_expired)} "
            f"skipped_over_cap={len(self.report.skipped_over_cap)} "
            f"skipped_budget={len(self.report.skipped_budget)} "
            f"skipped_cap={len(self.report.skipped_cap)} "
            f"orphans={len(self.report.orphans)} "
            f"mismatches={len(self.report.mismatches)} "
            f"pruned_age={len(self.report.pruned_age)} "
            f"pruned_size={len(self.report.pruned_size)} "
            f"still_over={str(self.report.still_over).lower()} "
            f"occupied_bytes={self.report.occupied_bytes} "
            f"dry_run={str(self.report.dry_run).lower()}"
        )
        for artifact_id, reason in self.report.mismatches:
            print(f"archive: mismatch artifact {artifact_id}: {reason}")
        for error in self.report.errors:
            print(f"archive: error: {error}")


def _is_expired(artifact: GitHubArtifact, now: datetime) -> bool:
    if artifact.expired:
        return True
    if not artifact.expires_at:
        return False
    try:
        return parse_time(artifact.expires_at) <= now
    except ValueError:
        return False
