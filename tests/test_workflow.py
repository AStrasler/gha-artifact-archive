"""The scheduled workflow stays on the free tier and does not publish artifacts."""

from pathlib import Path


def test_archive_workflow_is_free_tier_and_does_not_touch_releases() -> None:
    text = Path(".github/workflows/archive-artifacts.yml").read_text(encoding="utf-8")
    lowered = text.lower()
    assert "runs-on: ubuntu-latest" in text
    assert "workflow_dispatch:" in text
    assert "schedule:" in text
    assert "upload-artifact" not in lowered
    assert "gh release" not in lowered
    assert "/releases" not in lowered
    assert "actions/cache" not in lowered
    assert "GH_ARTIFACTS_PAT" in text
    assert "vars.DELETE_FROM_GITHUB || 'false'" in text
    delete_input = text.split("delete_from_github:", 1)[1].split("dry_run:", 1)[0]
    assert "default: false" in delete_input
