"""The Audioflow provider: decides which room the amplifier plays for."""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from typing import TYPE_CHECKING

from music_assistant.constants import ATTR_ANNOUNCEMENT_IN_PROGRESS, PLAYER_CONTROL_NONE
from music_assistant.controllers.players.constants import PlayerLockPurpose
from music_assistant.controllers.webserver.helpers.auth_middleware import system_auth_context
from music_assistant.models.player_provider import PlayerProvider
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, EventType, PlaybackState
from music_assistant_models.errors import (
    MusicAssistantError,
    PlayerCommandFailed,
    PlayerUnavailableError,
    SetupFailedError,
)

from .api import AudioflowApi, AudioflowError, SwitchInfo
from .constants import (
    BUSY_BOTH,
    BUSY_REFUSE,
    BUSY_TAKE_OVER,
    CONF_AMP,
    CONF_BUSY,
    CONF_FOREIGN,
    CONF_HOST,
    CONF_VOLUME,
    FOREIGN_PROTECT,
    FOREIGN_REPLACE,
    MAX_FAILED_POLLS,
    PENDING_TIMEOUT,
    POLL_INTERVAL,
    START_TIMEOUT,
    VOLUME_PER_ROOM,
    VOLUME_SHARED,
)
from .player import RoomPlayer

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.event import MassEvent
    from music_assistant_models.player import PlayerMedia

SETTINGS = {
    CONF_BUSY: (BUSY_TAKE_OVER, BUSY_BOTH, BUSY_REFUSE),
    CONF_VOLUME: (VOLUME_PER_ROOM, VOLUME_SHARED),
    CONF_FOREIGN: (FOREIGN_PROTECT, FOREIGN_REPLACE),
}


