"""
The brand images shipped in the integration and how Home Assistant serves them.

Covers: the file set, the home-assistant/brands image specification, the dark
variant, and the images served by the `brands` component with its fallbacks.
"""

from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_custom_components
from homeassistant.setup import async_setup_component
from PIL import Image

from custom_components.radoff.const import DOMAIN

BRAND_DIR = (
    Path(__file__).resolve().parent.parent / "custom_components" / DOMAIN / "brand"
)

ICONS = {"icon.png": 256, "icon@2x.png": 512}
LOGOS = {"logo.png": (128, 256), "dark_logo.png": (128, 256)}

# Requested image -> shipped file Home Assistant answers with.
SERVED = {
    "icon.png": "icon.png",
    "icon@2x.png": "icon@2x.png",
    "logo.png": "logo.png",
    "dark_logo.png": "dark_logo.png",
    "logo@2x.png": "logo.png",
    "dark_icon.png": "icon.png",
    "dark_icon@2x.png": "icon@2x.png",
}


def _open(name: str) -> Image.Image:
    with Image.open(BRAND_DIR / name) as image:
        assert image.format == "PNG", name
        return image.convert("RGBA")


def test_the_brand_folder_holds_exactly_the_shipped_images() -> None:
    """`brand/` holds the two icons, the logo and its dark variant, and nothing else."""
    assert BRAND_DIR.is_dir()
    assert {path.name for path in BRAND_DIR.iterdir()} == set(ICONS) | set(LOGOS)


@pytest.mark.parametrize(("name", "side"), ICONS.items())
def test_icons_are_square_at_their_specified_size(name: str, side: int) -> None:
    """Each icon is a square PNG of the size the brands specification sets."""
    assert _open(name).size == (side, side)


@pytest.mark.parametrize(("name", "bounds"), LOGOS.items())
def test_logos_have_their_shortest_side_in_the_specified_range(
    name: str, bounds: tuple[int, int]
) -> None:
    """Each logo is a landscape PNG whose shortest side is within the specified range."""
    width, height = _open(name).size
    assert width >= height
    assert bounds[0] <= height <= bounds[1]


@pytest.mark.parametrize("name", [*ICONS, *LOGOS])
def test_images_are_transparent_and_trimmed(name: str) -> None:
    """Each image has a transparent background and no empty border."""
    alpha = _open(name).getchannel("A")
    assert alpha.getextrema()[0] == 0
    assert alpha.getbbox() == (0, 0, *alpha.size)


def test_the_dark_logo_differs_from_the_logo_only_in_colour() -> None:
    """`dark_logo.png` keeps the size and alpha channel of `logo.png` and changes its colours."""
    logo, dark = _open("logo.png"), _open("dark_logo.png")
    assert dark.size == logo.size
    assert dark.getchannel("A").tobytes() == logo.getchannel("A").tobytes()
    assert dark.tobytes() != logo.tobytes()


async def test_home_assistant_sees_the_integration_branding(
    hass: HomeAssistant,
) -> None:
    """The loaded custom integration reports brand images of its own."""
    integration = (await async_get_custom_components(hass))[DOMAIN]
    assert integration.has_branding


@pytest.mark.parametrize(("requested", "shipped"), SERVED.items())
async def test_the_brands_api_serves_the_shipped_images(
    hass: HomeAssistant, hass_client: Any, requested: str, shipped: str
) -> None:
    """The brands API answers each image, or its fallback, with the shipped file."""
    assert await async_setup_component(hass, "brands", {})
    client = await hass_client()

    response = await client.get(f"/api/brands/integration/{DOMAIN}/{requested}")

    assert response.status == 200
    assert await response.read() == (BRAND_DIR / shipped).read_bytes()
