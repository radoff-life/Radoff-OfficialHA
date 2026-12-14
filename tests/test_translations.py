"""
Translation completeness against the schema the API serves.

Covers: measure names, qualitative sibling names, states, orphaned keys,
the same flow, repair and error keys in every language, the exception texts.
"""

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from custom_components.radoff.sensor import RADON_STAT_KEYS  # noqa: E402

from .conftest import load_fixture  # noqa: E402

RADOFF_DIR = REPO_ROOT / "custom_components" / "radoff"
STRINGS_PATH = RADOFF_DIR / "strings.json"
TRANSLATIONS_DIR = RADOFF_DIR / "translations"

# The catalogue's whole vocabulary: every measure of every device type, as
# `GET /analytics/measures-ranges` returns it without a `device_type`. Wider
# than the supported types need, on purpose: a measure the catalogue already
# has is translated before a supported type starts declaring it.
ALL_MEASURES: dict[str, dict] = load_fixture("measures_ranges/all.json")


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _translation_paths() -> list[Path]:
    return [STRINGS_PATH, *sorted(TRANSLATIONS_DIR.glob("*.json"))]


def _index_measures() -> dict[str, list[str]]:
    """`{measure: [status, ...]}` for every measure the API bands."""
    return {
        name: [band["status"] for band in measure["ranges"]]
        for name, measure in ALL_MEASURES.items()
        if measure["ranges"]
    }


# The entities every device gets whatever its type declares, by platform.
DIAGNOSTIC_ENTITIES = {
    "binary_sensor": "cloud_connection",
    "sensor": "last_data_received",
}

# The radon statistics sensors, named in each language with the exact words
# the entity_id comes from (the English ones).
RADON_STAT_NAMES = {
    "radon_average_24h": ("Radon 24h average", "Media radon 24 h"),
    "radon_average_7d": ("Radon 7-day average", "Media radon 7 giorni"),
    "radon_average_30d": ("Radon 30-day average", "Media radon 30 giorni"),
    "radon_average_annual": (
        "Radon annual average (indicative)",
        "Media radon annua (indicativa)",
    ),
    "radon_peak_24h": ("Radon 24h peak", "Picco radon 24 h"),
}

# The reference level and the verdict of each Sense, by platform, named in
# each language with the exact words the entity_id comes from (the English ones).
RADON_REFERENCE_NAMES = {
    ("select", "radon_reference_level"): (
        "Radon reference level",
        "Livello di riferimento radon",
    ),
    ("binary_sensor", "radon_above_reference"): (
        "Radon above reference level (indicative)",
        "Radon oltre il livello di riferimento (indicativo)",
    ),
}

