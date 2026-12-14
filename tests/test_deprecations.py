"""
Deprecated Home Assistant APIs the integration uses at import time.

Covers: every module of `custom_components.radoff`, imported in a fresh
interpreter, where the suite's own imports cannot have hidden the report.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from .conftest import DEPRECATED_USE

REPO_ROOT = Path(__file__).resolve().parent.parent

IMPORT_EVERY_MODULE = """
import importlib, pkgutil
import custom_components.radoff as package
for module in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
    importlib.import_module(module.name)
"""


def test_importing_the_integration_uses_no_deprecated_api() -> None:
    """No module of the integration makes Home Assistant report a deprecated API."""
    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-c", IMPORT_EVERY_MODULE],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert not DEPRECATED_USE.search(completed.stderr), completed.stderr
