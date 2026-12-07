"""Object keys include the artifact id so sanitized names cannot collide."""

import pytest

from archiver.keys import UnsafeName, object_key


def test_key_layout_includes_run_id_and_artifact_id() -> None:
    assert (
        object_key(
            "AStrasler/WHOOP-Lens",
            "android-build.yml",
            43819692657,
            "glassy-evidence-api-36-density-640",
            {},
            artifact_id=14204465357,
        )
        == "AStrasler/WHOOP-Lens/android-build.yml/43819692657/14204465357-glassy-evidence-api-36-density-640.zip"
    )


def test_sanitized_names_do_not_share_a_key() -> None:
    used: dict[str, int] = {}
    spaced = object_key("AStrasler/WHOOP-Lens", "android-build.yml", 10, "a b", used, artifact_id=8)
    underscored = object_key("AStrasler/WHOOP-Lens", "android-build.yml", 10, "a_b", used, artifact_id=5)
    assert spaced.endswith("/8-a_b.zip")
    assert underscored.endswith("/5-a_b.zip")
    assert spaced != underscored


def test_suffix_style_names_do_not_overwrite_each_other() -> None:
    used: dict[str, int] = {}
    named = object_key("AStrasler/WHOOP-Lens", "android-build.yml", 10, "bundle-5", used, artifact_id=10)
    plain = object_key("AStrasler/WHOOP-Lens", "android-build.yml", 10, "bundle", used, artifact_id=5)
    assert named.endswith("/10-bundle-5.zip")
    assert plain.endswith("/5-bundle.zip")
    assert named != plain


def test_repo_must_be_owner_and_name() -> None:
    with pytest.raises(UnsafeName):
        object_key("not-a-repo", "build.yml", 1, "name", {}, artifact_id=1)
    with pytest.raises(UnsafeName):
        object_key("../WHOOP-Lens", "build.yml", 1, "name", {}, artifact_id=1)


def test_dotdot_and_underscore_names_are_unsafe() -> None:
    with pytest.raises(UnsafeName):
        object_key("AStrasler/WHOOP-Lens", "android-build.yml", 1, "coverage..json", {}, artifact_id=1)
    with pytest.raises(UnsafeName):
        object_key("AStrasler/WHOOP-Lens", "android-build.yml", 1, "_", {}, artifact_id=2)
