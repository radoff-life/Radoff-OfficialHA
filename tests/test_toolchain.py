"""
The Home Assistant and Python versions every part of the toolchain agrees on.

Covers: requirement pins, `hacs.json`, the installed environment, CI, the dev
container and the ruff target.
"""

from __future__ import annotations

import json
import re
import tomllib
from importlib import metadata
from pathlib import Path
from typing import Any

import yaml
from awesomeversion import AwesomeVersion

REPO_ROOT = Path(__file__).resolve().parent.parent


def _pin(requirements: str, package: str) -> str:
    """Return the `==` version `package` is pinned to in a requirements file."""
    text = (REPO_ROOT / requirements).read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(package)}==(\S+)$", text, re.MULTILINE)
    assert match, f"{package} is not pinned with == in {requirements}"
    return match.group(1)


def _python_minor() -> str:
    """Return the `3.N` Python line the installed Home Assistant requires."""
    requires = metadata.metadata("homeassistant")["Requires-Python"]
    match = re.fullmatch(r">=(\d+\.\d+)(\.\d+)?", requires)
    assert match, f"unexpected Requires-Python: {requires}"
    return match.group(1)


def test_the_test_harness_targets_the_pinned_home_assistant() -> None:
    """`pytest-homeassistant` is pinned to the same version as `homeassistant`."""
    assert _pin("requirements-test.txt", "pytest-homeassistant") == _pin(
        "requirements.txt", "homeassistant"
    )


def test_the_environment_runs_the_pinned_home_assistant() -> None:
    """The installed `homeassistant` is the pinned one."""
    assert metadata.version("homeassistant") == _pin(
        "requirements.txt", "homeassistant"
    )


def test_hacs_minimum_is_not_above_the_tested_version() -> None:
    """The minimum version in `hacs.json` is at most the pinned `homeassistant`."""
    hacs = json.loads((REPO_ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert AwesomeVersion(hacs["homeassistant"]) <= AwesomeVersion(
        _pin("requirements.txt", "homeassistant")
    )


def _workflows() -> dict[str, dict[Any, Any]]:
    """Return every GitHub Actions workflow, by file name."""
    return {
        path.name: yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in (REPO_ROOT / ".github" / "workflows").glob("*.y*ml")
    }


def test_ci_runs_the_python_home_assistant_requires() -> None:
    """Every workflow that sets `PYTHON_VERSION` sets the line Home Assistant requires."""
    versions = {
        str(workflow["env"]["PYTHON_VERSION"])
        for workflow in _workflows().values()
        if "PYTHON_VERSION" in workflow.get("env", {})
    }
    assert versions == {_python_minor()}


def test_every_check_runs_on_pushes_and_pull_requests() -> None:
    """Lint, Mypy, Test, Hassfest and HACS run on every push and pull request."""
    checks = set()
    for workflow in _workflows().values():
        # PyYAML reads the bare `on:` key as the boolean True.
        events = workflow.get("on", workflow.get(True))
        if {"push", "pull_request"} <= set(events):
            checks |= {job.get("name") for job in workflow["jobs"].values()}
    assert {"Lint", "Mypy", "Test", "Hassfest", "HACS"} <= checks


def test_the_dev_container_runs_the_python_home_assistant_requires() -> None:
    """The dev container image is on the Python line Home Assistant requires."""
    devcontainer = json.loads(
        (REPO_ROOT / ".devcontainer.json").read_text(encoding="utf-8")
    )
    assert devcontainer["image"].endswith(f"/python:{_python_minor()}")


def test_ruff_targets_the_python_home_assistant_requires() -> None:
    """The ruff `target-version` is the Python line Home Assistant requires."""
    ruff = tomllib.loads((REPO_ROOT / ".ruff.toml").read_text(encoding="utf-8"))
    assert ruff["target-version"] == "py" + _python_minor().replace(".", "")
