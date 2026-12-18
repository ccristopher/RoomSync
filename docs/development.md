# Development Guide

## Environments

### Core Python Environment (Required)

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt -c constraints.txt
```

### Frontend Environment (UI Development)

```powershell
cd design/instrument-web-prototype
pnpm install --frozen-lockfile
```

### Optional ML Environment (Neural Beat Tracking)

Only needed if you are working on live automatic generation with `Beat This!`:

```powershell
py -m venv .venv_ml
.\.venv_ml\Scripts\python.exe -m pip install -r requirements-ml.txt
```

## Common Developer Commands

### Build the Browser Showcase

In the frontend directory, install dependencies and run
`pnpm exec vite build --config vite.showcase.config.ts`.
Then run `.\.venv\Scripts\python.exe -m tools.build_showcase` from the repository root.
The builder synthesizes two original tracks and samples their Maestro fixture
output into `dist/showcase`. Serve that directory over HTTP for local review.
The **Browser showcase** workflow uploads a Pages artifact and only deploys
when manually dispatched with `publish` enabled.

### Build the Windows Release

Build the React console with `pnpm run build` in the frontend directory first.
From the repository root, run `./installer/build.ps1` with Python 3.14.3 x64
and Inno Setup 6.7.3 available. Use `-Python` and `-Iscc` to pass their paths.
The **Build Windows installer** workflow produces the same two release assets
under `dist`, the installer and the wheel.

Test the release on clean Windows 10 and 11 x64 profiles, including a missing
WebView2 runtime. Test a failed checkpoint download and retry, an uncached
Cider listen, replay, and an upgrade with an existing saved show. Keep the
unsigned Windows prompt visible in the setup guide once confirmed.

Update the v0.1.0 release note with “Beat This! is required for live automatic
show generation. The v0.1.0 setup uses a separate ML environment and model
checkpoint.” Verify the new asset and Pages URLs before directing readers
to them.

### Run the Desktop App (Hardware-Free)

```powershell
.\.venv\Scripts\python.exe -m roomsync.desktop --dry-run
```

Launch with the live-mirrored 3D Bedroom Simulator:

```powershell
.\.venv\Scripts\python.exe -m roomsync.desktop --dry-run --simulator
```

Windows shortcut helpers are also provided at the repository root:

- `RoomSync.cmd` / `RoomSync.vbs` — launches `roomsync.desktop` using `.venv`.
- `RoomSync-Preview.cmd` — launches in `--dry-run` mode with an isolated preview preferences file (pass `--live-strip` for mixed preview with a physical strip).

### Run Headless Autopilot

```powershell
.\.venv\Scripts\python.exe -m roomsync.autopilot --dry-run --state-api-port 8765
```

### Run Maestro CLI on Sample Song Features

```powershell
.\.venv\Scripts\python.exe -m roomsync.concert_generator `
  --features features/beabadoobee_Estranged.json `
  --rich features_rich/beabadoobee_Estranged.json `
  --rhythm features_rhythm/beabadoobee_Estranged.json `
  --density concert
```

### Run the 3D Bedroom Simulator Standalone

```powershell
.\.venv\Scripts\python.exe -m roomsync.concert_simulator --mode solo --port 8766
```

### Scan and Save Local Lighting Hardware

```powershell
.\.venv\Scripts\python.exe -m roomsync.hardware_discovery --lan --timeout 5 --save
```

`--save` writes discovered addresses to `~/.roomsync/devices.json` so all fixtures appear immediately on startup without committing hardware addresses to Git. Use `--json` for machine-readable output.

### Frontend Live Development Server

Start the Vite dev server (proxies `/api/v1/*` to `http://127.0.0.1:8765` when Autopilot is running, or visit `/?demo` offline):

```powershell
cd design/instrument-web-prototype
pnpm run dev
```

Rebuild the production bundle consumed by `roomsync.desktop`:

```powershell
cd design/instrument-web-prototype
pnpm run build
```

## Running the Test Suite

```powershell
# Python syntax check and full hardware-free unit test suite
.\.venv\Scripts\python.exe -m compileall -q roomsync tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"

# Run a single test module
.\.venv\Scripts\python.exe -m unittest tests.test_concert_generator

# Simulator frontend JS syntax check
node --check roomsync/simulator_web/app.js

# React / TypeScript strict type-check and unit tests
cd design/instrument-web-prototype
pnpm exec tsc --noEmit --noUnusedLocals --noUnusedParameters
pnpm test
pnpm run build
```

## Linting

`pyproject.toml` configures Ruff for `roomsync/` and `tests/`:

```powershell
.\.venv\Scripts\python.exe -m ruff check roomsync tests
```

## Environment Variables

| Variable | Purpose |
|---|---|
| `ROOMSYNC_H6076_ADDRESS` | Explicit BLE MAC address for the Govee H6076 Floor Lamp |
| `ROOMSYNC_H617A_ADDRESS` | Explicit BLE MAC address for the Govee H617A LED Strip |
| `ROOMSYNC_ZENGGE_ADDRESS` | Explicit BLE MAC address for the ZENGGE Sunset Projector |
| `ROOMSYNC_H6076_IP` | Explicit LAN IP address for Govee H6076 UDP control |
| `CIDER_API_TOKEN` | Bearer token for Cider playback API (`/api/v2/playback`) |

## Cider transition compatibility

The Windows 4.1.0.11126 player emits a mode, but its event bridge hardcodes crossfade for start and completion, including Automix. Gapless uses a 40 ms blend. The adapter checks both installed assets, two recent effective-off settings reads, and boundary evidence. It never certifies an unmixed recording. A changed or ambiguous asset set disables reinterpretation.

For a new Cider release, check the player and bridge together. Compare natural handoff, skip, cancelled transition, and Automix events with the reported settings before adding any new fingerprint. Retire the adapter when supported builds reliably distinguish those modes. Never update a digest solely to make a build pass.

In the local state response, inspect cider_library for optional artwork access and generation.status.transition_compatibility during capture for handoff readiness. A missing Audio grant or an unknown build does not disable ordinary playback.
