"""Data update coordinator for the Atomberg integration."""

from datetime import timedelta
from functools import partial
from logging import getLogger
from typing import Literal

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_STATE_CHANGED, STATE_HOME
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import AtombergCloudAPI, CloudApiQuotaExceeded, get_device_cache
from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_SERIES,
    CONF_DISPLAY_NAME,
    CONF_IP_ADDRESS,
    MANUFACTURER,
    UNKNOWN_SERIES,
)
from .device import (
    ATTR_BRIGHTNESS,
    ATTR_IS_ONLINE,
    ATTR_LED,
    ATTR_LIGHT_MODE,
    ATTR_POWER,
    ATTR_SLEEP,
    ATTR_SPEED,
    ATTR_TIMER_HOURS,
    ATTR_TIMER_TIME_ELAPSED_MINS,
    LIGHT_MODE_DAYLIGHT,
    AtombergDevice,
    local_commands_only,
)
from .reconnect import ReconnectMonitor
from .udp_listener import UDPListener

_LOGGER = getLogger(__name__)

COMMAND_RECONCILE_DELAY_SECONDS = 3


_LOCAL_INITIAL_STATE = {
    ATTR_POWER: False,
    ATTR_LED: False,
    ATTR_SLEEP: False,
    ATTR_SPEED: 1,
    ATTR_TIMER_HOURS: 0,
    ATTR_TIMER_TIME_ELAPSED_MINS: 0,
    ATTR_IS_ONLINE: False,
    ATTR_BRIGHTNESS: 1,
    ATTR_LIGHT_MODE: LIGHT_MODE_DAYLIGHT,
}


