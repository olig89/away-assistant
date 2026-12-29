"""Clean before the return, on or off."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import AwayAssistantConfigEntry
from .entity import AwayEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: AwayAssistantConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([CleanBeforeReturn(entry.runtime_data)])


class CleanBeforeReturn(AwayEntity, SwitchEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:robot-vacuum"

    def __init__(self, manager) -> None:
        super().__init__(manager, "clean_before_return")

    @property
    def is_on(self) -> bool:
        return self.manager.clean_before_return

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.manager.async_set_value("clean_before_return", True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.manager.async_set_value("clean_before_return", False)
