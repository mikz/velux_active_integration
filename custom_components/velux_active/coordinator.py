"""Shared one-minute cloud polling and authentication lifecycle."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta
from time import monotonic
from typing import TypedDict

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    APIConnectionError,
    InvalidAuthError,
    RateLimitError,
    VeluxActiveAPI,
    VeluxDevice,
    VeluxGatewayData,
    VeluxHome,
    VeluxShutterData,
    VeluxWindowData,
    device_from_module,
)
from .const import DOMAIN, async_rate_limit_state
from .velux_active_client.feedback import Feedback

_LOGGER = logging.getLogger(__name__)


class HomeSnapshot(TypedDict):
    """Accepted status observations for one known home."""

    devices: list[VeluxDevice]


type VeluxSnapshot = dict[VeluxHome, HomeSnapshot]
type ManualResult = tuple[bool, BaseException | None]


class VeluxCoordinator(DataUpdateCoordinator[VeluxSnapshot]):
    """Poll status once per minute and let HA handle retries and reauthentication."""

    config_entry: VeluxActiveConfigEntry

    def __init__(self, hass: HomeAssistant, entry: VeluxActiveConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(minutes=1),
        )
        self.api = VeluxActiveAPI(
            aiohttp_client.async_get_clientsession(hass),
            rate_limit_state=async_rate_limit_state(hass),
        )
        self._entry = entry
        self.homes: list[VeluxHome] | None = None
        self._manual_task: asyncio.Task[ManualResult] | None = None
        self._device_reachability: dict[str, bool] = {}
        self._device_log_labels: dict[str, int] = {}
        self.topology_attempted_at: float | None = None
        self.topology_observed_at: float | None = None
        self.status_observed_at: float | None = None
        self.topology_failed = False
        self.refreshing = False
        self._feedback: dict[tuple[str, str], Feedback] = {}
        self.feedback_observed_at: float | None = None
        self._reconnect: asyncio.TimerHandle | None = None
        self._reconnect_delay = 5
        self._feedback_task: asyncio.Task[None] | None = None

    @callback
    def async_start_feedback(self) -> None:
        self._reconnect = None
        self._feedback_task = self._entry.async_create_background_task(
            self.hass, self._listen_for_feedback(), "VELUX ACTIVE event stream"
        )

    async def async_shutdown(self) -> None:
        """Close the socket and cancel any reconnect alongside the polling coordinator."""
        if self._reconnect is not None:
            self._reconnect.cancel()
            self._reconnect = None
        if self._feedback_task is not None:
            self._feedback_task.cancel()
            await asyncio.gather(self._feedback_task, return_exceptions=True)
        await super().async_shutdown()

    async def _listen_for_feedback(self) -> None:
        """A lost socket never stops the independent polling schedule."""
        delay = self._reconnect_delay
        try:
            async for updates in self.api.feedback_stream():
                delay = 5
                self._apply_feedback(updates)
        except RateLimitError as err:
            delay = max(delay, err.retry_after)
        except APIConnectionError, InvalidAuthError:
            _LOGGER.debug("VELUX event stream unavailable; polling continues")
        self._reconnect_delay = min(delay * 2, 300)
        self._reconnect = self.hass.loop.call_later(delay, self.async_start_feedback)

    @staticmethod
    def _with_feedback(device: VeluxDevice, event: Feedback) -> VeluxDevice:
        if device.reachable is False or (
            device.last_seen is not None and device.last_seen > event.last_seen
        ):
            return device
        if isinstance(device, VeluxGatewayData) and isinstance(event.value, bool):
            return replace(device, last_seen=event.last_seen, is_raining=event.value)
        if isinstance(device, (VeluxWindowData, VeluxShutterData)) and isinstance(
            event.value, tuple
        ):
            current, target = event.value
            return replace(
                device, last_seen=event.last_seen, current_position=current, target_position=target
            )
        return device

    @callback
    def _apply_feedback(self, updates: list[Feedback]) -> None:
        if not self.last_update_success:
            return
        events: dict[tuple[str, str], Feedback] = {}
        for event in updates:
            key = (event.home_id, event.device_id)
            if key not in events or event.order >= events[key].order:
                events[key] = event
        changed = False
        for home, snapshot in self.data.items():
            for index, device in enumerate(snapshot["devices"]):
                key = (home.id, device.id)
                if update := events.get(key):
                    previous = self._feedback.get(key)
                    if previous is not None and update.order < previous.order:
                        continue
                    observed = self._with_feedback(device, update)
                    if observed is not device:
                        self._feedback[key] = update
                        self.feedback_observed_at = monotonic()
                        if observed != device:
                            snapshot["devices"][index] = observed
                            changed = True
        if changed:
            # async_set_updated_data would postpone the next full status poll.
            self.async_update_listeners()

    def _reconcile_feedback(self, data: VeluxSnapshot) -> None:
        """An older REST response must not roll back device data received over the socket."""
        retained = {}
        for home, snapshot in data.items():
            for index, device in enumerate(snapshot["devices"]):
                key = (home.id, device.id)
                event = self._feedback.get(key)
                if event is None or device.last_seen is None:
                    continue
                if isinstance(device, VeluxGatewayData) and device.is_raining is None:
                    continue
                if isinstance(device, (VeluxWindowData, VeluxShutterData)) and (
                    device.current_position is None or device.target_position is None
                ):
                    continue
                observed = self._with_feedback(device, event)
                if observed is not device:
                    snapshot["devices"][index] = observed
                    # Once the REST snapshot catches up, later polls own this timestamp.
                    if device.last_seen < event.last_seen:
                        retained[key] = event
        self._feedback = retained

    @callback
    def async_register_devices(self) -> None:
        """Update observed devices without tying discovery to enabled entities."""
        if not self.last_update_success:
            return
        registry = dr.async_get(self.hass)
        devices = [device for home in self.data.values() for device in home["devices"]]
        gateways: dict[str, str] = {}
        for device in sorted(devices, key=lambda device: device.type != "NXG"):
            cover = device if isinstance(device, (VeluxWindowData, VeluxShutterData)) else None
            model = (cover.velux_type if cover else None) or device.type
            name = device.name if isinstance(device, VeluxGatewayData) else None
            bridge = None if isinstance(device, VeluxGatewayData) else device.bridge
            registered = registry.async_get_or_create(
                config_entry_id=self._entry.entry_id,
                identifiers={(DOMAIN, device.id)},
                name=name or f"{model.capitalize()} {device.id[-4:]}",
                manufacturer=(cover.manufacturer if cover else None) or "Velux",
                model=model,
                via_device_id=gateways.get(bridge) if bridge is not None else None,
            )
            if device.type == "NXG":
                gateways[device.id] = registered.id

    async def _async_manual_update(self) -> ManualResult:
        """Capture this operation's result before a later poll can change it."""
        await self.async_refresh()
        return self.last_update_success, self.last_exception

    async def async_manual_refresh(self) -> ManualResult:
        """Share entry-owned work; cancellation of a waiter leaves it running."""
        if self._manual_task is None or self._manual_task.done():
            self._manual_task = self._entry.async_create_background_task(
                self.hass,
                self._async_manual_update(),
                "VELUX ACTIVE manual refresh",
                eager_start=False,
            )
        operation = self._manual_task
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            if operation.cancelled():
                raise HomeAssistantError(
                    "VELUX ACTIVE was unloaded during refresh",
                    translation_domain=DOMAIN,
                    translation_key="unloaded",
                ) from None
            raise

    def _log_device_transitions(self, data: VeluxSnapshot) -> None:
        """Emit one anonymous device transition, regardless of entity count."""
        present = {device.id for home in data.values() for device in home["devices"]}
        for device_id in self._device_reachability.keys() - present:
            if self._device_reachability[device_id] is not False:
                _LOGGER.info("VELUX device %s is unavailable", self._device_log_labels[device_id])
            self._device_reachability[device_id] = False
        for home in data.values():
            for device in home["devices"]:
                reachable = device.reachable is not False
                previous = self._device_reachability.get(device.id)
                self._device_reachability[device.id] = reachable
                label = self._device_log_labels.setdefault(
                    device.id, len(self._device_log_labels) + 1
                )
                if reachable is False and previous is not False:
                    _LOGGER.info("VELUX device %s is unavailable", label)
                elif reachable is True and previous is False:
                    _LOGGER.info("VELUX device %s recovered", label)

    async def _async_update_data(self) -> VeluxSnapshot:
        self.refreshing = True
        try:
            return await self._async_fetch_data()
        finally:
            self.refreshing = False

    async def _async_fetch_data(self) -> VeluxSnapshot:
        try:
            if self.api.auth_token is None:
                await self.api.authenticate(
                    self._entry.data["username"], self._entry.data["password"]
                )
            if (
                self.topology_attempted_at is None
                or monotonic() >= self.topology_attempted_at + 300
            ):
                self.topology_attempted_at = monotonic()
                try:
                    homes = await self.api.get_home_data()
                except InvalidAuthError, RateLimitError:
                    self.topology_failed = True
                    raise
                except APIConnectionError:
                    self.topology_failed = True
                    if self.homes is None:
                        raise
                else:
                    self.homes = homes
                    self.topology_observed_at = monotonic()
                    self.topology_failed = False
            assert self.homes is not None
            data: VeluxSnapshot = {}
            status_ids: set[str] = set()
            for home in self.homes:
                modules = await self.api.get_home_statuses(home)
                home_ids = {module.id for module in modules}
                if status_ids.intersection(home_ids):
                    raise APIConnectionError("VELUX returned ambiguous account status")
                status_ids.update(home_ids)
                data[home] = {
                    "devices": [
                        device
                        for module in modules
                        if (device := device_from_module(module)) is not None
                    ]
                }
            self._reconcile_feedback(data)
            self._log_device_transitions(data)
            self.status_observed_at = monotonic()
            return data
        except InvalidAuthError as err:
            raise ConfigEntryAuthFailed(
                "VELUX login must be renewed",
                translation_domain=DOMAIN,
                translation_key="invalid_auth",
            ) from err
        except RateLimitError as err:
            raise UpdateFailed(
                "VELUX cloud requests are temporarily rate limited",
                retry_after=err.retry_after,
                translation_domain=DOMAIN,
                translation_key="rate_limited",
            ) from err
        except APIConnectionError as err:
            raise UpdateFailed(
                "Cannot fetch VELUX cloud data",
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
            ) from err

    @callback
    def async_can_remove_device(self, device_id: str) -> bool:
        """Authorize manual removal only with fresh, uncontradicted inventory."""
        return (
            not self.refreshing
            and self.last_update_success
            and self.topology_observed_at is not None
            and self.topology_observed_at <= monotonic() < self.topology_observed_at + 300
            and not self.topology_failed
            and device_id not in self.api.inventory_ids
            and device_id not in self.api.status_presence
        )


type VeluxActiveConfigEntry = ConfigEntry[VeluxCoordinator]
