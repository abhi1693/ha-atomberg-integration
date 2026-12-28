"""Exercise production local-only writes and selective cloud verification."""

import os
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.atomberg.api import AtombergCloudAPI, CloudApiQuotaExceeded
from custom_components.atomberg.coordinator import AtombergDataUpdateCoordinator
from custom_components.atomberg.device import AtombergDevice
from custom_components.atomberg.udp_listener import UDPListener
from tests.test_cloud_quota import create_budget


class HybridTests(unittest.IsolatedAsyncioTestCase):
    """Check hybrid operation without sending any real network traffic."""

    def setUp(self):
        """Simulate a cloud inventory and two DNS names."""
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "ATOMBERG_LOCAL_ONLY": "1",
                    "ATOMBERG_PROBE_HOSTS": '{"A":"a.fan.home","B":"b.fan.home"}',
                },
            )
        )
        self.hass = Mock()
        self.hass.states.async_all.return_value = []
        self.api = Mock()
        self.api.device_list = {}
        self.api.async_get_device_state = AsyncMock()
        self.api.async_send_command = AsyncMock()
        c = self.c = object.__new__(AtombergDataUpdateCoordinator)
        c.hass = self.hass
        c.api = self.api
        c.hybrid = True
        c.devices = []
        c.pending = {}
        c.async_update_listeners = Mock()
        c._command_revision = 0
        c._unloaded = False
        c._cancel_command_reconciliation = None
        for i, name in enumerate("AB"):
            data = {
                "name": name,
                "series": "I4",
                "device_id": f"{i:012d}",
                "state": {
                    "is_online": True,
                    "power": True,
                    "speed": 4,
                    "ts_epoch_seconds": 100,
                },
            }
            self.api.device_list[data["device_id"]] = data
            c.devices.append(AtombergDevice(data, self.api, self.hass))
        self.a, self.b = c.devices
        self.schedule = self.enterContext(
            patch("custom_components.atomberg.coordinator.async_call_later")
        )
        self.send = self.enterContext(
            patch.object(AtombergDevice, "_send_local_command", return_value=True)
        )
        self.dns = self.enterContext(
            patch(
                "asyncio.base_events.BaseEventLoop.getaddrinfo",
                new_callable=AsyncMock,
                return_value=[(0, 0, 0, 0, ("192.168.1.25", 0))],
            )
        )
        self.enterContext(
            patch(
                "custom_components.atomberg.coordinator.get_device_cache",
                return_value=AsyncMock(),
            )
        )

    async def test_local_power_and_group_confirmation(self):
        """Two fan shutdowns wait for one independent read."""
        for d in self.c.devices:
            await d.async_turn_off()
            self.c.async_publish_device_state(d)
            assert d.state["power_pending"]
        self.api.async_send_command.assert_not_called()
        assert self.send.call_count == 2
        assert self.schedule.call_args.args[1] == 3
        self.api.async_get_device_state.return_value = [
            {
                "device_id": d.id,
                "is_online": True,
                "power": False,
                "ts_epoch_seconds": 101,
            }
            for d in self.c.devices
        ]
        await self.c._verify_local_commands()
        self.api.async_get_device_state.assert_awaited_once_with(
            [self.a.id, self.b.id], call_type="verify"
        )
        assert all(
            not d.state["power_pending"] and not d.state["power"]
            for d in self.c.devices
        )

    async def test_stale_or_superseded(self):
        """Old readings cannot confirm a power change or undo a newer command."""
        await self.a.async_turn_off()
        self.c.async_publish_device_state(self.a)
        self.api.async_get_device_state.return_value = [
            {
                "device_id": self.a.id,
                "ts_epoch_seconds": 100,
                "is_online": True,
                "power": True,
            }
        ]
        await self.c._verify_local_commands()
        assert self.a.state["power_pending"]
        assert not self.a.state["power"]

        async def supersede(*args, **kwargs):
            await self.a.async_turn_on()
            self.c.async_publish_device_state(self.a)
            return [
                {
                    "device_id": self.a.id,
                    "ts_epoch_seconds": 110,
                    "is_online": True,
                    "power": False,
                }
            ]

        await self.a.async_turn_off()
        self.c.async_publish_device_state(self.a)
        self.api.async_get_device_state.side_effect = supersede
        await self.c._verify_local_commands()
        assert self.a.state["power_pending"] and self.a.state["power"]

    async def test_led(self):
        """LED changes alone never request confirmation."""
        await self.a.async_send_light_command({"led": True})
        self.c.async_publish_device_state(self.a)
        self.send.assert_called_once_with({"led": True})
        self.schedule.assert_not_called()
        self.api.async_send_command.assert_not_called()

    async def test_no_fallback(self):
        """An unresolvable device cannot trigger a cloud write."""
        self.dns.side_effect = OSError
        with pytest.raises(HomeAssistantError):
            await self.a.async_turn_on()
        self.send.assert_not_called()
        self.api.async_send_command.assert_not_called()
        with pytest.raises(HomeAssistantError):
            await AtombergCloudAPI(self.hass, "key", "token").async_send_command(
                self.a.id, {"power": True}
            )

    async def test_broadcast(self):
        """Only the final speed matters, and a real UDP report saves a read."""
        for speed in (2, 5):
            await self.a.async_set_speed(speed)
            self.c.async_publish_device_state(self.a)
        self.c.async_received_state(self.a, {"speed": 2})
        assert self.c.pending
        self.c.async_received_state(self.a, {"speed": 5})
        await self.c._verify_local_commands()
        self.api.async_get_device_state.assert_not_called()

    async def test_sleep_timer_power(self):
        """Sleep, timer and multi-packet power-on each require confirmation."""
        for command in (
            self.a.async_turn_on_sleep_mode(),
            self.a.async_set_timer(1),
            self.a.async_turn_on_at_speed(5),
        ):
            await command
            self.c.async_publish_device_state(self.a)
            assert self.c.pending.pop(self.a.id)
        assert self.send.call_count == 4
        self.api.async_send_command.assert_not_called()

    async def test_verify_limit(self):
        """Verifications stop without exhausting polling or reconnect allowance."""
        budget = create_budget()
        budget._calls = [
            {"kind": "verify", "timestamp": time.time()} for _ in range(150)
        ]
        with pytest.raises(CloudApiQuotaExceeded):
            await budget.async_acquire("verify")
        await budget.async_acquire("poll")

    async def test_quota_failure(self):
        """Failure to confirm cannot count as verified shutdown."""
        await self.a.async_turn_off()
        self.c.async_publish_device_state(self.a)
        self.api.async_get_device_state.side_effect = CloudApiQuotaExceeded("blocked")
        await self.c._verify_local_commands()
        assert self.a.state["power_pending"]
        self.send.assert_called_once()

    async def test_v3_local_entry(self):
        """Local discovery entries can send without any cloud inventory."""
        listener = UDPListener(self.hass)
        messages = []
        listener.add_callback("discovery", messages.append)
        listener.datagram_received(b"001122334455_I4", ("192.168.1.1", 5625))
        assert messages[0]["device_series"] == "I4"
        d = AtombergDevice(
            {**messages[0], "name": "local", "series": "I4", "state": {}},
            None,
            self.hass,
        )
        assert d.restore_state({"speed": 3})
        await d.async_turn_on()
        self.send.assert_called_once_with({"power": True})
        self.dns.assert_not_called()
