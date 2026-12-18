# RoomSync Web Instrument

React 19 + TypeScript + Vite control console for RoomSync Desktop. It connects to the loopback State API (`127.0.0.1:8765`) in live mode and includes a self-contained offline Demo mode (`?demo`) that runs without hardware or a backend process.

## Features

- **Reactive WebGL Atmosphere** — Live shader background responding to reported fixture colors, BPM, and musical energy, with automatic static fallback and full `prefers-reduced-motion` / `?reduceMotion` support.
- **Mode & Policy Controls** — Switch between Concert and Album Art modes, toggle Chill policy, control global lighting power, and toggle automatic Maestro generation.
- **Master Dimmer & Fixture Controls** — Precision rotary master brightness dial, per-fixture brightness limits, mute/rename controls, and connect/disconnect controls with coalesced command queues and authoritative receipts.
- **Interactive Score Scrubber** — Visualizes active concert sections and cue energy along the song timeline.
- **Offline Demo Mode** — Open `/?demo` to explore the console with simulated playback and zero network calls.

## Development Commands

```powershell
pnpm install --frozen-lockfile

# Development server (proxies /api/v1/* to http://127.0.0.1:8765)
pnpm run dev

# Strict TypeScript check
pnpm exec tsc --noEmit --noUnusedLocals --noUnusedParameters

# Unit test suite (68 tests)
pnpm test

# Production build (outputs dist/ served by roomsync.desktop)
pnpm run build
```

## Bundled Fonts

Default typography uses locally hosted **Barlow**, **Instrument Sans**, and **IBM Plex Mono** (`public/fonts/type-study/`), with their respective SIL Open Font License notices included alongside the font files.
