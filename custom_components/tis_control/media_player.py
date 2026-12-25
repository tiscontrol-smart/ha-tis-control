"""TIS bus audio modules: play and stop, volume and radio station."""

from __future__ import annotations

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TISConfigEntry, audio
from .const import KIND_MEDIA_PLAYER
from .entity import TISMachineEntity

# Commands are single UDP datagrams, so nothing needs throttling.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    async_add_entities(
        TISPlayer(hub, entry.entry_id, spec) for spec in hub.devices if spec["type"] == KIND_MEDIA_PLAYER
    )


class TISPlayer(TISMachineEntity, MediaPlayerEntity):
    """The module does not say whether it is playing, so that part of the state is assumed."""

    _attr_assumed_state = True
    _attr_state = MediaPlayerState.ON
    _attr_media_content_type = MediaType.MUSIC
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_STEP
    )

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        if self._radio and self.state_of("radio_stations"):
            return (
                self._attr_supported_features
                | MediaPlayerEntityFeature.NEXT_TRACK
                | MediaPlayerEntityFeature.PREVIOUS_TRACK
            )
        return self._attr_supported_features

    @property
    def _radio(self) -> bool:
        return self.state_of("audio_source") == audio.RADIO

    @property
    def volume_level(self) -> float | None:
        volume = self.state_of("audio_volume")
        return None if volume is None else volume / 100

    @property
    def media_title(self) -> str | None:
        return self.state_of("radio_name") if self._radio else None

    async def async_media_play(self) -> None:
        self._play(audio.PLAY, MediaPlayerState.PLAYING)

    async def async_media_stop(self) -> None:
        self._play(audio.STOP, MediaPlayerState.IDLE)

    async def async_set_volume_level(self, volume: float) -> None:
        percent = round(volume * 100)
        self._send(audio.volume(percent))
        self.hub.set_fields(self.address, {"audio_volume": percent})

    async def async_media_next_track(self) -> None:
        self._tune(1)

    async def async_media_previous_track(self) -> None:
        self._tune(-1)

    def _tune(self, step: int) -> None:
        total: int = self.state_of("radio_stations")
        self._send(audio.station((self.state_of("radio_station") - 1 + step) % total + 1))
        self._play(audio.PLAY, MediaPlayerState.PLAYING)

    def _play(self, content: bytes, state: MediaPlayerState) -> None:
        self._send(content)
        self._attr_state = state
        self.async_write_ha_state()

    def _send(self, content: bytes) -> None:
        self._command(self.hub.gateway.send, audio.CONTROL, *self.address, content)
