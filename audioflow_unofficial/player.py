"""The rooms of an Audioflow speaker switch as Music Assistant players."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

from music_assistant.constants import ATTR_VOLUME_TARGET
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant_models.enums import IdentifierType, PlaybackState, PlayerFeature
from music_assistant_models.player import DeviceInfo

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from music_assistant.constants import PlaybackMethod
    from music_assistant.models.player_protocol import PlayableFormat
    from music_assistant_models.player import PlayerMedia

    from .api import Zone
    from .provider import AudioflowProvider

KEY_VOLUME = "volume"
DEFAULT_VOLUME = 25

BASE_FEATURES = {
    PlayerFeature.PLAY_MEDIA,
    PlayerFeature.POWER,
    PlayerFeature.VOLUME_SET,
    PlayerFeature.VOLUME_MUTE,
}
# what a room can only do when the amplifier can
AMP_FEATURES = {PlayerFeature.PAUSE, PlayerFeature.ENQUEUE, PlayerFeature.GAPLESS_PLAYBACK}


class RoomPlayer(PlayerProtocol):
    """
    One or all sets of speakers of the switch.

    A room makes no sound of its own: it switches its speakers and has the amplifier play.
    The provider decides which room the amplifier plays for (its owner), and only the owner
    reports what the amplifier does.
    """

    def __init__(self, provider: AudioflowProvider, zone: Zone | None) -> None:
        """
        Initialize the room.

        :param provider: The provider of the switch.
        :param zone: The zone of the room, None for the player of all zones.
        """
        serial = provider.info.serial
        key = str(zone.number) if zone else "all"
        super().__init__(provider, f"{provider.domain}_{serial}_{key}")
        self.zone = zone
        self.pending = False
        """Whether the room was switched on while its speakers wait for music of their own."""
        self._attr_name = zone.name if zone else "All zones"
        self._attr_volume_level = DEFAULT_VOLUME
        self._attr_volume_muted = False
        self._attr_powered = False
        self._attr_device_info = DeviceInfo(manufacturer="Audioflow", model=provider.info.model)
        self._attr_device_info.add_identifier(IdentifierType.UUID, self.protocol_id)
        self._attr_device_info.add_identifier(IdentifierType.ZONE, key)

    @property
    def _prov(self) -> AudioflowProvider:
        return self.provider  # type: ignore[return-value]

    async def on_config_updated(self) -> None:
        """Restore the volume of the room."""
        if not self.followed:
            self._attr_volume_level = self.saved_volume

    @property
    def supported_features(self) -> set[PlayerFeature]:
        """Return the features of the room."""
        features = set(BASE_FEATURES)
        if self.zone:
            features.add(PlayerFeature.SET_MEMBERS)
        if amp := self._prov.amp:
            features |= AMP_FEATURES & amp.supported_features
        return features

    @property
    def can_group_with(self) -> set[str]:
        """Return the other rooms; the player of all zones groups with none."""
        if not self.zone:
            return set()
        return {
            room.protocol_id for room in self._prov.rooms.values() if room.zone and room is not self
        }

    @property
    def needs_poll(self) -> bool:
        """Return whether there is a position to follow."""
        return self._prov.owner is self

    @property
    def poll_interval(self) -> int:
        """Return the seconds between two polls."""
        return 1 if self._attr_playback_state == PlaybackState.PLAYING else 30

    async def poll(self) -> None:
        """Follow the position of the amplifier."""
        self.mirror_amp()

    # The room plays with the output of the amplifier, and in the way that one is set up.

    def resolve_output_protocol(self) -> PlayerProtocol:
        """Return the output of the amplifier."""
        return self._prov.amp_output or self

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the playback method of the amplifier."""
        if output := self._prov.amp_output:
            return {output.playback_method}
        return super().playback_methods

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the formats of the amplifier."""
        if output := self._prov.amp_output:
            return output.playable_formats
        return super().playable_formats

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return True: the sample rates are a setting of the amplifier."""
        return True

    @property
    def stops_on_pause(self) -> bool:
        """Return whether a pause would stop the amplifier."""
        return bool((output := self._prov.amp_output) and output.stops_on_pause)

    # The rooms that play what this one plays

    @property
    def rooms(self) -> list[RoomPlayer]:
        """Return the rooms whose speakers play what this room plays."""
        if not self.zone:
            return [room for room in self._prov.rooms.values() if room.zone]
        by_id = {room.protocol_id: room for room in self._prov.rooms.values()}
        return [by_id[x] for x in self._attr_group_members if x in by_id] or [self]

    @property
    def followed(self) -> RoomPlayer | None:
        """Return the room this one is grouped to, if any."""
        return next(
            (
                room
                for room in self._prov.rooms.values()
                if room is not self and self.protocol_id in room.group_members
            ),
            None,
        )

    @property
    def on(self) -> bool:
        """Return whether the speakers are switched on; for all zones, whether any are."""
        return (
            any(room.zone.on for room in self.rooms if room.zone)
            if not self.zone
            else (self.zone.on)
        )

    # Commands

    @asynccontextmanager
    async def prepare_play_media(self) -> AsyncIterator[None]:
        """Get the amplifier for this room before anything is switched on, or refuse."""
        async with self._prov.start_lock:
            await self._prov.claim(self)
            yield

    async def play_media(self, media: PlayerMedia) -> None:
        """Play media in this room."""
        await self._prov.start(self, media)

    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """Hand the next item to the amplifier."""
        await self._prov.enqueue(self, media)

    async def play(self) -> None:
        """Play on after a pause."""
        await self._prov.unpause(self)

    async def pause(self) -> None:
        """Pause the amplifier."""
        await self._prov.pause(self)

    async def hold(self) -> None:
        """Silence the amplifier while the queue of this room shows as paused."""
        await self._prov.hold(self)

    async def stop(self) -> None:
        """Stop the amplifier, if it plays for this room."""
        await self._prov.stop(self)
        self.set_idle()
        self.update_state()

    async def power(self, powered: bool) -> None:
        """Switch the speakers."""
        await self._prov.power(self, powered)

    async def volume_set(self, volume_level: int) -> None:
        """Set the volume of the room."""
        await self._prov.set_volume(self, volume_level)

    async def volume_mute(self, muted: bool) -> None:
        """Mute the amplifier, if it plays for this room."""
        await self._prov.set_mute(self, muted)

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """Add rooms to or remove rooms from what this room plays."""
        await self._prov.set_members(self, player_ids_to_add or [], player_ids_to_remove or [])

    # State

    def mirror_amp(self) -> None:
        """Report what the amplifier does for this room."""
        prov = self._prov
        if prov.owner is not self:
            return
        amp, output = prov.amp, prov.amp_output
        if not prov.active or amp is None or output is None:
            self.set_idle()
        else:
            self._attr_playback_state = amp.playback_state
            self._attr_elapsed_time = amp.elapsed_time
            self._attr_elapsed_time_last_updated = amp.elapsed_time_last_updated
            # the raw media of the output: the queue tells from it which item plays. The
            # source is the room, also when the amplifier names itself
            media = output.current_media
            if (
                media
                and media.source_id
                and self.player
                and prov.queue_id(media.source_id) == prov.queue_id(amp.player_id)
            ):
                media = replace(media, source_id=prov.queue_id(self.player.player_id))
            self._attr_current_media = media
            self._attr_volume_muted = amp.volume_muted
        self.update_state()

    def set_idle(self) -> None:
        """Report that nothing plays."""
        self._attr_playback_state = PlaybackState.IDLE
        self._attr_current_media = None
        self._attr_elapsed_time = None
        self._attr_elapsed_time_last_updated = None
        self._attr_volume_muted = False

    def set_group(self, rooms: list[RoomPlayer]) -> None:
        """
        Set the rooms that play with this one.

        :param rooms: The rooms, with or without this one.
        """
        others = [room.protocol_id for room in rooms if room is not self]
        self._attr_group_members = [self.protocol_id, *others] if others else []

    @property
    def saved_volume(self) -> int:
        """Return the volume that was last set for this room on its own."""
        value = self.get_setup_value(KEY_VOLUME, DEFAULT_VOLUME)
        return int(value) if isinstance(value, (int, float)) else DEFAULT_VOLUME

    def set_level(self, level: int, save: bool) -> None:
        """
        Report a volume.

        :param level: The volume.
        :param save: Whether the room comes back to it.
        """
        self._attr_volume_level = level
        if self.player:
            # the level of the last command counts for a moment in a change of the group volume,
            # which would then pull the rooms of a group apart
            self.player.extra_data.pop(ATTR_VOLUME_TARGET, None)
        if save and level != self.saved_volume:
            self._update_setup_data(KEY_VOLUME, level, immediate=False)
