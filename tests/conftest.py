"""A real Music Assistant server with a fake Audioflow and a fake amplifier."""

from __future__ import annotations

import asyncio
import io
import wave
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from aiohttp import web
from music_assistant.testing import full_mass_context

ROOT = Path(__file__).parent.parent
NAMES = ["Kitchen", "Bedroom", "Bathroom", "Patio"]


async def wait_for(predicate: Callable[[], object], timeout: float = 10) -> bool:
    """Wait until something is true and return whether it became so."""
    end = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > end:
            return False
        await asyncio.sleep(0.05)
    return True


class FakeSwitch:
    """The HTTP API of an Audioflow 3S-4Z."""

    def __init__(self) -> None:
        self.on = [False] * 4
        self.exclusive = False
        self.offline = False
        self.delay = 0.0
        self.log: list[str] = []

    async def start(self) -> None:
        """Start the server."""
        app = web.Application()
        app.router.add_get("/switch", self._switch)
        app.router.add_get("/zones", self._zones)
        app.router.add_put("/zones/{zone}", self._set)
        app.router.add_get("/clip.wav", self._clip)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.address = f"127.0.0.1:{self.runner.addresses[0][1]}"
        self.clip = f"http://{self.address}/clip.wav"

    def _check(self) -> None:
        if self.offline:
            raise web.HTTPServiceUnavailable

    async def _switch(self, _request: web.Request) -> web.Response:
        self._check()
        return web.json_response(
            {"serial": "000200001", "model": "3S-4Z", "version": "1", "exclusive": self.exclusive}
        )

    async def _zones(self, _request: web.Request) -> web.Response:
        self._check()
        zones = [
            {"id": i, "name": name, "enabled": 1, "state": "on" if self.on[i] else "off"}
            for i, name in enumerate(NAMES)
        ]
        return web.json_response({"zones": zones})

    async def _clip(self, _request: web.Request) -> web.Response:
        data = io.BytesIO()
        with wave.open(data, "wb") as clip:
            clip.setparams((1, 2, 16000, 0, "NONE", ""))
            clip.writeframes(b"\0" * 64000)
        return web.Response(body=data.getvalue(), content_type="audio/wav")

    async def _set(self, request: web.Request) -> web.Response:
        self._check()
        zone = int(request.match_info["zone"])
        on = (await request.text()) == "1"
        await asyncio.sleep(self.delay)
        self.on[zone - 1] = on
        self.log.append(f"{NAMES[zone - 1]} {'on' if on else 'off'}")
        return web.Response()

    @property
    def rooms(self) -> set[str]:
        """Return the names of the zones that are on."""
        return {name for name, on in zip(NAMES, self.on, strict=True) if on}


class House:
    """The server with its rooms, switch and amplifier."""

    def __init__(self, mass, switch, provider, amp) -> None:
        self.mass, self.switch, self.provider, self.amp = mass, switch, provider, amp
        self.log = switch.log = amp.log

    def room(self, name: str):
        """Return the player of a room."""
        return next(x.player for x in self.provider.rooms.values() if x._attr_name == name)

    def queue(self, name: str):
        """Return the queue of a room."""
        return self.mass.player_queues.get(self.room(name).player_id)

    async def play(self, name: str, tracks: int = 1) -> None:
        """Play fake tracks of a minute in a room."""
        music = self.mass.get_provider("test")
        items = [await music.get_track(f"0_0_{i}") for i in range(tracks)]
        await self.mass.player_queues.play_media(self.room(name).player_id, items)

    async def playing(self, name: str) -> bool:
        """Wait until a room plays."""
        return await wait_for(lambda: self.state(name) == ("playing", "playing"))

    async def silent(self, name: str) -> bool:
        """Wait until a room and its queue are idle."""
        return await wait_for(lambda: self.state(name) == ("idle", "idle"))

    def state(self, name: str) -> tuple[str, str]:
        """Return the state of the player of a room and that of its queue."""
        return self.room(name).state.playback_state.value, self.queue(name).state.value

    async def group(self, leader: str, *members: str) -> None:
        """Group rooms."""
        await self.mass.players.cmd_set_members(
            self.room(leader).player_id,
            player_ids_to_add=[self.room(x).player_id for x in members],
        )

    async def settings(self, **values: str) -> None:
        """Change settings of the provider."""
        await self.mass.config.save_provider_config(
            "audioflow_unofficial", values, self.provider.instance_id
        )


@asynccontextmanager
async def open_house(tmp_path: Path, switch: FakeSwitch) -> AsyncGenerator[House]:
    """Start the server, and set everything up the first time."""
    async with full_mass_context(tmp_path, dev_providers_paths=(ROOT, ROOT / "tests")) as mass:
        create = mass.config._create_provider_instance
        if not await mass.config.get_provider_configs(provider_domain="audioflow_unofficial"):
            await create("test", {})
            await create("fake_amp", {})
            assert await wait_for(lambda: mass.players.get_player_by_protocol("fake_amp"))
            amp_id = mass.players.get_player_by_protocol("fake_amp").player_id
            await create("audioflow_unofficial", {}, {"host": switch.address, "amp_player": amp_id})
        assert await wait_for(
            lambda: (
                mass.players.get_protocol("fake_amp")
                and (provider := mass.get_provider("audioflow_unofficial"))
                # the server registers them in steps: the queues, then who groups with whom
                and all(x.player and x.player.available for x in provider.rooms.values())
                and all(mass.player_queues.get(x.player.player_id) for x in provider.rooms.values())
                and all(
                    len(x.player.can_group_with) >= 3 for x in provider.rooms.values() if x.zone
                )
            )
        )
        amp = mass.players.get_protocol("fake_amp")
        yield House(mass, switch, mass.get_provider("audioflow_unofficial"), amp)


@pytest.fixture
async def switch() -> AsyncGenerator[FakeSwitch]:
    """Start the fake Audioflow."""
    switch = FakeSwitch()
    await switch.start()
    yield switch
    await switch.runner.cleanup()


@pytest.fixture
async def house(tmp_path: Path, switch: FakeSwitch) -> AsyncGenerator[House]:
    """Start the server with everything set up."""
    async with open_house(tmp_path, switch) as house:
        yield house
