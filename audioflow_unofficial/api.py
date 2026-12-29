"""Client for the local HTTP API of an Audioflow speaker switch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout


class AudioflowError(Exception):
    """The switch could not be reached or gave an answer that makes no sense."""


@dataclass
class Zone:
    """One set of speakers on the switch."""

    number: int
    """Number of the zone as printed on the switch, starting at 1."""
    name: str
    enabled: bool
    on: bool


@dataclass
class SwitchInfo:
    """What the switch tells about itself."""

    serial: str
    model: str
    exclusive: bool
    """Whether the switch only allows one zone at a time."""


class AudioflowApi:
    """Client for the local HTTP API of an Audioflow speaker switch."""

    def __init__(self, session: ClientSession, host: str) -> None:
        """
        Initialize the client.

        :param session: The HTTP session to use.
        :param host: Address of the switch.
        """
        self._session = session
        self._url = f"http://{host.strip().removeprefix('http://').rstrip('/')}"

    async def get_info(self) -> SwitchInfo:
        """Return what the switch tells about itself."""
        data = await self._get("switch")
        try:
            return SwitchInfo(
                serial=str(data["serial"]),
                model=str(data["model"]),
                exclusive=bool(data.get("exclusive", False)),
            )
        except (KeyError, TypeError) as err:
            raise AudioflowError(f"Unexpected answer: {err!r}") from err

    async def get_zones(self) -> list[Zone]:
        """Return the zones of the switch."""
        data = await self._get("zones")
        try:
            return [
                Zone(
                    number=int(zone["id"]) + 1,
                    name=str(zone.get("name") or f"Zone {int(zone['id']) + 1}"),
                    enabled=bool(int(zone["enabled"])),
                    on=zone["state"] == "on",
                )
                for zone in data["zones"]
            ]
        except (KeyError, TypeError, ValueError) as err:
            raise AudioflowError(f"Unexpected answer: {err!r}") from err

    async def set_zone(self, number: int, on: bool) -> None:
        """Switch one zone on or off."""
        await self._request("PUT", f"zones/{number}", "1" if on else "0")

    async def _get(self, path: str) -> dict[str, Any]:
        result = await self._request("GET", path)
        if not isinstance(result, dict):
            raise AudioflowError("Unexpected answer")
        return result

    async def _request(self, method: str, path: str, data: str | None = None) -> Any:
        try:
            async with self._session.request(
                method, f"{self._url}/{path}", data=data, timeout=ClientTimeout(total=5)
            ) as response:
                response.raise_for_status()
                # the switch does not label its answers as JSON
                return await response.json(content_type=None) if method == "GET" else None
        except (TimeoutError, ClientError, ValueError) as err:
            raise AudioflowError(str(err) or type(err).__name__) from err