class AudioflowProvider(PlayerProvider):
    """
    Player provider for an Audioflow speaker switch that is fed by one amplifier.

    One room at a time owns the amplifier: the one that played last. The others report that
    they play nothing. Music is handed to the player of the amplifier with the internal
    commands of the players controller, as the public ones lead back to the queue of the room
    (the sync groups of Music Assistant do the same).
    """

    info: SwitchInfo
    rooms: dict[int, RoomPlayer]
    """The rooms by zone number, with all zones as 0."""
    owner: RoomPlayer | None = None
    """The room the amplifier plays or last played for."""
    active: bool = False
    """Whether the owner started something it did not stop since."""

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the settings; the first option of each is the default."""
        return tuple(
            ConfigEntry(
                key=key,
                type=ConfigEntryType.STRING,
                default_value=options[0],
                options=[ConfigValueOption(option) for option in options],
            )
            for key, options in SETTINGS.items()
        )

    async def update_config(self, config: ProviderConfig, changed_keys: set[str]) -> None:
        """Take over changed settings without a reload, which would forget who plays."""
        ours = {f"values/{key}" for key in SETTINGS}
        await super().update_config(config, changed_keys - ours)

    async def handle_async_init(self) -> None:
        """Connect to the switch."""
        self.rooms = {}
        self.start_lock = asyncio.Lock()
        self._switch_lock = asyncio.Lock()
        self._retiring: set[RoomPlayer] = set()
        self._joining: list[RoomPlayer] = []
        self._failed_polls = 0
        self._switched = 0
        self._amp_volume: int | None = None
        self._started_source: str | None = None
        self._starting_until = 0.0
        self._poll_task: asyncio.Task[None] | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self.api = AudioflowApi(self.mass.http_session, str(self.get_setup_value(CONF_HOST)))
        try:
            self.info = await self.api.get_info()
            zones = await self.api.get_zones()
        except AudioflowError as err:
            raise SetupFailedError(f"Unable to connect to the Audioflow: {err}") from err
        for zone in zones:
            if zone.enabled:
                self.rooms[zone.number] = RoomPlayer(self, zone)
        self.rooms[0] = RoomPlayer(self, None)

    async def loaded_in_mass(self) -> None:
        """Register the rooms and start to follow the switch and the amplifier."""
        await self.discover_players()
        # after a reload the amplifier can still play for a room
        if amp := self.amp:
            self._amp_volume = amp.volume_level
            for room in self.rooms.values():
                if (
                    room.player
                    and self.amp_source == self.queue_id(room.player.player_id)
                    and amp.playback_state != PlaybackState.IDLE
                ):
                    self.owner, self.active = room, True
                    room.mirror_amp()
        self._unsubscribe = self.mass.subscribe(
            self._on_amp_updated, EventType.PLAYER_UPDATED, self._amp_id
        )
        self.publish()
        self._poll_task = self.mass.create_task(self._poll_loop())

    async def unload(self, is_removed: bool = False) -> None:
        """Stop following the switch and the amplifier."""
        if self._unsubscribe:
            self._unsubscribe()
        if self._poll_task:
            self._poll_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._poll_task

    async def discover_players(self) -> None:
        """Register the rooms that have no attached protocol."""
        for room in self.rooms.values():
            if self.get_protocol(room.protocol_id) is not room and self.mass.players.wants_protocol(
                room.protocol_id
            ):
                await self.mass.players.register(room)

    # The amplifier

    @property
    def _amp_id(self) -> str:
        return str(self.get_setup_value(CONF_AMP))

    @property
    def amp(self) -> Player | None:
        """Return the player of the amplifier while it can be played to."""
        player = self.mass.players.get_player(self._amp_id)
        return player if player and player.available and player.enabled else None

    @property
    def amp_output(self) -> PlayerProtocol | None:
        """Return the protocol that renders the audio of the amplifier."""
        return self.mass.players.get_playback_protocol(amp) if (amp := self.amp) else None

    def queue_id(self, source: str) -> str:
        """Return the id of the queue of a player; the id of any other source as it is."""
        # shortcut: before 2.12 a queue had the id of its player, drop this check with 2.11
        lookup = getattr(self.mass.player_queues, "queue_id_for", None)
        return lookup(source) if lookup else source

    @property
    def amp_source(self) -> str | None:
        """Return the active source of the amplifier, as the id of a queue when it is one."""
        source = amp.active_source if (amp := self.amp) else None
        return self.queue_id(source) if source else None

    def plays_for(self, room: RoomPlayer) -> bool:
        """Return whether the amplifier is at work for a room."""
        return self.owner is room and self.active

    def _busy(self, amp: Player) -> bool:
        """Return whether the amplifier plays, or loads what a room has just started."""
        return amp.playback_state == PlaybackState.PLAYING or (
            self.active
            and amp.playback_state == PlaybackState.IDLE
            and time.monotonic() < self._starting_until
        )

    def _plays_other(self, amp: Player) -> bool:
        """Return whether the amplifier plays something that was not started in a room."""
        ours = {self.queue_id(x.player.player_id) for x in self.rooms.values() if x.player}
        return amp.playback_state == PlaybackState.PLAYING and self.amp_source not in {
            *ours,
            self._started_source,
            None,
        }

    def _on_amp_updated(self, _event: MassEvent) -> None:
        """Follow the amplifier."""
        amp = self.amp
        if self.rooms[0]._attr_available != self._reachable:
            self.publish()
        if amp is None:
            return
        if amp.playback_state == PlaybackState.PLAYING:
            self._starting_until = 0
        # while a room starts, the amplifier can still report what it played before
        if self.active and not self.start_lock.locked() and self._plays_other(amp):
            self.logger.info("%s took over the amplifier", amp.active_source)
            self._retire(None, [])
        if amp.volume_level is not None and amp.volume_level != self._amp_volume:
            # changed at the amplifier itself
            self._amp_volume = amp.volume_level
            if self.owner and self.active and amp.playback_state != PlaybackState.IDLE:
                self._report_volume(self.owner, amp.volume_level)
        if self.owner:
            self.owner.mirror_amp()

    def error(
        self, key: str, *args: str, kind: type[MusicAssistantError] = PlayerCommandFailed
    ) -> MusicAssistantError:
        """Return an error with the text users get to see, from the strings of the provider."""
        return kind(
            f"{key}: {', '.join(args)}" if args else key,
            translation_key=key,
            translation_owner=self.translation_owner,
            translation_args=list(args),
        )

    # Playback

    async def claim(self, room: RoomPlayer) -> None:
        """
        Make a room the owner of the amplifier, or refuse. Switches no speakers.

        The caller holds the start lock.

        :param room: The room that is about to play.
        """
        if (amp := self.amp) is None or room.player is None:
            raise self.error("amp_unavailable", kind=PlayerUnavailableError)
        playing = self._busy(amp)
        # an amplifier that does not name its source seems to play its own queue
        amp_queue = self.queue_id(amp.player_id)
        own_queue = self.amp_source == amp_queue and (
            amp.playback_state != PlaybackState.PLAYING
            or self.mass.player_queues.is_playing_queue(amp_queue, amp)
        )
        foreign = self._plays_other(amp) and not own_queue
        busy = playing and (foreign or own_queue or (self.active and self.owner is not room))
        announcing = bool(room.player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS))
        setting = self.config.get_value(CONF_BUSY)
        if foreign and (announcing or self.config.get_value(CONF_FOREIGN) == FOREIGN_PROTECT):
            raise self.error("plays_something_else", amp.name)
        if busy and not foreign and (announcing or setting == BUSY_REFUSE):
            name = self.owner.display_name if self.owner and not own_queue else amp.name
            raise self.error("room_is_playing", name)
        join = []
        if busy and not foreign and setting == BUSY_BOTH and room.zone:
            join = [x for x in self.rooms.values() if x.zone and x.on and x not in room.rooms]
        if len(room.rooms) + len(join) > 1:
            await self._check_not_exclusive()
        self._joining = join
        before = self.owner, self.active
        if self.owner is not room:
            self._retire(room, join)
        try:
            if own_queue and amp.playback_state != PlaybackState.IDLE:
                with system_auth_context():
                    await self.mass.player_queues._handle_stop(amp_queue)
            elif amp.playback_state != PlaybackState.IDLE and (foreign or not self.active):
                await self._stop_amp(room)
            # a live source that is left there would seem to take over again
            await self.mass.players.deselect_source(amp.player_id, stop_playback=False)
        except BaseException:
            # the old music can still play, and only its owner can stop it
            self.owner, self.active = before
            if self.owner:
                self.owner.mirror_amp()
            raise

    async def start(self, room: RoomPlayer, media: PlayerMedia) -> None:
        """
        Play media in a room that has claimed the amplifier: speakers, volume, music.

        :param room: The room.
        :param media: The media to play.
        """
        if self.owner is not room or (amp := self.amp) is None or room.player is None:
            raise self.error("can_not_play_now", room.display_name)
        wanted = {*room.rooms, *self._joining}
        # speakers somebody switched on during the music stay on when the next track starts
        rooms = wanted if self.active else [x for x in self.rooms.values() if x.zone]
        await self._switch({x: x in wanted for x in rooms})
        level = room.volume_level
        if level is not None:
            await self._set_amp_volume(level)
        if not self.active and amp.volume_muted:
            await self._mute_amp(amp, False)
        self.active = True
        self._started_source = self.queue_id(media.source_id) if media.source_id else None
        self._starting_until = time.monotonic() + START_TIMEOUT
        lock = self.mass.players.get_player_lock(amp.player_id, PlayerLockPurpose.PLAYBACK)
        try:
            with system_auth_context():
                async with lock:
                    # an announcement names no source, and would leave that of the last room
                    amp.set_active_mass_source(self.queue_id(room.player.player_id))
                    await self.mass.players._handle_play_media(amp.player_id, media)
        except BaseException:
            # nothing loads that another room would have to wait for
            self._starting_until = 0
            raise
        room.mirror_amp()

    async def enqueue(self, room: RoomPlayer, media: PlayerMedia) -> None:
        """Hand the next item of the queue of a room to the amplifier."""
        if not (amp := self.amp):
            return
        async with self.mass.players.get_player_lock(amp.player_id, PlayerLockPurpose.PLAYBACK):
            # another room can have taken over while this one waited
            if self.plays_for(room):
                await self.mass.players._handle_enqueue_next_media(amp.player_id, media)

    async def pause(self, room: RoomPlayer) -> None:
        """Pause what a room plays."""
        if not (amp := self.amp):
            return
        async with self.mass.players.get_player_lock(amp.player_id, PlayerLockPurpose.PLAYBACK):
            if self.plays_for(room):
                await self.mass.players._handle_cmd_pause(amp.player_id)

    async def hold(self, room: RoomPlayer) -> None:
        """Silence the amplifier while the queue of a room shows as paused."""
        if not (amp := self.amp):
            return
        async with self.mass.players.get_player_lock(amp.player_id, PlayerLockPurpose.PLAYBACK):
            if self.plays_for(room) and (output := self.amp_output):
                await output.hold()

    async def unpause(self, room: RoomPlayer) -> None:
        """Play on in a room, from its queue when the amplifier has nothing paused for it."""
        amp = self.amp
        if self.plays_for(room) and amp and amp.playback_state == PlaybackState.PAUSED:
            async with self.mass.players.get_player_lock(amp.player_id, PlayerLockPurpose.PLAYBACK):
                if self.plays_for(room):
                    await self.mass.players._handle_cmd_play(amp.player_id)
        elif room.player:
            await self.mass.player_queues.resume(self.queue_id(room.player.player_id))

    async def stop(self, room: RoomPlayer) -> None:
        """Stop the amplifier if it plays for a room."""
        if self.plays_for(room):
            self.active = False
            await self._stop_amp(room)

    async def _stop_amp(self, room: RoomPlayer) -> None:
        if not (amp := self.amp):
            return
        async with self.mass.players.get_player_lock(amp.player_id, PlayerLockPurpose.PLAYBACK):
            # another room can have taken over while this one waited
            if self.owner is room:
                await self.mass.players._handle_cmd_stop(amp.player_id)

    # Hand over

    def _retire(self, new: RoomPlayer | None, join: list[RoomPlayer]) -> None:
        """
        Take the amplifier from its owner and give it to another room.

        The old owner keeps reporting what it did until its queue is stopped: a queue that sees
        its player go silent by itself may play on. That waits for the old room, so it runs
        in a task of its own.

        :param new: The room that takes over, if any.
        :param join: The rooms that join it.
        """
        old, was_active = self.owner, self.active
        self.owner, self.active = new, False
        if old is None:
            if join and new:
                self.mass.create_task(self._join(new, join))
            return
        if was_active or old.playback_state != PlaybackState.IDLE:
            rooms = ({*old.rooms} if old.zone else {old}) - {new, *join}
            self._retiring |= rooms
            self.mass.create_task(self._stop_queue(old, rooms, new, join))
        elif join and new:
            self.mass.create_task(self._join(new, join))

    async def _end_music(self, player_id: str) -> None:
        """Stop the queue of a room, and let go of a live source such as AirPlay."""
        with system_auth_context():
            await self.mass.player_queues._handle_stop(self.queue_id(player_id))
            await self.mass.players.deselect_source(player_id, stop_playback=False)

    async def _stop_queue(
        self,
        old: RoomPlayer,
        rooms: set[RoomPlayer],
        new: RoomPlayer | None,
        join: list[RoomPlayer],
    ) -> None:
        """Stop the queue of a room that lost the amplifier, unless it plays again."""
        try:
            if old.player:
                player_id = old.player.player_id
                async with self.mass.players.get_player_lock(player_id, PlayerLockPurpose.PLAYBACK):
                    if self.owner is not old:
                        await self._end_music(player_id)
        except MusicAssistantError as err:
            self.logger.warning("Could not stop the queue of %s: %s", old.display_name, err)
        finally:
            if self.owner is not old:
                old.set_idle()
                self._ungroup(old, old.rooms)
            self._retiring -= rooms
            self.publish()
        if join and new:
            await self._join(new, join)

    async def _join(self, room: RoomPlayer, join: list[RoomPlayer]) -> None:
        """Group rooms to the one that took over, once its music has started."""
        if not room.player:
            return
        async with self.mass.players.get_player_lock(
            room.player.player_id, PlayerLockPurpose.PLAYBACK
        ):
            if not self.plays_for(room):
                return
            with system_auth_context():
                await self.mass.players.cmd_set_members(
                    room.player.player_id,
                    player_ids_to_add=[x.player.player_id for x in join if x.player],
                )

    # Groups

    async def set_members(self, leader: RoomPlayer, add: list[str], remove: list[str]) -> None:
        """
        Change which rooms play with a room.

        :param leader: The room.
        :param add: The protocol ids to add.
        :param remove: The protocol ids to remove.
        """
        by_id = {room.protocol_id: room for room in self.rooms.values() if room.zone}
        added = [by_id[x] for x in add if x in by_id and by_id[x] not in leader.rooms]
        if leader.protocol_id in remove:
            removed = [room for room in leader.rooms if room is not leader]
        else:
            removed = [by_id[x] for x in remove if x in by_id and by_id[x] in leader.rooms]
        if added:
            await self._check_not_exclusive()
            if self.active and self.owner in added and self.owner.player:
                # a room that joins another one ends its own music
                await self._end_music(self.owner.player.player_id)
        if self.plays_for(leader):
            # first, so that rooms are only in the group when their speakers are
            await self._switch({**dict.fromkeys(added, True), **dict.fromkeys(removed, False)})
        if added:
            leader.set_group([*leader.rooms, *added])
            for room in added:
                room.set_level(leader.volume_level or 0, save=False)
        self._ungroup(leader, removed)
        leader.update_state()
        self.publish()

    def _ungroup(self, leader: RoomPlayer, rooms: Iterable[RoomPlayer]) -> None:
        """Take rooms from a group; each gets its own volume back."""
        rooms = [room for room in rooms if room is not leader]
        if not leader.zone or not rooms:
            return
        leader.set_group([room for room in leader.rooms if room not in rooms])
        for room in rooms:
            room.set_level(room.saved_volume, save=False)

    async def _check_not_exclusive(self) -> None:
        """Refuse more than one room while the switch only allows one."""
        try:
            self.info = await self.api.get_info()
        except AudioflowError as err:
            raise self.error("no_answer") from err
        if self.info.exclusive:
            raise self.error("exclusive_mode")

    # Volume

    async def set_volume(self, room: RoomPlayer, level: int) -> None:
        """Set the volume of a room, and of the amplifier when it plays for that room."""
        leader = room.followed or room
        self._report_volume(leader, level)
        shared = self.config.get_value(CONF_VOLUME) == VOLUME_SHARED
        if self.owner and self.active and (leader is self.owner or shared):
            await self._set_amp_volume(level)

    def _report_volume(self, leader: RoomPlayer, level: int) -> None:
        """Report one volume for a room and those that play with it."""
        shared = self.config.get_value(CONF_VOLUME) == VOLUME_SHARED
        rooms = self.rooms.values() if shared else {leader, *(leader.rooms if leader.zone else ())}
        for room in rooms:
            room.set_level(level, save=shared or room is leader)
            room.update_state()

    async def _set_amp_volume(self, level: int) -> None:
        amp = self.amp
        if not amp or amp.volume_control == PLAYER_CONTROL_NONE:
            return
        # a group sets the volume of each of its rooms, which is one and the same
        if level == self._amp_volume:
            return
        self._amp_volume = level
        try:
            await self.mass.players._handle_cmd_volume_set(amp.player_id, level)
        except BaseException:
            # the next start has to set it again
            self._amp_volume = None
            raise

    async def set_mute(self, room: RoomPlayer, muted: bool) -> None:
        """Mute the amplifier when it plays for a room."""
        if self.plays_for(room.followed or room) and (amp := self.amp):
            await self._mute_amp(amp, muted)

    async def _mute_amp(self, amp: Player, muted: bool) -> None:
        if amp.mute_control != PLAYER_CONTROL_NONE:
            await self.mass.players._handle_cmd_volume_mute(amp, amp.mute_control, muted)

    # Speakers

    async def power(self, room: RoomPlayer, on: bool) -> None:
        """
        Switch the speakers of a room.

        While the amplifier has music for another room, also paused, the speakers stay silent
        until this room gets music of its own. It does report on, as a start waits for that.
        """
        amp, owner = self.amp, self.owner
        shares = self.active and owner and (room is owner or room in owner.rooms)
        paused = self.active and (
            (amp and amp.playback_state == PlaybackState.PAUSED)
            # an amplifier that can not pause is stopped instead
            or (owner and owner.player and owner.player.fake_paused)
        )
        if on and amp and (paused or self._busy(amp)) and not shares:
            room.pending = True
            self.mass.call_later(
                PENDING_TIMEOUT, self._end_pending, room, task_id=f"pending_{room.protocol_id}"
            )
            self.publish()
            return
        room.pending = False
        await self._switch(dict.fromkeys(room.rooms if not room.zone else [room], on))

    def _end_pending(self, room: RoomPlayer) -> None:
        room.pending = False
        self.publish()

    async def _switch(self, wanted: dict[RoomPlayer, bool]) -> None:
        """
        Switch speakers, off before on.

        :param wanted: Whether each of the rooms is to be on.
        """
        try:
            async with self._switch_lock:
                for room, on in sorted(wanted.items(), key=lambda x: x[1]):
                    if room.zone and room.zone.on != on:
                        self._switched += 1
                        await self.api.set_zone(room.zone.number, on)
                        self._switched += 1
                        room.zone.on = on
        except AudioflowError as err:
            raise self.error("no_answer") from err
        finally:
            self.publish()

    async def _poll_loop(self) -> None:
        """Follow what is switched at the switch or by others; it does not tell by itself."""
        while True:
            await asyncio.sleep(POLL_INTERVAL)
            await self.poll_switch()

    async def poll_switch(self) -> None:
        """Read the switch once."""
        switched = self._switched
        try:
            zones = await self.api.get_zones()
        except AudioflowError as err:
            self._failed_polls += 1
            if self._failed_polls == MAX_FAILED_POLLS:
                self.logger.warning("The Audioflow does not answer: %s", err)
                self.publish()
            return
        self._failed_polls = 0
        if switched != self._switched:
            # a room was switched meanwhile, so this can be from before that
            return
        for zone in zones:
            if (room := self.rooms.get(zone.number)) and room.zone:
                room.zone.on = zone.on
        self.publish()

    @property
    def _reachable(self) -> bool:
        return self.amp is not None and self._failed_polls < MAX_FAILED_POLLS

    def publish(self) -> None:
        """Report which rooms are on."""
        owner = self.owner
        if owner and owner.zone and self.active:
            # Music Assistant hands the music of a leader that goes off to a room in its
            # group, so the ones that went off with it have to be out of the group first
            gone = [
                room
                for room in owner.rooms
                if room is not owner
                and room.zone
                and not room.zone.on
                and room not in self._retiring
            ]
            if gone:
                self._ungroup(owner, gone)
                owner.update_state()
        for room in sorted(self.rooms.values(), key=lambda x: x is owner):
            room._attr_available = self._reachable
            if room not in self._retiring:
                if room.on:
                    room.pending = False
                room._attr_powered = room.on or room.pending
            room.update_state()
