"""
Parallel updates of the platforms.

Covers: every platform of the integration sets PARALLEL_UPDATES to 0, since
none of them makes a request of its own: the coordinators fetch the data.
"""

from __future__ import annotations

import importlib

import pytest

from custom_components.radoff import PLATFORMS


@pytest.mark.parametrize("platform", PLATFORMS)
def test_platform_does_not_limit_parallel_updates(platform: str) -> None:
    """The platform reads from its coordinator or saves locally, so it sets 0."""
    module = importlib.import_module(f"custom_components.radoff.{platform}")

    assert module.PARALLEL_UPDATES == 0
