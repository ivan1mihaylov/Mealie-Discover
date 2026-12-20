"""Diagnostics for Mealie Discover: Settings → Devices & services → ⋮ → Download diagnostics.

What an issue report needs - which sources are set up, whether Mealie's recipe
list could be read, how much is kept in memory - without the Mealie token or
the YouTube key.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_MEALIE_TOKEN, CONF_YOUTUBE_KEY

TO_REDACT = {CONF_MEALIE_TOKEN, CONF_YOUTUBE_KEY}
REDACTED = "**REDACTED**"


def _redact(settings: dict[str, Any]) -> dict[str, Any]:
    return {
        key: REDACTED if key in TO_REDACT and value else value
        for key, value in settings.items()
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return what is worth attaching to an issue."""
    discovery = entry.runtime_data
    known = discovery._known  # noqa: SLF001 - counted, not shown
    return {
        "entry": {"data": _redact(dict(entry.data)), "options": _redact(dict(entry.options))},
        "providers": discovery.providers,
        "social_to_mealie": discovery.social,
        "recipes_in_mealie": {
            "with_source_address": None if known is None else len(known),
            "error": discovery.known_error,
        },
        "youtube_searches_cached": len(discovery._youtube_cache),  # noqa: SLF001
        "importable_results": len(discovery.allowed),
    }
