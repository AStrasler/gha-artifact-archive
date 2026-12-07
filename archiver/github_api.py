"""GitHub Actions artifact client. The token is sent only to api.github.com."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from urllib.request import HTTPRedirectHandler

from archiver.errors import GitHubError
from archiver.github_scope import validate_github_request
from archiver.keys import workflow_name
from archiver.model import GitHubArtifact, WorkflowRun

_API_VERSION = "2022-11-28"
_USER_AGENT = "gha-artifact-archive"


class _NoRedirect(HTTPRedirectHandler):
    """Stop urllib from forwarding Authorization to the signed download host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        raise HTTPError(req.full_url, code, msg, headers, fp)


class GitHubApi:
    def __init__(
        self,
        token: str,
        base_url: str = "https://api.github.com",
        sleeper: Callable[[float], None] = time.sleep,
        opener: object | None = None,
    ) -> None:
        self._token = token
        self._base = base_url.rstrip("/")
        self._opener = opener or build_opener(_NoRedirect())
        self._sleep = sleeper

    def list_artifacts(self, repo: str) -> list[GitHubArtifact]:
        artifacts: list[GitHubArtifact] = []
        page = 1
        while page <= 1000:
            payload = self._json("GET", f"/repos/{repo}/actions/artifacts?per_page=100&page={page}")
            batch = payload.get("artifacts") or []
            artifacts.extend(self._parse(repo, raw) for raw in batch)
            if len(batch) < 100:
                break
            page += 1
        return artifacts

    def get_workflow_run(self, repo: str, run_id: int) -> WorkflowRun:
        """Read the workflow file path, run number, and status. Nothing else on the run."""
        if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
            raise GitHubError("workflow run id must be a positive integer")
        payload = self._json("GET", f"/repos/{repo}/actions/runs/{run_id}")
        path = payload.get("path")
        if not isinstance(path, str) or not path.strip():
            raise GitHubError("workflow run has no file path")
        number = payload.get("run_number")
        status = payload.get("status")
        return WorkflowRun(
            workflow=workflow_name(path),
            run_number=int(number) if isinstance(number, int) and not isinstance(number, bool) else 0,
            status=status.strip().lower() if isinstance(status, str) else "",
        )

    def download_zip(self, repo: str, artifact_id: int) -> bytes:
        url = f"{self._base}/repos/{repo}/actions/artifacts/{artifact_id}/zip"
        send_token = True
        for _ in range(5):
            status, headers, body = self._request(
                "GET",
                url,
                auth=send_token,
                artifact_zip_redirect=not send_token,
            )
            if status in (301, 302, 303, 307, 308):
                location = headers.get("Location") if headers is not None else None
                if not location:
                    raise GitHubError("GitHub artifact download returned a redirect without a location")
                url = location
                send_token = False
                continue
            if status != 200:
                raise GitHubError(f"GitHub artifact download failed with HTTP {status}")
            return body
        raise GitHubError("GitHub artifact download exceeded redirects")

    def delete_artifact(self, repo: str, artifact_id: int) -> None:
        status, _headers, _body = self._request(
            "DELETE",
            f"{self._base}/repos/{repo}/actions/artifacts/{artifact_id}",
            auth=True,
        )
        if status not in (204, 404):
            raise GitHubError(f"GitHub artifact delete failed with HTTP {status}")

    def _parse(self, repo: str, raw: dict) -> GitHubArtifact:
        run = raw.get("workflow_run") or {}
        run_id = run.get("id")
        return GitHubArtifact(
            repo=repo,
            artifact_id=int(raw["id"]),
            name=str(raw.get("name") or "artifact"),
            size=int(raw.get("size_in_bytes") or 0),
            expired=bool(raw.get("expired")),
            digest=raw.get("digest"),
            created_at=raw.get("created_at"),
            expires_at=raw.get("expires_at"),
            run_id=int(run_id) if run_id is not None else 0,
        )

    def _json(self, method: str, path: str) -> dict:
        status, _headers, body = self._request(method, self._base + path, auth=True)
        if status != 200:
            raise GitHubError(f"GitHub request failed with HTTP {status}")
        return json.loads(body.decode("utf-8"))

    def _request(
        self,
        method: str,
        url: str,
        *,
        auth: bool,
        artifact_zip_redirect: bool = False,
    ) -> tuple[int, object, bytes]:
        # Refuse releases, tags, packages, caches, and every other GitHub route
        # before the socket opens. A tokenless GET is only the zip redirect.
        validate_github_request(
            method,
            url,
            authenticated=auth,
            artifact_zip_redirect=artifact_zip_redirect,
        )
        request = Request(url, headers=self._headers(auth), method=method)
        for attempt in range(5):
            try:
                with self._opener.open(request, timeout=120) as response:
                    return response.status, response.headers, response.read()
            except HTTPError as error:
                status = int(error.code)
                headers = error.headers
                try:
                    body = error.read() if error.fp is not None else b""
                except Exception:
                    body = b""
                if status in (301, 302, 303, 307, 308):
                    return status, headers, body
                if attempt < 4 and self._should_retry(status, headers):
                    self._sleep(self._retry_delay(headers, attempt, status))
                    continue
                if status >= 400:
                    return status, headers, self._redact(body)
        raise GitHubError("GitHub request failed")

    def _headers(self, auth: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": _USER_AGENT,
            "X-GitHub-Api-Version": _API_VERSION,
        }
        if auth:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _should_retry(self, status: int, headers: object) -> bool:
        if status in (429, 500, 502, 503, 504):
            return True
        if status == 403 and headers is not None:
            if headers.get("Retry-After"):  # type: ignore[attr-defined]
                return True
            remaining = headers.get("X-RateLimit-Remaining")  # type: ignore[attr-defined]
            return remaining == "0"
        return False

    def _retry_delay(self, headers: object, attempt: int, status: int) -> float:
        if headers is not None:
            retry_after = headers.get("Retry-After")  # type: ignore[attr-defined]
            if isinstance(retry_after, str) and retry_after.isdigit():
                return float(min(int(retry_after), 300))
            if status in (403, 429):
                reset = headers.get("X-RateLimit-Reset")  # type: ignore[attr-defined]
                if isinstance(reset, str) and reset.isdigit():
                    wait = int(reset) - time.time()
                    if wait > 0:
                        return float(min(wait, 300))
        return float(min(2**attempt, 30))

    def _redact(self, body: bytes) -> bytes:
        if not body or not self._token:
            return body
        return body.replace(self._token.encode(), b"[redacted]")
