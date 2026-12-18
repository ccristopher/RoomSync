# Repository Map

## Top-Level Layout

| Path | Description |
|---|---|
| [`roomsync/`](../roomsync/) | Core Python lighting engine, desktop shell, Maestro generator, hardware adapters, and Bedroom Simulator |
| [`design/instrument-web-prototype/`](../design/instrument-web-prototype/) | React 19 + TypeScript + Vite desktop control console |
| [`tests/`](../tests/) | Hardware-free Python unit & integration test suite |
| [`docs/`](../docs/) | Architecture, development workflow, and repository reference |
| [`features/`](../features/), [`features_rich/`](../features_rich/), [`features_rhythm/`](../features_rhythm/) | Bundled sample song feature profiles (`beabadoobee — Estranged`) for out-of-the-box Maestro and Simulator testing |
| [`timelines/`](../timelines/) | Bundled sample choreography timeline (`beabadoobee_Estranged.json`) |
| [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) | Automated Windows Python, frontend, and repository-hygiene CI checks |
| [`pyproject.toml`](../pyproject.toml) | Package metadata, console script entry points, and Ruff configuration |
| [`requirements.txt`](../requirements.txt), [`requirements-dev.txt`](../requirements-dev.txt), [`requirements-ml.txt`](../requirements-ml.txt), [`constraints.txt`](../constraints.txt) | Pinned dependency specifications |
| `RoomSync.cmd`, `RoomSync.vbs`, `RoomSync-Preview.cmd` | Windows desktop launcher helpers |

## `roomsync/` Package Breakdown

### Desktop App, State API & Runtime Orchestration
- `desktop.py` — Native `pywebview` shell, Autopilot subprocess supervisor, single-instance lock, and optional simulator sidecar
- `window_frame.py` — Borderless Windows DWM titlebar and drag-region helpers
- `state_api.py` — Loopback-only HTTP State API (`127.0.0.1`) with bearer token auth and bounded command receipts
- `preferences.py` — Atomic validation and persistence for user preferences
- `autopilot.py` — Main real-time lighting orchestrator (Cider playback tracking, mode arbitration, trims, color locks, hot-swap)
- `autopilot_cache.py` — Verified show cache with exact-identity-first lookup
- `autopilot_console.py` — Human-readable runtime activity log stream
- `fixture_lifecycle.py` — Generation-tracked asynchronous connect/disconnect manager
- `power_control.py` — Explicit power-off/power-on gate with scene restore
- `chill.py` — Independent low-intensity Chill lighting policy
- `album_art.py`, `artwork_identity.py`, `color_extract.py`, `ambient.py`, `palette.py` — Album-art color extraction, curated palettes, and ambient mode

### Choreography Engine & Maestro Generator
- `show_model.py` — Pure JSON-serializable timeline/cue schema and scene reconstruction
- `choreography.py` — Real-time `ChoreographyPlayer`, cue execution, and seek recovery
- `effects.py` — Expressive lighting effects (`impact`, `sweep`, `bloom`, `riser`, `pulse`, `twinkle`, `accent`)
- `spatial.py` — Multi-segment projection for H6076 (7 zones) and H617A (15 zones)
- `transition.py` — Smooth perceptual RGB and brightness interpolation
- `score_preview.py` — Compact timeline preview builder for the UI Score scrubber
- `concert_generator/` — Maestro choreography generator (`analyzer.py`, `structure.py`, `color_engine.py`, `composer.py`, `critic.py`, `__main__.py`)
- `sample_timelines/` — Built-in prototype timelines for unit tests and demos

### Audio Capture, Content Sync & Automatic Generation
- `cider.py`, `cider_transition_compat.py` — Cider HTTP playback API client and transition handling
- `process_loopback.py`, `process_continuity.py`, `experimental_drain.py`, `capture_timeline.py`, `audio_diagnose.py` — Windows WASAPI process loopback audio acquisition (in-memory only)
- `supervised_acquisition.py`, `approximate_acquisition.py`, `profile_integrity.py` — Complete-song boundary capture and integrity checks
- `feature_recorder.py`, `rich_feature_recorder.py`, `rhythm_analyzer.py` — Audio feature extraction and optional ML beat tracking
- `approximate_alignment.py`, `fast_content_sync.py`, `live_content_sync.py`, `live_content_sync_mock.py` — Acoustic fingerprinting and live clock alignment
- `automatic_generation.py`, `approximate_generation.py`, `approximate_replay.py`, `provisional_playback.py`, `timing_diagnostics.py` — Background Maestro generation, provisional caching, and live hot-swapping

### Hardware Adapters & Discovery
- `unified.py` — Unified async lighting controller and mock adapter (`MockUnifiedLight`)
- `hardware_discovery.py` — Centralized BLE/LAN fixture discovery, env-var pinning, controller factory, and discovery CLI
- `hardware_lock.py` — Shared Windows named mutex for exclusive physical hardware ownership
- `h6076_ble.py` — Govee H6076 Floor Lamp BLE driver (7-segment)
- `govee_lan.py` — Govee LAN UDP driver (`4001`/`4003`)
- `govee_ble.py` — Govee H617A LED Strip BLE driver (15-segment)
- `zengge_ble.py` — ZENGGE Sunset Projector BLE driver (`LEDnetWF`)

### 3D Bedroom Simulator
- `concert_simulator.py` — Local HTTP/SSE backend bridging Live RoomSync Desktop state and Maestro V6 previews
- `simulator_web/` — WebGL2 virtual room (`index.html`, `app.js`, `renderer.js`, `audio_preview.js`, `styles.css`)
