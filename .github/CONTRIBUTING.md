# Contributing

Thanks for helping improve RoomSync.

## How it is put together

Cider playback metadata and in-memory WASAPI loopback audio feed `roomsync/engine/autopilot.py`. Autopilot manages clock sync, show caching, Maestro generation, lighting modes, and per-fixture policies, then pushes frames through `UnifiedLightingController` to the BLE/LAN drivers in `roomsync/hardware/`. A loopback-only State API (`127.0.0.1`) serves the `pywebview` React console (`ui/`) and the optional 3D bedroom simulator (`roomsync/simulator/`).

| Package | Role |
| --- | --- |
| `roomsync/desktop/` | `pywebview` shell, DWM titlebar helpers, State API, preferences |
| `roomsync/engine/` | Autopilot, pure `show_model`, choreography player, effects, ambient mode, cache, controls |
| `roomsync/maestro/` | Audio analysis, section planning, OKLCH color engine, composer, and critic |
| `roomsync/audio/` | Cider client, RAM-only WASAPI loopback capture, feature recorders, Beat This! rhythm, content sync |
| `roomsync/hardware/` | Unified controller, discovery CLI, instance lock, Govee H6076/H617A and ZENGGE drivers |
| `roomsync/simulator/` | Live-mirror and standalone WebGL2 bedroom simulator |
| `roomsync/samples/` | Synthetic `afterglow` sample profiles |

## Ground rules

- Automated tests never touch real hardware. Use `MockUnifiedLight`, fake transports, and simulated clocks.
- Keep `roomsync/engine/show_model.py` free of BLE/LAN drivers and runtime orchestration imports.
- Live hardware sessions hold `InstanceLock` (`roomsync/hardware/lock.py`). Explicit `ROOMSYNC_*_ADDRESS` / `ROOMSYNC_H6076_IP` env vars always win over discovery, and error recovery never unpairs Bluetooth devices.
- Never commit MAC addresses, private LAN IPs, local user paths, `reports/`, `.tmp/`, or screenshots. Keep captured PCM strictly in memory.
- Any UI motion change must respect both normal motion and `prefers-reduced-motion: reduce` / `?reduceMotion`.

## Local setup

You need Python 3.12+ and Node.js 22+ with pnpm 9.x.

```powershell
pnpm --dir ui install --frozen-lockfile
pnpm --dir ui run build

py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]" -c installer/constraints.txt
```

If you are working on live automatic generation with Beat This!, create a separate ML environment:

```powershell
py -m venv .venv_ml
.\.venv_ml\Scripts\python.exe -m pip install -e ".[ml]" -c installer/constraints.txt
```

## Common commands

```powershell
# Desktop app with simulated lights (add --simulator for the 3D room)
.\.venv\Scripts\python.exe -m roomsync.desktop --dry-run

# Desktop app with an isolated preferences file
.\.venv\Scripts\python.exe -m roomsync.desktop --dry-run --preferences-file "$env:USERPROFILE\.roomsync\preview-preferences.json"

# Headless Autopilot
.\.venv\Scripts\python.exe -m roomsync.engine.autopilot --dry-run --state-api-port 8765

# Maestro CLI on the bundled sample track
.\.venv\Scripts\python.exe -m roomsync.maestro `
  --profile roomsync/samples/profile.json `
  --rich-profile roomsync/samples/rich_profile.json `
  --rhythm-profile roomsync/samples/rhythm_profile.json `
  --density concert

# Standalone 3D simulator
.\.venv\Scripts\python.exe -m roomsync.simulator --mode solo --port 8766

# UI dev server (proxies /api/v1/* to 127.0.0.1:8765; visit /?demo offline)
pnpm --dir ui run dev
```

## Checks before opening a PR

```powershell
.\.venv\Scripts\python.exe -m ruff check roomsync tests installer
.\.venv\Scripts\python.exe -m ruff format --check roomsync tests installer
.\.venv\Scripts\python.exe -m compileall -q roomsync tests installer
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"

node --check roomsync/simulator/web/app.js
node --check roomsync/simulator/web/renderer.js
node --check roomsync/simulator/web/audio_preview.js

pnpm --dir ui run format:check
pnpm --dir ui run deadcode
pnpm --dir ui exec tsc --noEmit --noUnusedLocals --noUnusedParameters
pnpm --dir ui test
pnpm --dir ui run build
```

## Building the Windows installer

Build the UI first, then run `./installer/build.ps1` with Python 3.14.3 x64 and Inno Setup 6 installed (use `-Python` and `-Iscc` if they are not on `PATH`). The script builds a temporary wheel inside `dist/installer-inputs/`, embeds Python with CPU PyTorch and Beat This!, checks the WebView2 bootstrapper signature, and outputs `dist/RoomSyncSetup.exe`.

## Environment variables

| Variable | Purpose |
| --- | --- |
| `ROOMSYNC_H6076_ADDRESS` | Explicit BLE MAC for the Govee H6076 floor lamp |
| `ROOMSYNC_H617A_ADDRESS` | Explicit BLE MAC for the Govee H617A LED strip |
| `ROOMSYNC_ZENGGE_ADDRESS` | Explicit BLE MAC for the ZENGGE sunset projector |
| `ROOMSYNC_H6076_IP` | Explicit LAN IP for Govee H6076 UDP control |
| `CIDER_API_TOKEN` | Bearer token for Cider playback API |
| `CIDER_AUDIO_TOKEN` | Optional bearer token for Cider Playback + Audio access |

## Security & license

Report security or privacy issues privately following [SECURITY.md](SECURITY.md). Contributions are licensed under the [GNU GPL v3.0](../LICENSE).
