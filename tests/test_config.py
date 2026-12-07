"""Secret preflight must name what is missing and never echo a value."""

from __future__ import annotations

import pytest

from archiver.config import (
    REQUIRED_SECRETS,
    ensure_secrets,
    format_missing_secrets,
    missing_secret_names,
    parse_repos,
)

SECRET_NAMES = list(REQUIRED_SECRETS)


def test_missing_secrets_message_names_gaps_without_values(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SECRET_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "super-secret-value")

    missing = missing_secret_names()
    message = format_missing_secrets(missing)

    assert "GH_ARTIFACTS_PAT" in missing
    assert "R2_BUCKET" in missing
    assert "R2_SECRET_ACCESS_KEY" not in missing
    assert "super-secret-value" not in message
    assert "No artifacts were copied or deleted" in message


def test_ensure_secrets_exits_when_a_secret_is_blank(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    for name in SECRET_NAMES:
        monkeypatch.setenv(name, "present")
    monkeypatch.setenv("R2_BUCKET", "   ")

    with pytest.raises(SystemExit) as raised:
        ensure_secrets()

    assert raised.value.code == 1
    captured = capsys.readouterr()
    assert "R2_BUCKET" in captured.err
    assert "present" not in captured.err
    assert captured.out == ""


def test_parse_repos_accepts_lines_commas_and_comments() -> None:
    assert parse_repos("AStrasler/WHOOP-Lens, AStrasler/Raven\n# skip\nAStrasler/HomeHub-tvOS\n") == [
        "AStrasler/WHOOP-Lens",
        "AStrasler/Raven",
        "AStrasler/HomeHub-tvOS",
    ]
