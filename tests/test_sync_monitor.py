"""Sync roles, groups and conflict detection."""

from __future__ import annotations

import time
from unittest.mock import MagicMock

from custom_components.brightsign.const import (
    DOMAIN,
    SYNC_CONFLICT_CHECKS,
    SYNC_ROLE_FOLLOWER,
    SYNC_ROLE_LEADER,
    SYNC_ROLE_NONE,
)
from custom_components.brightsign.ptp import PtpListener, PtpSource
from custom_components.brightsign.sync import SyncListener, UdpSyncListener
from custom_components.brightsign.sync_monitor import SyncMonitor, script_sends_heartbeat
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

LEADER_A = "10.0.0.5"
FOLLOWER = "10.0.0.6"
LEADER_B = "10.0.0.7"


async def test_roles_groups_and_conflict(hass: HomeAssistant) -> None:
    sync = SyncListener(hass)
    ptp = PtpListener(hass)
    udp_sync = UdpSyncListener(hass)
    monitor = SyncMonitor(hass, sync, ptp, udp_sync)
    unregister = [
        monitor.async_register(LEADER_A, "Wall-leader"),
        monitor.async_register(FOLLOWER, "Wall-follower1"),
    ]
    first_seen = MagicMock()
    monitor.async_on_first_seen(FOLLOWER, first_seen)

    now = time.monotonic()
    sync.sources[LEADER_A] = (now, "1")
    ptp.sources[LEADER_A] = PtpSource(domain=1, master_seen=now)
    ptp.sources[FOLLOWER] = PtpSource(domain=1, follower_seen=now)
    monitor.async_check()

    assert monitor.view(LEADER_A).role == SYNC_ROLE_LEADER
    assert monitor.view(LEADER_A).sync_group == "1"
    assert monitor.view(LEADER_A).ptp_domain == 1
    assert monitor.view(FOLLOWER).role == SYNC_ROLE_FOLLOWER
    assert monitor.view(FOLLOWER).ptp_domain == 1
    assert not monitor.view(LEADER_A).conflict
    first_seen.assert_called_once()
    assert monitor.seen(FOLLOWER)

    # A second leader in the same group (not configured in Home Assistant)
    issues = ir.async_get(hass)
    for check in range(SYNC_CONFLICT_CHECKS):
        sync.sources[LEADER_B] = (time.monotonic(), "1")
        sync.sources[LEADER_A] = (time.monotonic(), "1")
        monitor.async_check()
        if check < SYNC_CONFLICT_CHECKS - 1:
            assert not monitor.view(LEADER_A).conflict  # debounced
    assert monitor.view(LEADER_A).conflict
    assert monitor.view(LEADER_A).other_leaders == (LEADER_B,)
    issue = issues.async_get_issue(DOMAIN, "sync_conflict_sync_1")
    assert issue is not None
    assert "Wall-leader (10.0.0.5)" in issue.translation_placeholders["leaders"]

    # The other leader stops: the conflict and the issue disappear
    del sync.sources[LEADER_B]
    monitor.async_check()
    assert not monitor.view(LEADER_A).conflict
    assert issues.async_get_issue(DOMAIN, "sync_conflict_sync_1") is None

    # No traffic any more: no role
    sync.sources.clear()
    ptp.sources.clear()
    monitor.async_check()
    assert monitor.view(LEADER_A).role == SYNC_ROLE_NONE

    for stop in unregister:
        stop()


