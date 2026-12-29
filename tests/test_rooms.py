"""What happens between the rooms."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from music_assistant.models.plugin import PluginProvider
from music_assistant_models.enums import PlaybackState
from music_assistant_models.errors import MusicAssistantError
from music_assistant_models.media_items import AudioSource, ProviderMapping

from .conftest import FakeSwitch, House, open_house, wait_for


def plays(house: House) -> int:
    """Return how often something was started on the amplifier."""
    return sum(x.startswith("play ") for x in house.log)


# A second room


async def test_both_play(house: House) -> None:
    """The new room leads and the ones already on join it."""
    await house.settings(when_another_room_plays="both")
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    await house.play("Patio")
    patio, kitchen = house.room("Patio"), house.room("Kitchen")
    assert await wait_for(lambda: kitchen.synced_to == patio.player_id)
    assert await wait_for(lambda: house.queue("Kitchen").state == PlaybackState.IDLE)
    assert house.state("Patio") == ("playing", "playing")
    assert house.switch.rooms == {"Kitchen", "Patio"}
    assert "Kitchen off" not in house.log


async def test_refuse_while_busy(house: House) -> None:
    """The second room is refused, stays off, and the music plays on."""
    await house.settings(when_another_room_plays="refuse")
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    with pytest.raises(MusicAssistantError, match="room_is_playing: Kitchen"):
        await house.play("Patio")
    assert await house.silent("Patio")
    assert "Patio on" not in house.log
    assert "stop" not in house.log
    assert house.state("Kitchen") == ("playing", "playing")
    # a paused room is not in the way
    await house.mass.players.cmd_pause(house.room("Kitchen").player_id)
    assert await wait_for(lambda: house.state("Kitchen")[0] == "paused")
    await house.play("Patio")
    assert await house.playing("Patio")
    assert await house.silent("Kitchen")


@pytest.mark.parametrize("setting", ["take_over", "both", "refuse"])
async def test_resume_of_a_room_that_is_off(house: House, setting: str) -> None:
    """A resume switches the room on before the check; its speakers have to wait for it."""
    await house.play("Patio")
    assert await house.playing("Patio")
    await house.mass.players.cmd_stop(house.room("Patio").player_id)
    assert await house.silent("Patio")
    await house.mass.players.cmd_power(house.room("Patio").player_id, False)
    await house.settings(when_another_room_plays=setting)
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    house.log.clear()
    resume = house.mass.players.cmd_resume(house.room("Patio").player_id)
    if setting == "refuse":
        with pytest.raises(MusicAssistantError):
            await resume
        assert "Patio on" not in house.log
        assert house.state("Kitchen") == ("playing", "playing")
        assert house.room("Patio").powered
        house.provider._end_pending(house.provider.rooms[4])
        assert await wait_for(lambda: not house.room("Patio").powered)
        return
    async with asyncio.timeout(10):
        await resume
    assert await house.playing("Patio")
    assert house.switch.rooms == ({"Patio"} if setting == "take_over" else {"Patio", "Kitchen"})


async def test_two_rooms_at_once(house: House) -> None:
    """Two starts at the same moment do not wait for each other, and one of them wins."""
    house.amp.delay = 0.3
    async with asyncio.timeout(15):
        await asyncio.gather(
            house.play("Kitchen"),
            house.play("Patio"),
            house.play("Bedroom"),
            return_exceptions=True,
        )
    owner = house.provider.owner._attr_name
    others = {"Kitchen", "Patio", "Bedroom"} - {owner}
    assert await house.playing(owner)
    for name in others:
        assert await house.silent(name)
    assert house.switch.rooms == {owner}
    await asyncio.sleep(3)
    assert house.state(owner) == ("playing", "playing")


async def test_old_room_starts_again_while_taken_over(house: House) -> None:
    """The room that was started last plays, also when it was just taken over."""
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    house.amp.delay = 0.3
    first = asyncio.create_task(house.play("Patio"))
    assert await wait_for(lambda: house.provider.owner is house.provider.rooms[4])
    async with asyncio.timeout(15):
        await asyncio.gather(first, house.play("Kitchen"), return_exceptions=True)
    assert await house.playing("Kitchen"), (house.state("Kitchen"), house.log)
    assert await house.silent("Patio")
    assert house.switch.rooms == {"Kitchen"}


async def test_stop_of_a_room_that_does_not_play(house: House) -> None:
    """Only the room that plays can stop the amplifier."""
    await house.play("Kitchen")
    await house.play("Patio")
    assert await house.playing("Patio")
    assert await house.silent("Kitchen")
    house.log.clear()
    await house.mass.players.cmd_stop(house.room("Kitchen").player_id)
    await house.provider.rooms[1].stop()
    assert "stop" not in house.log
    assert house.state("Patio") == ("playing", "playing")


# Other things on the amplifier


async def test_foreign_replaced(house: House) -> None:
    """Music takes over from something else when it is set so, but an announcement never does."""
    await house.settings(when_amp_plays_something_else="replace")
    house.amp.play_airplay()
    with pytest.raises(MusicAssistantError):
        await house.mass.players.play_announcement(house.room("Patio").player_id, house.switch.clip)
    assert "stop" not in house.log
    assert house.switch.rooms == set()
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    assert house.log[0] == "stop"


async def test_foreign_during_music(house: House) -> None:
    """AirPlay on the amplifier ends the music of the room and is left alone."""
    await house.play("Kitchen", tracks=3)
    assert await house.playing("Kitchen")
    count = plays(house)
    house.amp.play_airplay()
    assert await house.silent("Kitchen")
    await asyncio.sleep(2)
    assert "stop" not in house.log
    assert plays(house) == count
    assert house.amp.playback_state == PlaybackState.PLAYING


async def test_amplifier_played_directly(house: House) -> None:
    """Music on the player of the amplifier itself counts as another room."""
    music = house.mass.get_provider("test")
    amp = house.amp.player.player_id
    await house.mass.player_queues.play_media(amp, await music.get_track("0_0_0"))
    assert await wait_for(lambda: house.amp.player.playback_state == PlaybackState.PLAYING)
    await house.settings(when_another_room_plays="refuse")
    with pytest.raises(MusicAssistantError, match="room_is_playing: Amp"):
        await house.play("Kitchen")
    await house.settings(when_another_room_plays="take_over")
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    # and the other way around
    await house.mass.player_queues.play_media(amp, await music.get_track("0_0_1"))
    assert await house.silent("Kitchen")
    assert await wait_for(lambda: house.provider.amp_source == house.provider.queue_id(amp))
    assert house.amp.player.playback_state == PlaybackState.PLAYING


async def test_announcement_to_a_busy_house(house: House) -> None:
    """An announcement does not end the music in another room."""
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    house.log.clear()
    with pytest.raises(MusicAssistantError, match="room_is_playing: Kitchen"):
        await house.mass.players.play_announcement(house.room("Patio").player_id, house.switch.clip)
    assert house.state("Kitchen") == ("playing", "playing")
    assert not {"stop", "Patio on"} & set(house.log)
    assert await wait_for(
        lambda: not house.room("Patio").powered or house.provider.rooms[4].pending
    )


# Volume


async def test_volume(house: House) -> None:
    """Each room has its own volume, a group has one."""
    players = house.mass.players
    kitchen, patio = house.room("Kitchen"), house.room("Patio")
    await players.cmd_volume_set(kitchen.player_id, 20)
    await players.cmd_volume_set(patio.player_id, 40)
    assert not house.log, "the amplifier plays for no room yet"
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    assert house.amp.volume_level == 20
    await players.cmd_volume_set(patio.player_id, 45)
    assert house.amp.volume_level == 20

    await house.group("Kitchen", "Patio")
    assert await wait_for(lambda: patio.volume_level == 20)
    house.log.clear()
    await players.cmd_group_volume(kitchen.player_id, 30)
    assert await wait_for(lambda: (kitchen.volume_level, patio.volume_level) == (30, 30))
    assert [x for x in house.log if x.startswith("volume")] == ["volume 30"]
    await players.cmd_volume_set(patio.player_id, 33)
    assert house.amp.volume_level == 33
    assert await wait_for(lambda: kitchen.volume_level == 33)
    house.log.clear()
    await players.cmd_group_volume(kitchen.player_id, 25)
    assert [x for x in house.log if x.startswith("volume")] == ["volume 25"]
    await players.cmd_ungroup(patio.player_id)
    assert await wait_for(lambda: patio.volume_level == 45)
    assert house.switch.rooms == {"Kitchen"}

    # turned at the amplifier itself
    await house.amp.volume_set(28)
    assert await wait_for(lambda: kitchen.volume_level == 28)
    await house.play("Patio")
    assert await house.playing("Patio")
    assert house.amp.volume_level == 45
    assert kitchen.volume_level == 28

    await players.cmd_volume_mute(kitchen.player_id, True)
    assert not house.amp.volume_muted
    await players.cmd_volume_mute(patio.player_id, True)
    assert house.amp.volume_muted
    # the next room does not start muted
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    assert not house.amp.volume_muted


async def test_shared_volume(house: House) -> None:
    """With one level for all rooms every slider moves."""
    await house.settings(room_volume="shared")
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    await house.mass.players.cmd_volume_set(house.room("Patio").player_id, 37)
    assert house.amp.volume_level == 37
    assert await wait_for(lambda: house.room("Kitchen").volume_level == 37)


async def test_reload(house: House) -> None:
    """A reload of the provider does not end the music."""
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    house.log.clear()
    await house.mass.config._reload_provider(house.provider.instance_id)
    old, house.provider = house.provider, house.mass.get_provider("audioflow_unofficial")
    assert old is not house.provider
    assert await house.playing("Kitchen")
    assert "stop" not in house.log
    await house.mass.players.cmd_stop(house.room("Kitchen").player_id)
    assert "stop" in house.log


async def test_restart(switch: FakeSwitch, tmp_path: Path) -> None:
    """Volumes and settings survive a restart of the server."""
    async with open_house(tmp_path, switch) as house:
        await house.mass.players.cmd_volume_set(house.room("Patio").player_id, 41)
        await house.settings(when_another_room_plays="refuse")
    async with open_house(tmp_path, switch) as house:
        assert await wait_for(lambda: house.room("Patio").volume_level == 41)
        assert house.provider.config.get_value("when_another_room_plays") == "refuse"


# Groups and power


@pytest.mark.parametrize("setting", ["take_over", "refuse"])
async def test_evening_routine(house: House, setting: str) -> None:
    """Three of four grouped rooms go off at once, the leader among them; the last plays on."""
    await house.settings(when_another_room_plays=setting)
    await house.group("Kitchen", "Bedroom", "Bathroom", "Patio")
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    assert await wait_for(lambda: len(house.switch.rooms) == 4)
    house.log.clear()
    house.switch.on = [False, True, False, False]
    await house.provider.poll_switch()
    assert await house.playing("Bedroom"), (house.state("Bedroom"), house.log)
    await asyncio.sleep(2)
    assert house.switch.rooms == {"Bedroom"}
    # it leaves the old group and starts its own, but no other room comes back on
    assert {x for x in house.log if x.endswith(" on")} <= {"Bedroom on"}


async def test_group_changes_during_music(house: House) -> None:
    """Speakers follow the group, and the music does not stop."""
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    count = plays(house)
    await house.group("Kitchen", "Patio")
    assert house.switch.rooms == {"Kitchen", "Patio"}
    assert await wait_for(lambda: house.room("Patio").playback_state == PlaybackState.PLAYING)
    await house.mass.players.cmd_ungroup(house.room("Patio").player_id)
    assert house.switch.rooms == {"Kitchen"}
    assert plays(house) == count
    # the leader leaves: the other one plays on
    await house.group("Kitchen", "Patio")
    await house.mass.players.cmd_ungroup(house.room("Kitchen").player_id)
    assert await house.playing("Patio")
    assert await wait_for(lambda: house.switch.rooms == {"Patio"})


async def test_power_off(house: House) -> None:
    """Switching a room off ends its music and switches its speakers."""
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    await house.mass.players.cmd_power(house.room("Kitchen").player_id, False)
    assert await house.silent("Kitchen")
    assert house.switch.rooms == set()
    assert "stop" in house.log


async def test_all_zones(house: House) -> None:
    """All zones plays on while any room is on, and one room can take over from it."""
    await house.play("All zones")
    assert await house.playing("All zones")
    assert len(house.switch.rooms) == 4
    house.switch.on = [False, True, False, False]
    await house.provider.poll_switch()
    assert await wait_for(lambda: not house.room("Kitchen").powered)
    assert house.room("All zones").powered
    assert house.state("All zones") == ("playing", "playing")
    started = asyncio.get_running_loop().time()
    await house.play("Kitchen")
    assert asyncio.get_running_loop().time() - started < 5
    assert await house.playing("Kitchen")
    assert await house.silent("All zones")
    assert house.switch.rooms == {"Kitchen"}
    assert not house.room("All zones").can_group_with


async def test_exclusive_mode(house: House) -> None:
    """A switch that allows one zone at a time refuses more, and is not changed."""
    house.switch.exclusive = True
    with pytest.raises(MusicAssistantError, match="exclusive"):
        await house.group("Kitchen", "Patio")
    # Music Assistant switches a room on before it joins; that is one zone, which is allowed
    assert house.log == ["Patio on"]
    with pytest.raises(MusicAssistantError, match="exclusive"):
        await house.play("All zones")
    assert house.log == ["Patio on"]
    await house.play("Kitchen")
    assert await house.playing("Kitchen")


async def test_speakers_switched_by_hand(house: House) -> None:
    """Speakers that were added at the switch stay on with the next track."""
    await house.play("Kitchen", tracks=3)
    assert await house.playing("Kitchen")
    house.switch.on[3] = True
    await house.provider.poll_switch()
    assert await wait_for(lambda: house.room("Patio").powered)
    await house.mass.player_queues.next(house.queue("Kitchen").queue_id)
    await asyncio.sleep(1)
    assert await house.playing("Kitchen")
    assert house.switch.rooms == {"Kitchen", "Patio"}


async def test_offline(house: House) -> None:
    """The rooms go away with the switch and with the amplifier, and come back."""
    kitchen = house.room("Kitchen")
    house.switch.offline = True
    for _ in range(2):
        await house.provider.poll_switch()
    assert kitchen.available
    await house.provider.poll_switch()
    assert await wait_for(lambda: not kitchen.available)
    house.switch.offline = False
    await house.provider.poll_switch()
    assert await wait_for(lambda: kitchen.available)
    house.amp._attr_available = False
    house.amp.update_state()
    assert await wait_for(lambda: not kitchen.available)
    house.amp._attr_available = True
    house.amp.update_state()
    assert await wait_for(lambda: kitchen.available)
    house.switch.offline = True
    with pytest.raises(MusicAssistantError):
        await house.play("Kitchen")
    house.switch.offline = False
    await house.play("Kitchen")
    assert await house.playing("Kitchen")


async def test_failing_amplifier(house: House) -> None:
    """A start the amplifier does not take leaves nothing playing."""
    house.amp.fail = True
    with pytest.raises((MusicAssistantError, RuntimeError)):
        await house.play("Kitchen")
    assert await house.silent("Kitchen")
    house.amp.fail = False
    # it does not count as playing either
    await house.settings(when_another_room_plays="refuse")
    await house.play("Patio")
    assert await house.playing("Patio")


# What the reviews found


async def test_cancelled_takeover_can_be_stopped(house: House) -> None:
    """A takeover that is cancelled before the old music stopped leaves it to its room."""
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    house.amp.delay = 1
    task = asyncio.create_task(house.play("Patio"))
    assert await wait_for(lambda: "stop" in house.log)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    house.amp.delay = 0
    assert await wait_for(lambda: not house.provider._retiring)
    assert house.amp.playback_state == PlaybackState.PLAYING
    assert house.room("Kitchen").state.playback_state == PlaybackState.PLAYING
    await house.mass.players.cmd_stop(house.room("Kitchen").player_id)
    assert await wait_for(lambda: house.amp.playback_state == PlaybackState.IDLE)
    assert await house.silent("Kitchen")
    assert await house.silent("Patio")


async def test_volume_of_a_silent_amplifier(house: House) -> None:
    """A room keeps its volume when the amplifier is turned up after its music has ended."""
    kitchen = house.room("Kitchen")
    await house.mass.players.cmd_volume_set(kitchen.player_id, 20)
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    # while it plays the room follows
    await house.amp.volume_set(30)
    assert await wait_for(lambda: kitchen.volume_level == 30)
    await house.amp.finish_track(60)
    assert await house.silent("Kitchen")
    await house.amp.volume_set(70)
    await asyncio.sleep(0.5)
    assert kitchen.volume_level == house.provider.rooms[1].saved_volume == 30


async def test_volume_of_a_silent_room(house: House) -> None:
    """The volume of the last room does not touch what the amplifier plays for others."""
    kitchen = house.room("Kitchen")
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    await house.mass.players.cmd_stop(kitchen.player_id)
    assert await house.silent("Kitchen")
    house.amp.play_airplay()
    assert await wait_for(lambda: house.amp.playback_state == PlaybackState.PLAYING)
    level = house.amp.volume_level
    await house.mass.players.cmd_volume_set(kitchen.player_id, 80)
    await asyncio.sleep(0.5)
    assert house.amp.volume_level == level
    assert kitchen.volume_level == 80


async def test_power_on_while_another_room_is_paused(house: House) -> None:
    """Its speakers stay off, or they would play along when the other room plays on."""
    kitchen, patio = house.room("Kitchen"), house.room("Patio")
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    await house.mass.players.cmd_pause(kitchen.player_id)
    assert await wait_for(lambda: house.state("Kitchen")[0] == "paused")
    await house.mass.players.cmd_power(patio.player_id, True)
    assert patio.powered
    await house.mass.players.cmd_play(kitchen.player_id)
    assert await house.playing("Kitchen")
    assert house.switch.rooms == {"Kitchen"}
    # music of its own does switch them on
    await house.play("Patio")
    assert await house.playing("Patio")
    assert house.switch.rooms == {"Patio"}


async def test_failed_stop_of_the_old_queue(house: House, monkeypatch) -> None:
    """The old room goes idle also when its queue could not be stopped."""
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    stop = house.mass.player_queues._handle_stop

    failed = []

    async def fail(queue_id: str, *args, **kwargs) -> None:
        if queue_id == house.queue("Kitchen").queue_id:
            failed.append(queue_id)
            raise MusicAssistantError("no")
        await stop(queue_id, *args, **kwargs)

    monkeypatch.setattr(house.mass.player_queues, "_handle_stop", fail)
    await house.play("Patio")
    assert await wait_for(lambda: house.state("Patio")[0] == "playing")
    assert await wait_for(lambda: house.state("Kitchen")[0] == "idle")
    assert failed


async def test_playing_room_joins_a_silent_one(house: House) -> None:
    """Its own music ends, or nothing could stop it any more."""
    await house.play("Patio", tracks=2)
    assert await house.playing("Patio")
    await house.group("Kitchen", "Patio")
    assert await wait_for(lambda: house.amp.playback_state == PlaybackState.IDLE)
    await asyncio.sleep(1)
    assert plays(house) == 1
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    assert house.switch.rooms == {"Kitchen", "Patio"}


async def test_unnamed_source_is_protected(house: House) -> None:
    """Something else on an amplifier that does not tell what it plays is not its own queue."""
    house.amp._attr_active_source = None
    house.amp.report(PlaybackState.PLAYING, 0)
    assert await wait_for(lambda: house.amp.player.playback_state == PlaybackState.PLAYING)
    with pytest.raises(MusicAssistantError, match="plays_something_else"):
        await house.play("Kitchen")
    assert "stop" not in house.log
    assert house.switch.rooms == set()


async def test_while_the_amplifier_loads(house: House, monkeypatch) -> None:
    """A room counts as playing from its start, also while the amplifier still loads."""
    await house.settings(when_another_room_plays="refuse")

    async def load(media) -> None:
        house.log.append("play slowly")
        await house.amp._load(media)
        house.amp.update_state()

    monkeypatch.setattr(house.amp, "play_media", load)
    task = asyncio.create_task(house.play("Kitchen"))
    assert await wait_for(
        lambda: "play slowly" in house.log and not house.provider.start_lock.locked()
    )
    with pytest.raises(MusicAssistantError, match="room_is_playing: Kitchen"):
        await house.play("Patio")
    await house.mass.players.cmd_power(house.room("Patio").player_id, True)
    assert house.switch.rooms == {"Kitchen"}
    house.amp.report(PlaybackState.PLAYING, 0)
    await task
    assert await house.playing("Kitchen")
    assert house.switch.rooms == {"Kitchen"}


async def test_pause_during_a_takeover(house: House, monkeypatch) -> None:
    """A slow pause of the old room does not pause the music of the new one."""
    await house.play("Kitchen")
    assert await house.playing("Kitchen")

    async def pause() -> None:
        house.log.append("pause")
        await asyncio.sleep(1)
        house.amp.report(PlaybackState.PAUSED)

    monkeypatch.setattr(house.amp, "pause", pause)
    task = asyncio.create_task(house.mass.players.cmd_pause(house.room("Kitchen").player_id))
    assert await wait_for(lambda: "pause" in house.log)
    await house.play("Patio")
    await task
    await asyncio.sleep(0.5)
    assert house.state("Patio") == ("playing", "playing")


async def test_ungroup_while_the_switch_is_offline(house: House) -> None:
    """A room whose speakers can not be switched off stays in the group."""
    kitchen, patio = house.room("Kitchen"), house.room("Patio")
    await house.group("Kitchen", "Patio")
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    house.switch.offline = True
    with pytest.raises(MusicAssistantError, match="no_answer"):
        await house.mass.players.cmd_ungroup(patio.player_id)
    assert patio.synced_to == kitchen.player_id
    house.switch.offline = False
    await house.mass.players.cmd_ungroup(patio.player_id)
    assert await wait_for(lambda: not patio.synced_to)
    assert house.switch.rooms == {"Kitchen"}


async def test_failed_volume_is_set_again(house: House, monkeypatch) -> None:
    """A start does not trust a volume the amplifier did not take."""
    kitchen = house.room("Kitchen")
    await house.mass.players.cmd_volume_set(kitchen.player_id, 20)
    volume_set = house.amp.volume_set

    async def fail(_level: int) -> None:
        raise MusicAssistantError("no")

    monkeypatch.setattr(house.amp, "volume_set", fail)
    with pytest.raises(MusicAssistantError):
        await house.play("Kitchen")
    assert plays(house) == 0
    monkeypatch.setattr(house.amp, "volume_set", volume_set)
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    assert house.amp.volume_level == 20


async def test_queue_moves_to_another_room(house: House) -> None:
    """The rooms play on after a transfer, which can give their queues other ids."""
    await house.play("Kitchen", tracks=2)
    assert await house.playing("Kitchen")
    await house.mass.player_queues.transfer_queue(
        house.queue("Kitchen").queue_id, house.queue("Bedroom").queue_id
    )
    assert await house.playing("Bedroom")
    assert await house.silent("Kitchen")
    assert house.switch.rooms == {"Bedroom"}
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    assert await house.silent("Bedroom")


async def play_live(house: House, player_id: str, monkeypatch) -> None:
    """Play a live source, as an AirPlay receiver does. Only its lookup and audio are fake."""
    mapping = ProviderMapping(item_id="main", provider_domain="live", provider_instance="live")
    source = AudioSource(
        item_id="main", provider="live", name="AirPlay", provider_mappings={mapping}
    )
    plugin = MagicMock(spec=PluginProvider, instance_id="live")
    resolve = house.mass.players._resolve_audio_source_uri

    async def lookup(uri: str):
        return (source, plugin) if uri == source.uri else await resolve(uri)

    async def drain(_url: str) -> None:
        return

    monkeypatch.setattr(house.mass.players, "_resolve_audio_source_uri", lookup)
    monkeypatch.setattr(house.amp, "_drain", drain)
    await house.mass.players.select_source(player_id, source.uri)
    assert house.mass.players.audio_sources.get(player_id)
    assert await wait_for(lambda: house.amp.player.playback_state == PlaybackState.PLAYING)


@pytest.mark.parametrize("new", ["Patio", "group"])
async def test_live_source_ends(house: House, monkeypatch, new: str) -> None:
    """A room that loses the amplifier lets go of its live source."""
    kitchen = house.room("Kitchen").player_id
    await play_live(house, kitchen, monkeypatch)
    if new == "Patio":
        await house.play("Patio")
        assert await house.playing("Patio")
    else:
        await house.group("Patio", "Kitchen")
    assert await wait_for(lambda: not house.mass.players.audio_sources.get(kitchen))


async def test_live_source_left_on_the_amplifier(house: House, monkeypatch) -> None:
    """A paused live source of the amplifier does not take over from the room that starts."""
    amp = house.amp.player.player_id
    await play_live(house, amp, monkeypatch)
    house.amp.report(PlaybackState.PAUSED)
    assert await wait_for(lambda: house.amp.player.playback_state == PlaybackState.PAUSED)
    await play_live(house, house.room("Kitchen").player_id, monkeypatch)
    assert not house.mass.players.audio_sources.get(amp)
    await asyncio.sleep(1)
    assert house.provider.plays_for(house.provider.rooms[1])


async def test_power_during_a_pause_that_stops(house: House, monkeypatch) -> None:
    """A room that is switched on stays silent also when the amplifier can not pause."""
    monkeypatch.setattr(type(house.amp), "stops_on_pause", True)
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    await house.mass.players.cmd_pause(house.room("Kitchen").player_id)
    assert await wait_for(lambda: house.amp.player.playback_state == PlaybackState.IDLE)
    await house.mass.players.cmd_power(house.room("Patio").player_id, True)
    assert house.switch.rooms == {"Kitchen"}


async def test_hold_during_a_takeover(house: House, monkeypatch) -> None:
    """A slow pause by stopping does not stop the music of the new room."""
    monkeypatch.setattr(type(house.amp), "stops_on_pause", True)
    await house.play("Kitchen")
    assert await house.playing("Kitchen")

    async def hold() -> None:
        house.log.append("hold")
        await asyncio.sleep(1)
        house.amp.report(PlaybackState.IDLE)

    monkeypatch.setattr(house.amp, "hold", hold)
    task = asyncio.create_task(house.mass.players.cmd_pause(house.room("Kitchen").player_id))
    assert await wait_for(lambda: "hold" in house.log)
    await house.play("Patio")
    await task
    await asyncio.sleep(0.5)
    assert house.state("Patio") == ("playing", "playing")


async def test_all_off_while_a_room_starts(house: House) -> None:
    """The speakers are on when a room starts while they are being switched off."""
    await house.mass.players.cmd_power(house.room("Kitchen").player_id, True)
    assert house.switch.rooms == {"Kitchen"}
    house.switch.delay = 1
    task = asyncio.create_task(house.provider.power(house.provider.rooms[0], False))
    await asyncio.sleep(0.3)
    await house.play("Kitchen")
    await task
    assert house.switch.rooms == {"Kitchen"}
