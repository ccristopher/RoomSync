# RoomSync

RoomSync is a Windows desktop lighting instrument that synchronizes multi-fixture RGB lighting to live music playback. It pairs a native `pywebview` React control console with a real-time Python orchestration engine, automatic Maestro concert choreography generation, album-art ambient lighting, and a WebGL2 3D Bedroom Simulator.

## Features

- **Maestro Concert Choreography (`roomsync/concert_generator/`)** — Deterministic, beat-synced concert lighting across up to three fixtures with multi-zone segment control, dynamic brightness headroom, OKLCH color harmony, and expressive effects (`impact`, `sweep`, `bloom`, `riser`, `pulse`, `twinkle`, `accent`).
- **Live Automatic Generation** — Captures Cider playback audio via Windows WASAPI process loopback in RAM, aligns content timing, generates a Maestro show automatically, and hot-swaps playback once ready. Raw audio is never persisted to disk.
- **Album Art Ambient Mode & Chill Policy** — Extracts cohesive full-spectrum palettes from live album artwork and provides an independent low-intensity Chill modifier, master dimmer, per-fixture brightness trims, and color locks.
- **Native Desktop App & Offline Demo** — Local `pywebview` desktop shell backed by a loopback-only HTTP State API (`127.0.0.1`) with per-process bearer authentication and an interactive offline Demo mode (`?demo`) that requires no physical lights.
- **3D Bedroom Simulator (`roomsync/concert_simulator.py`)** — Browser-based WebGL2 virtual room that mirrors live RoomSync Desktop output at 30 Hz or previews Maestro choreography directly with an interactive waveform timeline and 6-axis scorecard.
- **Hardware Safety** — Exclusive hardware ownership via a shared Windows named mutex, exact address matching when fixtures are configured, full-spectrum `[0, 255]` RGB support across all fixtures, and non-destructive Bluetooth error recovery.

## Supported Hardware

| Fixture | Role | Transport | Control |
|---|---|---|---|
| **Govee H6076 Floor Lamp** | Primary vertical light | BLE GATT (7-segment) or LAN UDP (`4001`/`4003`) | RGB, brightness, per-segment colors |
| **Govee H617A LED Strip** | Spatial accent strip | BLE GATT (15-segment) | RGB, brightness, per-segment colors |
| **ZENGGE Sunset Projector** | Background scene wash | BLE GATT (`LEDnetWF`) | Full-spectrum RGB, brightness |

All fixtures are optional: RoomSync runs cleanly in `--dry-run` simulation mode or with any subset of connected devices.

## Quick Start (Windows)

### 1. Prerequisites

