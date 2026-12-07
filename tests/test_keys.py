"""Object keys follow <repo>/<workflow>/<run_id>/<artifact_name>.zip."""

import pytest

from archiver.keys import object_key


def test_key_layout_for_a_whoop_lens_artifact() -> None:
    assert (
        object_key(
            "AStrasler/WHOOP-Lens",
            "android-build.yml",
            43819692657,
            "glassy-evidence-api-36-density-640",
            {},
        )
        == "AStrasler/WHOOP-Lens/android-build.yml/43819692657/glassy-evidence-api-36-density-640.zip"
    )


def test_duplicate_names_in_one_run_do_not_overwrite() -> None:
    used: dict[str, int] = {}
    first = object_key("AStrasler/WHOOP-Lens", "android-build.yml", 10, "evidence", used, artifact_id=1)
    second = object_key("AStrasler/WHOOP-Lens", "android-build.yml", 10, "evidence", used, artifact_id=2)
    assert first.endswith("/evidence.zip")
    assert second.endswith("/evidence-2.zip")
    assert first != second


def test_repo_must_be_owner_and_name() -> None:
    with pytest.raises(ValueError):
        object_key("not-a-repo", "build.yml", 1, "name", {})
    with pytest.raises(ValueError):
        object_key("AStrasler/../WHOOP-Lens", "build.yml", 1, "name", {})