REQUIRED_SLUGS = sorted(ALL_MEASURES)
INDEX_MEASURES = _index_measures()
ALLOWED_SLUGS = (
    set(REQUIRED_SLUGS)
    | {f"{name}_index" for name in INDEX_MEASURES}
    | {DIAGNOSTIC_ENTITIES["sensor"]}
    | set(RADON_STAT_NAMES)
)
TRANSLATION_PATHS = _translation_paths()
DOCS = {path: _load(path) for path in TRANSLATION_PATHS}


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
@pytest.mark.parametrize("slug", REQUIRED_SLUGS)
def test_every_measure_has_a_name(path: Path, slug: str) -> None:
    """Every measure the API serves has a translated name."""
    sensor_entities = DOCS[path].get("entity", {}).get("sensor", {})
    assert slug in sensor_entities, f"{path.name}: missing entity.sensor.{slug}"
    assert sensor_entities[slug].get("name"), (
        f"{path.name}: entity.sensor.{slug} has no non-empty 'name'"
    )


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
@pytest.mark.parametrize("slug", sorted(f"{name}_index" for name in INDEX_MEASURES))
def test_every_banded_measure_has_an_index_name(path: Path, slug: str) -> None:
    """A measure the API bands has a translated name for its sibling."""
    sensor_entities = DOCS[path].get("entity", {}).get("sensor", {})
    assert slug in sensor_entities, f"{path.name}: missing entity.sensor.{slug}"
    assert sensor_entities[slug].get("name"), (
        f"{path.name}: entity.sensor.{slug} has no non-empty 'name'"
    )


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
@pytest.mark.parametrize(("platform", "key"), DIAGNOSTIC_ENTITIES.items())
def test_every_diagnostic_entity_has_a_name(
    path: Path, platform: str, key: str
) -> None:
    """The two diagnostic entities are named in every translation file."""
    entry = DOCS[path].get("entity", {}).get(platform, {}).get(key, {})
    assert entry.get("name"), f"{path.name}: entity.{platform}.{key} has no name"


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
@pytest.mark.parametrize("slug", sorted(RADON_STAT_NAMES))
def test_every_radon_stat_sensor_has_its_name(path: Path, slug: str) -> None:
    """The radon statistics sensors are named as the plan words them, per language."""
    english, italian = RADON_STAT_NAMES[slug]
    entry = DOCS[path].get("entity", {}).get("sensor", {}).get(slug, {})
    expected = italian if path.name == "it.json" else english
    assert entry.get("name") == expected, f"{path.name}: entity.sensor.{slug}"


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
@pytest.mark.parametrize(("platform", "key"), sorted(RADON_REFERENCE_NAMES))
def test_the_radon_reference_entities_have_their_names(
    path: Path, platform: str, key: str
) -> None:
    """The reference level and the verdict are named as the plan words them, per language."""
    english, italian = RADON_REFERENCE_NAMES[platform, key]
    entry = DOCS[path].get("entity", {}).get(platform, {}).get(key, {})
    expected = italian if path.name == "it.json" else english
    assert entry.get("name") == expected, f"{path.name}: entity.{platform}.{key}"


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
def test_no_orphaned_binary_sensor_names(path: Path) -> None:
    """No entity.binary_sensor key is left over beyond the cloud connection and the verdict."""
    keys = set(DOCS[path].get("entity", {}).get("binary_sensor", {}))
    orphans = keys - {DIAGNOSTIC_ENTITIES["binary_sensor"], "radon_above_reference"}
    assert not orphans, f"{path.name}: orphaned entity.binary_sensor keys: {orphans}"


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
def test_no_orphaned_entity_names(path: Path) -> None:
    """No entity.sensor key is left over from a removed or renamed measure."""
    sensor_entities = set(DOCS[path].get("entity", {}).get("sensor", {}).keys())
    orphans = sensor_entities - ALLOWED_SLUGS
    assert not orphans, f"{path.name}: orphaned entity.sensor keys: {sorted(orphans)}"


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
@pytest.mark.parametrize("name", sorted(INDEX_MEASURES))
def test_index_translation_states_match_the_served_bands(path: Path, name: str) -> None:
    """Translated states are exactly the bands the API serves."""
    slug = f"{name}_index"
    declared = set(INDEX_MEASURES[name])
    sensor_entities = DOCS[path].get("entity", {}).get("sensor", {})
    assert slug in sensor_entities, f"{path.name}: missing entity.sensor.{slug}"
    state_keys = set(sensor_entities[slug].get("state", {}).keys())
    missing = declared - state_keys
    orphaned = state_keys - declared
    assert not missing, (
        f"{path.name}: entity.sensor.{slug}.state missing keys {sorted(missing)}"
    )
    assert not orphaned, (
        f"{path.name}: entity.sensor.{slug}.state has orphaned keys {sorted(orphaned)}"
    )


def test_every_index_translation_key_has_state_icons() -> None:
    """Every `*_index` key of `strings.json` has an icon for each of its states, and `icons.json` holds no other key but the radon statistics."""
    declared = {
        slug: set(entity["state"])
        for slug, entity in DOCS[STRINGS_PATH]["entity"]["sensor"].items()
        if slug.endswith("_index")
    }
    icons = _load(RADOFF_DIR / "icons.json")["entity"]["sensor"]
    assert declared
    assert set(icons) == set(declared) | set(RADON_STAT_KEYS)
    for slug, states in declared.items():
        assert set(icons[slug]["state"]) == states, slug
        assert icons[slug]["default"] == icons[slug]["state"]["good"], slug