async def test_ptp_from_other_devices_is_ignored(hass: HomeAssistant) -> None:
    """PTP masters that are not configured players (e.g. audio networks) never conflict."""
    sync = SyncListener(hass)
    ptp = PtpListener(hass)
    udp_sync = UdpSyncListener(hass)
    monitor = SyncMonitor(hass, sync, ptp, udp_sync)
    stop = monitor.async_register(LEADER_A, "Player")
    now = time.monotonic()
    ptp.sources[LEADER_A] = PtpSource(domain=0, master_seen=now)
    ptp.sources["10.0.0.99"] = PtpSource(domain=0, master_seen=now)  # audio grandmaster
    for _ in range(SYNC_CONFLICT_CHECKS + 1):
        sync.sources[LEADER_A] = (time.monotonic(), "1")  # a presentation that really syncs
        ptp.sources[LEADER_A].master_seen = time.monotonic()
        ptp.sources["10.0.0.99"].master_seen = time.monotonic()
        monitor.async_check()
    assert monitor.view(LEADER_A).role == SYNC_ROLE_LEADER
    assert not monitor.view(LEADER_A).conflict
    stop()


async def test_ptp_alone_is_no_sync(hass: HomeAssistant) -> None:
    """Players keep their PTP setting after a sync presentation: a clock alone is no sync."""
    sync = SyncListener(hass)
    ptp = PtpListener(hass)
    udp_sync = UdpSyncListener(hass)
    monitor = SyncMonitor(hass, sync, ptp, udp_sync)
    players = (LEADER_A, FOLLOWER, LEADER_B)
    unregister = [monitor.async_register(host, f"Player {host}") for host in players]
    for _ in range(SYNC_CONFLICT_CHECKS + 1):
        now = time.monotonic()
        ptp.sources[LEADER_A] = PtpSource(domain=1, master_seen=now)
        ptp.sources[LEADER_B] = PtpSource(domain=1, master_seen=now)
        ptp.sources[FOLLOWER] = PtpSource(domain=1, follower_seen=now)
        monitor.async_check()
    for host in players:
        assert monitor.view(host).role == SYNC_ROLE_NONE
        assert monitor.view(host).ptp_domain == 1  # the setting is still shown
        assert not monitor.view(host).conflict
        assert not monitor.seen(host)
    assert ir.async_get(hass).async_get_issue(DOMAIN, "sync_conflict_ptp_1") is None
    for stop in unregister:
        stop()


async def test_standalone_script_is_never_in_a_sync_group(hass: HomeAssistant) -> None:
    sync = SyncListener(hass)
    ptp = PtpListener(hass)
    udp_sync = UdpSyncListener(hass)
    monitor = SyncMonitor(hass, sync, ptp, udp_sync)
    unregister = [
        monitor.async_register(LEADER_A, "Wall-leader"),
        monitor.async_register(FOLLOWER, "Lobby-single"),
    ]
    now = time.monotonic()
    sync.sources[LEADER_A] = (now, "1")  # a real sync group elsewhere on the network
    ptp.sources[LEADER_A] = PtpSource(domain=1, master_seen=now)
    ptp.sources[FOLLOWER] = PtpSource(domain=1, follower_seen=now)  # old PTP setting
    monitor.async_set_script_status(FOLLOWER, {"role": "standalone", "group": "-"})
    monitor.async_check()
    assert monitor.view(LEADER_A).role == SYNC_ROLE_LEADER
    assert monitor.view(FOLLOWER).role == SYNC_ROLE_NONE
    assert monitor.view(FOLLOWER).sync_group is None
    assert not monitor.seen(FOLLOWER)
    for stop in unregister:
        stop()


async def test_ethernet_sync_masters(hass: HomeAssistant) -> None:
    """Masters of Ethernet sync scripts are seen by their broadcasts; two masters conflict."""
    sync = SyncListener(hass)
    ptp = PtpListener(hass)
    udp_sync = UdpSyncListener(hass)
    monitor = SyncMonitor(hass, sync, ptp, udp_sync)
    stop = monitor.async_register(LEADER_A, "Wall-leader")
    udp_sync.sources[LEADER_A] = time.monotonic()
    monitor.async_check()
    assert monitor.view(LEADER_A).role == SYNC_ROLE_LEADER
    assert monitor.view(LEADER_A).sync_group == "UDP 11167"
    udp_sync.sources["10.0.0.20"] = time.monotonic()  # a second master on the network
    for _ in range(SYNC_CONFLICT_CHECKS):
        monitor.async_check()
    assert monitor.view(LEADER_A).conflict
    assert ir.async_get(hass).async_get_issue(DOMAIN, "sync_conflict_udp_11167") is not None
    stop()
    assert ir.async_get(hass).async_get_issue(DOMAIN, "sync_conflict_udp_11167") is None


