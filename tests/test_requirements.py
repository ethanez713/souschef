"""The lock file CI and the hosted app install from follows pyproject.toml."""

from __future__ import annotations

import re
import tomllib

import pytest

from souschef.config import REPO_ROOT

PIN = re.compile(r"^([\w.-]+)(?:\[[^\]]*\])?==([\w.]+)", re.MULTILINE)


def _pins(text: str) -> dict[str, str]:
    return dict(PIN.findall(text))


@pytest.fixture
def project() -> dict:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]


def test_every_dependency_is_locked_at_its_pinned_version(project: dict) -> None:
    locked = _pins((REPO_ROOT / "requirements.txt").read_text())
    declared = _pins("\n".join(project["dependencies"]))
    assert len(declared) == len(project["dependencies"])
    assert {name: locked.get(name) for name in declared} == declared


def test_ci_and_a_local_install_check_with_the_same_tools(project: dict) -> None:
    ci = _pins((REPO_ROOT / "requirements-lint.txt").read_text())
    local = _pins("\n".join(project["optional-dependencies"]["dev"]))
    shared = ("ruff", "mypy", "pytest")
    assert {name: ci[name] for name in shared} == {name: local[name] for name in shared}
