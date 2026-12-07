"""R2 object keys. The artifact id is part of every key so names cannot collide."""

from __future__ import annotations

import re

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


class UnsafeName(ValueError):
    """An artifact or workflow name cannot be turned into a safe object key."""


def workflow_name(path: str) -> str:
    """Use the workflow file name from a run's path, keeping `.yml` intact."""
    prefix = ".github/workflows/"
    relative = path[len(prefix) :] if path.startswith(prefix) else path.rsplit("/", 1)[-1]
    return _component(relative.replace("/", "__"), label="workflow")


def object_key(
    repo: str,
    workflow: str,
    run_id: int,
    name: str,
    used: dict[str, int],
    artifact_id: int,
) -> str:
    """Build `<repo>/<workflow>/<run_id>/<artifact_id>-<sanitized_name>.zip`.

    The artifact id is always in the key. `used` maps a key to the artifact
    that owns it; a second artifact that lands on the same key is refused.
    """
    owner, separator, repo_name = repo.partition("/")
    if not separator or "/" in repo_name or not owner or not repo_name:
        raise UnsafeName(f"unsafe repo: {repo!r}")
    safe_repo = f"{_component(owner, label='owner')}/{_component(repo_name, label='repo')}"
    safe_workflow = _component(workflow, label="workflow")
    safe_name = _component(name, label="artifact name")
    key = f"{safe_repo}/{safe_workflow}/{int(run_id)}/{int(artifact_id)}-{safe_name}.zip"
    owner_id = used.get(key)
    if owner_id is not None and owner_id != int(artifact_id):
        raise UnsafeName(f"key {key} is already owned by artifact {owner_id}")
    used[key] = int(artifact_id)
    return key


def _component(value: str, *, label: str) -> str:
    if ".." in value or not value.strip():
        raise UnsafeName(f"unsafe {label}: {value!r}")
    cleaned = _SAFE.sub("_", value.strip()).strip("._")
    if not cleaned or cleaned in {".", ".."}:
        raise UnsafeName(f"unsafe {label}: {value!r}")
    return cleaned
