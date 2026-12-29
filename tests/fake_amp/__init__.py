"""
An amplifier for the tests, that reports like the WiiM provider of Music Assistant.

It names itself as the source of a stream of the server, tells the item it plays only by its
URL, and reports the source "unknown" while nothing is loaded. It really fetches the stream, but
the test decides when a track ends.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress

from aiohttp import ClientError
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.models.player_provider import PlayerProvider
from music_assistant_models.enums import PlaybackState, PlayerFeature, ProviderFeature
from music_assistant_models.player import PlayerMedia, PlayerSource


async def setup(mass, manifest, config):
    """Set up the provider."""
    return FakeAmpProvider(mass, manifest, config, {ProviderFeature.SYNC_PLAYERS})


class FakeAmpProvider(PlayerProvider):
    """Provider of one amplifier."""

    async def get_config_entries(self):
        """Return no settings."""
        return ()

    async def discover_players(self):
        """Register the amplifier."""
        if self.get_protocol("fake_amp") is None:
            self.device = FakeAmp(self, "fake_amp")
            await self.mass.players.register(self.device)

    async def loaded_in_mass(self):
        """Register the amplifier."""
        await self.discover_players()


class FakeAmp(PlayerProtocol):
    """The amplifier."""

    _attr_trusts_reported_source = True

    def __init__(self, provider, protocol_id):
        super().__init__(provider, protocol_id)
        self.log: list[str] = []
        self.next: PlayerMedia | None = None
        self.delay = 0.0
        self.fail = False
        self._fetch: asyncio.Task | None = None
        self._attr_name = "Amp"
        self._attr_volume_level = 11
        self._attr_volume_muted = False
        self._attr_active_source = "unknown"
        self._attr_supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.PAUSE,
            PlayerFeature.ENQUEUE,
            PlayerFeature.GAPLESS_PLAYBACK,
            PlayerFeature.VOLUME_SET,
            PlayerFeature.VOLUME_MUTE,
        }
        self._attr_source_list = [
            PlayerSource(id=x, name=x, passive=True) for x in ("unknown", "airplay", "external")
        ]

    def report(self, state, elapsed=None):
        """Report a state."""
        self._attr_playback_state = state
        if elapsed is not None:
            self._attr_elapsed_time = elapsed
        self._attr_elapsed_time_last_updated = time.time()
        self.update_state()

    async def _load(self, media):
        self._attr_active_source = self.player.player_id
        url = await self.mass.streams.resolve_stream_url(self.protocol_id, media)
        self._attr_current_media = PlayerMedia(uri=url, source_id=self.player.player_id)
        if self._fetch:
            self._fetch.cancel()
        self._fetch = self.mass.create_task(self._drain(url))

    async def _drain(self, url):
        with suppress(ClientError):
            async with self.mass.http_session.get(url) as response:
                self.log.append(f"fetch {response.status}")
                async for _ in response.content.iter_chunked(65536):
                    pass

    async def play_media(self, media):
        """Play media."""
        self.log.append(f"play {media.queue_item_id or media.media_type.value}")
        await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("no")
        self.next = None
        await self._load(media)
        self.report(PlaybackState.PLAYING, 0)

    async def enqueue_next_media(self, media):
        """Take the next item."""
        self.log.append(f"enqueue {media.queue_item_id}")
        self.next = media

    async def play(self):
        """Play on."""
        self.log.append("unpause")
        self.report(PlaybackState.PLAYING)

    async def pause(self):
        """Pause."""
        self.log.append("pause")
        self.report(PlaybackState.PAUSED, self.corrected_elapsed_time)

    async def stop(self):
        """Stop."""
        self.log.append("stop")
        await asyncio.sleep(self.delay)
        if self._fetch:
            self._fetch.cancel()
        self.next = None
        self._attr_active_source = "unknown"
        self._attr_current_media = None
        self.report(PlaybackState.IDLE, 0)

    async def volume_set(self, volume_level):
        """Set the volume."""
        self.log.append(f"volume {volume_level}")
        self._attr_volume_level = volume_level
        self.update_state()

    async def volume_mute(self, muted):
        """Mute."""
        self.log.append(f"mute {muted}")
        self._attr_volume_muted = muted
        self.update_state()

    # what happens at the device

    async def finish_track(self, duration):
        """Play the track to its end, and the next one if it has one."""
        self.report(PlaybackState.PLAYING, duration)
        await asyncio.sleep(0.6)
        if (media := self.next) is None:
            self._attr_active_source = "unknown"
            self.report(PlaybackState.IDLE, duration)
            return
        self.next = None
        await self._load(media)
        self.report(PlaybackState.PLAYING, 0)

    def play_airplay(self):
        """Start something Music Assistant knows nothing of."""
        self._attr_active_source = "airplay"
        self._attr_current_media = PlayerMedia(uri="wiimu_airplay", source_id="airplay")
        self.report(PlaybackState.PLAYING, 0)
