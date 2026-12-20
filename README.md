<div align="center">

<h1>RoomSync</h1>

<p><b>Local music-synced light shows for Cider on Windows.</b></p>

<p>
  <a href="https://github.com/ccristopher/RoomSync/releases/latest">Download</a>
  &nbsp;·&nbsp;
  <a href="https://roomsync-showcase.vercel.app/">Browser demo</a>
  &nbsp;·&nbsp;
  <a href="docs/setup.md">Setup</a>
  &nbsp;·&nbsp;
  <a href=".github/CONTRIBUTING.md">Contributing</a>
</p>

<p>
  <a href="https://github.com/ccristopher/RoomSync/releases/latest"><img src="https://img.shields.io/github/v/release/ccristopher/RoomSync?style=flat&color=1f2328" alt="Latest release" /></a>
  <img src="https://img.shields.io/badge/Windows-10%20%7C%2011%20x64-1f2328?style=flat" alt="Windows 10 or 11 x64" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0-1f2328?style=flat" alt="GPL-3.0 license" /></a>
</p>

<img width="100%" src="docs/preview.webp" alt="RoomSync desktop app showing synced palettes, song timelines, and per-light controls." />

</div>

RoomSync watches what's playing in [Cider](https://cider.sh/), analyzes each song locally in memory, and drives Govee and ZENGGE smart lights in sync with the music.

## Install

Download **`RoomSyncSetup.exe`** from [Releases](https://github.com/ccristopher/RoomSync/releases/latest) (Windows 10 or 11 x64).

- **Try it without lights:** pick **Launch RoomSync demo** at the end of setup (or open **RoomSync Demo** from the Start menu). It uses virtual lights and works without a Cider account.
- **Connect Cider and lights:** follow the [setup guide](docs/setup.md) to grant Playback/Audio permissions, discover fixtures, and enable automatic show generation with Beat This!.

## Features

- **Local and in-memory:** Cider audio is analyzed via Windows WASAPI loopback in RAM and never saved to disk.
- **Automatic light shows:** Finds beats, downbeats, and song sections to build matching choreography with Maestro.
- **Two modes:** Concert mode plays timed shows; Ambient mode derives colors from album artwork.
- **Per-light controls:** Master dimmer, per-fixture brightness limits, color locks, mute, rename, and connection management.
- **Built-in 3D preview:** Launch with `--simulator` to mirror lights in a WebGL2 bedroom simulator, or explore the [browser demo](https://roomsync-showcase.vercel.app/).

## Supported lights

| Light | Connection |
| --- | --- |
| Govee H6076 Floor Lamp | Bluetooth LE or LAN |
| Govee H617A LED Strip | Bluetooth LE |
| ZENGGE Sunset Projector (LEDnetWF) | Bluetooth LE |

## Project layout

| Path | Contents |
| --- | --- |
| [`roomsync/`](roomsync/) | Desktop shell, lighting engine, Maestro generator, audio sync, hardware drivers, and 3D simulator |
| [`ui/`](ui/) | React + TypeScript + Vite desktop console |
| [`tests/`](tests/) | Hardware-free Python test suite |
| [`installer/`](installer/) | Inno Setup recipe, embedded Python runtime builder, and dependency constraints |
| [`docs/`](docs/) | End-user setup guide and README preview |

## Running from source

Requires Python 3.12+ and Node.js 22+ with pnpm. No physical lights or Cider required:

```powershell
# 1. Build the desktop UI bundle into roomsync/_ui/
pnpm --dir ui install --frozen-lockfile
pnpm --dir ui run build

# 2. Install RoomSync and run in simulated dry-run mode
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]" -c installer/constraints.txt
.\.venv\Scripts\python.exe -m roomsync.desktop --dry-run
```

See [`.github/CONTRIBUTING.md`](.github/CONTRIBUTING.md) for architecture notes, developer commands, tests, and installer builds.

## Contributing & Security

Bug reports and pull requests are welcome — see [`.github/CONTRIBUTING.md`](.github/CONTRIBUTING.md). Report security or privacy issues privately following [`.github/SECURITY.md`](.github/SECURITY.md).

## License

Licensed under the [GNU GPL v3](LICENSE). Bundled fonts include their own notices in [`ui/public/fonts/`](ui/public/fonts/).

The hosted [browser demo](https://roomsync-showcase.vercel.app/) uses separately licensed music: [Lovers Rock by TV Girl](https://freemusicarchive.org/music/TV_Girl/French_exit/TV_Girl_-_French_Exit_-_09_Lovers_Rock/) (noncommercial with attribution) and [Ember by Kubbi](https://www.newgrounds.com/audio/listen/974737) ([CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/)). Neither recording is included in this repository.
