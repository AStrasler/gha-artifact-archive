"""SHA-256 checks for a downloaded artifact and the copy read back from R2."""

from __future__ import annotations

import hashlib
import re

_HEX = re.compile(r"[0-9a-f]{64}")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_digest(data: bytes, github_digest: str | None) -> tuple[str, str | None]:
    """Return `(local_hex, failure_reason)`.

    A missing GitHub digest is not a failure: the local hash is the fallback
    and the R2 round trip still has to match it. A present digest that is not
    SHA-256, or that does not match the bytes, is a failure.
    """
    local = sha256_hex(data)
    if github_digest is None:
        return local, None
    if str(github_digest).strip() == "":
        return local, "unrecognized_digest"
    token = str(github_digest).strip().lower()
    expected = token.split(":", 1)[1] if token.startswith("sha256:") else token
    if _HEX.fullmatch(expected) is None:
        return local, "unrecognized_digest"
    if local != expected:
        return local, "github_digest_mismatch"
    return local, None