def test_script_versions_with_heartbeat() -> None:
    assert script_sends_heartbeat("client v2026-11-23")
    assert script_sends_heartbeat("2026-12-01")
    assert not script_sends_heartbeat("v2026-11-19")
    assert not script_sends_heartbeat("v2019-04-05")
    assert not script_sends_heartbeat(None)


async def test_registry_roles_and_client_reported_conflict(hass: HomeAssistant) -> None:
    """Script roles from the registry show followers; a client's second master is a conflict."""
    sync = SyncListener(hass)
    ptp = PtpListener(hass)
    udp_sync = UdpSyncListener(hass)
    monitor = SyncMonitor(hass, sync, ptp, udp_sync)
    stops = [
        monitor.async_register(LEADER_A, "Wall-leader"),
        monitor.async_register(FOLLOWER, "Wall-follower1"),
    ]
    monitor.async_set_script_status(
        LEADER_A, {"role": "master", "group": "Wall", "script": "master v2026-11-23"}
    )
    monitor.async_set_script_status(
        FOLLOWER,
        {"role": "client", "group": "Wall", "master_ip": LEADER_A, "master_conflict": "no"},
    )
    monitor.async_check()
    assert monitor.view(LEADER_A).role == SYNC_ROLE_LEADER
    assert monitor.view(LEADER_A).sync_group == "Wall"
    assert monitor.view(FOLLOWER).role == SYNC_ROLE_FOLLOWER
    assert monitor.view(FOLLOWER).sync_group == "Wall"
    assert not monitor.view(LEADER_A).conflict

    # The client hears a second master that Home Assistant itself cannot hear
    monitor.async_set_script_status(
        FOLLOWER,
        {
            "role": "client",
            "group": "Wall",
            "master_ip": LEADER_A,
            "master_conflict": "yes",
            "master_ip2": "10.0.0.30",
        },
    )
    for _ in range(SYNC_CONFLICT_CHECKS):
        monitor.async_check()
    assert monitor.view(LEADER_A).conflict
    assert monitor.view(LEADER_A).other_leaders == ("10.0.0.30",)
    assert not monitor.view(FOLLOWER).conflict  # shown on the leaders
    assert ir.async_get(hass).async_get_issue(DOMAIN, "sync_conflict_udp_11167") is not None

    # A public address reported by a client is ignored
    monitor.async_set_script_status(
        FOLLOWER,
        {"role": "client", "master_conflict": "yes", "master_ip": "8.8.8.8", "master_ip2": "x"},
    )
    monitor.async_check()
    assert not monitor.view(LEADER_A).conflict
    for stop in stops:
        stop()


async def test_master_with_heartbeat_is_forgotten_after_a_minute(hass: HomeAssistant) -> None:
    sync = SyncListener(hass)
    ptp = PtpListener(hass)
    udp_sync = UdpSyncListener(hass)
    monitor = SyncMonitor(hass, sync, ptp, udp_sync)
    stops = [monitor.async_register(LEADER_A, "A"), monitor.async_register(LEADER_B, "B")]
    two_minutes_ago = time.monotonic() - 120
    udp_sync.sources[LEADER_A] = two_minutes_ago
    udp_sync.sources[LEADER_B] = two_minutes_ago
    udp_sync.heartbeats.add(LEADER_A)  # sends heartbeats: silent for 2 minutes = stopped
    monitor.async_check()
    assert monitor.view(LEADER_A).role == SYNC_ROLE_NONE
    assert monitor.view(LEADER_B).role == SYNC_ROLE_LEADER  # older script: 10 minutes
    for stop in stops:
        stop()
