"""
What the README tells an installer, against the files it speaks for.

Covers: the repository and the zip it points an installer to, the minimum
Home Assistant version, the automation examples, the removal and
troubleshooting sections, the logger the debug-logging snippet names, what the
README and the release notes say about the air quality index, and what the
README says about the radon averages and peak having no device class.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.radoff.sensor import RadoffRadonStatSensor

REPO_ROOT = Path(__file__).resolve().parent.parent
README = (REPO_ROOT / "README.md").read_text(encoding="utf-8")


def _manifest_repository() -> tuple[str, str]:
    """Return the `(owner, repository)` the manifest's documentation points to."""
    manifest = json.loads(
        (REPO_ROOT / "custom_components/radoff/manifest.json").read_text(
            encoding="utf-8"
        )
    )
    owner, repository = urlparse(manifest["documentation"]).path.strip("/").split("/")
    return owner, repository


def test_the_readme_hacs_button_opens_this_repository() -> None:
    """Every HACS button in the README opens the manifest's repository."""
    buttons = re.findall(
        r"https://my\.home-assistant\.io/redirect/hacs_repository/\?[^)\s]+", README
    )
    assert buttons

    for button in buttons:
        query = parse_qs(urlparse(button).query)
        assert (query["owner"][0], query["repository"][0]) == _manifest_repository()


def test_the_readme_names_this_repository_and_its_release_zip() -> None:
    """The README gives the manifest's repository URL and the zip `hacs.json` names."""
    owner, repository = _manifest_repository()
    hacs = json.loads((REPO_ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert f"https://github.com/{owner}/{repository}" in README
    assert f"`{hacs['filename']}`" in README


def test_the_readme_states_the_hacs_minimum() -> None:
    """The README names the minimum Home Assistant version `hacs.json` declares."""
    hacs = json.loads((REPO_ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert f"Home Assistant {hacs['homeassistant']}" in README


def _automation_examples() -> list[dict]:
    """Return every automation of the YAML blocks in the README's "Automations" section."""
    section = README.split("\n## Automations\n", 1)[1].split("\n## ", 1)[0]
    blocks = re.findall(r"```yaml\n(.*?)```", section, flags=re.DOTALL)
    return [
        automation
        for block in blocks
        for automation in yaml.safe_load(block)["automation"]
    ]


async def test_the_readme_automation_examples_load_as_valid_automations(
    hass: HomeAssistant,
) -> None:
    """The README's three automation examples set up, with radon, CO2 and state triggers."""
    examples = _automation_examples()
    assert [example["triggers"][0]["trigger"] for example in examples] == [
        "air_quality.radon_crossed_threshold",
        "air_quality.co2_crossed_threshold",
        "state",
    ]

    assert await async_setup_component(hass, "automation", {"automation": examples})
    await hass.async_block_till_done()

    states = {state.name: state.state for state in hass.states.async_all("automation")}
    assert states == {example["alias"]: "on" for example in examples}


def _section(title: str) -> str:
    """Return the body of the README's `## title` section."""
    return README.split(f"\n## {title}\n", 1)[1].split("\n## ", 1)[0]


def test_the_readme_explains_removal_and_troubleshooting() -> None:
    """The README has a section on removing the integration and one on its problems."""
    assert "Settings" in _section("Removing the integration")
    assert "Enable debug logging" in _section("Troubleshooting")


def test_the_readme_debug_logging_snippet_names_the_manifest_logger() -> None:
    """The `logger:` snippet turns debug on for the logger the manifest declares."""
    manifest = json.loads(
        (REPO_ROOT / "custom_components/radoff/manifest.json").read_text(
            encoding="utf-8"
        )
    )
    blocks = re.findall(r"```yaml\n(.*?)```", _section("Troubleshooting"), re.DOTALL)
    logs = [
        yaml.safe_load(block)["logger"]["logs"]
        for block in blocks
        if "logger:" in block
    ]
    assert logs == [{name: "debug" for name in manifest["loggers"]}]


def test_the_readme_removal_names_the_marketplace_and_statistics_actions() -> None:
    """Removal tells to **Uninstall** in the Marketplace and to find Statistics under Tools."""
    removal = _section("Removing the integration")
    assert "**Uninstall**" in removal
    assert "Delete and uninstall" not in removal
    assert "**Settings → Tools → Statistics**" in removal
    assert "Developer tools" not in removal


def test_the_readme_troubleshooting_claims_only_what_the_logs_say() -> None:
    """Troubleshooting does not mention a verification step, nor whose quota a 429 is."""
    troubleshooting = _section("Troubleshooting")
    assert "verification step" not in troubleshooting
    assert "quota is shared" not in troubleshooting
    assert "written once per run" not in troubleshooting


def test_the_readme_does_not_cite_multi_factor_authentication() -> None:
    """The README does not speak of multi-factor authentication."""
    assert "multi-factor" not in README.lower()


def test_the_readme_says_a_device_deleted_while_unloaded_comes_back() -> None:
    """Home Assistant refuses to delete a device Radoff lists; one deleted unloaded returns."""
    troubleshooting = " ".join(_section("Troubleshooting").split())
    assert (
        "Home Assistant does not delete a device Radoff still lists; one deleted "
        "while the integration was not loaded comes back on the next poll."
    ) in troubleshooting
    assert "while Radoff still lists it is created again" not in troubleshooting


def test_the_readme_removal_step_two_removes_the_code_after_step_one() -> None:
    """Step 2 of the removal starts with `Then remove the code`, with no condition."""
    removal = " ".join(_section("Removing the integration").split())
    assert "2. Then remove the code **after** step 1" not in removal
    assert "2. Then remove the code, **after** step 1," in removal
    assert "Only if you installed it" not in removal


def test_the_readme_has_no_disabled_air_quality_index() -> None:
    """The README has none of the phrases that called the air quality index disabled."""
    text = " ".join(README.split())
    assert "created **disabled**" not in text
    assert "unreliable" not in text
    assert "behaves differently depending on where you came from" not in text
    assert "Two entities behave differently on purpose:" in text


def test_the_release_notes_have_no_disabled_air_quality_index() -> None:
    """The release notes have none of the phrases that called the air quality index disabled."""
    notes = " ".join(
        (REPO_ROOT / "RELEASE_NOTES.md").read_text(encoding="utf-8").split()
    )
    for phrase in (
        "Indice di qualità dell'aria disabilitato",
        "non è affidabile",
        "Air quality index disabled",
        "not reliable",
    ):
        assert phrase not in notes


def test_the_readme_says_the_radon_averages_and_peak_have_no_radon_device_class() -> (
    None
):
    """The README says they have no radon device class, and `RadoffRadonStatSensor` has none."""
    assert RadoffRadonStatSensor.__new__(RadoffRadonStatSensor).device_class is None
    text = " ".join(README.split())
    assert (
        "all in Bq/m³ only - unlike the *Radon* sensor they have no radon device "
        "class, so their unit cannot be changed to pCi/L:"
    ) in text
    assert (
        "The radon averages and peak have no radon device class, so these radon "
        "triggers and conditions leave them out even when you target a Sense's "
        "area or device: they fire for its *Radon* sensor only. To automate on an "
        "average, use a `numeric_state` trigger on its entity."
    ) in " ".join(_section("Automations").split())