def test_every_radon_stat_key_has_the_radioactive_icon() -> None:
    """Each radon statistic has `mdi:radioactive` as its default icon."""
    icons = _load(RADOFF_DIR / "icons.json")["entity"]["sensor"]
    assert RADON_STAT_KEYS
    for key in RADON_STAT_KEYS:
        assert icons[key] == {"default": "mdi:radioactive"}, key


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
def test_the_deleted_vocabulary_is_gone(path: Path) -> None:
    """No `medium` state survives in any translation file."""
    sensor_entities = DOCS[path].get("entity", {}).get("sensor", {})
    with_medium = [
        slug
        for slug, entry in sensor_entities.items()
        if "medium" in entry.get("state", {})
    ]
    assert not with_medium, f"{path.name}: `medium` still translated in {with_medium}"


def _key_paths(node: Any, prefix: str = "") -> set[str]:
    """Every dotted path to a string in one translation document."""
    if not isinstance(node, dict):
        return {prefix}
    return {
        path
        for key, child in node.items()
        for path in _key_paths(child, f"{prefix}.{key}" if prefix else key)
    }


@pytest.mark.parametrize("path", TRANSLATION_PATHS[1:], ids=lambda p: p.name)
@pytest.mark.parametrize("section", ["config", "options", "issues", "exceptions"])
def test_every_language_has_the_same_keys_as_strings(path: Path, section: str) -> None:
    """Each translation file carries exactly the keys `strings.json` declares."""
    declared = _key_paths(DOCS[STRINGS_PATH].get(section, {}))
    translated = _key_paths(DOCS[path].get(section, {}))
    assert translated == declared, (
        f"{path.name} {section}: missing {sorted(declared - translated)}, "
        f"extra {sorted(translated - declared)}"
    )


# The exception keys the integration raises, with the placeholders each
# message must carry: `{error}` is the scrubbed text of what failed.
EXCEPTION_PLACEHOLDERS = {
    "missing_domain_prefix": set(),
    "domain_access_denied": set(),
    "update_timeout": {"seconds"},
    "request_timeout": {"error"},
    "auth_challenge_required": {"error"},
    "auth_invalid": {"error"},
    "auth_expired": {"error"},
    "auth_unavailable": {"error"},
    "api_key_not_ready": {"error"},
    "rate_limited": {"error"},
    "auth_error": {"error"},
    "server_error": {"error"},
    "connection_error": {"error"},
    "unexpected_error": {"error"},
    "schema_rate_limited": {"error"},
    "schema_unavailable": {"error"},
    "recorder_unreadable": set(),
}


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
def test_every_exception_key_is_translated_in_en_and_it(path: Path) -> None:
    """Every raised exception key has a message in each language, with exactly its placeholders."""
    messages = DOCS[path].get("exceptions", {})
    assert set(messages) == set(EXCEPTION_PLACEHOLDERS), path.name
    for key, expected in EXCEPTION_PLACEHOLDERS.items():
        text = messages[key].get("message")
        assert text, f"{path.name}: exceptions.{key} has no message"
        assert set(re.findall(r"{(\w+)}", text)) == expected, f"{path.name}: {key}"


def test_the_exception_messages_of_strings_are_the_english_ones() -> None:
    """`strings.json` carries the same exception messages as `en.json`."""
    assert (
        DOCS[STRINGS_PATH]["exceptions"]
        == DOCS[TRANSLATIONS_DIR / "en.json"]["exceptions"]
    )


