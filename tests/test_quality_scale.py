"""
The integration quality scale self-assessment shipped beside the manifest.

Covers: the rule set, the allowed statuses, the reason every unmet rule gives,
and the single coordinator module that `common-modules` rests on.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

import custom_components.radoff as integration

QUALITY_SCALE = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "radoff"
    / "quality_scale.yaml"
)

# `ALL_RULES` in `script/hassfest/quality_scale.py` of home-assistant/core at
# tag 2026.11.3, the Home Assistant version this repository pins.
RULES = frozenset(
    {
        # Bronze
        "action-setup",
        "appropriate-polling",
        "brands",
        "common-modules",
        "config-flow",
        "config-flow-test-coverage",
        "dependency-transparency",
        "docs-actions",
        "docs-conditions",
        "docs-high-level-description",
        "docs-installation-instructions",
        "docs-removal-instructions",
        "docs-triggers",
        "entity-event-setup",
        "entity-unique-id",
        "has-entity-name",
        "runtime-data",
        "test-before-configure",
        "test-before-setup",
        "unique-config-entry",
        # Silver
        "action-exceptions",
        "config-entry-unloading",
        "docs-configuration-parameters",
        "docs-installation-parameters",
        "entity-unavailable",
        "integration-owner",
        "log-when-unavailable",
        "parallel-updates",
        "reauthentication-flow",
        "test-coverage",
        # Gold
        "devices",
        "diagnostics",
        "discovery",
        "discovery-update-info",
        "docs-data-update",
        "docs-examples",
        "docs-known-limitations",
        "docs-supported-devices",
        "docs-supported-functions",
        "docs-troubleshooting",
        "docs-use-cases",
        "dynamic-devices",
        "entity-category",
        "entity-device-class",
        "entity-disabled-by-default",
        "entity-translations",
        "exception-translations",
        "icon-translations",
        "reconfiguration-flow",
        "repair-issues",
        "stale-devices",
        # Platinum
        "async-dependency",
        "inject-websession",
        "strict-typing",
    }
)


def _rules() -> dict[str, Any]:
    """Return the `rules` mapping of the self-assessment."""
    data = yaml.safe_load(QUALITY_SCALE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert set(data) == {"rules"}
    return data["rules"]


def test_every_official_rule_is_assessed_and_nothing_else() -> None:
    """The file lists exactly the rules hassfest knows at the pinned version."""
    assert set(_rules()) == RULES


@pytest.mark.parametrize("rule", sorted(RULES))
def test_each_rule_has_a_status_and_every_unmet_one_a_reason(rule: str) -> None:
    """Each rule is `done`, `todo` or `exempt`, and a `todo` or `exempt` says why."""
    value = _rules()[rule]
    if value == "done":
        return

    assert isinstance(value, dict), f"{rule}: {value!r}"
    assert set(value) == {"status", "comment"}, rule
    assert value["status"] in {"done", "todo", "exempt"}, rule
    assert isinstance(value["comment"], str), rule
    assert value["comment"].strip(), rule


def test_every_coordinator_is_defined_in_the_coordinator_module() -> None:
    """Each `DataUpdateCoordinator` subclass of the integration lives in `coordinator.py`."""
    coordinators = {
        cls
        for module_info in pkgutil.walk_packages(
            integration.__path__, f"{integration.__name__}."
        )
        for _, cls in inspect.getmembers(
            importlib.import_module(module_info.name), inspect.isclass
        )
        if issubclass(cls, DataUpdateCoordinator)
        and cls.__module__.startswith(integration.__name__)
    }

    assert {cls.__name__ for cls in coordinators} >= {
        "RadoffCoordinator",
        "RadonStatsCoordinator",
    }
    assert {cls.__module__ for cls in coordinators} == {
        f"{integration.__name__}.coordinator"
    }
