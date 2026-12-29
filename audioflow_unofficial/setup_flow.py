"""Setup flow for the Audioflow provider."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from music_assistant.models.setup_flow import SetupFlowError
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, PlayerFeature, PlayerType

from .api import AudioflowApi, AudioflowError
from .constants import CONF_AMP, CONF_HOST

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession


async def run_setup(session: SetupSession) -> None:
    """Ask for the address of the switch and the player that feeds it."""
    errors: dict[str, str | SetupFlowError] | None = None
    values = dict(session.context.setup_data)
    while True:
        amps = [
            ConfigValueOption(player.player_id, title=player.name)
            for player in session.mass.players.all_players()
            if player.type == PlayerType.PLAYER
            and PlayerFeature.PLAY_MEDIA in player.supported_features
            and not (
                player.own_protocol
                and player.own_protocol.provider.domain == "audioflow_unofficial"
            )
        ]
        entries = [
            ConfigEntry(key=CONF_HOST, type=ConfigEntryType.STRING, required=True),
            ConfigEntry(key=CONF_AMP, type=ConfigEntryType.STRING, required=True, options=amps),
        ]
        entries = [replace(entry, value=values.get(entry.key)) for entry in entries]
        values.update(await session.form(entries, step_id="user", errors=errors, last_step=True))
        try:
            await AudioflowApi(session.mass.http_session, str(values[CONF_HOST])).get_info()
        except AudioflowError:
            errors = {CONF_HOST: "cannot_connect"}
            continue
        try:
            await session.finish(values)
            return
        except SetupFlowError as err:
            errors = {"base": err}
