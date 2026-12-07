"""GitHub routes this archiver is allowed to call.

The archive source is the Actions artifacts API only:

- ``GET /repos/{owner}/{repo}/actions/artifacts``
- ``GET /repos/{owner}/{repo}/actions/artifacts/{id}/zip``
- ``DELETE /repos/{owner}/{repo}/actions/artifacts/{id}``

One extra read, ``GET /repos/{owner}/{repo}/actions/runs/{run_id}``, supplies the
workflow file name and run number. The artifact payload does not include
either, and the object key needs both. That call does not download logs, jobs,
or artifacts.

Every other GitHub route is refused before a connection is opened. That
includes releases and release assets, tags, packages, and Actions caches.
Signed files published as GitHub Releases are not Actions artifacts.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from archiver.errors import GitHubError

# Path fragments that must never be requested. Kept in this module so the
# rest of the program cannot construct them by accident.
FORBIDDEN_GITHUB_PATHS = (
    "/releases",
    "/tags",
    "/packages",
    "/actions/caches",
    "/git/refs",
    "/git/tags",
)

_ARTIFACT = re.compile(r"^/repos/[^/]+/[^/]+/actions/artifacts(?:/\d+(?:/zip)?)?$")
_RUN_READ = re.compile(r"^/repos/[^/]+/[^/]+/actions/runs/\d+$")
_ARTIFACT_DELETE = re.compile(r"^/repos/[^/]+/[^/]+/actions/artifacts/\d+$")

_REFUSAL = (
    "refusing this GitHub request: only Actions artifacts are archived. "
    "Releases, release assets, tags, packages, and caches are never listed, "
    "downloaded, modified, or deleted."
)


def validate_github_request(method: str, url: str) -> None:
    """Raise ``GitHubError`` unless this request is an allowed artifact operation.

    A download redirect leaves ``/repos/...`` for a short-lived blob URL. That
    GET is allowed. A redirect back onto any other GitHub API route is not.
    """
    parsed = urlparse(url)
    path = parsed.path or "/"
    host = (parsed.hostname or "").lower()
    github_api = host == "api.github.com" or path.startswith("/repos/")
    if not github_api:
        if method != "GET":
            raise GitHubError(_REFUSAL)
        return
    lowered = path.lower()
    if any(snippet in lowered for snippet in FORBIDDEN_GITHUB_PATHS):
        raise GitHubError(_REFUSAL)
    if method == "GET" and (_ARTIFACT.match(path) or _RUN_READ.match(path)):
        return
    if method == "DELETE" and _ARTIFACT_DELETE.match(path):
        return
    raise GitHubError(_REFUSAL)
