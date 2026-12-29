# Audioflow for Music Assistant (unofficial)

> [!IMPORTANT]
> **This is an independent community project.** It is not made, endorsed, sponsored or supported by, or affiliated with, Audioflow, Music Assistant, Home Assistant, the Open Home Foundation or Nabu Casa. All product names and trademarks belong to their owners and are only used to say what this works with. Please report problems with this provider here, not to them.

Makes the rooms of an [Audioflow](https://flow.audio) speaker switch players of their own in [Music Assistant](https://music-assistant.io).

An Audioflow switches up to four sets of speakers that share one amplifier, and Music Assistant only sees the amplifier. With this provider you get a player for every zone, named as on the switch, and an **All zones** player. Playing to one switches on its speakers and plays through the amplifier.

> [!NOTE]
> This provider was created with assistance from AI (Claude Code). It is in beta: the automated tests use a real Music Assistant server with a simulated switch and amplifier, and it was tried in one home on an Audioflow 3S-4Z with a WiiM Amp.

## Support

If this provider is useful to you, you can support its development here. Donations go to the author of this provider, not to any of the projects or companies above:

[![Sponsor on GitHub](https://img.shields.io/badge/Sponsor-GitHub-EA4AAA?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/jtscott) [![Donate with PayPal](https://img.shields.io/badge/Donate-PayPal-00457C?logo=paypal&logoColor=white)](https://www.paypal.com/donate/?hosted_button_id=N34GTJYSF8WDW)

## Requirements

- Music Assistant 2.11.3 or later. The provider uses internal commands of the server, so a new version can break it. The tests run on the stable, beta and nightly versions.
- An Audioflow with network access, such as the 3S-4Z.
- An amplifier or streamer that already is a player in Music Assistant, wired to the input of the Audioflow.

## Setup

Install the provider from the community catalog in the Marketplace of Music Assistant, once it is listed there. Then add **Audioflow (unofficial)** in the settings, enter the address of the switch and pick the amplifier. You can hide the player of the amplifier afterwards. Do not disable it: the rooms play through it.

## Settings

| Setting | Default | Other choices |
| --- | --- | --- |
| Starting music in a second room | The new room takes over | Both rooms play the new music, or refuse while another room is playing |
| Room volume | Remember a level for each room | One level for all rooms |
| When the amplifier plays something else, such as AirPlay or a line input | Leave it playing and refuse | Music takes over |

## Good to know

- One amplifier plays one thing at a time, so two rooms can not play different music.
- Group rooms to add one to what is playing. Grouped rooms share one volume, and get their own back afterwards.
- An announcement to a room is refused while another room is playing. A room that is paused gives way, and its music ends.
- Rooms that are grouped while the provider reloads, such as for an update, have to be grouped again.
- Switching a room off anywhere, also at the switch itself, ends its music. The switch is read every 10 seconds.
- In the exclusive mode of the switch only one zone can be on, so groups and All zones are refused.
- Check that your amplifier can drive all sets of speakers at once before you use All zones.

## Development

`./test.sh` runs the tests in Docker, on the stable version or on another one with `SERVER=beta ./test.sh`. `./lint.sh` checks the style afterwards.

## License

[Apache 2.0](LICENSE)