# The words the Radoff app shows for each band, so Home Assistant and the app
# agree on what a reading means. The app picks them per measure: one set for
# the pollutants, one for the AQI, one for temperature and humidity. Its
# English says "Critic"/"Criticism"; "Critical" is meant.
_POLLUTANT_LABELS = {
    "en": {
        "excellent": "Optimal",
        "high": "Acceptable",
        "good": "Moderate",
        "poor": "High",
        "terrible": "Critical",
    },
    "it": {
        "excellent": "Ottimo",
        "high": "Accettabile",
        "good": "Moderato",
        "poor": "Elevato",
        "terrible": "Critico",
    },
}
_AQI_LABELS = {
    "en": {
        "excellent": "Excellent",
        "high": "Good",
        "good": "Acceptable",
        "poor": "Poor",
        "terrible": "Critical",
    },
    "it": {
        "excellent": "Ottima",
        "high": "Buona",
        "good": "Accettabile",
        "poor": "Scarsa",
        "terrible": "Critica",
    },
}
_COMFORT_LABELS = {
    "en": {"low": "Low", "good": "Optimal", "high": "High"},
    "it": {"low": "Bassa", "good": "Ottimale", "high": "Alta"},
}
_LABELS_BY_MEASURE = {
    "aqi_value": _AQI_LABELS,
    "internal_temperature": _COMFORT_LABELS,
    "relative_humidity": _COMFORT_LABELS,
}
_LANGUAGE_OF = {"strings.json": "en", "en.json": "en", "it.json": "it"}


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
@pytest.mark.parametrize("name", sorted(INDEX_MEASURES))
def test_index_states_use_the_words_of_the_radoff_app(path: Path, name: str) -> None:
    """Each band of an index is labelled with the word the Radoff app shows for it."""
    labels = _LABELS_BY_MEASURE.get(name, _POLLUTANT_LABELS)[_LANGUAGE_OF[path.name]]
    sensor_entities = DOCS[path].get("entity", {}).get("sensor", {})
    assert sensor_entities[f"{name}_index"].get("state") == labels


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
@pytest.mark.parametrize(
    "keys",
    [
        ("config", "error", "too_many_keys"),
        ("issues", "switch_to_api_key", "title"),
        ("issues", "switch_to_api_key", "fix_flow", "step", "confirm", "description"),
        ("issues", "switch_to_api_key", "fix_flow", "abort", "too_many_keys"),
        ("issues", "switch_to_api_key", "fix_flow", "abort", "cannot_connect"),
        ("issues", "switch_to_api_key", "fix_flow", "abort", "invalid_auth"),
        ("issues", "switch_to_api_key", "fix_flow", "abort", "entry_not_found"),
        ("issues", "switch_to_api_key", "fix_flow", "abort", "unknown"),
        ("issues", "api_key_not_ready", "title"),
        ("issues", "api_key_not_ready", "description"),
    ],
    ids=lambda keys: ".".join(keys),
)
def test_every_api_key_message_is_written(path: Path, keys: tuple[str, ...]) -> None:
    """The errors and repairs of the API key flows have a text in every language."""
    node: Any = DOCS[path]
    for key in keys:
        node = node[key]
    assert isinstance(node, str)
    assert node


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
def test_the_reference_level_options_are_labelled_in_bq_m3(path: Path) -> None:
    """Each reference level option is labelled with its value in Bq/m³, in every language."""
    entry = DOCS[path].get("entity", {}).get("select", {}).get("radon_reference_level")
    assert entry is not None, f"{path.name}: entity.select.radon_reference_level"
    assert entry.get("state") == {
        "100": "100 Bq/m³",
        "200": "200 Bq/m³",
        "300": "300 Bq/m³",
    }


