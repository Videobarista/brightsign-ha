"""Playback status reported by a player script, as a (read-only) media player."""

from __future__ import annotations

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BrightSignConfigEntry
from .coordinator import BrightSignCoordinator
from .entity import BrightSignScriptEntity, async_add_script_entities

PARALLEL_UPDATES = 0

_STATES = {
    "playing": MediaPlayerState.PLAYING,
    "paused": MediaPlayerState.PAUSED,
    "starting": MediaPlayerState.BUFFERING,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BrightSignConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create the playback entity for players that report a script status."""
    coordinator = entry.runtime_data.coordinator
    async_add_script_entities(
        coordinator, {"state": lambda: ScriptMediaPlayer(coordinator)}, async_add_entities
    )


class ScriptMediaPlayer(BrightSignScriptEntity, MediaPlayerEntity):
    """State, volume, mute and video file reported by the scripts."""

    _attr_translation_key = "script_playback"
    _attr_media_content_type = MediaType.VIDEO
    _attr_supported_features = MediaPlayerEntityFeature(0)

    def __init__(self, coordinator: BrightSignCoordinator) -> None:
        super().__init__(coordinator, "state")

    @property
    def state(self) -> MediaPlayerState:
        if not self.player_online:
            return MediaPlayerState.OFF
        return _STATES.get((self.script_value() or "").lower(), MediaPlayerState.ON)

    @property
    def volume_level(self) -> float | None:
        value = self.script_value("volume")
        if value is None or not value.isdigit() or int(value) > 100:
            return None
        return int(value) / 100

    @property
    def is_volume_muted(self) -> bool | None:
        return {"yes": True, "no": False}.get((self.script_value("muted") or "").lower())

    @property
    def media_title(self) -> str | None:
        return self.script_value("video_file")
