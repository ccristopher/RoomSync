# Contributing to RoomSync

Thank you for contributing to RoomSync.

## Architecture Overview

```text
Cider Playback API ──┐
                     ├──▶ Autopilot (roomsync/engine/autopilot.py)
WASAPI Loopback ─────┤      ├── Clock, content sync, show cache & Maestro generation
(in-memory PCM)      │      ├── ChoreographyPlayer, effects, spatial & ambient modes
                     │      ├── Power, chill, master & per-fixture trim policies
                     │      └── UnifiedLightingController ──▶ BLE / LAN drivers (roomsync/hardware/)
                     │
                     └──▶ Loopback State API (127.0.0.1, roomsync/desktop/state_api.py)
                            ├── Native pywebview shell + React/TS console (ui/)
                            └── Optional 3D Bedroom Simulator (roomsync/simulator/)
```

| Package | Responsibility |
| --- | --- |
| `roomsync/desktop/` | Native `pywebview` supervisor, DWM window frame, loopback State API, preferences |
| `roomsync/engine/` | Autopilot orchestrator, pure `show_model`, choreography player, effects, ambient, cache, controls |
| `roomsync/maestro/` | Music analyzer, structure planner, OKLCH color engine, composer, and quality critic |
| `roomsync/audio/` | Cider client, WASAPI loopback capture (RAM-only), feature recorders, Beat This! rhythm, content sync |
| `roomsync/hardware/` | `UnifiedLightingController`, discovery CLI, instance lock, Govee H6076/H617A & ZENGGE drivers |
| `roomsync/simulator/` | Live-mirror and standalone WebGL2 bedroom simulator server + web assets |
| `roomsync/samples/` | Compact synthetic sample song profiles (`afterglow`) and prototype timeline |

## Development Rules

- **Hardware-free tests:** Never actuate real hardware in automated tests. Use `MockUnifiedLight`, mocked transports, and simulated clocks.
- **Keep `roomsync/engine/show_model.py` pure:** Do not import BLE/LAN drivers or runtime orchestration modules into the timeline data model.
- **Hardware safety:** Live sessions hold `InstanceLock` (`roomsync/hardware/lock.py`). Explicit fixture addresses (`ROOMSYNC_*_ADDRESS`, `ROOMSYNC_H6076_IP`) take precedence over discovery. Never automatically unpair Bluetooth devices on error.
- **Privacy & audio hygiene:** Never commit MAC addresses, private LAN IPs, local home paths, `reports/`, `.tmp/`, or screenshot captures. Captured WASAPI loopback PCM must stay in RAM and never be written to disk.
- **Reduced motion:** UI changes to transitions, hover/press feedback, layout shifts, or music-reactive visuals must work cleanly under both normal motion and `prefers-reduced-motion: reduce` / `?reduceMotion`.

## Local Setup

Requires Python 3.12+ and Node.js 22+ with pnpm 9.x.

```powershell
# 1. Build the React + TypeScript desktop UI into roomsync/_ui/
pnpm --dir ui install --frozen-lockfile
pnpm --dir ui run build

# 2. Install RoomSync editable with dev tools
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]" -c installer/constraints.txt
```

Optional ML environment (only for Beat This! live automatic generation):

```powershell
py -m venv .venv_ml
.\.venv_ml\Scripts\python.exe -m pip install -e ".[ml]" -c installer/constraints.txt
```

## Common Commands

```powershell
# Launch desktop app without hardware (add --simulator for the 3D preview room)
.\.venv\Scripts\python.exe -m roomsync.desktop --dry-run

# Launch desktop app with isolated preferences file
.\.venv\Scripts\python.exe -m roomsync.desktop --dry-run --preferences-file "$env:USERPROFILE\.roomsync\preview-preferences.json"

# Run headless Autopilot
.\.venv\Scripts\python.exe -m roomsync.engine.autopilot --dry-run --state-api-port 8765

# Run Maestro CLI on the bundled sample song
.\.venv\Scripts\python.exe -m roomsync.maestro `
  --profile roomsync/samples/profile.json `
  --rich-profile roomsync/samples/rich_profile.json `
  --rhythm-profile roomsync/samples/rhythm_profile.json `
  --density concert

# Run the 3D simulator standalone
.\.venv\Scripts\python.exe -m roomsync.simulator --mode solo --port 8766

# UI dev server (proxies /api/v1/* to 127.0.0.1:8765; open /?demo offline)
pnpm --dir ui run dev
```

## Checks Before Opening a PR

```powershell
# Python lint, format, compile, and unit tests
.\.venv\Scripts\python.exe -m ruff check roomsync tests
.\.venv\Scripts\python.exe -m ruff format --check roomsync tests
.\.venv\Scripts\python.exe -m compileall -q roomsync tests installer
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"

# Simulator JS syntax
node --check roomsync/simulator/web/app.js
node --check roomsync/simulator/web/renderer.js
node --check roomsync/simulator/web/audio_preview.js

# UI type-check, tests, and build
pnpm --dir ui exec tsc --noEmit --noUnusedLocals --noUnusedParameters
pnpm --dir ui test
pnpm --dir ui run build
```

## Building the Windows Installer

Build the UI bundle first, then run `./installer/build.ps1` with Python 3.14.3 x64 and Inno Setup 6 available (`-Python` and `-Iscc` override paths). The script builds an ephemeral wheel into `dist/installer-inputs/`, embeds Python + CPU PyTorch + Beat This!, verifies the WebView2 bootstrapper signature, and outputs `dist/RoomSyncSetup.exe`.

## Environment Variables

| Variable | Purpose |
| --- | --- |
| `ROOMSYNC_H6076_ADDRESS` | Explicit BLE MAC address for the Govee H6076 Floor Lamp |
| `ROOMSYNC_H617A_ADDRESS` | Explicit BLE MAC address for the Govee H617A LED Strip |
| `ROOMSYNC_ZENGGE_ADDRESS` | Explicit BLE MAC address for the ZENGGE Sunset Projector |
| `ROOMSYNC_H6076_IP` | Explicit LAN IP address for Govee H6076 UDP control |
| `CIDER_API_TOKEN` | Bearer token for Cider playback API |
| `CIDER_AUDIO_TOKEN` | Optional Bearer token for Cider Playback + Audio grant |

## Reporting Security Issues

Please follow [SECURITY.md](SECURITY.md) rather than opening a public issue for security or privacy vulnerabilities.

## License

By contributing to RoomSync, you agree that your contributions are licensed under the **GNU General Public License v3.0** ([LICENSE](../LICENSE)).
