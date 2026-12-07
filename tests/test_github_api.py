"""Artifact downloads, and the boundary that keeps releases untouched."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from archiver.errors import GitHubError
from archiver.github_api import GitHubApi
from archiver.github_scope import FORBIDDEN_GITHUB_PATHS, validate_github_request


def test_download_strips_authorization_on_redirect() -> None:
    seen: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path.endswith("/zip"):
                host, port = self.server.server_address[:2]
                self.send_response(302)
                self.send_header("Location", f"http://{host}:{port}/blob")
                self.end_headers()
                return
            body = b"zip-bytes"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        client = GitHubApi("secret-token-value", base_url=f"http://127.0.0.1:{port}")
        payload = client.download_zip("AStrasler/WHOOP-Lens", 11)
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    assert payload == b"zip-bytes"
    assert seen[0][0].endswith("/actions/artifacts/11/zip")
    assert seen[0][1] == "Bearer secret-token-value"
    assert seen[1][0] == "/blob"
    assert seen[1][1] is None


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
    for method, url in forbidden:
        with pytest.raises(GitHubError, match="Releases, release assets, tags, packages, and caches"):
            validate_github_request(method, url)

    allowed = [
        ("GET", f"{repo}/actions/artifacts"),
        ("GET", f"{repo}/actions/artifacts/11/zip"),
        ("DELETE", f"{repo}/actions/artifacts/11"),
        ("GET", f"{repo}/actions/runs/43819692657"),
    ]
    for method, url in allowed:
        validate_github_request(method, url)


def test_a_redirect_into_release_assets_is_not_followed() -> None:
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            seen.append(self.path)
            if self.path.endswith("/zip"):
                host, port = self.server.server_address[:2]
                self.send_response(302)
                location = f"http://{host}:{port}/repos/AStrasler/WHOOP-Lens/releases/assets/99"
                self.send_header("Location", location)
                self.end_headers()
                return
            body = b"release-asset"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        client = GitHubApi("secret-token-value", base_url=f"http://127.0.0.1:{port}")
        with pytest.raises(GitHubError):
            client.download_zip("AStrasler/WHOOP-Lens", 11)
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    assert seen == [f"/repos/AStrasler/WHOOP-Lens/actions/artifacts/11/zip"]
    assert all("/releases" not in path for path in seen)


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
