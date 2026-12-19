<div align="center">

<img width="88" src="assets/readme/icon.png" alt="RoomSync icon" />

<h1>RoomSync</h1>

<p><b>Turn songs playing in Cider into light shows on Windows.</b></p>

<p>
  <a href="https://roomsync-showcase.vercel.app/">Browser demo</a>
  &nbsp;•&nbsp;
  <a href="https://github.com/ccristopher/RoomSync/releases/latest">Download</a>
  &nbsp;•&nbsp;
  <a href="docs/setup.md">Setup</a>
  &nbsp;•&nbsp;
  <a href="docs/architecture.md">How it's built</a>
  &nbsp;•&nbsp;
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

<p>
  <a href="https://github.com/ccristopher/RoomSync/releases/latest"><img src="https://img.shields.io/github/v/release/ccristopher/RoomSync?style=flat&color=1f2328" alt="Latest release" /></a>
  <img src="https://img.shields.io/badge/Windows-10%20%7C%2011%20x64-1f2328?style=flat" alt="Windows 10 or 11 x64" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0-1f2328?style=flat" alt="GPL-3.0 license" /></a>
</p>

<p>
  <a href="https://roomsync-showcase.vercel.app/">
    <img width="100%" src="assets/readme/roomsync-demo.webp" alt="RoomSync app showing four songs with matching colors, song timelines, and light levels: blush by natalie jinju, Pimple by ILLIT, It's Alright by beabadoobee, and Rise & Shine by The Cardigans." />
  </a>
</p>

<p>
  <a href="https://roomsync-showcase.vercel.app/"><b>Try the interactive browser demo</b></a>
  &nbsp;•&nbsp;
  <a href="https://github.com/ccristopher/RoomSync/releases/latest"><b>Download for Windows</b></a>
</p>

</div>

<br />

RoomSync is a Windows app that watches what's playing in [Cider](https://cider.sh/), analyzes each song on your PC, and syncs smart lights to the music.

## Install

Download **RoomSyncSetup.exe** from [Releases](https://github.com/ccristopher/RoomSync/releases/latest) on Windows 10 or 11 (64-bit).

- **Try it without lights:** pick **Launch RoomSync demo** at the end of setup (or open **RoomSync Demo** from the Start menu). It uses virtual lights and works without a Cider account.
- **Use it with Apple Music:** follow the [setup guide](docs/setup.md) to connect Cider and pair your lights. The installer also sets up Beat This!, which detects beats so RoomSync can build new light shows automatically.

There's also a Python wheel option covered in [docs/setup.md](docs/setup.md#advanced-wheel-installation).

## Features

- **Runs on your PC.** RoomSync listens to Cider's audio in memory only and never saves recordings to disk.
- **Automatic light shows.** It finds beats and song sections to build a matching light show for each track.
- **Two modes.** Concert mode plays shows timed to the song. Ambient mode pulls colors from the album cover.
- **Per-light controls.** Adjust overall brightness, set a brightness limit for each light, mute or rename lights, and manage connections right from the app.
- **Built-in previews.** Explore a sample show in the [browser demo](https://roomsync-showcase.vercel.app/), or launch the desktop app with `--simulator` to open the 3D preview room.

## Supported lights

| Light | Connection |
| --- | --- |
| Govee H6076 Floor Lamp | Bluetooth LE or LAN |
| Govee H617A LED Strip | Bluetooth LE |
| ZENGGE Sunset Projector (LEDnetWF) | Bluetooth LE |

Works with any mix of these lights.

## Project layout

| Path | What's inside |
| --- | --- |
| [`roomsync/`](roomsync/) | Python app, light show generator, light drivers, and 3D simulator |
| [`design/instrument-web-prototype/`](design/instrument-web-prototype/) | React + TypeScript desktop UI |
| [`tests/`](tests/) | Automated tests (runs without lights) |
| [`docs/`](docs/) | [Setup](docs/setup.md), [architecture](docs/architecture.md), [dev guide](docs/development.md), and [file map](docs/repository_map.md) |
| [`installer/`](installer/) | Windows installer scripts |
| [`showcase/`](showcase/) | Browser demo files |

## Running from source

You can run the app and test suite with just Python and Node — no physical lights or Cider required.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt -c constraints.txt
.\.venv\Scripts\python.exe -m roomsync.desktop --dry-run
```

See [docs/development.md](docs/development.md) for frontend setup, tests, and simulator commands.

## Contributing

Bug reports and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for local setup and checks, and [SECURITY.md](SECURITY.md) for privacy details or reporting a security issue.

## License

RoomSync is licensed under the [GNU GPL v3](LICENSE). Bundled fonts have their own notices in [the font directory](design/instrument-web-prototype/public/fonts/type-study).

The [browser demo](https://roomsync-showcase.vercel.app/) uses separately licensed music. [Lovers Rock by TV Girl](https://freemusicarchive.org/music/TV_Girl/French_exit/TV_Girl_-_French_Exit_-_09_Lovers_Rock/) is for noncommercial use with attribution. [Ember by Kubbi](https://www.newgrounds.com/audio/listen/974737) and its synchronized preview are licensed under [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/). Neither recording is included in this repository.
