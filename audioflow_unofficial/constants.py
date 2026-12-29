"""Constants of the Audioflow provider."""

from typing import Final

CONF_HOST: Final = "host"
CONF_AMP: Final = "amp_player"

CONF_BUSY: Final = "when_another_room_plays"
BUSY_TAKE_OVER: Final = "take_over"
BUSY_BOTH: Final = "both"
BUSY_REFUSE: Final = "refuse"

CONF_VOLUME: Final = "room_volume"
VOLUME_PER_ROOM: Final = "per_room"
VOLUME_SHARED: Final = "shared"

CONF_FOREIGN: Final = "when_amp_plays_something_else"
FOREIGN_PROTECT: Final = "protect"
FOREIGN_REPLACE: Final = "replace"

POLL_INTERVAL: Final = 10
MAX_FAILED_POLLS: Final = 3
# how long an amplifier may take to load what it was given
START_TIMEOUT: Final = 10
# how long a room that was switched on while the amp plays for another one waits for its music
PENDING_TIMEOUT: Final = 30
