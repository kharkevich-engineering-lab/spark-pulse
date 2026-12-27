"""The rule the PR-title workflow applies, as a script a test can import."""

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "check_pr_title",
    Path(__file__).resolve().parent.parent / "scripts" / "check-pr-title.py",
)
rule = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rule)


@pytest.mark.parametrize(
    "title",
    [
        "fix: hold revisions",
        "feat(ui): a page",
        "test: x",
        "chore!: drop it",
        "ci: pin actions",
    ],
)
def test_good_titles(title):
    assert rule.problem(title) == ""


@pytest.mark.parametrize(
    "title,why",
    [
        ("Fix: thing", "type"),
        ("refactor: thing", "type"),
        ("feat: Thing", "uppercase"),
        ("no colon", "not 'type"),
        ("feat:nospace", "not 'type"),
        ("", "not 'type"),
    ],
)
def test_bad_titles(title, why):
    assert why in rule.problem(title)
