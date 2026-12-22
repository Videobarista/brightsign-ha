"""Sync roles, sync groups and sync conflicts of the BrightSign players on the network.

Combines the two passive listeners every few seconds:

- roSyncManager traffic (sync.py): every sender is a sync leader; the domain in its
  messages is the sync group (not readable when the traffic is encrypted).
- PTP traffic (ptp.py): the clock that players in a sync group share. Players with a PTP
  domain elect a clock master among themselves, also when nothing plays in sync, and that
  master need not be the sync leader. So the PTP role is reported on its own, and PTP only
  tells who follows: a player in the PTP domain of an active roSyncManager leader. Other
  devices can use PTP too (for example audio networks), so only configured players are
  taken from it.
- Ethernet sync scripts (sync.py): the master broadcasts short commands to UDP 11167 when
  its video (re)starts, and newer scripts a heartbeat every 10 seconds. Clients do not send
  anything themselves.
- The script status some players keep in their registry (read by the coordinator):
  the role (master, client, standalone) and group of every script player, and on clients
  whether they hear a second master. That also shows followers, and conflicts with a master
  Home Assistant itself cannot hear. A standalone player follows nobody, whatever PTP does.

Two leaders in the same group is a conflict: after it lasts 30 seconds it is shown on the
players involved and as a repair issue, with the addresses of all leaders (also those
that are not configured in Home Assistant).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import ipaddress
import logging
import re
import time

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from .api import is_local_address
from .const import (
    DOMAIN,
    PTP_ROLE_FOLLOWER,
    PTP_ROLE_MASTER,
    PTP_ROLE_NONE,
    SCRIPT_HEARTBEAT_SINCE,
    SCRIPT_ROLE_CLIENT,
    SCRIPT_ROLE_MASTER,
    SCRIPT_ROLE_STANDALONE,
    SIGNAL_SYNC_ROLE,
    SYNC_CHECK_INTERVAL,
    SYNC_CONFLICT_CHECKS,
    SYNC_ROLE_FOLLOWER,
    SYNC_ROLE_LEADER,
    SYNC_ROLE_NONE,
    SYNC_TIMEOUT,
    UDP_SYNC_HEARTBEAT_TIMEOUT,
    UDP_SYNC_PORT,
    UDP_SYNC_TIMEOUT,
)
from .ptp import PtpListener
from .sync import SyncListener, UdpSyncListener

_LOGGER = logging.getLogger(__name__)
_SHARED_KEY = f"{DOMAIN}_sync_monitor"
_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def script_sends_heartbeat(version: str | None) -> bool:
    """True for script versions (dated YYYY-MM-DD) that send a heartbeat."""
    match = _DATE.search(version or "")
    return bool(match) and match.group(0) >= SCRIPT_HEARTBEAT_SINCE


def _local_ipv4(value: str | None) -> str | None:
    try:
        address = str(ipaddress.IPv4Address((value or "").strip()))
    except ValueError:
        return None
    return address if is_local_address(address) else None


@dataclass(frozen=True)
class SyncView:
    """Sync situation of one player."""

    role: str = SYNC_ROLE_NONE
    sync_group: str | None = None  # roSyncManager domain (leaders, unencrypted traffic)
    ptp_domain: int | None = None
    ptp_role: str = PTP_ROLE_NONE  # clock election, says nothing about sync
    conflict: bool = False
    other_leaders: tuple[str, ...] = ()


def _issue_id(kind: str, group: str) -> str:
    return f"sync_conflict_{kind}_{re.sub(r'[^a-z0-9]+', '_', group.lower())[:32]}"


class SyncMonitor:
    """Shared by all entries: works out roles and conflicts, one update per change."""

    def __init__(
        self,
        hass: HomeAssistant,
        sync: SyncListener,
        ptp: PtpListener,
        udp_sync: UdpSyncListener,
    ) -> None:
        self._hass = hass
        self._sync = sync
        self._ptp = ptp
        self._udp_sync = udp_sync
        self._players: dict[str, str] = {}  # configured host -> player name
        self._scripts: dict[str, dict[str, str]] = {}  # host -> script status
        self._udp_label = f"UDP {UDP_SYNC_PORT}"
        self._views: dict[str, SyncView] = {}
        self._seen: set[str] = set()
        self._first_seen: dict[str, list[Callable[[], None]]] = {}
        self._conflict_checks: dict[tuple[str, str], int] = {}
        self._unsub: CALLBACK_TYPE | None = None

    # ----- players -----------------------------------------------------------

    @callback
    def async_register(self, host: str, name: str) -> CALLBACK_TYPE:
        """Track a configured player; returns the callback that stops tracking it."""
        self._players[host] = name
        if self._unsub is None:
            self._unsub = async_track_time_interval(
                self._hass, self.async_check, SYNC_CHECK_INTERVAL
            )

        @callback
        def unregister() -> None:
            self._players.pop(host, None)
            self._scripts.pop(host, None)
            self._views.pop(host, None)
            self._seen.discard(host)
            self._first_seen.pop(host, None)
            if not self._players and self._unsub is not None:
                self._unsub()
                self._unsub = None
                for kind, group in list(self._conflict_checks):
                    ir.async_delete_issue(self._hass, DOMAIN, _issue_id(kind, group))
                self._conflict_checks.clear()

        return unregister

    @callback
    def async_set_script_status(self, host: str, status: dict[str, str]) -> None:
        """Latest script status of a configured player (empty: none or offline)."""
        if host in self._players:
            if status:
                self._scripts[host] = dict(status)
            else:
                self._scripts.pop(host, None)

    def _heartbeat_master(self, address: str) -> bool:
        if address in self._udp_sync.heartbeats:
            return True
        return script_sends_heartbeat(self._scripts.get(address, {}).get("script"))

    def view(self, host: str) -> SyncView:
        """Current sync situation of a configured player."""
        return self._views.get(host, SyncView())

    def seen(self, host: str) -> bool:
        """True once the player took part in a sync group or in PTP."""
        return host in self._seen

    @callback
    def async_on_first_seen(self, host: str, action: Callable[[], None]) -> None:
        """Run ``action`` once, when the player first shows up in a sync group or in PTP."""
        self._first_seen.setdefault(host, []).append(action)

    # ----- periodic check ------------------------------------------------------

    @callback
    def async_check(self, _now: datetime | None = None) -> None:
        """Work out roles, groups and conflicts from the latest traffic."""
        now = time.monotonic()

        # roSyncManager: every recent sender is a leader of its domain
        sync_active: dict[str, str | None] = {}
        sync_groups: dict[str, list[str]] = {}
        for address, (last_seen, domain) in list(self._sync.sources.items()):
            if now - last_seen < SYNC_TIMEOUT:
                sync_active[address] = domain
                if domain:
                    sync_groups.setdefault(domain, []).append(address)

        # PTP: clock masters and followers among the configured players, and the PTP domains
        # in which a presentation really syncs (those of the active roSyncManager leaders)
        ptp_roles: dict[str, tuple[str, int]] = {}
        ptp_masters: dict[int, list[str]] = {}
        synced_domains: set[int] = set()
        for address, source in list(self._ptp.sources.items()):
            master = source.master_seen is not None and now - source.master_seen < SYNC_TIMEOUT
            follower = (
                source.follower_seen is not None and now - source.follower_seen < SYNC_TIMEOUT
            )
            if not (master or follower):
                continue
            if address in sync_active:
                synced_domains.add(source.domain)
            if address not in self._players:
                continue
            if master:
                ptp_roles[address] = (PTP_ROLE_MASTER, source.domain)
                ptp_masters.setdefault(source.domain, []).append(address)
            else:
                ptp_roles[address] = (PTP_ROLE_FOLLOWER, source.domain)

        # Ethernet sync scripts: every recent sender is a master. Masters that send a
        # heartbeat are forgotten after a minute, older ones after ten.
        udp_masters = [
            address
            for address, last_seen in list(self._udp_sync.sources.items())
            if now - last_seen
            < (UDP_SYNC_HEARTBEAT_TIMEOUT if self._heartbeat_master(address) else UDP_SYNC_TIMEOUT)
        ]
        udp_group = f"UDP {UDP_SYNC_PORT}"

        # Script status from the registry: roles and groups, and on clients a second master.
        # All script masters on one network broadcast to the same port, so they share one
        # group for conflicts, whatever group name they report.
        script_roles: dict[str, str] = {}
        udp_leaders = set(udp_masters)
        for host, status in list(self._scripts.items()):
            role = status.get("role", "").lower()
            if role == SCRIPT_ROLE_MASTER:
                script_roles[host] = SYNC_ROLE_LEADER
                udp_leaders.add(host)
            elif role == SCRIPT_ROLE_CLIENT:
                script_roles[host] = SYNC_ROLE_FOLLOWER
                if status.get("master_conflict", "").lower() == "yes":
                    for key in ("master_ip", "master_ip2"):
                        if address := _local_ipv4(status.get(key)):
                            udp_leaders.add(address)

        script_groups = sorted(
            {status["group"] for status in self._scripts.values() if status.get("group")}
        )
        self._udp_label = udp_group + (f" ({', '.join(script_groups)})" if script_groups else "")
        conflicts = self._async_update_conflicts(
            {
                "sync": sync_groups,
                "ptp": {
                    str(domain): masters
                    for domain, masters in ptp_masters.items()
                    if domain in synced_domains  # two clocks only hurt when something syncs
                },
                "udp": {str(UDP_SYNC_PORT): sorted(udp_leaders)},
            }
        )

        for host in list(self._players):
            udp_master = host in udp_masters
            script_group = (
                self._scripts.get(host, {}).get("group") if host in script_roles else None
            )
            role = SYNC_ROLE_LEADER if host in sync_active or udp_master else SYNC_ROLE_NONE
            if host in script_roles and host not in sync_active:
                role = script_roles[host]
            ptp_role, ptp_domain = ptp_roles.get(host, (PTP_ROLE_NONE, None))
            standalone = (
                self._scripts.get(host, {}).get("role", "").lower() == SCRIPT_ROLE_STANDALONE
            )
            if role == SYNC_ROLE_NONE and ptp_domain in synced_domains and not standalone:
                role = SYNC_ROLE_FOLLOWER
            leaders = conflicts.get(host, ())
            if role == SYNC_ROLE_NONE:
                leaders = ()  # conflicts are shown on the players that really sync
            view = SyncView(
                role=role,
                sync_group=sync_active.get(host)
                or script_group
                or (udp_group if udp_master or host in script_roles else None),
                ptp_domain=ptp_domain,
                ptp_role=ptp_role,
                conflict=bool(leaders),
                other_leaders=tuple(address for address in leaders if address != host),
            )
            changed = view != self._views.get(host)
            self._views[host] = view
            in_use = role != SYNC_ROLE_NONE or ptp_role != PTP_ROLE_NONE
            if in_use and host not in self._seen:
                self._seen.add(host)
                for action in self._first_seen.pop(host, []):
                    action()
            if changed:
                async_dispatcher_send(self._hass, SIGNAL_SYNC_ROLE.format(host))

    def _async_update_conflicts(
        self, groups_by_kind: dict[str, dict[str, list[str]]]
    ) -> dict[str, tuple[str, ...]]:
        """Debounced conflicts: address -> all leaders of its group (when 2 or more)."""
        conflicts: dict[str, tuple[str, ...]] = {}
        current: set[tuple[str, str]] = set()
        for kind, groups in groups_by_kind.items():
            for group, leaders in groups.items():
                if len(leaders) < 2:
                    continue
                key = (kind, group)
                current.add(key)
                checks = self._conflict_checks.get(key, 0) + 1
                self._conflict_checks[key] = checks
                if checks < SYNC_CONFLICT_CHECKS:
                    continue
                ordered = tuple(sorted(leaders))
                for address in ordered:
                    conflicts[address] = ordered
                if checks == SYNC_CONFLICT_CHECKS:
                    self._async_raise_issue(kind, group, ordered)
        for key in [key for key in self._conflict_checks if key not in current]:
            if self._conflict_checks.pop(key) >= SYNC_CONFLICT_CHECKS:
                _LOGGER.info("Sync conflict in group %s is over", key[1])
            ir.async_delete_issue(self._hass, DOMAIN, _issue_id(*key))
        return conflicts

    def _async_raise_issue(self, kind: str, group: str, leaders: tuple[str, ...]) -> None:
        names = ", ".join(
            f"{self._players[address]} ({address})" if address in self._players else address
            for address in leaders
        )
        label = {"sync": group, "ptp": f"PTP {group}", "udp": self._udp_label}[kind]
        _LOGGER.warning("Sync group %s has more than one leader: %s", label, names)
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            _issue_id(kind, group),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="sync_conflict",
            translation_placeholders={"group": label, "leaders": names},
        )


def async_get_monitor(
    hass: HomeAssistant, sync: SyncListener, ptp: PtpListener, udp_sync: UdpSyncListener
) -> SyncMonitor:
    """The shared sync monitor."""
    monitor: SyncMonitor | None = hass.data.get(_SHARED_KEY)
    if monitor is None:
        monitor = SyncMonitor(hass, sync, ptp, udp_sync)
        hass.data[_SHARED_KEY] = monitor
    return monitor
