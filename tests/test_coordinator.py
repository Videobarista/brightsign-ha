"""Coordinator behaviour: another player at the address, new interfaces."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.brightsign.api import BrightSignConnectionError, LwsData, ProbeResult
from custom_components.brightsign.const import (
    CONF_ADOPTED_NAME,
    CONF_HAS_LWS,
    CONF_HOSTNAME,
    CONF_MAC,
    CONF_NETWORK_ONLY,
    CONF_REST_SCHEME,
    CONF_SERIAL,
    DOMAIN,
    REDETECT_EVERY,
)
from custom_components.brightsign.coordinator import BrightSignCoordinator
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir


def _client(serial: str) -> MagicMock:
    client = MagicMock()
    client.host = "10.0.0.5"
    client.async_get_info = AsyncMock(return_value={"serial": serial, "model": "XT1144"})
    client.async_get_video_output = AsyncMock(return_value={})
    client.async_get_power_save = AsyncMock(return_value=None)
    client.async_get_video_modes = AsyncMock(return_value=[])
    client.async_get_edid = AsyncMock(return_value={})
    client.async_get_storage = AsyncMock(return_value={})
    client.async_get_unit_name = AsyncMock(return_value="Wall-leader")
    client.async_get_lws = AsyncMock(side_effect=BrightSignConnectionError("closed"))
    client.async_get_script_status = AsyncMock(return_value=None)
    client.async_reachable = AsyncMock(return_value=True)
    return client


def _entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="AAAA11111111",
        title="BrightSign XT1144 AAAA11111111",
        data={CONF_HOST: "10.0.0.5", CONF_SERIAL: "AAAA11111111"},
    )
    entry.add_to_hass(hass)
    return entry


async def test_another_player_at_the_address(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    client = _client("BBBB22222222")
    coordinator = BrightSignCoordinator(hass, entry, client, has_rest=True, has_lws=False)
    data = await coordinator._async_update_data()
    assert not data.online
    assert data.other_player == "BBBB22222222"
    issue_id = f"address_taken_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    client.async_get_info = AsyncMock(return_value={"serial": "aaaa11111111"})
    coordinator.data = data
    data = await coordinator._async_update_data()
    assert data.online
    assert data.unit_name == "Wall-leader"
    assert data.player_name == "Wall-leader"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_new_web_server_is_detected(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    client = _client("AAAA11111111")
    client.async_get_lws = AsyncMock(
        return_value=LwsData(identity={"serialNumber": "AAAA11111111"})
    )
    coordinator = BrightSignCoordinator(hass, entry, client, has_rest=True, has_lws=False)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        for _ in range(REDETECT_EVERY):
            await coordinator._async_update_data()
    assert entry.data[CONF_HAS_LWS] is True
    reload.assert_called_once_with(entry.entry_id)


async def test_own_host_name_names_the_player(hass: HomeAssistant) -> None:
    """A player that reports no name is named after its own host name."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="10.0.0.6",
        title="BrightSign player",
        data={CONF_HOST: "10.0.0.6", CONF_HOSTNAME: "Wall-leader"},
    )
    entry.add_to_hass(hass)
    client = _client("CCCC33333333")
    client.host = "10.0.0.6"
    coordinator = BrightSignCoordinator(hass, entry, client, has_rest=False, has_lws=False)
    data = await coordinator._async_update_data()
    assert data.online
    assert entry.title == "Wall-leader"


async def test_default_host_name_is_not_used_as_name(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="10.0.0.7",
        title="BrightSign player",
        data={CONF_HOST: "10.0.0.7", CONF_HOSTNAME: "brightsign-cccc33333333"},
    )
    entry.add_to_hass(hass)
    client = _client("CCCC33333333")
    client.host = "10.0.0.7"
    coordinator = BrightSignCoordinator(hass, entry, client, has_rest=False, has_lws=False)
    await coordinator._async_update_data()
    assert entry.title == "BrightSign player"


async def test_adopted_name_follows_the_player(hass: HomeAssistant) -> None:
    """A name the integration gave changes with the player; a name the user chose stays."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="AAAA11111111",
        title="Old presentation",
        data={
            CONF_HOST: "10.0.0.5",
            CONF_SERIAL: "AAAA11111111",
            CONF_ADOPTED_NAME: "Old presentation",
        },
    )
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "AAAA11111111")},
        name="Old presentation",
    )
    coordinator = BrightSignCoordinator(
        hass, entry, _client("AAAA11111111"), has_rest=True, has_lws=False
    )
    await coordinator._async_update_data()
    assert entry.title == "Wall-leader"  # the unit name the player reports now
    assert registry.async_get(device.id).name == "Wall-leader"

    hass.config_entries.async_update_entry(entry, title="Lobby screen")  # renamed by the user
    await coordinator._async_update_data()
    assert entry.title == "Lobby screen"


async def test_script_name_goes_before_an_old_unit_name(hass: HomeAssistant) -> None:
    """The SD card that runs now names the player, not a unit name from an earlier set-up."""
    entry = _entry(hass)
    client = _client("AAAA11111111")
    client.async_get_script_status = AsyncMock(
        return_value={"player": "Lobby-single1", "role": "standalone"}
    )
    coordinator = BrightSignCoordinator(hass, entry, client, has_rest=True, has_lws=False)
    data = await coordinator._async_update_data()
    assert data.unit_name == "Wall-leader"
    assert entry.title == "Lobby-single1"


async def test_name_of_another_player_is_not_taken(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Two players never end up with the same name."""
    caplog.set_level(logging.INFO, logger="custom_components.brightsign")
    other = MockConfigEntry(
        domain=DOMAIN, unique_id="BBBB22222222", title="Wall-leader", data={CONF_HOST: "10.0.0.8"}
    )
    other.add_to_hass(hass)
    entry = _entry(hass)
    coordinator = BrightSignCoordinator(
        hass, entry, _client("AAAA11111111"), has_rest=True, has_lws=False
    )
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert entry.title == "BrightSign XT1144 AAAA11111111"
    assert caplog.text.count("which another BrightSign player already has") == 1

    hass.config_entries.async_update_entry(other, title="Wall-leader 2")  # name is free again
    await coordinator._async_update_data()
    assert entry.title == "Wall-leader"


