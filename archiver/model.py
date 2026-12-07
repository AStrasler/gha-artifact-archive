"""Records shared by the GitHub client, the manifest, and the planner."""

from __future__ import annotations

from dataclasses import dataclass

from archiver.errors import ManifestError


@dataclass
class WorkflowRun:
    workflow: str
    run_number: int
    status: str = "completed"


@dataclass
class GitHubArtifact:
    repo: str
    artifact_id: int
    name: str
    size: int
    expired: bool
    digest: str | None
    created_at: str | None
    expires_at: str | None
    run_id: int
    workflow: str | None = None
    run_number: int | None = None


@dataclass
class Entry:
    repo: str
    workflow: str
    run_id: int
    run_number: int | None
    artifact_id: int
    name: str
    size: int
    github_digest: str | None
    r2_key: str
    verified: bool
    copied_at: str | None
    deleted_from_github: bool
    pruned_from_r2: bool
    reason: str | None
    sha256: str | None
    artifact_created_at: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo,
            "workflow": self.workflow,
            "run_id": self.run_id,
            "run_number": self.run_number,
            "artifact_id": self.artifact_id,
            "name": self.name,
            "size": self.size,
            "github_digest": self.github_digest,
            "r2_key": self.r2_key,
            "verified": self.verified,
            "copied_at": self.copied_at,
            "deleted_from_github": self.deleted_from_github,
            "pruned_from_r2": self.pruned_from_r2,
            "reason": self.reason,
            "sha256": self.sha256,
            "artifact_created_at": self.artifact_created_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> Entry:
        run_number = raw.get("run_number")
        return cls(
            repo=str(raw["repo"]),
            workflow=str(raw["workflow"]),
            run_id=int(raw["run_id"]),  # type: ignore[arg-type]
            run_number=None if run_number is None else int(run_number),  # type: ignore[arg-type]
            artifact_id=int(raw["artifact_id"]),  # type: ignore[arg-type]
            name=str(raw["name"]),
            size=int(raw["size"]),  # type: ignore[arg-type]
            github_digest=raw.get("github_digest"),  # type: ignore[arg-type]
            r2_key=str(raw["r2_key"]),
            verified=_require_bool(raw, "verified"),
            copied_at=raw.get("copied_at"),  # type: ignore[arg-type]
            deleted_from_github=_require_bool(raw, "deleted_from_github"),
            pruned_from_r2=_require_bool(raw, "pruned_from_r2"),
            reason=raw.get("reason"),  # type: ignore[arg-type]
            sha256=raw.get("sha256"),  # type: ignore[arg-type]
            artifact_created_at=raw.get("artifact_created_at"),  # type: ignore[arg-type]
        )


def _require_bool(raw: dict[str, object], field: str) -> bool:
    value = raw[field]
    if type(value) is not bool:
        raise ManifestError(
            f"index field {field} must be a boolean; refusing to continue"
        )
    return value


@dataclass(frozen=True)
class ObjectInfo:
    key: str
    size: int
