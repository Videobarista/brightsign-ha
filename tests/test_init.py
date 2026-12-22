"""Setting up players: entities per interface, sync entities, unloading."""

from __future__ import annotations

from collections.abc import Generator
import json
import logging
import time
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.brightsign.api import BrightSignConnectionError
from custom_components.brightsign.const import (
    CONF_FINGERPRINT,
    CONF_HAS_LEGACY,
    CONF_HAS_LWS,
    CONF_HOSTNAME,
    CONF_MAC,
    CONF_NETWORK_ONLY,
    CONF_REST_SCHEME,
    CONF_SERIAL,
    DOMAIN,
)
from custom_components.brightsign.diagnostics import async_get_config_entry_diagnostics
from custom_components.brightsign.ptp import PtpSource
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

CLIENT = "custom_components.brightsign.api.BrightSignClient"
# The camera platform needs Home Assistant's HTTP server; it is left out here.
PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.EVENT,
    Platform.MEDIA_PLAYER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
]


@pytest.fixture(autouse=True)
def no_sockets() -> Generator[None]:
    """The shared listeners are not opened in tests."""
    with (
        patch("custom_components.brightsign.PLATFORMS", PLATFORMS),
        patch("custom_components.brightsign.sync.SyncListener.async_start", AsyncMock()),
        patch("custom_components.brightsign.ptp.PtpListener.async_start", AsyncMock()),
        patch("custom_components.brightsign.sync.UdpSyncListener.async_start", AsyncMock()),
        patch(
            "custom_components.brightsign.async_register_player",
            AsyncMock(return_value=lambda: None),
        ),
    ):
        yield


def _entity_id(hass: HomeAssistant, platform: str, unique_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)


