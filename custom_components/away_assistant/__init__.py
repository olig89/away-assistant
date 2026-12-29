"""Away Assistant: one switch for "we're away".

The decisions live in ``core/`` (no Home Assistant imports); ``manager.py`` runs them inside Home Assistant.
"""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .manager import AwayAssistant

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.DATETIME,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type AwayAssistantConfigEntry = ConfigEntry[AwayAssistant]


SERVICE_IMPORT_DAY = "import_day"
IMPORT_DAY_SCHEMA = vol.Schema(
    {
        vol.Required("day"): vol.All(cv.date, lambda d: d.isoformat()),
        vol.Required("lights"): {cv.entity_id: list},
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async def import_day(call: ServiceCall) -> ServiceResponse:
        entries = [e for e in hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED]
        if not entries:
            raise ServiceValidationError("Away Assistant isn't set up")
        return await entries[0].runtime_data.async_import_day(call.data["day"], call.data["lights"])

    hass.services.async_register(
        DOMAIN, SERVICE_IMPORT_DAY, import_day, schema=IMPORT_DAY_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: AwayAssistantConfigEntry) -> bool:
    manager = AwayAssistant(hass, entry)
    await manager.async_start()
    entry.runtime_data = manager
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: AwayAssistantConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: AwayAssistantConfigEntry) -> None:
    """Removing the integration deletes its store (and with it anything still saved to put back)."""
    from homeassistant.helpers.storage import Store

    from .const import STORAGE_VERSION

    store: Store[dict] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
    data = await store.async_load() or {}
    saved = data.get("saved", {})
    kinds = [*saved.values(), (data.get("clean") or {}).get("switches", {})]
    held = [f"{entity_id} → {value}" for kind in kinds for entity_id, value in kind.items()]
    if held:
        from homeassistant.components import persistent_notification

        persistent_notification.async_create(
            hass,
            "Away Assistant was removed while it still held these to put back. Set them by hand:\n- " + "\n- ".join(held),
            "Away Assistant removed",
            f"{DOMAIN}_removed",
        )
    await store.async_remove()
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.day").async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: AwayAssistantConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop()
    return unloaded
