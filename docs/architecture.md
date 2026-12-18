# RoomSync Architecture

RoomSync separates music observation, choreography generation, real-time playback orchestration, hardware I/O, and the desktop interface into cleanly bounded layers.

## High-Level Data Flow

```text
Cider Playback API ──┐
                     ├──▶ Autopilot Runtime (roomsync/autopilot.py)
WASAPI Loopback ─────┤      │   ├── Playback Clock & Content Sync
(in-memory PCM)      │      │   ├── Show Cache & Automatic Maestro Generation
                     │      │   ├── ChoreographyPlayer & Expressive Effects
                     │      │   ├── Album Art Ambient, Chill, Power & Trim Policy
                     │      │   └── Hardware Fixture Lifecycle (InstanceLock)
                     │      │
                     │      ├──▶ UnifiedLightingController ──▶ BLE / LAN Fixtures
                     │      │       (H6076 Floor Lamp, H617A Strip, ZENGGE Projector)
                     │      │
                     │      └──▶ Loopback State API (127.0.0.1:8765)
                     │              ├──▶ Desktop Console (pywebview + React/TS)
                     │              └──▶ 3D Bedroom Simulator (WebGL2, optional)
```

## Core Subsystems

### 1. Desktop Shell & State API

- [`roomsync/desktop.py`](../roomsync/desktop.py) launches and supervises the headless Autopilot subprocess, enforces single-instance desktop ownership, serves the built frontend bundle, and hosts the native `pywebview` window (`roomsync/window_frame.py`).
- [`roomsync/state_api.py`](../roomsync/state_api.py) exposes read-only snapshots (`/api/v1/state`) and authenticated control intents (`/api/v1/mode`, `/api/v1/power`, `/api/v1/master`, `/api/v1/chill`, `/api/v1/autopilot`, `/api/v1/fixture-trim`, `/api/v1/fixture-color`, `/api/v1/fixture-connection`) strictly on `127.0.0.1` with `Host`, `Origin`, `X-RoomSync-Intent`, and per-process bearer-token checks.
- [`roomsync/preferences.py`](../roomsync/preferences.py) atomically saves and validates user control preferences in `~/.roomsync/preferences.json`.

### 2. Autopilot Runtime & Playback Policy

- [`roomsync/autopilot.py`](../roomsync/autopilot.py) coordinates Cider polling, show lookup, mode selection (`concert` vs `album-art`), Chill modulation (`roomsync/chill.py`), power gating (`roomsync/power_control.py`), fixture trims, color locks, and live hot-swapping when newly generated shows publish.
- [`roomsync/fixture_lifecycle.py`](../roomsync/fixture_lifecycle.py) runs fixture connect/disconnect work asynchronously with per-device generation tracking so stale connection completions cannot override newer user disconnects and slow BLE operations cannot stall the render loop.
- [`roomsync/hardware_lock.py`](../roomsync/hardware_lock.py) provides a shared Windows named mutex guaranteeing exclusive physical hardware ownership.

### 3. Choreography Engine & Show Model

- [`roomsync/show_model.py`](../roomsync/show_model.py) defines pure, hardware-free JSON-serializable dataclasses (`ChoreographyTimeline`, `ChoreographyCue`, `DeviceLightingTarget`, `SectionSegment`) and scene reconstruction helpers (`reconstruct_scene_at`).
- [`roomsync/choreography.py`](../roomsync/choreography.py) executes timelines at real-time frame rates with smooth RGB/brightness transitions (`roomsync/transition.py`), cue cursor tracking, seek recovery, and spatial segment projection (`roomsync/spatial.py`).
- [`roomsync/effects.py`](../roomsync/effects.py) implements overlay and scene effects (`impact`, `sweep`, `bloom`, `riser`, `pulse`, `twinkle`, `accent`).
- [`roomsync/score_preview.py`](../roomsync/score_preview.py) builds compact timeline summaries sent to the UI's Score scrubber.

