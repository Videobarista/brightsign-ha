"""Base entities for the BrightSign integration."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import info_value
from .const import CONF_MAC, CONF_SERIAL, DOMAIN, MANUFACTURER, SIGNAL_SYNC_ROLE
from .coordinator import BrightSignCoordinator
from .sync import SyncTracker
from .sync_monitor import SyncMonitor, SyncView


def build_device_info(coordinator: BrightSignCoordinator) -> DeviceInfo:
    """Device registry info from the entry plus the latest poll."""
    entry = coordinator.config_entry
    data = coordinator.data
    info = data.info if data else {}
    identity = data.lws.identity if data and data.lws else {}
    legacy = data.legacy if data else {}
    # Optional fields go in at construction: device infos are dataclasses, and setting a
    # field afterwards (device["..."] = ...) is deprecated.
    optional: dict[str, Any] = {}
    if not coordinator.network_only:  # a network-only player has no web page to open
        optional["configuration_url"] = f"http://{entry.data[CONF_HOST]}/"
    if mac := entry.data.get(CONF_MAC):
        optional["connections"] = {(CONNECTION_NETWORK_MAC, mac)}
    return DeviceInfo(
        identifiers={(DOMAIN, entry.unique_id or entry.entry_id)},
        manufacturer=MANUFACTURER,
        name=entry.title,
        model=info_value(info, "model") or legacy.get("model"),
        sw_version=info_value(info, "FWVersion")
        or identity.get("firmwareVersion")
        or legacy.get("firmware"),
        serial_number=info_value(info, "serial")
        or identity.get("serialNumber")
        or legacy.get("serial")
        or entry.data.get(CONF_SERIAL),
        **optional,
    )


class BrightSignEntity(CoordinatorEntity[BrightSignCoordinator]):
    """Entity backed by the poll coordinator.

    A switched-off player is normal in AV installations: entities stay available and show
    the player as offline (off / unknown) instead of turning unavailable.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: BrightSignCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.unique_id or entry.entry_id}_{key}"
        self._attr_device_info = build_device_info(coordinator)

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data is not None

    @property
    def player_online(self) -> bool:
        """True while the player answers on the network."""
        data = self.coordinator.data
        return data is not None and data.online


class BrightSignScriptEntity(BrightSignEntity):
    """Entity for one key of the script status (registry section "indyvideo")."""

    def __init__(self, coordinator: BrightSignCoordinator, script_key: str) -> None:
        super().__init__(coordinator, f"script_{script_key}")
        self._script_key = script_key

    def script_value(self, key: str | None = None) -> str | None:
        """Value of a script status key; None while the player is offline or lacks it."""
        data = self.coordinator.data
        if data is None or not data.online:
            return None
        return data.script.get(key or self._script_key)


@callback
def async_add_script_entities(
    coordinator: BrightSignCoordinator,
    factories: dict[str, Callable[[], Entity]],
    add: Callable[[list[Entity]], None],
) -> None:
    """Create script status entities only for the keys a player reports, also later on."""
    added: set[str] = set()

    @callback
    def _check() -> None:
        data = coordinator.data
        status = data.script if data is not None else {}
        new = [key for key in factories if key in status and key not in added]
        if new:
            added.update(new)
            add([factories[key]() for key in new])

    _check()
    coordinator.config_entry.async_on_unload(coordinator.async_add_listener(_check))


class BrightSignSyncEntity(Entity):
    """Entity fed by passive sync multicast traffic from this player."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: BrightSignCoordinator, tracker: SyncTracker, key: str) -> None:
        entry = coordinator.config_entry
        self._tracker = tracker
        self._attr_unique_id = f"{entry.unique_id or entry.entry_id}_{key}"
        self._attr_device_info = build_device_info(coordinator)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._tracker.async_add_listener(self.async_write_ha_state))


@callback
def async_add_sync_entities_when_leader(
    hass: HomeAssistant,
    coordinator: BrightSignCoordinator,
    tracker: SyncTracker,
    platform: str,
    keys: list[str],
    factory: Callable[[], list[Entity]],
    add: Callable[[list[Entity]], None],
) -> None:
    """Sync entities only exist for sync leaders: they are added as soon as the first
    sync traffic from this player arrives (platform and keys are kept for callers)."""
    if tracker.seen:
        add(factory())
    else:
        tracker.async_on_first_seen(lambda: add(factory()))


class BrightSignSyncRoleEntity(Entity):
    """Entity fed by the sync monitor (role, group and conflicts of this player)."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: BrightSignCoordinator, monitor: SyncMonitor, key: str) -> None:
        entry = coordinator.config_entry
        self._monitor = monitor
        self._host = entry.data[CONF_HOST]
        self._attr_unique_id = f"{entry.unique_id or entry.entry_id}_{key}"
        self._attr_device_info = build_device_info(coordinator)

    @property
    def sync_view(self) -> SyncView:
        """Current sync situation of this player."""
        return self._monitor.view(self._host)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_SYNC_ROLE.format(self._host), self.async_write_ha_state
            )
        )


@callback
def async_add_when_in_sync_group(
    monitor: SyncMonitor,
    host: str,
    factory: Callable[[], list[Entity]],
    add: Callable[[list[Entity]], None],
) -> None:
    """Sync role entities exist once the player took part in a sync group or in PTP."""
    if monitor.seen(host):
        add(factory())
    else:
        monitor.async_on_first_seen(host, lambda: add(factory()))
