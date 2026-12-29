"""Adding the provider in the settings, and its texts."""

from __future__ import annotations

import json
import re

from .conftest import ROOT, House


async def test_setup_flow(house: House) -> None:
    """A wrong address is told in the form, the right one adds the rooms."""
    config = house.mass.config
    address = house.provider.api._url.removeprefix("http://")
    await config.remove_provider_config(house.provider.instance_id)
    step = await config.setup_provider("audioflow_unofficial")
    amps = next(x for x in step.entries if x.key == "amp_player").options
    assert [x.title for x in amps] == ["Amp"]
    values = {"host": "127.0.0.1:1", "amp_player": amps[0].value}
    step = await config.submit_setup_flow(step.flow_id, values)
    assert step.errors == {"host": "cannot_connect"}
    step = await config.submit_setup_flow(step.flow_id, {**values, "host": address})
    assert step.type.value == "finish"
    provider = house.mass.get_provider("audioflow_unofficial")
    assert [x._attr_name for x in provider.rooms.values()] == [
        "Kitchen",
        "Bedroom",
        "Bathroom",
        "Patio",
        "All zones",
    ]


async def test_texts(house: House) -> None:
    """Every setting and each of its options has a text."""
    texts = json.loads((ROOT / "audioflow_unofficial" / "strings.json").read_text())[
        "config_entries"
    ]
    for entry in await house.provider.get_config_entries():
        assert texts[entry.key]["label"]
        assert set(texts[entry.key]["options"]) == {x.value for x in entry.options}
    errors = json.loads((ROOT / "audioflow_unofficial" / "strings.json").read_text())["errors"]
    used = set(
        re.findall(r'error\("(\w+)"', (ROOT / "audioflow_unofficial" / "provider.py").read_text())
    )
    assert used | {"cannot_connect"} == set(errors)
