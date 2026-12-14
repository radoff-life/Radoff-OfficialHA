"""
How `scripts/lint` behaves when CI runs it: it reports formatting and lint
findings, fails on them and never rewrites the files it checks.

Covers: `--check` mode.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Clean for every lint rule, so only the formatting is wrong.
UNFORMATTED = '"""Module."""\n\nVALUE=1\n'


def _run_lint(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run a copy of `scripts/lint` on a tree holding one unformatted module."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(REPO_ROOT / "scripts" / "lint", tmp_path / "scripts" / "lint")
    shutil.copy(REPO_ROOT / ".ruff.toml", tmp_path / ".ruff.toml")
    (tmp_path / "module.py").write_text(UNFORMATTED, encoding="utf-8")
    return subprocess.run(  # noqa: S603
        ["bash", str(tmp_path / "scripts" / "lint"), *args],  # noqa: S607
        # The ruff of the environment running the tests.
        env={
            **os.environ,
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_check_mode_fails_on_unformatted_code(tmp_path: Path) -> None:
    """With `--check`, a module that is only unformatted fails the script."""
    assert _run_lint(tmp_path, "--check").returncode != 0


def test_check_mode_leaves_files_untouched(tmp_path: Path) -> None:
    """With `--check`, the script does not rewrite the module it reports on."""
    _run_lint(tmp_path, "--check")
    assert (tmp_path / "module.py").read_text(encoding="utf-8") == UNFORMATTED