async def test_basic_player_and_sync_role(hass: HomeAssistant) -> None:
    """A player without DWS: basic entities; sync entities appear with sync traffic."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="ABCD12345678",
        title="Wall-leader",
        minor_version=2,
        data={
            CONF_HOST: "10.0.0.5",
            CONF_PASSWORD: "",
            CONF_REST_SCHEME: None,
            CONF_HAS_LWS: False,
            CONF_HAS_LEGACY: False,
            CONF_SERIAL: "ABCD12345678",
            CONF_HOSTNAME: "Wall-leader",
        },
    )
    entry.add_to_hass(hass)
    with (
        patch(f"{CLIENT}.async_reachable", AsyncMock(return_value=True)),
        patch(
            f"{CLIENT}.async_get_lws", AsyncMock(side_effect=BrightSignConnectionError("closed"))
        ),
        patch(
            f"{CLIENT}.async_get_legacy_info",
            AsyncMock(side_effect=BrightSignConnectionError("closed")),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        online = _entity_id(hass, "binary_sensor", "ABCD12345678_online")
        assert online is not None
        assert hass.states.get(online).state == "on"
        host_name = _entity_id(hass, "sensor", "ABCD12345678_host_name")
        assert hass.states.get(host_name).state == "Wall-leader"
        source = _entity_id(hass, "sensor", "ABCD12345678_data_source")
        assert hass.states.get(source).state == "basic"
        registry = dr.async_get(hass)
        device = registry.async_get_device_by_identifier((DOMAIN, "ABCD12345678"), entry.entry_id)
        assert device is not None
        assert device.configuration_url == "http://10.0.0.5/"
        assert _entity_id(hass, "sensor", "ABCD12345678_sync_role") is None

        runtime = entry.runtime_data
        runtime.udp_sync.sources["10.0.0.5"] = time.monotonic()
        runtime.monitor.async_check()
        await hass.async_block_till_done()
        role = _entity_id(hass, "sensor", "ABCD12345678_sync_role")
        assert role is not None
        assert hass.states.get(role).state == "leader"
        group = _entity_id(hass, "sensor", "ABCD12345678_sync_group")
        assert hass.states.get(group).state == "UDP 11167"
        conflict = _entity_id(hass, "binary_sensor", "ABCD12345678_sync_conflict")
        assert hass.states.get(conflict).state == "off"
        ptp_role = _entity_id(hass, "sensor", "ABCD12345678_ptp_role")
        assert hass.states.get(ptp_role).state == "none"

        # The presentation stops syncing; the player still takes part in PTP
        runtime.udp_sync.sources.clear()
        runtime.ptp.sources["10.0.0.5"] = PtpSource(domain=1, master_seen=time.monotonic())
        runtime.monitor.async_check()
        await hass.async_block_till_done()
        assert hass.states.get(role).state == "none"
        assert hass.states.get(group).state == "unknown"
        assert hass.states.get(ptp_role).state == "master"

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.NOT_LOADED


async def test_rest_player_entities(hass: HomeAssistant) -> None:
    """A player with the REST API gets the REST entities; no duplicate video mode sensor."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="UJE2TEST0001",
        title="BrightSign XT1144 UJE2TEST0001",
        minor_version=2,
        data={
            CONF_HOST: "10.0.0.50",
            CONF_PASSWORD: "UJE2TEST0001",
            CONF_REST_SCHEME: "https",
            CONF_FINGERPRINT: "ab" * 32,
            CONF_HAS_LWS: False,
            CONF_HAS_LEGACY: False,
            CONF_SERIAL: "UJE2TEST0001",
        },
    )
    entry.add_to_hass(hass)
    info = {"serial": "UJE2TEST0001", "model": "XT1144", "FWVersion": "9.0.1"}
    video = {"attached": True, "activeMode": {"modeName": "1920x1080x60p"}}
    with (
        patch(f"{CLIENT}.async_get_info", AsyncMock(return_value=info)),
        patch(f"{CLIENT}.async_get_video_output", AsyncMock(return_value=video)),
        patch(f"{CLIENT}.async_get_power_save", AsyncMock(return_value=False)),
        patch(f"{CLIENT}.async_get_video_modes", AsyncMock(return_value=["1920x1080x60p"])),
        patch(f"{CLIENT}.async_get_edid", AsyncMock(return_value={})),
        patch(f"{CLIENT}.async_get_storage", AsyncMock(return_value={"free": 10, "size": 20})),
        patch(f"{CLIENT}.async_get_unit_name", AsyncMock(return_value="Lobby")),
        patch(f"{CLIENT}.async_get_script_status", AsyncMock(return_value=None)),
        patch(f"{CLIENT}.async_reachable", AsyncMock(return_value=True)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert entry.title == "Lobby"  # the unit name replaces the generated title

        unit_name = _entity_id(hass, "sensor", "UJE2TEST0001_unit_name")
        assert hass.states.get(unit_name).state == "Lobby"
        select = _entity_id(hass, "select", "UJE2TEST0001_video_mode_select")
        assert hass.states.get(select).state == "1920x1080x60p"
        assert _entity_id(hass, "sensor", "UJE2TEST0001_video_mode") is None
        storage = _entity_id(hass, "sensor", "UJE2TEST0001_storage_used")
        assert hass.states.get(storage).state == "50.0"

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_migration_detects_the_info_page_again(hass: HomeAssistant) -> None:
    """Entries from 0.3.0 (minor version 1) look for the Info page again."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="ABCD12345679",
        title="Old player",
        data={
            CONF_HOST: "10.0.0.9",
            CONF_REST_SCHEME: None,
            CONF_HAS_LWS: False,
            CONF_HAS_LEGACY: False,
        },
    )
    entry.add_to_hass(hass)
    legacy = AsyncMock(return_value={"serial": "ABCD12345679", "firmware": "7.1.113"})
    with (
        patch(f"{CLIENT}.async_get_legacy_info", legacy),
        patch(f"{CLIENT}.async_reachable", AsyncMock(return_value=True)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.minor_version == 2
        assert entry.data[CONF_HAS_LEGACY] is True
        legacy.assert_called()
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


def _registry(status: dict[str, str]) -> dict:
    """A registry dump with the script section and a section holding credentials."""
    return {
        "success": True,
        "value": {
            "networking": {"un": "", "access_token": "secret-access-token"},
            "bsn": {"refresh_token": "secret-refresh-token"},
            "indyvideo": status,
        },
    }


MASTER_STATUS = {
    "role": "master",
    "player": "Wall-leader",
    "group": "Wall",
    "script": "master v2026-11-23",
    "video_file": "loop.mp4",
    "ip": "10.0.0.52",
    "net_mode": "dhcp-fallback",
    "state": "playing",
    "volume": "50",
    "muted": "no",
    "loops": "12",
    "last_command": "ply",
}


async def test_script_status_entities(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Entities only for the keys a player reports; the registry dump never leaks."""
    caplog.set_level(logging.DEBUG, logger="custom_components.brightsign")
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="UJE2TEST0002",
        title="Wall leader",
        minor_version=2,
        data={
            CONF_HOST: "10.0.0.52",
            CONF_PASSWORD: "UJE2TEST0002",
            CONF_REST_SCHEME: "https",
            CONF_FINGERPRINT: "ab" * 32,
            CONF_HAS_LWS: False,
            CONF_HAS_LEGACY: False,
            CONF_SERIAL: "UJE2TEST0002",
        },
    )
    entry.add_to_hass(hass)
    rest = AsyncMock(return_value=_registry(MASTER_STATUS))
    with (
        patch(f"{CLIENT}._rest", rest),
        patch(f"{CLIENT}.async_get_info", AsyncMock(return_value={"serial": "UJE2TEST0002"})),
        patch(f"{CLIENT}.async_get_video_output", AsyncMock(return_value={"attached": True})),
        patch(f"{CLIENT}.async_get_power_save", AsyncMock(return_value=False)),
        patch(f"{CLIENT}.async_get_video_modes", AsyncMock(return_value=[])),
        patch(f"{CLIENT}.async_get_edid", AsyncMock(return_value={})),
        patch(f"{CLIENT}.async_get_storage", AsyncMock(return_value={})),
        patch(f"{CLIENT}.async_get_unit_name", AsyncMock(return_value=None)),
        patch(f"{CLIENT}.async_reachable", AsyncMock(return_value=True)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        loops = _entity_id(hass, "sensor", "UJE2TEST0002_script_loops")
        assert hass.states.get(loops).state == "12"
        net_mode = _entity_id(hass, "sensor", "UJE2TEST0002_script_net_mode")
        assert hass.states.get(net_mode).state == "dhcp_fallback"
        role = _entity_id(hass, "sensor", "UJE2TEST0002_script_role")
        assert hass.states.get(role).state == "master"
        player = hass.states.get(_entity_id(hass, "media_player", "UJE2TEST0002_script_state"))
        assert player.state == "playing"
        assert player.attributes["volume_level"] == 0.5
        assert player.attributes["is_volume_muted"] is False
        assert player.attributes["media_title"] == "loop.mp4"
        # Keys only clients have: no entities on the master
        assert _entity_id(hass, "binary_sensor", "UJE2TEST0002_script_master_link") is None

        # The player becomes a client: its new keys get entities
        rest.return_value = _registry(
            {**MASTER_STATUS, "role": "client", "master_link": "ok", "master_conflict": "no"}
        )
        coordinator = entry.runtime_data.coordinator
        coordinator._script_read = None
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        link = _entity_id(hass, "binary_sensor", "UJE2TEST0002_script_master_link")
        assert hass.states.get(link).state == "on"
        conflict = _entity_id(hass, "binary_sensor", "UJE2TEST0002_script_master_conflict")
        assert hass.states.get(conflict).state == "off"

        diagnostics = json.dumps(await async_get_config_entry_diagnostics(hass, entry))
        assert "secret" not in diagnostics
        assert "Wall-leader" not in diagnostics
        assert "secret" not in caplog.text

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_network_only_player(hass: HomeAssistant) -> None:
    """A player that offers nothing: online, address, host name, and why there is no more."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="90:ac:3f:00:00:66",
        title="Lobby-single",
        minor_version=2,
        data={
            CONF_HOST: "10.0.0.66",
            CONF_PASSWORD: "",
            CONF_REST_SCHEME: None,
            CONF_HAS_LWS: False,
            CONF_HAS_LEGACY: False,
            CONF_MAC: "90:ac:3f:00:00:66",
            CONF_HOSTNAME: "Lobby-single",
            CONF_NETWORK_ONLY: True,
        },
    )
    entry.add_to_hass(hass)
    presence = AsyncMock(return_value="90:ac:3f:00:00:66")
    reachable = AsyncMock(return_value=False)
    with (
        patch(f"{CLIENT}.async_presence", presence),
        patch(f"{CLIENT}.async_reachable", reachable),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        unique = "90:ac:3f:00:00:66"
        assert hass.states.get(_entity_id(hass, "binary_sensor", f"{unique}_online")).state == "on"
        assert hass.states.get(_entity_id(hass, "sensor", f"{unique}_ip_address")).state == (
            "10.0.0.66"
        )
        assert hass.states.get(_entity_id(hass, "sensor", f"{unique}_host_name")).state == (
            "Lobby-single"
        )
        assert hass.states.get(_entity_id(hass, "sensor", f"{unique}_data_source")).state == "none"
        assert _entity_id(hass, "sensor", f"{unique}_unit_name") is None
        presence.assert_awaited_with("90:ac:3f:00:00:66")
        reachable.assert_not_awaited()

        device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, unique), entry.entry_id)
        assert device is not None
        assert device.configuration_url is None  # no web page to open
        assert device.connections == {(dr.CONNECTION_NETWORK_MAC, "90:ac:3f:00:00:66")}

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