- Windows 10/11 (x64)
- Python 3.12+
- Node.js 22.12+ and pnpm 9.15.4 for desktop builds from source
- [Cider](https://cider.sh/) for live Apple Music playback integration (optional in `--dry-run` / Demo mode)

### 2. Install Python Dependencies

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -c constraints.txt
```

Build the React frontend before launching the desktop app or building a wheel from source.

```powershell
cd design/instrument-web-prototype
pnpm install --frozen-lockfile
pnpm run build
cd ../..
```

To build an installable wheel with the frontend and sample song, run `.\.venv\Scripts\python.exe -m pip wheel . --no-deps -w dist` from the repository root. Wheel users can launch roomsync-desktop without Node.js.

### 3. Try RoomSync Without Hardware

Launch the desktop app with simulated fixtures:

```powershell
.\.venv\Scripts\python.exe -m roomsync.desktop --dry-run
```

Or launch the desktop app alongside the live 3D Bedroom Simulator:

```powershell
.\.venv\Scripts\python.exe -m roomsync.desktop --dry-run --simulator
```

You can also run the Bedroom Simulator standalone on the bundled sample song (`beabadoobee — Estranged`):

```powershell
.\.venv\Scripts\python.exe -m roomsync.concert_simulator --mode solo
```

In the simulator's Maestro V6 view, use Palette and Density to regenerate a song from its feature profiles. Learned songs replay a saved timeline. Their settings are read-only because the cache omits the original analysis profiles.

Or run the frontend offline Demo directly in a browser:

```powershell
cd design/instrument-web-prototype
pnpm run dev
# Open http://127.0.0.1:5173/?demo
```

### 4. Connect Physical Fixtures

Discover nearby BLE and LAN fixtures and save their addresses locally to `~/.roomsync/devices.json` (outside the repository):

```powershell
.\.venv\Scripts\python.exe -m roomsync.hardware_discovery --lan --save
```

If the saved file is unreadable or invalid, discovery stops. Repair the file or move it aside before scanning again.

You can also override saved fixtures via environment variables:

```powershell
$env:ROOMSYNC_H6076_ADDRESS = "AA:BB:CC:DD:EE:01"
$env:ROOMSYNC_H617A_ADDRESS = "AA:BB:CC:DD:EE:02"
$env:ROOMSYNC_ZENGGE_ADDRESS = "AA:BB:CC:DD:EE:03"
# Optional LAN IP if using H6076 over Wi-Fi LAN instead of BLE:
$env:ROOMSYNC_H6076_IP = "192.0.2.10"
```

In **Cider → Settings → Connectivity**, grant an application named **RoomSync** the permissions you need, then restart RoomSync. On Windows, RoomSync can discover its own grants in Cider's local configuration.

| Permission | Used for |
| --- | --- |
| Playback | Current track, clock, and events |
| Playback + Audio | Checking that Automix and Crossfade are off before interpreting ambiguous handoffs |
| Library (optional) | Animated cover lookup. Static covers work without it. |

Cider 4.1.0.11126 reports gapless and Automix handoffs as crossfades. For automatic generation, turn off Automix, Crossfade, and crossfade on skip. RoomSync accepts ambiguous events only on verified builds with recent settings checks. Unknown builds can still play shows but may reject new recordings at track changes.

To request Playback and Audio in Cider, run `.\.venv\Scripts\python.exe -m roomsync.cider_transition_compat --authorize`. Append `--library` to include animated covers. Review the permission dialog in Cider and restart RoomSync after approving.

An explicit environment token overrides discovery. Include the scopes needed above, or use CIDER_AUDIO_TOKEN for a separate Playback + Audio grant. Keep credentials out of Git. Example for the current PowerShell session

```powershell
$env:CIDER_API_TOKEN = "<your_token>"
```

Then start RoomSync Desktop:

```powershell
.\.venv\Scripts\python.exe -m roomsync.desktop
```

## Optional ML Rhythm Pipeline

Core playback, album-art ambient mode, Maestro generation on existing features, and the Bedroom Simulator do **not** require PyTorch or a GPU.

To enable neural beat tracking (`Beat This!`) during live automatic song generation, install the optional ML environment separately:

```powershell
py -m venv .venv_ml
.\.venv_ml\Scripts\python.exe -m pip install -r requirements-ml.txt
```

RoomSync never downloads model weights automatically at runtime; see [`requirements-ml.txt`](requirements-ml.txt) for checkpoint placement.

## Testing

All automated tests run without touching physical hardware:

```powershell
# Python compilation & test suite
.\.venv\Scripts\python.exe -m compileall -q roomsync tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"

# Frontend type-check, unit tests, and production build
cd design/instrument-web-prototype
pnpm exec tsc --noEmit --noUnusedLocals --noUnusedParameters
pnpm test
pnpm run build
```

## Documentation

- [Architecture Overview](docs/architecture.md)
- [Development Guide](docs/development.md)
- [Repository Map](docs/repository_map.md)
- [Web Instrument README](design/instrument-web-prototype/README.md)
- [Contributing Guide](CONTRIBUTING.md)
- [Security & Privacy Policy](SECURITY.md)

## License

RoomSync is licensed under the **GNU General Public License v3.0**. See [LICENSE](LICENSE) for full terms. Bundled web fonts carry their respective SIL Open Font License notices under `design/instrument-web-prototype/public/fonts/type-study/`.
