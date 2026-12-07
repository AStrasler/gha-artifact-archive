"""R2 object keys. The repo keeps its owner/name slash; nothing else may add one."""

from __future__ import annotations

import re

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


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
    artifact_id: int | None = None,
) -> str:
    """Build `<repo>/<workflow>/<run_id>/<artifact_name>.zip`.

    A second artifact with the same name in one run gets `-<artifact_id>` so
    the first object is not overwritten.
    """
    owner, separator, repo_name = repo.partition("/")
    if not separator or "/" in repo_name:
        raise ValueError(f"unsafe repo: {repo!r}")
    safe_repo = f"{_component(owner, label='owner')}/{_component(repo_name, label='repo')}"
    safe_workflow = _component(workflow, label="workflow")
    safe_name = _component(name, label="artifact name")
    key = f"{safe_repo}/{safe_workflow}/{int(run_id)}/{safe_name}.zip"
    owner_id = used.get(key)
    if artifact_id is not None and owner_id is not None and owner_id != artifact_id:
        key = f"{safe_repo}/{safe_workflow}/{int(run_id)}/{safe_name}-{int(artifact_id)}.zip"
    if artifact_id is not None:
        used[key] = artifact_id
    return key


def _component(value: str, *, label: str) -> str:
    if ".." in value or not value.strip():
        raise ValueError(f"unsafe {label}: {value!r}")
    cleaned = _SAFE.sub("_", value.strip()).strip("._")
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError(f"unsafe {label}: {value!r}")
    return cleaned
