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

RoomSync listens to what is playing in [Cider](https://cider.sh/), analyzes each track on your PC, and drives Govee and ZENGGE smart lights in sync with the music. Audio is captured through Windows WASAPI loopback in memory and never saved to disk.

## Install

Download `RoomSyncSetup.exe` from [Releases](https://github.com/ccristopher/RoomSync/releases/latest) on Windows 10 or 11 (x64).

To try it without lights or a Cider account, pick **Launch RoomSync demo** at the end of setup (or open **RoomSync Demo** from the Start menu). To connect Cider and real fixtures, follow [docs/setup.md](docs/setup.md).

## What it does

- Generates timed light shows from beats, downbeats, and song sections using Maestro.
- Switches between Concert mode (timed choreography) and Ambient mode (colors pulled from album art).
- Gives you a master dimmer plus per-light brightness limits, color locks, mute, rename, and reconnect controls.
- Includes a WebGL2 3D bedroom simulator (`--simulator`) so you can preview shows before touching physical lights.

## Supported lights

| Light | Connection |
| --- | --- |
| Govee H6076 Floor Lamp | Bluetooth LE or LAN |
| Govee H617A LED Strip | Bluetooth LE |
| ZENGGE Sunset Projector (LEDnetWF) | Bluetooth LE |

## Layout

| Path | Contents |
| --- | --- |
| [`roomsync/`](roomsync/) | Desktop shell, lighting engine, Maestro generator, audio sync, hardware drivers, and 3D simulator |
| [`ui/`](ui/) | React, TypeScript, and Vite desktop UI |
| [`tests/`](tests/) | Hardware-free Python test suite |
| [`installer/`](installer/) | Inno Setup recipe, embedded Python build script, and constraints |
| [`docs/`](docs/) | Setup guide and README preview |

## Running from source

You need Python 3.12+ and Node.js 22+ with pnpm. No physical lights or Cider install are required for dry-run mode or tests.

```powershell
pnpm --dir ui install --frozen-lockfile
pnpm --dir ui run build

py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]" -c installer/constraints.txt
.\.venv\Scripts\python.exe -m roomsync.desktop --dry-run
```

Developer commands, architecture notes, and installer build steps live in [.github/CONTRIBUTING.md](.github/CONTRIBUTING.md).

## Contributing & Security

Bug reports and pull requests are welcome. See [.github/CONTRIBUTING.md](.github/CONTRIBUTING.md) before opening a PR, and report security or privacy issues privately via [.github/SECURITY.md](.github/SECURITY.md).

## License

RoomSync is licensed under the [GNU GPL v3](LICENSE). Bundled font notices are in [`ui/public/fonts/`](ui/public/fonts/).

The hosted [browser demo](https://roomsync-showcase.vercel.app/) uses separately licensed audio: [Lovers Rock by TV Girl](https://freemusicarchive.org/music/TV_Girl/French_exit/TV_Girl_-_French_Exit_-_09_Lovers_Rock/) (noncommercial with attribution) and [Ember by Kubbi](https://www.newgrounds.com/audio/listen/974737) ([CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/)). Neither track is included in this repository.
