"""Validate physical power loss and LAN return without sending commands."""

import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.atomberg.api import CloudApiQuotaExceeded
from custom_components.atomberg.fan import AtombergFanEntity
from custom_components.atomberg.reconnect import ReconnectMonitor, reachable


class ReconnectTests(unittest.IsolatedAsyncioTestCase):
    """Simulate the motor state before and after wall power returns."""

    def setUp(self):
        """Start with a stale running fan."""
        self.fan = Mock(id="one")
        self.fan.state = {"is_online": False, "power": True, "ts_epoch_seconds": 50}
        self.fan.update_state.side_effect = self.fan.state.update
        self.coordinator = Mock(devices=[self.fan])
        self.read = self.coordinator.api.async_get_device_state = AsyncMock()
        with patch("custom_components.atomberg.reconnect.async_track_time_interval"):
            self.monitor = ReconnectMonitor(self.coordinator)
        self.monitor.targets = {self.fan: "fan.home"}
        self.enterContext(
            patch("custom_components.atomberg.reconnect.reachable", return_value=True)
        )

    async def test_forced_update_routes_to_probe(self):
        """The generic entity refresh goes through the per-device reconnect path."""
        fan = object.__new__(AtombergFanEntity)
        fan._device = self.fan
        fan._attr_device_state = self.fan.state
        fan.coordinator = self.coordinator
        self.coordinator.reconnect = self.monitor
        self.read.return_value = []
        await fan.async_update()
        self.read.assert_awaited_once_with(["one"], call_type="reconnect")
        self.coordinator.async_request_refresh.assert_not_called()

    async def test_manual_retry_only_checks_target(self):
        """A manual probe cannot wake a fan or consume another fan's attempts."""
        other = Mock(id="two")
        self.monitor.arrived(other)
        self.read.return_value = [
            {
                "device_id": "one",
                "is_online": True,
                "power": False,
                "ts_epoch_seconds": 51,
            }
        ]
        await self.monitor.retry(self.fan)
        self.read.assert_awaited_once_with(["one"], call_type="reconnect")
        assert self.fan.state["power"] is False
        assert self.monitor.pending[other][1] == 3
        self.fan._send_local_command.assert_not_called()
        self.coordinator.api.async_send_command.assert_not_called()

    async def test_manual_retry_offline(self):
        """An offline probe costs no cloud calls and duplicate taps are coalesced."""
        with patch(
            "custom_components.atomberg.reconnect.reachable", return_value=False
        ) as ping:
            await self.monitor.retry(self.fan)
            await self.monitor.retry(self.fan)
            ping.assert_awaited_once_with("fan.home")
        self.read.assert_not_awaited()
        assert not self.fan.state["is_online"]

    async def test_manual_retry_after_exhaustion(self):
        """A reachable device with unconfirmed power gets one more fresh read."""
        self.fan.state.update(is_online=True, power=None)
        self.read.return_value = [
            {
                "device_id": "one",
                "is_online": True,
                "power": True,
                "ts_epoch_seconds": 51,
            }
        ]
        await self.monitor.retry(self.fan)
        assert self.fan.state["power"] is True
        assert not self.monitor.pending

    async def test_old_power_is_never_published(self):
        """A reply, an offline reading and an old reading cannot resurrect power."""
        self.read.return_value = [{"device_id": "one", **self.fan.state}]
        await self.monitor.tick(None)
        assert self.fan.state["power"] is None
        self.read.return_value[0]["is_online"] = True
        await self.monitor.tick(None)
        assert self.fan.state["power"] is None
        self.read.return_value[0].update(power=False, ts_epoch_seconds=51)
        await self.monitor.tick(None)
        assert self.fan.state["power"] is False
        await self.monitor.tick(None)
        assert self.read.await_count == 3

    async def test_batch_and_preserve_real_running_fan(self):
        """Two fans coming online together use one call."""
        other = Mock(id="two")
        other.state = {"is_online": True, "power": None}
        self.monitor.arrived(other)
        self.read.return_value = [
            {
                "device_id": "one",
                "is_online": True,
                "power": True,
                "ts_epoch_seconds": 51,
            }
        ]
        await self.monitor.tick(None)
        assert self.fan.state["power"] is True
        self.read.assert_awaited_once_with(["two", "one"], call_type="reconnect")

    async def test_superseded_result(self):
        """A completed request cannot reverse a later command."""

        async def command(*args, **kwargs):
            self.fan.state["power"] = False
            return [
                {
                    "device_id": "one",
                    "is_online": True,
                    "power": True,
                    "ts_epoch_seconds": 51,
                }
            ]

        self.read.side_effect = command
        await self.monitor.tick(None)
        assert self.fan.state["power"] is False

    async def test_limit(self):
        """A quota denial leaves power unknown and does not trigger retries."""
        self.read.side_effect = CloudApiQuotaExceeded("blocked")
        for _ in range(4):
            await self.monitor.tick(None)
        assert self.fan.state["power"] is None
        assert self.read.await_count == 1

    async def test_dns_change(self):
        """Look up the name again on every probe."""
        loop = Mock()
        loop.getaddrinfo = AsyncMock(
            side_effect=[
                [(0, 0, 0, 0, (ip, 0))] for ip in ("192.168.1.1", "192.168.1.2")
            ]
        )
        with (
            patch(
                "custom_components.atomberg.reconnect.asyncio.get_running_loop",
                return_value=loop,
            ),
            patch(
                "custom_components.atomberg.reconnect.async_ping",
                return_value=Mock(is_alive=True),
            ) as ping,
        ):
            for _ in range(2):
                assert await reachable("fan.home")
            assert [c.args[0] for c in ping.await_args_list] == [
                "192.168.1.1",
                "192.168.1.2",
            ]
