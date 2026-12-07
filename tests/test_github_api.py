"""Artifact downloads, and the boundary that keeps releases untouched."""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from archiver.errors import GitHubError
from archiver.github_api import GitHubApi
from archiver.github_scope import FORBIDDEN_GITHUB_PATHS, validate_github_request


class _Response:
    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self.headers = headers
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class _Opener:
    def __init__(self, redirect: str) -> None:
        self.redirect = redirect
        self.seen: list[tuple[str, str | None]] = []

    def open(self, request: object, timeout: int = 120) -> _Response:
        del timeout
        url = request.full_url  # type: ignore[attr-defined]
        header = request.get_header("Authorization")  # type: ignore[attr-defined]
        self.seen.append((url, header))
        if url.endswith("/zip"):
            return _Response(302, {"Location": self.redirect}, b"")
        return _Response(200, {}, b"zip-bytes")


def test_download_strips_authorization_on_redirect() -> None:
    opener = _Opener("https://example-bucket.r2.cloudflarestorage.com/blob")
    client = GitHubApi("secret-token-value", opener=opener)
    payload = client.download_zip("AStrasler/WHOOP-Lens", 11)
    assert payload == b"zip-bytes"
    assert opener.seen[0][0].endswith("/actions/artifacts/11/zip")
    assert opener.seen[0][0].startswith("https://api.github.com/")
    assert opener.seen[0][1] == "Bearer secret-token-value"
    assert opener.seen[1][0] == "https://example-bucket.r2.cloudflarestorage.com/blob"
    assert opener.seen[1][1] is None


def test_default_opener_returns_a_redirect_instead_of_following_it() -> None:
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1/should-not-be-fetched")
            self.end_headers()

        def log_message(self, fmt: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        client = GitHubApi("secret-token-value")

        def allow(*_args: object, **_kwargs: object) -> None:
            return None

        import archiver.github_api as github_api

        original = github_api.validate_github_request
        github_api.validate_github_request = allow  # type: ignore[assignment]
        try:
            status, headers, _body = client._request(
                "GET",
                f"http://127.0.0.1:{port}/repos/AStrasler/WHOOP-Lens/actions/artifacts/11/zip",
                auth=True,
            )
        finally:
            github_api.validate_github_request = original  # type: ignore[assignment]
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    assert status == 302
    assert headers.get("Location") == "http://127.0.0.1/should-not-be-fetched"
    assert seen == ["/repos/AStrasler/WHOOP-Lens/actions/artifacts/11/zip"]


def test_server_error_ignores_rate_limit_reset() -> None:
    client = GitHubApi("secret-token-value", sleeper=lambda _seconds: None)
    headers = {"X-RateLimit-Reset": str(int(time.time()) + 10_000), "X-RateLimit-Remaining": "0"}
    assert client._retry_delay(headers, 0, 502) == 1.0
    assert client._retry_delay(headers, 0, 429) > 1.0


def test_token_is_not_sent_to_another_host() -> None:
    opener = _Opener("https://example-bucket.r2.cloudflarestorage.com/blob")
    client = GitHubApi("secret-token-value", base_url="http://127.0.0.1:9", opener=opener)
    with pytest.raises(GitHubError):
        client.download_zip("AStrasler/WHOOP-Lens", 11)
    assert opener.seen == []


def test_release_tag_package_and_cache_routes_are_refused() -> None:
    repo = "https://api.github.com/repos/AStrasler/WHOOP-Lens"
    forbidden = [
        ("GET", f"{repo}/releases"),
        ("GET", f"{repo}/releases/latest"),
        ("GET", f"{repo}/releases/assets/42"),
        ("DELETE", f"{repo}/releases/42"),
        ("DELETE", f"{repo}/releases/assets/42"),
        ("GET", f"{repo}/tags"),
        ("DELETE", f"{repo}/git/refs/tags/v1.2.3"),
        ("GET", f"{repo}/packages"),
        ("GET", "https://api.github.com/orgs/AStrasler/packages"),
        ("GET", f"{repo}/actions/caches"),
        ("DELETE", f"{repo}/actions/caches/9"),
        ("POST", f"{repo}/actions/artifacts"),
        ("GET", f"{repo}/actions/runs/9/logs"),
        ("DELETE", f"{repo}/actions/runs/9"),
    ]
    forbidden.append(("GET", f"{repo}/actions/artifacts/11"))
    forbidden.append(("GET", f"{repo}/actions/runs/not-a-number"))
    forbidden.append(("GET", "https://codeload.github.com/AStrasler/WHOOP-Lens/legacy.tar.gz/refs/heads/main"))
    forbidden.append(("GET", "https://github.com/AStrasler/WHOOP-Lens/releases/download/v1/app.apk"))
    for method, url in forbidden:
        with pytest.raises(GitHubError, match="Releases, release assets, tags, packages, and caches"):
            validate_github_request(method, url, authenticated=True)

    allowed = [
        ("GET", f"{repo}/actions/artifacts"),
        ("GET", f"{repo}/actions/artifacts/11/zip"),
        ("DELETE", f"{repo}/actions/artifacts/11"),
        ("GET", "https://api.github.com/repos/tags-sync/app/actions/artifacts"),
        ("GET", f"{repo}/actions/runs/43819692657"),
    ]
    for method, url in allowed:
        validate_github_request(method, url, authenticated=True)
    blob = "https://example-bucket.r2.cloudflarestorage.com/blob"
    with pytest.raises(GitHubError):
        validate_github_request("GET", blob, authenticated=False)
    validate_github_request("GET", blob, authenticated=False, artifact_zip_redirect=True)
    with pytest.raises(GitHubError):
        validate_github_request(
            "GET",
            "https://codeload.github.com/AStrasler/WHOOP-Lens/zipball/main",
            authenticated=False,
            artifact_zip_redirect=True,
        )


def test_a_redirect_into_release_assets_is_not_followed() -> None:
    opener = _Opener("https://github.com/AStrasler/WHOOP-Lens/releases/download/v1/app.apk")
    client = GitHubApi("secret-token-value", opener=opener)
    with pytest.raises(GitHubError):
        client.download_zip("AStrasler/WHOOP-Lens", 11)
    assert len(opener.seen) == 1
    assert opener.seen[0][0].endswith("/actions/artifacts/11/zip")
    assert all("/releases" not in url for url, _header in opener.seen)


def test_archiver_sources_do_not_build_release_tag_package_or_cache_urls() -> None:
    root = Path(__file__).resolve().parents[1] / "archiver"
    offenders: list[str] = []
    for path in root.rglob("*.py"):
        if path.name == "github_scope.py":
            continue
        text = path.read_text(encoding="utf-8")
        for snippet in FORBIDDEN_GITHUB_PATHS:
            if snippet in text:
                offenders.append(f"{path.name} contains {snippet}")
    assert offenders == []
