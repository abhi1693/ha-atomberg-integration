"""Support for Atomberg Fans."""

from logging import getLogger
from typing import Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util.percentage import (
    ordered_list_item_to_percentage,
    percentage_to_ordered_list_item,
)

from .const import CONF_CONTROL_METHOD, ControlMethod
from .coordinator import AtombergDataUpdateCoordinator
from .device import ATTR_POWER, ATTR_SPEED, AtombergDevice
from .entity import AtombergEntity, platform_async_setup_entry
from .ir_fan import async_setup_entry as ir_fan_async_setup_entry

_LOGGER = getLogger(__name__)

ORDERED_FAN_SPEEDS = range(1, 7)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up fan entities — routes to IR or cloud implementation."""
    if entry.data.get(CONF_CONTROL_METHOD) == ControlMethod.IR:
        await ir_fan_async_setup_entry(hass, entry, async_add_entities)
        return

    await platform_async_setup_entry(hass, entry, async_add_entities, AtombergFanEntity)


class AtombergFanEntity(AtombergEntity, FanEntity):
    """Atomberg Fan."""

    _attr_supported_features = (
        FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
        | FanEntityFeature.SET_SPEED
    )

    def __init__(
        self,
        coordinator: AtombergDataUpdateCoordinator,
        device: AtombergDevice,
    ) -> None:
        """Init Atomberg Fan."""
        super().__init__(coordinator, device, _LOGGER)

        self._attr_unique_id = self._get_unique_id(Platform.FAN)
        self._attr_name = self._device.name

    async def async_update(self) -> None:
        """Run an immediate reachability check for an unavailable fan."""
        if not self.enabled:
            return
        monitor = self.coordinator.reconnect
        if (
            monitor
            and self._device in monitor.targets
            and (not self.available or self.is_on is None)
        ):
            await monitor.retry(self._device)
            return
        await super().async_update()

    @property
    def is_on(self) -> bool | None:
        """Whether the fan is on."""
        return self.device_state[ATTR_POWER]

    @property
    def extra_state_attributes(self):
        """Expose unconfirmed power so shutdown automations can wait."""
        return {"power_pending": self.device_state.get("power_pending", False)}

    @property
    def speed_count(self) -> int:
        """Return the number of speeds the fan supports."""
        return len(ORDERED_FAN_SPEEDS)

    @property
    def percentage(self) -> int:
        """Get fan speed in percentage."""
        return ordered_list_item_to_percentage(
            ORDERED_FAN_SPEEDS,
            self.device_state.get(ATTR_SPEED, ORDERED_FAN_SPEEDS[0]),
        )

    async def async_set_percentage(self, percentage: int) -> None:
        """Set the speed percentage of the fan."""
        if percentage == 0:
            changed = await self._device.async_turn_off()
        else:
            changed = await self._device.async_set_speed(
                percentage_to_ordered_list_item(
                    ORDERED_FAN_SPEEDS, percentage=percentage
                )
            )
        if changed:
            self.publish_command_state()

    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Turn on the entity, optionally at a selected discrete speed."""
        if percentage is None:
            changed = await self._device.async_turn_on()
        else:
            changed = await self._device.async_turn_on_at_speed(
                percentage_to_ordered_list_item(
                    ORDERED_FAN_SPEEDS, percentage=percentage
                )
            )
        if changed:
            self.publish_command_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the entity."""
        if await self._device.async_turn_off():
            self.publish_command_state()