_UNSUPPORTED_CHALLENGE = {
    "en": (
        "Your Radoff account still has the temporary password from the "
        "invitation email. Sign in once to the Radoff app or website and "
        "choose your own password, then {retry}"
    ),
    "it": (
        "Il tuo account Radoff ha ancora la password temporanea dell'email "
        "d'invito. Accedi una volta all'app o al sito Radoff e scegli la tua "
        "password, poi {retry}"
    ),
}
_RETRY = {
    "en": (
        "try adding the integration again with it.",
        "start this repair again.",
        "reload the integration, and Home Assistant will ask for your password "
        "again if it is still needed.",
    ),
    "it": (
        "riprova ad aggiungere l'integrazione con quella.",
        "riavvia questa riparazione.",
        "ricarica l'integrazione: Home Assistant ti chiederà di nuovo la "
        "password, se serve ancora.",
    ),
}


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
def test_the_unsupported_challenge_texts_name_the_temporary_password(
    path: Path,
) -> None:
    """The `unsupported_challenge` texts, the re-auth one included, say what the user does, in their language."""
    language = "it" if path.name == "it.json" else "en"
    add, repair, reauth = _RETRY[language]
    template = _UNSUPPORTED_CHALLENGE[language]
    doc = DOCS[path]
    assert doc["config"]["abort"]["unsupported_challenge"] == template.format(retry=add)
    assert doc["config"]["abort"]["reauth_unsupported_challenge"] == template.format(
        retry=reauth
    )
    for issue in ("missing_domain_prefix", "domain_access_denied"):
        abort = doc["issues"][issue]["fix_flow"]["abort"]
        assert abort["unsupported_challenge"] == template.format(retry=repair)


_NO_SUPPORTED_DEVICES_END = {
    "en": (
        "Submit to add the integration anyway. A Now+ or a Sense added to the "
        "domain later in the Radoff app appears at the next poll."
    ),
    "it": (
        "Conferma per aggiungere comunque l'integrazione. Un Now+ o un Sense "
        "aggiunto in seguito al dominio dall'app Radoff compare al prossimo "
        "aggiornamento."
    ),
}


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
def test_the_no_supported_devices_step_says_a_new_device_appears_at_the_next_poll(
    path: Path,
) -> None:
    """The warning for a domain with no device does not tell to reload for a device added later."""
    language = "it" if path.name == "it.json" else "en"
    text = DOCS[path]["config"]["step"]["no_supported_devices"]["description"]
    assert text.endswith(_NO_SUPPORTED_DEVICES_END[language])
    assert "reload" not in text.lower()
    assert "ricarica" not in text.lower()


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
def test_no_text_cites_multi_factor_authentication(path: Path) -> None:
    """No text of the integration speaks of multi-factor authentication."""
    text = path.read_text(encoding="utf-8").lower()
    assert "multi-factor" not in text
    assert "più fattori" not in text


def test_the_italian_texts_accent_the_word_gia() -> None:
    """No Italian text writes `già` without its accent."""
    text = (TRANSLATIONS_DIR / "it.json").read_text(encoding="utf-8")
    assert re.findall(r"\bgia\b", text, re.IGNORECASE) == []


def _form_steps(doc: dict) -> dict[str, dict]:
    """Every flow step with form fields, by dotted location: config, options, repairs."""
    flows = {"config": doc.get("config", {}), "options": doc.get("options", {})}
    for issue, body in doc.get("issues", {}).items():
        if "fix_flow" in body:
            flows[f"issues.{issue}.fix_flow"] = body["fix_flow"]
    return {
        f"{flow}.step.{step}": body
        for flow, content in flows.items()
        for step, body in content.get("step", {}).items()
        if "data" in body
    }


@pytest.mark.parametrize("path", TRANSLATION_PATHS, ids=lambda p: p.name)
def test_every_form_field_has_a_description(path: Path) -> None:
    """Every field of every flow step is described, in each language."""
    steps = _form_steps(DOCS[path])
    assert steps, f"{path.name}: no flow step with fields found"
    for location, body in steps.items():
        described = body.get("data_description", {})
        assert set(described) == set(body["data"]), (
            f"{path.name} {location}: fields {sorted(body['data'])}, "
            f"described {sorted(described)}"
        )
        assert all(described.values()), f"{path.name} {location}: empty description"
