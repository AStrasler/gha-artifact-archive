"""In-memory GitHub and R2 stand-ins for the archive tests."""

from __future__ import annotations

import json

from archiver.model import GitHubArtifact, ObjectInfo, WorkflowRun
from archiver.r2_api import BucketUnavailable, R2NotFound


class FakeGitHub:
    def __init__(
        self,
        artifacts: list[GitHubArtifact],
        payloads: dict[int, bytes],
        runs: dict[tuple[str, int], WorkflowRun],
    ) -> None:
        self.artifacts = artifacts
        self.payloads = payloads
        self.runs = runs
        self.deleted: list[int] = []
        self.downloads: list[int] = []
        self.listed: list[str] = []
        self.run_lookups: list[tuple[str, int]] = []
        self.fail_run_after: int | None = None

    def list_artifacts(self, repo: str) -> list[GitHubArtifact]:
        self.listed.append(repo)
        return [artifact for artifact in self.artifacts if artifact.repo == repo]

    def get_workflow_run(self, repo: str, run_id: int) -> WorkflowRun:
        self.run_lookups.append((repo, run_id))
        if self.fail_run_after is not None and len(self.run_lookups) > self.fail_run_after:
            raise RuntimeError("lookup failed")
        return self.runs[(repo, run_id)]

    def download_zip(self, repo: str, artifact_id: int) -> bytes:
        self.downloads.append(artifact_id)
        return self.payloads[artifact_id]

    def delete_artifact(self, repo: str, artifact_id: int) -> None:
        self.deleted.append(artifact_id)
        self.artifacts = [
            artifact
            for artifact in self.artifacts
            if not (artifact.repo == repo and artifact.artifact_id == artifact_id)
        ]


class FakeR2:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.metadata: dict[str, dict[str, str]] = {}
        self.head_extra = 0
        self.corrupt_reads = False
        self.bucket_ok = True
        self.fail_json = False
        self.fail_deletes: set[str] = set()
        self.puts: list[str] = []
        self.deletes: list[str] = []

    def head_bucket(self) -> None:
        if not self.bucket_ok:
            raise BucketUnavailable(
                "R2 bucket is missing or the R2 credentials were rejected"
            )

    def get_json(self, key: str) -> dict | None:
        raw = self.objects.get(key)
        if raw is None:
            return None
        return json.loads(raw)

    def put_json(self, key: str, payload: dict) -> None:
        if self.fail_json:
            raise RuntimeError("manifest write failed")
        self.objects[key] = (json.dumps(payload, indent=2) + "\n").encode()

    def put_bytes(self, key: str, data: bytes, metadata: dict[str, str] | None = None) -> None:
        self.puts.append(key)
        self.objects[key] = data
        self.metadata.pop(key, None)
        if metadata:
            self.metadata[key] = {str(name).lower(): str(value) for name, value in metadata.items()}

    def get_bytes(self, key: str) -> bytes:
        if key not in self.objects:
            raise R2NotFound(key)
        data = self.objects[key]
        if self.corrupt_reads:
            return data + b"!"
        return data

    def head_size(self, key: str) -> int:
        if key not in self.objects:
            raise R2NotFound(key)
        return len(self.objects[key]) + self.head_extra

    def head_metadata(self, key: str) -> dict[str, str]:
        if key not in self.objects:
            raise R2NotFound(key)
        return dict(self.metadata.get(key, {}))

    def delete(self, key: str) -> None:
        self.deletes.append(key)
        if key in self.fail_deletes:
            raise RuntimeError("delete failed")
        self.objects.pop(key, None)
        self.metadata.pop(key, None)

    def list_objects(self) -> list[ObjectInfo]:
        return [ObjectInfo(key, len(data)) for key, data in sorted(self.objects.items())]
