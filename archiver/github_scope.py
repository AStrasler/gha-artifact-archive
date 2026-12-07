"""GitHub routes this archiver is allowed to call.

Authenticated requests go only to ``https://api.github.com`` and only to the
Actions artifacts API:

- ``GET /repos/{owner}/{repo}/actions/artifacts``
- ``GET /repos/{owner}/{repo}/actions/artifacts/{id}/zip``
- ``DELETE /repos/{owner}/{repo}/actions/artifacts/{id}``

The zip download follows GitHub's redirect without the token. That second
request must not be ``api.github.com`` or ``github.com``. Releases, release
assets, tags, packages, caches, and workflow-run URLs are refused. Signed
files published as GitHub Releases are not Actions artifacts.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from archiver.errors import GitHubError

# Matched against the path *after* ``/repos/{owner}/{repo}`` so a repository
# named ``tags-sync`` is not confused with the tags API.
FORBIDDEN_GITHUB_PATHS = (
    "/releases",
    "/tags",
    "/packages",
    "/actions/caches",
    "/git/refs",
    "/git/tags",
)

_LIST = re.compile(r"^/repos/[^/]+/[^/]+/actions/artifacts$")
_ZIP = re.compile(r"^/repos/[^/]+/[^/]+/actions/artifacts/\d+/zip$")
_DELETE = re.compile(r"^/repos/[^/]+/[^/]+/actions/artifacts/\d+$")
_GITHUB_HOSTS = {"api.github.com", "github.com", "www.github.com"}

_REFUSAL = (
    "refusing this GitHub request: only Actions artifacts are archived. "
    "Releases, release assets, tags, packages, and caches are never listed, "
    "downloaded, modified, or deleted."
)


def validate_github_request(method: str, url: str, *, authenticated: bool = False) -> None:
    """Raise ``GitHubError`` unless this request is allowed.

    The token is sent only to ``https://api.github.com`` artifact routes.
    A token-free GET may go to the signed blob host, and nowhere on GitHub.
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    scheme = (parsed.scheme or "").lower()
    path = parsed.path or "/"
    if authenticated:
        if scheme != "https" or host != "api.github.com":
            raise GitHubError(_REFUSAL)
        if _forbidden(path) or not _artifact_route(method, path):
            raise GitHubError(_REFUSAL)
        return
    if method != "GET" or host in _GITHUB_HOSTS or _forbidden(path):
        raise GitHubError(_REFUSAL)


def _artifact_route(method: str, path: str) -> bool:
    if method == "GET" and (_LIST.match(path) or _ZIP.match(path)):
        return True
    return method == "DELETE" and _DELETE.match(path) is not None


def _forbidden(path: str) -> bool:
    lowered = _after_repo(path).lower()
    return any(snippet in lowered for snippet in FORBIDDEN_GITHUB_PATHS)


def _after_repo(path: str) -> str:
    parts = path.split("/")
    if len(parts) >= 5 and parts[1] == "repos":
        return "/" + "/".join(parts[4:])
    return path