async def test_script_status_read_at_most_once_a_minute(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    client = _client("AAAA11111111")
    client.async_get_script_status = AsyncMock(return_value={"role": "master", "loops": "3"})
    coordinator = BrightSignCoordinator(hass, entry, client, has_rest=True, has_lws=False)
    clock = [1000.0]
    with patch("custom_components.brightsign.coordinator.monotonic", side_effect=lambda: clock[0]):
        data = await coordinator._async_update_data()
        assert data.script == {"role": "master", "loops": "3"}
        clock[0] += 30
        data = await coordinator._async_update_data()
        assert client.async_get_script_status.call_count == 1
        assert data.script["loops"] == "3"  # the last values stay
        clock[0] += 31
        await coordinator._async_update_data()
        assert client.async_get_script_status.call_count == 2

        # Players without the section are asked only every 5 minutes
        client.async_get_script_status = AsyncMock(return_value=None)
        clock[0] += 61
        data = await coordinator._async_update_data()
        assert data.script == {}
        clock[0] += 120
        await coordinator._async_update_data()
        assert client.async_get_script_status.call_count == 1
        clock[0] += 200
        await coordinator._async_update_data()
        assert client.async_get_script_status.call_count == 2


MAC = "90:ac:3f:00:00:66"


def _network_only(hass: HomeAssistant, probe: ProbeResult) -> tuple[MockConfigEntry, MagicMock]:
    """A network-only entry and a client whose later probes return the given result."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MAC,
        title="Lobby-single",
        data={
            CONF_HOST: "10.0.0.66",
            CONF_MAC: MAC,
            CONF_HOSTNAME: "Lobby-single",
            CONF_ADOPTED_NAME: "Lobby-single",
            CONF_NETWORK_ONLY: True,
        },
    )
    entry.add_to_hass(hass)
    client = _client("unused")
    client.host = "10.0.0.66"
    client.async_presence = AsyncMock(return_value=MAC)
    probe_client = MagicMock()
    probe_client.async_probe = AsyncMock(return_value=probe)
    client.probe_client = MagicMock(return_value=probe_client)
    return entry, client


async def test_network_only_player_online_by_presence(hass: HomeAssistant) -> None:
    entry, client = _network_only(hass, ProbeResult(reachable=False))
    coordinator = BrightSignCoordinator(hass, entry, client, has_rest=False, has_lws=False)
    assert coordinator.network_only
    assert (await coordinator._async_update_data()).online
    client.async_presence.assert_awaited_with(MAC)
    client.async_reachable.assert_not_awaited()
    client.async_presence = AsyncMock(return_value=None)
    assert not (await coordinator._async_update_data()).online


async def test_network_only_player_picks_up_its_web_server(hass: HomeAssistant) -> None:
    entry, client = _network_only(
        hass,
        ProbeResult(
            reachable=True, rest_scheme="https", serial="DDDD44444444", fingerprint="ab" * 32
        ),
    )
    coordinator = BrightSignCoordinator(hass, entry, client, has_rest=False, has_lws=False)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        for _ in range(REDETECT_EVERY):
            await coordinator._async_update_data()
    assert entry.data[CONF_NETWORK_ONLY] is False
    assert entry.data[CONF_REST_SCHEME] == "https"
    assert entry.data[CONF_SERIAL] == "DDDD44444444"
    reload.assert_called_once_with(entry.entry_id)


async def test_network_only_player_asks_for_its_password(hass: HomeAssistant) -> None:
    entry, client = _network_only(
        hass, ProbeResult(reachable=True, rest_scheme="https", auth_failed=True)
    )
    coordinator = BrightSignCoordinator(hass, entry, client, has_rest=False, has_lws=False)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        for _ in range(REDETECT_EVERY):
            await coordinator._async_update_data()
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["step_id"] for flow in flows] == ["web_server"]
    assert entry.data[CONF_NETWORK_ONLY] is True  # until the password is entered
    reload.assert_not_called()


async def test_network_only_player_without_web_server_stays(hass: HomeAssistant) -> None:
    entry, client = _network_only(hass, ProbeResult(reachable=False, legacy=None))
    coordinator = BrightSignCoordinator(hass, entry, client, has_rest=False, has_lws=False)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        for _ in range(REDETECT_EVERY):
            await coordinator._async_update_data()
    assert entry.data[CONF_NETWORK_ONLY] is True
    reload.assert_not_called()
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