class AtombergDataUpdateCoordinator(DataUpdateCoordinator):
    """Atomberg data update coordinator."""

    hybrid = False

    def __init__(
        self,
        hass: HomeAssistant,
        api: AtombergCloudAPI | None,
        udp_listener: UDPListener,
        config_entry: ConfigEntry,
    ) -> None:
        """Init data update coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{MANUFACTURER} Coordinator",
            update_interval=timedelta(minutes=30) if api is not None else None,
        )

        self.api = api
        self.udp_listener = udp_listener
        if api is not None:
            # Cloud mode: build device list from API inventory.
            self.devices = [
                AtombergDevice(data=data, hass=hass, api=api, config_entry=config_entry)
                for data in api.device_list.values()
            ]
        else:
            # Local UDP mode: single device from config entry data.
            cfg = config_entry
            self.devices = [
                AtombergDevice(
                    data={
                        "device_id": cfg.data[CONF_DEVICE_ID],
                        "name": cfg.data[CONF_DISPLAY_NAME],
                        "series": cfg.data.get(CONF_DEVICE_SERIES, UNKNOWN_SERIES),
                        "model": "Atomberg Fan",
                        "state": dict(_LOCAL_INITIAL_STATE),
                        "ip_address": cfg.data.get(CONF_IP_ADDRESS) or None,
                    },
                    api=None,
                    hass=hass,
                    config_entry=cfg,
                )
            ]

        self._devices_by_mac = {device.mac: device for device in self.devices}
        self._cancel_command_reconciliation = None
        self._command_revision = 0
        self._unloaded = False

        self.hybrid = api is not None and local_commands_only()
        self.pending = {}
        self.reconnect = ReconnectMonitor(self) if api is not None else None
        if self.reconnect:
            self.config_entry.async_on_unload(self.reconnect.stop)

        # Local broadcasts must not postpone the fixed cloud polling interval.
        self.udp_listener.add_callback(
            self.config_entry, self.async_set_local_updated_data
        )
        if api is None:
            return
        self.config_entry.async_on_unload(
            self.hass.bus.async_listen(
                EVENT_STATE_CHANGED, self._async_handle_tracker_state
            )
        )
        self.config_entry.async_on_unload(self._stop_checks)

    @callback
    def _stop_checks(self):
        self._unloaded = True
        self.pending.clear()
        self._async_cancel_command_reconciliation()

    async def _async_update_data(self) -> dict:
        """Refresh device availability and state from the cloud API."""
        try:
            data = await self._async_refresh_cloud_state(
                "poll", "cloud", self._command_revision
            )
        except UpdateFailed:
            if not self.hybrid:
                raise
            _LOGGER.warning(
                "Cloud polling failed, keeping local fan controls available"
            )
            data = None
        return data or self._all_device_states("local")

    async def _async_refresh_cloud_state(
        self,
        call_type: Literal["setup", "poll", "command"],
        source: str,
        expected_command_revision: int | None = None,
    ) -> dict | None:
        """Fetch, publish and persist authoritative cloud device states."""
        device_ids = [device.id for device in self.devices]
        try:
            states = await self.api.async_get_device_state(
                device_ids, call_type=call_type
            )
        except CloudApiQuotaExceeded as err:
            _LOGGER.warning("Skipping Atomberg cloud refresh: %s", err)
            return self._all_device_states("quota")
        except Exception as err:
            raise UpdateFailed("Unable to refresh Atomberg cloud state") from err

        if states is None:
            raise UpdateFailed("Atomberg cloud state response was unsuccessful")

        if (
            expected_command_revision is not None
            and expected_command_revision != self._command_revision
        ):
            _LOGGER.debug(
                "Discarding Atomberg cloud state for superseded command revision %d",
                expected_command_revision,
            )
            return None

        states_by_id = {state["device_id"]: state for state in states}
        for device in self.devices:
            if state := states_by_id.get(device.id):
                if (
                    self.hybrid
                    and state.get("is_online")
                    and isinstance(state.get("power"), bool)
                ):
                    state["power_pending"] = False
                device.update_state(state)
                if cached_device := self.api.device_list.get(device.id):
                    cached_device["state"] = device.state

        await get_device_cache(self.hass).async_save(self.api.device_list)
        if self.hybrid:
            # Saving the cache yielded to the event loop. Never republish a stale snapshot.
            return self._all_device_states(source)
        return {"source": source, "devices": states_by_id}

    @callback
    def async_schedule_command_reconciliation(self) -> None:
        """Debounce one authoritative cloud refresh after successful commands."""
        self._async_cancel_command_reconciliation()
        command_revision = self._command_revision
        self._cancel_command_reconciliation = async_call_later(
            self.hass,
            COMMAND_RECONCILE_DELAY_SECONDS,
            partial(self._async_reconcile_command_states, command_revision),
        )

    @callback
    def _async_cancel_command_reconciliation(self) -> None:
        """Cancel a pending command reconciliation callback."""
        if self._cancel_command_reconciliation is None:
            return
        self._cancel_command_reconciliation()
        self._cancel_command_reconciliation = None

    async def _async_reconcile_command_states(
        self, command_revision: int, _now
    ) -> None:
        """Replace optimistic command state with authoritative cloud state."""
        self._cancel_command_reconciliation = None
        if self.hybrid:
            await self._verify_local_commands()
            return
        try:
            data = await self._async_refresh_cloud_state(
                "command",
                "command-confirmed",
                expected_command_revision=command_revision,
            )
        except UpdateFailed as err:
            _LOGGER.warning("Unable to confirm Atomberg command state: %s", err)
            return
        if data is None:
            return
        self.async_set_updated_data(data)

    async def _verify_local_commands(self):
        """One read per batch. A delayed result must never undo a newer action."""
        batch = self.pending.copy()
        if not batch:
            return
        try:
            readings = await self.api.async_get_device_state(
                list(batch), call_type="verify"
            )
        except Exception as err:
            _LOGGER.warning(
                "Local fan commands remain unconfirmed: %s", type(err).__name__
            )
            readings = []
        if self._unloaded:
            return
        by_id = {s["device_id"]: s for s in readings or []}
        for device in self.devices:
            request = batch.get(device.id)
            if request is None or self.pending.get(device.id) is not request:
                continue
            del self.pending[device.id]
            state = by_id.get(device.id)
            if (
                not state
                or not state.get("is_online")
                or not isinstance(state.get("power"), bool)
            ):
                continue
            previous = device.state.get("ts_epoch_seconds")
            if previous and (state.get("ts_epoch_seconds") or 0) <= previous:
                continue
            # Never roll back an unrelated LED change while confirming a motor command.
            fields = {
                "power",
                "speed",
                "sleep",
                "timer_hours",
                "timer_time_elapsed_mins",
                "ts_epoch_seconds",
            }
            device.update_state(
                {
                    **{k: v for k, v in state.items() if k in fields},
                    "power_pending": False,
                }
            )
            self.api.device_list[device.id]["state"] = state
        self.async_set_local_updated_data(self._all_device_states("verified"))
        if readings:
            await get_device_cache(self.hass).async_save(self.api.device_list)

    @callback
    def async_received_state(self, device, state):
        """Drop speed-only checks when a matching broadcast arrives."""
        request = self.pending.get(device.id)
        if (
            request
            and set(request) == {"speed"}
            and state.get("speed") == request["speed"]
        ):
            self.pending.pop(device.id)
        if "power" in state:
            state["power_pending"] = False

    @callback
    def _async_handle_tracker_state(self, event: Event) -> None:
        """Refresh LAN presence when a matching network tracker changes."""
        entity_id = event.data.get("entity_id", "")
        if not entity_id.startswith("device_tracker."):
            return

        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        state_with_mac = new_state or old_state
        if state_with_mac is None or not (mac := state_with_mac.attributes.get("mac")):
            return
        device = self._devices_by_mac.get(format_mac(mac))
        if device is None:
            return

        online = bool(
            new_state is not None
            and new_state.state == STATE_HOME
            and (ip_address := new_state.attributes.get("ip"))
        )
        device.update_ip_address(ip_address if online else None)
        update = {"is_online": online}
        if online and not device.state["is_online"]:
            # A network arrival cannot confirm a motor setting from before power loss.
            update["power"] = None
            update["power_pending"] = False
            self.reconnect.arrived(device)
        if not online:
            self.reconnect.departed(device)
            if self.hybrid:
                self.pending.pop(device.id, None)
        device.update_state(update)
        self.async_set_local_updated_data(self._all_device_states("presence"))

    @callback
    def async_set_local_updated_data(self, data: dict) -> None:
        """Publish local data without postponing scheduled cloud polling."""
        self.data = data
        self.last_update_success = True
        self.async_update_listeners()

    @callback
    def async_publish_device_state(self, device: AtombergDevice) -> None:
        """Publish requested state now and schedule cloud confirmation."""
        self._command_revision += 1
        if self.hybrid:
            sent, device.sent = device.sent, {}
            fields = {
                k: v
                for k, v in sent.items()
                if k in {"power", "speed", "sleep", "timer"}
            }
            if fields:
                self.pending[device.id] = {**self.pending.get(device.id, {}), **fields}
                self.async_schedule_command_reconciliation()
            self.async_set_local_updated_data(self._all_device_states("command"))
            return
        devices = dict((self.data or {}).get("devices", {}))
        devices[device.id] = device.state
        self.async_set_updated_data({"source": "command", "devices": devices})
        if device.last_command_used_cloud:
            self.async_schedule_command_reconciliation()

    def _all_device_states(self, source: str) -> dict:
        """Build coordinator data from the most recently known device state."""
        return {
            "source": source,
            "devices": {device.id: device.state for device in self.devices},
        }

    @callback
    def async_set_initial_data(self) -> None:
        """Seed entities from setup without repeating the cloud state call."""
        self.async_set_updated_data(self._all_device_states("setup"))
