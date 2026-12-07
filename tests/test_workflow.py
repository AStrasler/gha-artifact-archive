"""The scheduled workflow stays on the free tier and does not publish artifacts."""

from pathlib import Path

import pytest

from archiver.config import env_bool

_DELETE_EXPRESSION = (
    "(github.event_name == 'workflow_dispatch' && github.event.inputs.delete_from_github)"
    " || (github.event_name != 'workflow_dispatch' && vars.DELETE_FROM_GITHUB)"
    " || 'false'"
)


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
    assert f"DELETE_FROM_GITHUB: ${{{{ {_DELETE_EXPRESSION} }}}}" in text
    assert "github.event.inputs.delete_from_github || vars.DELETE_FROM_GITHUB" not in text
    delete_input = text.split("delete_from_github:", 1)[1].split("dry_run:", 1)[0]
    assert "default: false" in delete_input


@pytest.mark.parametrize("string_false_is_truthy", [True, False])
@pytest.mark.parametrize(
    ("event_name", "dispatch_input", "variable", "deletes"),
    [
        ("workflow_dispatch", "false", "true", False),
        ("workflow_dispatch", False, "true", False),
        ("workflow_dispatch", "true", "false", True),
        ("workflow_dispatch", "true", "", True),
        ("schedule", "", "true", True),
        ("schedule", "", "false", False),
        ("schedule", "", "", False),
    ],
)
def test_dispatch_false_forces_deletes_off(
    event_name: str,
    dispatch_input: object,
    variable: str,
    deletes: bool,
    string_false_is_truthy: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = _eval_delete_expression(
        event_name,
        dispatch_input,
        variable,
        string_false_is_truthy=string_false_is_truthy,
    )
    if isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = "" if value is None else str(value)
    monkeypatch.setenv("DELETE_FROM_GITHUB", text)
    assert env_bool("DELETE_FROM_GITHUB", False) is deletes


def _eval_delete_expression(
    event_name: str,
    dispatch_input: object,
    variable: str,
    *,
    string_false_is_truthy: bool,
) -> object:
    env = {
        "github.event_name": event_name,
        "github.event.inputs.delete_from_github": dispatch_input,
        "vars.DELETE_FROM_GITHUB": variable,
    }
    parser = _Expr(_DELETE_EXPRESSION, env, string_false_is_truthy)
    value = parser.parse_or()
    parser.skip()
    assert parser.done()
    return value


class _Expr:
    def __init__(self, text: str, env: dict[str, object], string_false_is_truthy: bool) -> None:
        self.text = text
        self.index = 0
        self.env = env
        self.string_false_is_truthy = string_false_is_truthy

    def done(self) -> bool:
        return self.index >= len(self.text)

    def skip(self) -> None:
        while not self.done() and self.text[self.index].isspace():
            self.index += 1

    def consume(self, token: str) -> bool:
        self.skip()
        if self.text.startswith(token, self.index):
            self.index += len(token)
            return True
        return False

    def truthy(self, value: object) -> bool:
        if value is None or value is False or value == "":
            return False
        if value == "false" and not self.string_false_is_truthy:
            return False
        return True

    def parse_or(self) -> object:
        left = self.parse_and()
        while self.consume("||"):
            right = self.parse_and()
            left = left if self.truthy(left) else right
        return left

    def parse_and(self) -> object:
        left = self.parse_cmp()
        while self.consume("&&"):
            right = self.parse_cmp()
            left = right if self.truthy(left) else left
        return left

    def parse_cmp(self) -> object:
        left = self.parse_primary()
        if self.consume("=="):
            return left == self.parse_primary()
        if self.consume("!="):
            return left != self.parse_primary()
        return left

    def parse_primary(self) -> object:
        self.skip()
        if self.consume("("):
            value = self.parse_or()
            if not self.consume(")"):
                raise AssertionError("missing )")
            return value
        if self.consume("'"):
            end = self.text.index("'", self.index)
            value = self.text[self.index:end]
            self.index = end + 1
            return value
        start = self.index
        while not self.done() and self.text[self.index] not in " ()|&!=":
            self.index += 1
        name = self.text[start:self.index]
        if name not in self.env:
            raise AssertionError(f"unknown {name}")
        return self.env[name]
