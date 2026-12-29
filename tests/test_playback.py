"""Playing to a room through the amplifier."""

from __future__ import annotations

import asyncio

import pytest
from music_assistant_models.enums import PlaybackState
from music_assistant_models.errors import MusicAssistantError

from .conftest import House, wait_for


async def test_order_and_transport(house: House) -> None:
    """Play, pause, resume, next track, end of the queue."""
    kitchen = house.room("Kitchen")
    house.mass.player_queues.set_autoplay(kitchen.player_id, False)
    await house.play("Kitchen", tracks=2)
    assert await house.playing("Kitchen")
    log = [x for x in house.log if not x.startswith(("fetch", "enqueue"))]
    assert log[0] == "Kitchen on"
    assert log[1].startswith("volume")
    assert log[2].startswith("play")
    assert await wait_for(lambda: "fetch 200" in house.log)
    queue = house.queue("Kitchen")
    items = house.mass.player_queues.items(queue.queue_id)
    first, second = items[0], items[1]
    assert await wait_for(lambda: queue.current_item == first)
    assert kitchen.powered

    await house.mass.players.cmd_pause(kitchen.player_id)
    assert await wait_for(lambda: house.state("Kitchen") == ("paused", "paused"))
    plays = sum(x.startswith("play ") for x in house.log)
    await house.mass.players.cmd_play(kitchen.player_id)
    assert await house.playing("Kitchen")
    # a real unpause, not a new start of the track
    assert "unpause" in house.log
    assert sum(x.startswith("play ") for x in house.log) == plays

    # the amplifier got the next track ahead of time and plays on by itself
    assert await wait_for(lambda: house.amp.next is not None)
    assert house.amp.next.queue_item_id == second.queue_item_id
    await house.amp.finish_track(60)
    assert await wait_for(lambda: queue.current_item == second), queue.current_item
    assert house.state("Kitchen") == ("playing", "playing")

    await house.amp.finish_track(60)
    assert await house.silent("Kitchen")
    # and it stays at its end
    await asyncio.sleep(7)
    assert house.state("Kitchen") == ("idle", "idle")
    assert sum(x.startswith("play ") for x in house.log) == plays


async def test_stop(house: House) -> None:
    """A stop reaches the amplifier once and the room can play again."""
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    await house.mass.players.cmd_stop(house.room("Kitchen").player_id)
    assert await house.silent("Kitchen")
    assert house.log.count("stop") == 1
    await house.play("Kitchen")
    assert await house.playing("Kitchen")


async def test_position(house: House) -> None:
    """The position of the queue is that of the amplifier."""
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    house.amp.report(PlaybackState.PLAYING, 30)
    assert await wait_for(lambda: 29 < house.queue("Kitchen").corrected_elapsed_time < 35)
    await house.mass.player_queues.next(house.queue("Kitchen").queue_id)


async def test_take_over(house: House) -> None:
    """A second room takes over, and the queue of the first does not start again."""
    await house.play("Kitchen", tracks=3)
    assert await house.playing("Kitchen")
    await house.play("Patio")
    assert await house.playing("Patio")
    assert await house.silent("Kitchen")
    assert house.switch.rooms == {"Patio"}
    assert await wait_for(lambda: not house.room("Kitchen").powered)
    assert await house.playing("Patio")
    # the first room is told to stop only after the second owns the amplifier
    await asyncio.sleep(3)
    assert house.state("Kitchen") == ("idle", "idle")
    assert house.state("Patio") == ("playing", "playing")
    # its queue still knows where it was
    assert house.queue("Kitchen").current_item is not None


async def test_refused_leaves_queue_stopped(house: House) -> None:
    """Something else on the amplifier is protected; the room stays off and shows as stopped."""
    house.amp.play_airplay()
    with pytest.raises(MusicAssistantError, match="plays_something_else"):
        await house.play("Kitchen")
    assert await house.silent("Kitchen")
    assert house.log == []
    assert not house.room("Kitchen").powered
    assert house.amp.playback_state.value == "playing"


async def test_announcement(house: House) -> None:
    """An announcement plays in a free room, which goes back to how it was."""
    kitchen = house.room("Kitchen")
    await house.mass.players.cmd_volume_set(kitchen.player_id, 20)
    task = asyncio.create_task(
        house.mass.players.play_announcement(kitchen.player_id, house.switch.clip)
    )
    assert await wait_for(lambda: "play announcement" in house.log), house.log
    assert house.switch.rooms == {"Kitchen"}
    await asyncio.sleep(3)
    house.amp.report(PlaybackState.IDLE, 0)
    await asyncio.wait_for(task, 60)
    assert await wait_for(lambda: house.switch.rooms == set())
    assert kitchen.volume_level == 20


async def test_leader_switched_off_elsewhere(house: House) -> None:
    """The music goes on in the room that is left when the leader goes off at the switch."""
    await house.group("Kitchen", "Patio")
    await house.play("Kitchen")
    assert await house.playing("Kitchen")
    assert house.switch.rooms == {"Kitchen", "Patio"}
    house.switch.on[0] = False
    await house.provider.poll_switch()
    assert await house.playing("Patio"), (house.state("Patio"), house.log)
    assert await house.silent("Kitchen")
    assert house.switch.rooms == {"Patio"}
    assert not house.room("Kitchen").powered
