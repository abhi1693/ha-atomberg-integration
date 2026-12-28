"""Use LAN reachability to request motor state, never to infer it."""

import asyncio
import json
import logging
import os
import socket
from datetime import timedelta
from ipaddress import IPv4Address

from homeassistant.helpers.event import async_track_time_interval
from icmplib import async_ping

from .api import CloudApiQuotaExceeded

_LOGGER = logging.getLogger(__name__)


async def reachable(host: str) -> bool:
    """Resolve each time so a DNS change does not require a restart."""
    try:
        async with asyncio.timeout(2):
            addresses = await asyncio.get_running_loop().getaddrinfo(
                host.rstrip(".") + ".", None, family=socket.AF_INET
            )
            address = IPv4Address(addresses[0][4][0])
            if not address.is_private or address.is_loopback or address.is_link_local:
                return False
            reply = await async_ping(str(address), count=1, timeout=1, privileged=False)
            return reply.is_alive
    except (OSError, TimeoutError, IndexError):
        return False


class ReconnectMonitor:
    """Batch simultaneous arrivals and avoid polling known online fans."""

    def __init__(self, coordinator):
        """Register optional local probes and a shared confirmation timer."""
        self.coordinator = coordinator
        self.pending = {}
        self.busy = False
        self.stopped = False
        hosts = json.loads(os.environ.get("ATOMBERG_PROBE_HOSTS", "{}"))
        self.targets = {
            device: hosts[device.name]
            for device in coordinator.devices
            if device.name in hosts
        }
        for device in coordinator.devices:
            if device.state["is_online"] and device.state.get("power") is None:
                self.arrived(device)
        self.cancel = async_track_time_interval(
            coordinator.hass, self.tick, timedelta(seconds=3)
        )

    def stop(self):
        """Cancel polling and invalidate any in-flight results."""
        self.stopped = True
        self.cancel()
        self.pending.clear()

    def arrived(self, device):
        """Give the fan three opportunities to report after boot."""
        self.pending[device] = (object(), 3)

    def departed(self, device):
        """Invalidate any pending check on loss of power."""
        self.pending.pop(device, None)

    async def tick(self, _now):
        """Check offline devices concurrently without overlapping ticks."""
        if self.busy or self.stopped:
            return
        self.busy = True
        try:
            offline = [d for d in self.targets if not d.state["is_online"]]
            replies = await asyncio.gather(
                *(reachable(self.targets[d]) for d in offline), return_exceptions=True
            )
            if self.stopped:
                return
            for device, reply in zip(offline, replies, strict=True):
                if reply is True and not device.state["is_online"]:
                    device.update_state(
                        {"is_online": True, "power": None, "power_pending": False}
                    )
                    self.arrived(device)
            if self.pending:
                self.publish()
                await self.confirm()
        finally:
            self.busy = False

    def publish(self):
        """Update entities without resetting the normal cloud schedule."""
        coordinator = self.coordinator
        coordinator.async_set_local_updated_data(
            coordinator._all_device_states("reconnect")
        )

    async def confirm(self):
        """Only apply readings for the same arrival, still awaiting power."""
        batch = self.pending.copy()
        try:
            states = await self.coordinator.api.async_get_device_state(
                [d.id for d in batch], call_type="reconnect"
            )
        except CloudApiQuotaExceeded:
            states = []
            batch = {d: (token, 1) for d, (token, _) in batch.items()}
        except Exception as err:
            _LOGGER.warning("Atomberg reconnect check failed: %s", type(err).__name__)
            states = []
        readings = {s["device_id"]: s for s in states or []}
        for device, (token, attempts) in batch.items():
            if self.pending.get(device, (None,))[0] is not token:
                continue
            self.pending.pop(device)
            current = device.state
            if not current["is_online"] or current.get("power") is not None:
                continue
            state = readings.get(device.id, {})
            if (
                state.get("is_online")
                and isinstance(state.get("power"), bool)
                and (
                    not current.get("ts_epoch_seconds")
                    or state.get("ts_epoch_seconds", 0) > current["ts_epoch_seconds"]
                )
            ):
                device.update_state(state)
            elif attempts > 1:
                self.pending[device] = (token, attempts - 1)
        if not self.stopped:
            self.publish()