### 4. Maestro Concert Generator (`roomsync/concert_generator/`)

Maestro converts song audio features (`SongFeatureProfile`, `RichFeatureProfile`, optional `RhythmProfile`) into deterministic 3-fixture choreography:

1. **Musical Analysis (`analyzer.py`)** — Extracts beat/downbeat grids, spectral energy curves, transients, silence pockets, and harmonic character.
2. **Structure Planning (`structure.py`)** — Segments the song into dramatic roles (`intro`, `verse`, `buildup`, `chorus`, `breakdown`, `bridge`, `climax`, `outro`) with earned brightness headroom ceilings.
3. **Color Story (`color_engine.py`)** — Composes cohesive OKLCH palettes from explicit color anchors, album artwork, curated palettes (`roomsync/palette.py`), or synesthetic audio properties.
4. **Choreography Composition (`composer.py`)** — Places base transitions, sculpted multi-segment palettes, and musical overlays within BLE/LAN packet budgets.
5. **Quality Critic (`critic.py`)** — Scores dynamic arc, beat/structural alignment, spatial choreography, OKLCH color craft, expressive pacing, and packet cleanliness on a 6-axis rubric.

### 5. Live Audio Capture & Automatic Generation

- [`roomsync/process_loopback.py`](../roomsync/process_loopback.py), [`roomsync/process_continuity.py`](../roomsync/process_continuity.py), and [`roomsync/experimental_drain.py`](../roomsync/experimental_drain.py) capture Cider process audio via Windows WASAPI loopback in RAM without writing raw PCM to disk.
- [`roomsync/supervised_acquisition.py`](../roomsync/supervised_acquisition.py) and [`roomsync/approximate_acquisition.py`](../roomsync/approximate_acquisition.py) validate track boundaries and continuity.
- [`roomsync/approximate_alignment.py`](../roomsync/approximate_alignment.py), [`roomsync/fast_content_sync.py`](../roomsync/fast_content_sync.py), and [`roomsync/live_content_sync.py`](../roomsync/live_content_sync.py) align playback clocks to audio content.
- [`roomsync/automatic_generation.py`](../roomsync/automatic_generation.py), [`roomsync/approximate_generation.py`](../roomsync/approximate_generation.py), and [`roomsync/provisional_playback.py`](../roomsync/provisional_playback.py) run off-thread Maestro analysis, store verified/provisional bundles, and hot-swap completed shows seamlessly.

### 6. Hardware Abstraction Layer

- [`roomsync/unified.py`](../roomsync/unified.py) exposes a common async interface (`UnifiedLight`, `UnifiedLightingController`, `MockUnifiedLight`) over individual transport adapters:
  - [`roomsync/h6076_ble.py`](../roomsync/h6076_ble.py) — Govee H6076 BLE GATT (7-segment)
  - [`roomsync/govee_lan.py`](../roomsync/govee_lan.py) — Govee LAN UDP (`4001`/`4003`)
  - [`roomsync/govee_ble.py`](../roomsync/govee_ble.py) — Govee H617A BLE GATT (15-segment)
  - [`roomsync/zengge_ble.py`](../roomsync/zengge_ble.py) — ZENGGE Sunset Projector BLE GATT (`LEDnetWF`)
- [`roomsync/hardware_discovery.py`](../roomsync/hardware_discovery.py) centralizes BLE/LAN scanning, environment-variable address pinning, and controller construction.

### 7. Frontend & 3D Bedroom Simulator

- [`design/instrument-web-prototype/`](../design/instrument-web-prototype/) is a React 19 + TypeScript + Vite console featuring a reactive WebGL shader atmosphere, Score scrubber, master dial, fixture trim/color/connection controls, and offline Demo mode (`?demo`).
- [`roomsync/concert_simulator.py`](../roomsync/concert_simulator.py) + [`roomsync/simulator_web/`](../roomsync/simulator_web/) provide a WebGL2 virtual room mirroring live RoomSync Desktop state or previewing Maestro shows directly.
