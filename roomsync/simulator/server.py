"""
roomsync.simulator.server
~~~~~~~~~~~~~~~~~~~~~~~~~~
Real-time Bedroom Concert Simulator Server & Live RoomSync App Mirror.

Two seamlessly integrated capabilities in one photorealistic 3D bedroom:
  1. **Live Room Mirror (default)**: Connects to your running RoomSync Desktop /
     Autopilot instance (`GET /api/v1/state`, default `http://127.0.0.1:8765`) at
     30 Hz and mirrors every live H6076 (7-seg), H617A (15-seg), and ZENGGE
     (full-spectrum RGB) lighting command, power/brightness/chill/color-lock state,
     and live Cider album artwork onto the virtual bedroom while you listen to
     music normally — no physical lights required.
  2. **Maestro Concert Preview**: Runs RoomSync's actual `ChoreographyPlayer`
     and `UnifiedLightingController` with Maestro — automatically syncing to
     Cider's live playback clock whenever a matching song is playing, or running
     interactively in Sandbox mode.

Run standalone (auto-connects to running RoomSync Desktop + Cider):
  python -m roomsync.simulator.server --port 8766

Or launch directly alongside the normal RoomSync Desktop app:
  python -m roomsync.desktop.app --dry-run --simulator
"""

from __future__ import annotations

import argparse
import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import http.client
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
from pathlib import Path
import queue
import re
import socket
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse
import urllib.request
import webbrowser

import numpy as np

from roomsync.engine.ambient import AmbientScene, FALLBACK, PaletteLoader
from roomsync.engine.choreography import ChoreographyPlayer, TimelineClock
from roomsync.audio.cider import CiderClient
from roomsync.maestro import (
    DressRehearsalCritic,
    MaestroConfig,
    MaestroConcertGenerator,
    MusicalScoreAnalyzer,
)
from roomsync.audio.feature_recorder import SongFeatureProfile
from roomsync.audio.rhythm_analyzer import RhythmProfile
from roomsync.audio.rich_feature_recorder import RichFeatureProfile
from roomsync.engine.show_model import ChoreographyTimeline, sanitize_filename
from roomsync.hardware.unified import UnifiedLightingController

logger = logging.getLogger(__name__)

PKG_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = Path(__file__).resolve().parent / "web"


def _empty_engine_frame(section_label: str = "Standby", cue_label: str = "—") -> Dict[str, Any]:
    return {
        "h6076": {
            "color": [0, 0, 0],
            "brightness": 0,
            "segments": [[0, 0, 0] for _ in range(7)],
            "send_count": 0,
            "mask_updates": 0,
        },
        "h617a": {
            "color": [0, 0, 0],
            "brightness": 0,
            "segments": [[0, 0, 0] for _ in range(15)],
            "send_count": 0,
            "mask_updates": 0,
        },
        "zengge": {"color": [0, 0, 0], "brightness": 0, "segments": [[0, 0, 0]], "send_count": 0, "mask_updates": 0},
        "telemetry": {
            "active_section": section_label,
            "active_cue_label": cue_label,
            "is_transitioning": False,
            "is_effect_active": False,
            "active_effect_type": "",
            "active_effect_label": "",
            "cues_executed": 0,
            "frames_dispatched": 0,
            "total_packets": 0,
        },
    }


# ---------------------------------------------------------------------------
# Instrumented Virtual Hardware Adapter (Exact UnifiedLight Contract)
# ---------------------------------------------------------------------------


class SimulatorLightAdapter:
    """
    Virtual lighting fixture implementing RoomSync's `UnifiedLight` protocol
    for real `UnifiedLightingController` + `ChoreographyPlayer` execution.

    Faithfully tracks per-segment RGB state:
      - h6076 : 7 addressable vertical segments (bits 0..6, mask 0x007F)
      - h617a : 15 addressable horizontal segments (bits 0..14, mask 0x7FFF)
      - zengge: full-spectrum [0, 255] RGB sunset projector
    """

    def __init__(
        self,
        device_key: str,
        name: str,
        short_name: str,
        transport: str,
        segment_count: int = 1,
        segment_control_enabled: bool = False,
    ) -> None:
        self.device_key = device_key
        self.name = name
        self.short_name = short_name
        self.transport = transport
        self.device_id = f"SIM-{device_key.upper()}"
        self.segment_count = max(1, int(segment_count))
        self.segment_control_enabled = bool(segment_control_enabled)
        self.is_connected = False
        self.is_powered_on = True

        # Live photometric state (`segments` is a dict matching H617ABleLight!)
        self.color: List[int] = [0, 0, 0]
        self.segments: Dict[int, Tuple[int, int, int]] = {i: (0, 0, 0) for i in range(self.segment_count)}
        self.brightness: int = 0

        # Telemetry counters
        self.send_count: int = 0
        self.color_updates: int = 0
        self.mask_updates: int = 0
        self.brightness_updates: int = 0
        self._lock = threading.Lock()

    async def connect(self) -> float:
        self.is_connected = True
        return 0.5

    async def disconnect(self) -> float:
        self.is_connected = False
        return 0.2

    async def power_on(self) -> float:
        self.is_powered_on = True
        return 0.3

    async def power_off(self) -> float:
        self.is_powered_on = False
        with self._lock:
            self.brightness = 0
            self.color = [0, 0, 0]
            self.segments = {i: (0, 0, 0) for i in range(self.segment_count)}
        return 0.3

    async def set_color(self, r: int, g: int, b: int) -> float:
        rgb = (
            max(0, min(255, int(r))),
            max(0, min(255, int(g))),
            max(0, min(255, int(b))),
        )
        with self._lock:
            self.color = [rgb[0], rgb[1], rgb[2]]
            self.segments = {i: rgb for i in range(self.segment_count)}
            self.send_count += 1
            self.color_updates += 1
        return 1.2

    async def set_color_mask(self, r: int, g: int, b: int, mask: int) -> float:
        rgb = (
            max(0, min(255, int(r))),
            max(0, min(255, int(g))),
            max(0, min(255, int(b))),
        )
        m = int(mask)
        with self._lock:
            for idx in range(self.segment_count):
                if m & (1 << idx):
                    self.segments[idx] = rgb
            n = self.segment_count
            self.color = [
                int(round(sum(self.segments[i][0] for i in range(n)) / n)),
                int(round(sum(self.segments[i][1] for i in range(n)) / n)),
                int(round(sum(self.segments[i][2] for i in range(n)) / n)),
            ]
            self.send_count += 1
            self.mask_updates += 1
        return 1.4

    async def set_brightness(self, level: int) -> float:
        lvl = max(0, min(100, int(level)))
        with self._lock:
            self.brightness = lvl
            self.send_count += 1
            self.brightness_updates += 1
        return 0.9

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "color": list(self.color),
                "brightness": self.brightness,
                "segments": [list(self.segments[i]) for i in range(self.segment_count)],
                "send_count": self.send_count,
                "mask_updates": self.mask_updates,
            }


# ---------------------------------------------------------------------------
# Synchronized Master Simulation Clock
# ---------------------------------------------------------------------------


class MasterSimClock(TimelineClock):
    """
    Thread-safe playback clock for the simulated Maestro show.
    """

    def __init__(self, duration_s: float = 180.0) -> None:
        self._lock = threading.Lock()
        self.duration_s = max(1.0, float(duration_s))
        self._anchor_track_s = 0.0
        self._anchor_wall_s = time.monotonic()
        self._paused = True
        self._speed = 1.0
        self._seek_generation = 0
        self._scrub_step_active = False

    def current_time(self) -> float:
        with self._lock:
            return self._current_unlocked()

    def _current_unlocked(self) -> float:
        if self._paused:
            return self._anchor_track_s
        elapsed = (time.monotonic() - self._anchor_wall_s) * self._speed
        t = self._anchor_track_s + elapsed
        if t >= self.duration_s:
            self._anchor_track_s = self.duration_s
            self._anchor_wall_s = time.monotonic()
            self._paused = True
            return self.duration_s
        return max(0.0, t)

    def is_paused(self) -> bool:
        with self._lock:
            self._current_unlocked()
            return False if self._scrub_step_active else self._paused

    def is_actually_paused(self) -> bool:
        with self._lock:
            self._current_unlocked()
            return self._paused

    def set_scrub_step(self, active: bool) -> None:
        with self._lock:
            self._scrub_step_active = bool(active)

    @property
    def speed(self) -> float:
        with self._lock:
            return self._speed

    def play(self) -> float:
        with self._lock:
            cur = self._current_unlocked()
            if cur >= self.duration_s - 0.05:
                cur = 0.0
                self._seek_generation += 1
            self._anchor_track_s = cur
            self._anchor_wall_s = time.monotonic()
            self._paused = False
            return cur

    def pause(self) -> float:
        with self._lock:
            cur = self._current_unlocked()
            self._anchor_track_s = cur
            self._anchor_wall_s = time.monotonic()
            self._paused = True
            return cur

    def seek(self, time_s: float) -> float:
        with self._lock:
            clamped = max(0.0, min(self.duration_s, float(time_s)))
            self._anchor_track_s = clamped
            self._anchor_wall_s = time.monotonic()
            self._seek_generation += 1
            return clamped

    def sync_external_time(self, time_s: float, playing: bool) -> float:
        """Align to an external browser <audio> element clock without jitter."""
        with self._lock:
            cur = self._current_unlocked()
            target = max(0.0, min(self.duration_s, float(time_s)))
            if abs(target - cur) > 0.06 or (not playing and not self._paused) or (playing and self._paused):
                self._anchor_track_s = target
                self._anchor_wall_s = time.monotonic()
                self._paused = not playing
                if abs(target - cur) > 0.25:
                    self._seek_generation += 1
            return target

    def set_speed(self, speed: float) -> float:
        with self._lock:
            cur = self._current_unlocked()
            self._anchor_track_s = cur
            self._anchor_wall_s = time.monotonic()
            self._speed = max(0.25, min(3.0, float(speed)))
            return self._speed

    def reset_duration(self, duration_s: float) -> None:
        with self._lock:
            self.duration_s = max(1.0, float(duration_s))
            self._anchor_track_s = 0.0
            self._anchor_wall_s = time.monotonic()
            self._paused = True
            self._seek_generation += 1

    def seek_generation(self) -> int:
        with self._lock:
            return self._seek_generation


# ---------------------------------------------------------------------------
# Song Catalog Discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SongCatalogEntry:
    song_id: str
    title: str
    artist: str
    duration_s: float
    feature_path: Optional[Path]
    rich_path: Optional[Path]
    rhythm_path: Optional[Path]
    markers_path: Optional[Path]
    has_rich: bool
    has_rhythm: bool
    pair_path: Optional[Path] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "song_id": self.song_id,
            "title": self.title,
            "artist": self.artist,
            "duration_s": round(self.duration_s, 2),
            "has_rich": self.has_rich,
            "has_rhythm": self.has_rhythm,
            "has_markers": self.markers_path is not None,
            "source": "learned" if self.pair_path is not None else "features",
        }


def _resolve_simulator_pairs_dirs(root: Path = REPO_ROOT) -> List[Path]:
    dirs: List[Path] = [Path.home() / ".roomsync" / "simulator-pairs"]
    local = root / "experimental_cache" / "simulator-pairs"
    if local.is_dir():
        dirs.append(local)
    return dirs


def discover_song_catalog(
    root: Path = REPO_ROOT,
    extra_pairs_dirs: Optional[List[Path]] = None,
) -> List[SongCatalogEntry]:
    """
    Discover bundled sample profiles, optional local `features/`, and learned Maestro shows in `simulator-pairs/`.
    """
    samples_dir = PKG_ROOT / "samples"
    feat_dir = root / "features"
    rich_dir = root / "features_rich"
    rhythm_dir = root / "features_rhythm"

    # Bundled synthetic sample song first; additional user profiles are discovered below.
    canonical_specs = [
        (
            "afterglow",
            samples_dir / "profile.json",
            samples_dir / "rich_profile.json",
            samples_dir / "rhythm_profile.json",
            None,
        ),
    ]

    entries: List[SongCatalogEntry] = []
    seen_paths: set[Path] = set()

    for sid, fp, rp, rhp, mp in canonical_specs:
        if not fp.is_file():
            continue
        seen_paths.add(fp.resolve())
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        entries.append(
            SongCatalogEntry(
                song_id=sid,
                title=str(raw.get("title") or sid.title()),
                artist=str(raw.get("artist") or "Unknown"),
                duration_s=float(raw.get("duration_s") or 0.0),
                feature_path=fp,
                rich_path=rp if (rp and rp.is_file()) else None,
                rhythm_path=rhp if (rhp and rhp.is_file()) else None,
                markers_path=mp if (mp and mp.is_file()) else None,
                has_rich=bool(rp and rp.is_file()),
                has_rhythm=bool(rhp and rhp.is_file()),
            )
        )

    # Discover any additional full-length (> 30s) profiles in features/
    if feat_dir.is_dir():
        for fp in sorted(feat_dir.glob("*.json")):
            if fp.resolve() in seen_paths:
                continue
            try:
                raw = json.loads(fp.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    continue
                dur = float(raw.get("duration_s") or 0.0)
                if dur < 30.0:
                    continue
                title = str(raw.get("title") or fp.stem)
                artist = str(raw.get("artist") or "Unknown")
                # Skip duplicate title/artist already registered
                if any(e.title.lower() == title.lower() and e.artist.lower() == artist.lower() for e in entries):
                    continue
                rp = rich_dir / fp.name
                rhp = rhythm_dir / fp.name
                entries.append(
                    SongCatalogEntry(
                        song_id=fp.stem.lower(),
                        title=title,
                        artist=artist,
                        duration_s=dur,
                        feature_path=fp,
                        rich_path=rp if rp.is_file() else None,
                        rhythm_path=rhp if rhp.is_file() else None,
                        markers_path=None,
                        has_rich=rp.is_file(),
                        has_rhythm=rhp.is_file(),
                    )
                )
            except Exception:
                continue

    # Include derived shows learned by Autopilot.
    pair_dirs = list(extra_pairs_dirs) if extra_pairs_dirs is not None else _resolve_simulator_pairs_dirs(root)
    pair_files: List[Path] = []
    for pdir in pair_dirs:
        if pdir.is_dir():
            pair_files.extend(pdir.glob("*.json"))
    pair_files.sort(key=lambda p: p.stat().st_mtime if p.is_file() else 0.0, reverse=True)
    for pp in pair_files:
        try:
            if pp.stat().st_size > 16 * 1024 * 1024:
                continue
            raw = json.loads(pp.read_text(encoding="utf-8"))
            if raw.get("schema") != "roomsync-simulator-pair-v1":
                continue
            ident = raw.get("identity") or {}
            title = str(ident.get("title") or "").strip()
            artist = str(ident.get("artist") or "Unknown").strip()
            dur = float(raw.get("duration_s") or 0.0)
            if not title or dur < 5.0:
                continue
            if any(
                _norm_match_text(e.title) == _norm_match_text(title)
                and _norm_match_text(e.artist) == _norm_match_text(artist)
                for e in entries
            ):
                continue
            entries.append(
                SongCatalogEntry(
                    song_id=f"learned_{pp.stem[:16]}",
                    title=title,
                    artist=artist,
                    duration_s=dur,
                    feature_path=None,
                    rich_path=None,
                    rhythm_path=None,
                    markers_path=None,
                    has_rich=True,
                    has_rhythm=raw.get("tempo_source") == "ml_rhythm",
                    pair_path=pp,
                )
            )
        except Exception:
            continue

    return entries


# ---------------------------------------------------------------------------
# Dual-Engine Live Playback Harness (Actual ChoreographyPlayer x 2)
# ---------------------------------------------------------------------------


class _EngineRig:
    """Encapsulates one live `UnifiedLightingController` + `ChoreographyPlayer`."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.h6076 = SimulatorLightAdapter(
            "h6076",
            "Govee H6076 Floor Lamp",
            "H6076",
            "SIM-LAN",
            segment_count=7,
            segment_control_enabled=True,
        )
        self.h617a = SimulatorLightAdapter(
            "h617a",
            "Govee H617A LED Strip",
            "H617A",
            "SIM-BLE",
            segment_count=15,
            segment_control_enabled=True,
        )
        self.zengge = SimulatorLightAdapter(
            "zengge",
            "ZENGGE Sunset Projector",
            "ZENGGE",
            "SIM-BLE",
            segment_count=1,
            segment_control_enabled=False,
        )
        self.controller = UnifiedLightingController([self.h6076, self.h617a, self.zengge])
        self.timeline: Optional[ChoreographyTimeline] = None
        self.player: Optional[ChoreographyPlayer] = None
        self.scorecard: Optional[Dict[str, Any]] = None
        self.meta_summary: Dict[str, Any] = {}

    async def connect(self) -> None:
        await self.controller.connect_all()

    def attach_timeline(self, timeline: ChoreographyTimeline, clock: MasterSimClock) -> None:
        self.timeline = timeline
        # Reset fixture adapters cleanly
        for dev in (self.h6076, self.h617a, self.zengge):
            dev.send_count = 0
            dev.color_updates = 0
            dev.mask_updates = 0
            dev.brightness_updates = 0
        self.player = ChoreographyPlayer(
            timeline=timeline,
            controller=self.controller,
            clock=clock,
            transition_hz=8.0,  # Smooth responsive simulation while obeying spatial.py's 4 Hz H617A cadence!
            enable_brightness=True,
        )
        self.player._running = True

    async def step_at(self, t: float) -> None:
        if self.player is not None:
            await self.player.step(t)

    def frame_snapshot(self) -> Dict[str, Any]:
        tel = self.player.telemetry if self.player else None
        active_fx_label = ""
        if self.player and self.player._active_effects:
            effs = self.player._active_effects
            first_eff = next(iter(effs.values())) if isinstance(effs, dict) else effs[0]
            active_fx_label = getattr(first_eff, "label", "") or ""
        return {
            "h6076": self.h6076.snapshot(),
            "h617a": self.h617a.snapshot(),
            "zengge": self.zengge.snapshot(),
            "telemetry": {
                "active_section": tel.active_section if tel else "",
                "active_cue_label": tel.active_cue_label if tel else "",
                "is_transitioning": bool(tel.is_transitioning) if tel else False,
                "is_effect_active": bool(tel.is_effect_active) if tel else False,
                "active_effect_type": (tel.active_effect_type if tel else "") or "",
                "active_effect_label": active_fx_label,
                "cues_executed": int(tel.cues_executed) if tel else 0,
                "frames_dispatched": int(tel.frames_dispatched) if tel else 0,
                "total_packets": self.h6076.send_count + self.h617a.send_count + self.zengge.send_count,
            },
        }


# ---------------------------------------------------------------------------
# Live RoomSync App Mirror, Cider Sync & Same-Origin Album Artwork Proxy
# ---------------------------------------------------------------------------


def _norm_match_text(text: Optional[str]) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", str(text).lower())
    return re.sub(r"[^a-z0-9]+", "", cleaned)


def match_catalog_song(
    catalog: List[SongCatalogEntry],
    artist: Optional[str],
    title: Optional[str],
) -> Optional[str]:
    """Match live Cider/RoomSync (artist, title) against local feature profiles."""
    nt = _norm_match_text(title)
    na = _norm_match_text(artist)
    if not nt:
        return None
    title_matches: List[SongCatalogEntry] = []
    for entry in catalog:
        et = _norm_match_text(entry.title)
        ea = _norm_match_text(entry.artist)
        if et == nt:
            if na and ea and (ea == na or ea in na or na in ea):
                return entry.song_id
            title_matches.append(entry)
    if len(title_matches) == 1:
        return title_matches[0].song_id
    return None


def _clamp_rgb_list(rgb: Any, fallback: Tuple[int, int, int] = (0, 0, 0)) -> List[int]:
    if isinstance(rgb, (list, tuple)) and len(rgb) >= 3:
        try:
            return [
                max(0, min(255, int(rgb[0]))),
                max(0, min(255, int(rgb[1]))),
                max(0, min(255, int(rgb[2]))),
            ]
        except (TypeError, ValueError):
            pass
    return [fallback[0], fallback[1], fallback[2]]


def _build_fixture_frame_from_state(
    fx: Optional[Dict[str, Any]],
    segment_count: int,
    power_enabled: bool,
) -> Dict[str, Any]:
    if not power_enabled or not fx:
        return {
            "color": [0, 0, 0],
            "brightness": 0,
            "segments": [[0, 0, 0] for _ in range(segment_count)],
            "connected": False if (fx and fx.get("connected") is False) else True,
            "virtual": False,
            "send_count": 0,
            "mask_updates": 0,
        }
    is_connected = fx.get("connected") is not False
    use_virtual = not is_connected
    if use_virtual:
        # Hybrid mode: physical fixture isn't present right now, so mirror its
        # policy-scaled virtual scene if Autopilot published one (stay dark if none).
        v_col = fx.get("virtual_color")
        v_bri = fx.get("virtual_brightness")
        v_segs = fx.get("virtual_segment_colors")
        if v_col is None and v_segs is None:
            return {
                "color": [0, 0, 0],
                "brightness": 0,
                "segments": [[0, 0, 0] for _ in range(segment_count)],
                "connected": False,
                "virtual": False,
                "send_count": 0,
                "mask_updates": 0,
            }
        bri = max(0, min(100, int(v_bri))) if isinstance(v_bri, (int, float)) else 0
        base_col = _clamp_rgb_list(v_col, (0, 0, 0))
        raw_segs = v_segs
    else:
        bri_raw = fx.get("brightness")
        if bri_raw is None:
            bri_raw = fx.get("virtual_brightness")
        bri = max(0, min(100, int(bri_raw))) if isinstance(bri_raw, (int, float)) else 0
        raw_col = fx.get("color") if fx.get("color") is not None else fx.get("virtual_color")
        base_col = _clamp_rgb_list(raw_col, (0, 0, 0))
        raw_segs = fx.get("segment_colors")
        if not (isinstance(raw_segs, list) and any(s is not None for s in raw_segs)):
            raw_segs = fx.get("virtual_segment_colors")

    segs: List[List[int]] = []
    if isinstance(raw_segs, list) and len(raw_segs) > 0:
        for i in range(segment_count):
            src = raw_segs[i] if i < len(raw_segs) else None
            segs.append(_clamp_rgb_list(src, tuple(base_col)) if src is not None else list(base_col))
        if base_col == [0, 0, 0] and any(s != [0, 0, 0] for s in segs):
            base_col = [
                int(round(sum(s[0] for s in segs) / segment_count)),
                int(round(sum(s[1] for s in segs) / segment_count)),
                int(round(sum(s[2] for s in segs) / segment_count)),
            ]
    else:
        segs = [list(base_col) for _ in range(segment_count)]
    return {
        "color": base_col,
        "brightness": bri,
        "segments": segs,
        "connected": is_connected,
        "virtual": use_virtual,
        "trim": int(fx.get("trim", 100)),
        "color_lock": fx.get("color_lock"),
        "send_count": 0,
        "mask_updates": 0,
    }


class ArtworkProxyCache:
    """Bounded async same-origin cache for live Cider / RoomSync album art."""

    def __init__(self, max_entries: int = 16) -> None:
        self._max_entries = max(4, int(max_entries))
        self._lock = threading.Lock()
        self._items: "OrderedDict[str, Tuple[bytes, str]]" = OrderedDict()
        self._inflight: set[str] = set()

    @staticmethod
    def key_for_url(url: Optional[str]) -> str:
        if not url or not isinstance(url, str):
            return ""
        u = url.strip()
        if not (u.startswith("http://") or u.startswith("https://")):
            return ""
        return hashlib.sha1(u.encode("utf-8")).hexdigest()[:12]

    def ensure_cached(self, url: Optional[str]) -> str:
        key = self.key_for_url(url)
        if not key or not url:
            return ""
        with self._lock:
            if key in self._items:
                self._items.move_to_end(key)
                return key
            if key in self._inflight:
                return key
            self._inflight.add(key)

        def _fetch() -> None:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "RoomSync/1.0"})
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    if resp.status == 200:
                        data = resp.read(4 * 1024 * 1024)
                        ctype = resp.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
                        if data and ctype.startswith("image/"):
                            with self._lock:
                                self._items[key] = (data, ctype)
                                self._items.move_to_end(key)
                                while len(self._items) > self._max_entries:
                                    self._items.popitem(last=False)
            except Exception as exc:
                logger.debug("Simulator artwork fetch failed for %s: %s", url, exc)
            finally:
                with self._lock:
                    self._inflight.discard(key)

        threading.Thread(target=_fetch, name="sim-art-fetch", daemon=True).start()
        return key

    def get(self, key: str) -> Optional[Tuple[bytes, str]]:
        with self._lock:
            item = self._items.get(key)
            if item is not None:
                self._items.move_to_end(key)
            return item


class LiveAppMirror:
    """
    Real-time bridge to a running RoomSync Desktop / Autopilot instance
    (`GET /api/v1/state`) with automatic fallback to direct `CiderClient`.
    """

    def __init__(
        self,
        catalog: List[SongCatalogEntry],
        app_url: Optional[str] = "http://127.0.0.1:8765",
        enable_cider_fallback: bool = True,
    ) -> None:
        self.catalog = catalog
        self.app_url = (app_url or "").strip().rstrip("/") or None
        self.enable_cider_fallback = bool(enable_cider_fallback)
        self.artwork_cache = ArtworkProxyCache()

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._cider: Optional[CiderClient] = None
        self._ambient: Optional[AmbientScene] = None
        self._palette_loader: Optional[PaletteLoader] = None
        self._last_art_sig: Optional[Tuple[str, str]] = None
        self._live_state: Dict[str, Any] = self._empty_state()

    def _empty_state(self) -> Dict[str, Any]:
        return {
            "source": "offline",
            "app_url": self.app_url or "",
            "lighting_mode": "disconnected",
            "mode_label": "Waiting for RoomSync App / Cider…",
            "power_enabled": True,
            "master_brightness": 100,
            "chill": False,
            "selected_mode": "concert",
            "show_selected": None,
            "show_revision": None,
            "show_active": False,
            "generation": {
                "enabled": False,
                "state": None,
                "stage": None,
                "active_title": None,
                "last_outcome": None,
            },
            "playback": {
                "title": None,
                "artist": None,
                "state": "unavailable",
                "position_s": 0.0,
                "duration_s": 0.0,
                "clock_source": None,
                "artwork_url": None,
                "artwork_key": "",
                "matched_song_id": None,
                "_anchor_mono": 0.0,
            },
            "h6076": _build_fixture_frame_from_state(None, 7, False),
            "h617a": _build_fixture_frame_from_state(None, 15, False),
            "zengge": _build_fixture_frame_from_state(None, 1, False),
            "telemetry": {
                "active_section": "Waiting for RoomSync App",
                "active_cue_label": "Run RoomSync Desktop (--dry-run) or play music in Cider",
                "is_transitioning": False,
                "is_effect_active": False,
                "active_effect_type": "",
                "active_effect_label": "",
                "cues_executed": 0,
                "frames_dispatched": 0,
                "total_packets": 0,
            },
            "sections": [],
            "events": [],
            "revision": 0,
        }

    def set_app_url(self, app_url: Optional[str]) -> None:
        with self._lock:
            self.app_url = (app_url or "").strip().rstrip("/") or None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._poll_loop, name="sim-live-mirror", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.5)

    def _poll_loop(self) -> None:
        conn: Optional[http.client.HTTPConnection] = None
        conn_target: Tuple[str, int] = ("", 0)
        next_app_probe = 0.0
        next_cider_poll = 0.0

        try:
            while not self._stop.is_set():
                now = time.perf_counter()
                url = self.app_url
                app_ok = False

                if url and now >= next_app_probe:
                    parsed = urlparse(url)
                    host = parsed.hostname or "127.0.0.1"
                    port = parsed.port or (443 if parsed.scheme == "https" else 80)
                    try:
                        if conn is None or conn_target != (host, port):
                            if conn is not None:
                                try:
                                    conn.close()
                                except Exception:
                                    pass
                            conn = http.client.HTTPConnection(host, port, timeout=0.35)
                            conn_target = (host, port)
                        conn.request(
                            "GET", "/api/v1/state", headers={"Host": f"{host}:{port}", "Accept": "application/json"}
                        )
                        resp = conn.getresponse()
                        body = resp.read()
                        if resp.status == 200 and body:
                            snap = json.loads(body.decode("utf-8"))
                            if isinstance(snap, dict) and "schema_version" in snap:
                                self.ingest_app_state(snap)
                                app_ok = True
                    except Exception:
                        if conn is not None:
                            try:
                                conn.close()
                            except Exception:
                                pass
                            conn = None
                        next_app_probe = now + 1.0

                if app_ok:
                    time.sleep(0.033)  # ~30 Hz live mirror of RoomSync Desktop / Autopilot!
                    continue

                # RoomSync Desktop app not running — fall back to direct Cider polling!
                if self.enable_cider_fallback and now >= next_cider_poll:
                    next_cider_poll = now + 0.25
                    try:
                        if self._cider is None:
                            self._cider = CiderClient(timeout=0.5)
                        track = self._cider.get_playback()
                        if track is not None and track.title:
                            self.ingest_cider_track(track)
                        else:
                            self._mark_offline()
                    except Exception:
                        self._mark_offline()
                elif not self.enable_cider_fallback:
                    self._mark_offline()

                time.sleep(0.05)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _mark_offline(self) -> None:
        with self._lock:
            if self._live_state.get("source") != "offline":
                self._live_state = self._empty_state()

    def ingest_app_state(self, snap: Dict[str, Any]) -> None:
        """Ingest one RoomSync Desktop / Autopilot `StateAPI` JSON snapshot."""
        control = snap.get("control") or {}
        playback = snap.get("playback") or {}
        lighting = snap.get("lighting") or {}
        show = snap.get("show") or {}
        gen = snap.get("generation") or {}
        session = snap.get("session") or {}

        power_enabled = bool((control.get("power") or {}).get("enabled", True))
        master_bri = int(control.get("master_brightness", 100))
        chill = bool(control.get("chill", False))
        selected_mode = str(control.get("selected_mode", "concert"))
        lighting_mode = str(lighting.get("mode", "disconnected"))

        fx_by_id: Dict[str, Dict[str, Any]] = {}
        for fx in lighting.get("fixtures") or []:
            if isinstance(fx, dict) and fx.get("id"):
                fx_by_id[str(fx["id"]).lower()] = fx

        h6076 = _build_fixture_frame_from_state(fx_by_id.get("h6076"), 7, power_enabled)
        h617a = _build_fixture_frame_from_state(fx_by_id.get("h617a"), 15, power_enabled)
        zengge = _build_fixture_frame_from_state(fx_by_id.get("zengge"), 1, power_enabled)

        title = playback.get("title")
        artist = playback.get("artist")
        pb_state = str(playback.get("state") or "unavailable")
        pos_s = float(playback.get("position_s") or 0.0)
        dur_s = float(playback.get("duration_s") or 0.0)
        artwork_url = playback.get("artwork_url")
        art_key = self.artwork_cache.ensure_cached(artwork_url)
        matched_song_id = match_catalog_song(self.catalog, artist, title)

        show_rev = show.get("revision")
        show_active = bool(show.get("active"))
        show_selected = show.get("selected")
        sections = show.get("sections") or []
        events = show.get("events") or []

        # Derive current section & cue from the live RoomSync show timeline
        active_sec = ""
        active_cue = ""
        for sec in sections:
            st = float(sec.get("start_s", 0.0))
            en = float(sec.get("end_s", 0.0))
            if st <= pos_s <= en:
                active_sec = str(sec.get("name") or "")
                break
        for ev in events:
            et = float(ev.get("time_s", 0.0))
            if et <= pos_s + 0.05:
                active_cue = str(ev.get("label") or "")
            else:
                break

        # Friendly status label for HUD
        if not power_enabled:
            mode_label = "Power Off"
        elif lighting_mode in ("cached-concert", "provisional-concert", "provisional-startup"):
            rev_str = str(show_rev or "")
            if rev_str.startswith("6"):
                mode_label = "Concert · Maestro"
            elif rev_str.startswith("5"):
                mode_label = "Concert · Legacy"
            else:
                mode_label = "Concert Show"
        elif lighting_mode == "album-art-ambient":
            mode_label = "Album-Art Ambient"
        elif lighting_mode == "paused":
            mode_label = "Paused"
        elif lighting_mode == "idle":
            mode_label = "Idle"
        else:
            mode_label = "Waiting for Cider…"

        if not active_sec:
            active_sec = mode_label
        if not active_cue:
            if title and artist:
                active_cue = f"{artist} — {title}"
            else:
                active_cue = "Connected to RoomSync Desktop"

        gen_status = gen.get("status") if isinstance(gen.get("status"), dict) else {}
        active_id = gen_status.get("active_identity") if isinstance(gen_status.get("active_identity"), dict) else {}
        gen_info = {
            "enabled": bool(gen.get("enabled", False)),
            "state": gen_status.get("state"),
            "stage": gen_status.get("generation_stage"),
            "active_title": active_id.get("title"),
            "last_outcome": gen_status.get("last_outcome"),
        }

        dev_info = snap.get("dev") if isinstance(snap.get("dev"), dict) else {}
        dev_virtual_lights = bool(dev_info.get("virtual_lights", False))

        with self._lock:
            self._live_state = {
                "source": "roomsync_app",
                "app_url": self.app_url or "",
                "dev_virtual_lights": dev_virtual_lights,
                "lighting_mode": "power-off" if not power_enabled else lighting_mode,
                "mode_label": mode_label,
                "power_enabled": power_enabled,
                "master_brightness": master_bri,
                "chill": chill,
                "selected_mode": selected_mode,
                "show_selected": show_selected,
                "show_revision": show_rev,
                "show_active": show_active,
                "generation": gen_info,
                "playback": {
                    "title": title,
                    "artist": artist,
                    "state": pb_state,
                    "position_s": round(pos_s, 3),
                    "duration_s": round(dur_s, 3),
                    "clock_source": playback.get("clock_source"),
                    "artwork_url": artwork_url,
                    "artwork_key": art_key,
                    "matched_song_id": matched_song_id,
                    "_anchor_mono": time.perf_counter(),
                },
                "h6076": h6076,
                "h617a": h617a,
                "zengge": zengge,
                "telemetry": {
                    "active_section": active_sec,
                    "active_cue_label": active_cue,
                    "is_transitioning": False,
                    "is_effect_active": False,
                    "active_effect_type": "",
                    "active_effect_label": "",
                    "cues_executed": len(events),
                    "frames_dispatched": int(session.get("revision") or 0),
                    "total_packets": int(session.get("revision") or 0),
                },
                "sections": sections[:64],
                "events": events[:256],
                "revision": int(session.get("revision") or 0),
            }

    def set_dev_virtual_lights(self, enabled: bool) -> Dict[str, Any]:
        """Toggle virtual-lights preview on the connected RoomSync Desktop StateAPI."""
        if not self.app_url:
            raise RuntimeError("RoomSync Desktop app URL is not configured.")
        origin = self.app_url
        boot_req = urllib.request.Request(
            f"{self.app_url}/api/v1/control-session",
            data=b"{}",
            method="POST",
            headers={
                "Origin": origin,
                "Content-Type": "application/json",
                "X-RoomSync-Intent": "set-dev-virtual-lights",
            },
        )
        with urllib.request.urlopen(boot_req, timeout=1.5) as resp:
            boot = json.loads(resp.read().decode("utf-8"))
        session_id = boot.get("session_id")
        token = boot.get("token")
        if not session_id or not token:
            raise RuntimeError("Failed to establish StateAPI control session.")
        body = json.dumps(
            {
                "session_id": session_id,
                "request_id": f"sim-vl-{int(time.time() * 1000)}",
                "intent": "set-dev-virtual-lights",
                "enabled": bool(enabled),
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.app_url}/api/v1/dev/virtual-lights",
            data=body,
            method="POST",
            headers={
                "Origin": origin,
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                "X-RoomSync-Intent": "set-dev-virtual-lights",
            },
        )
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        with self._lock:
            self._live_state["dev_virtual_lights"] = bool(result.get("enabled", enabled))
        return result

    def ingest_cider_track(self, track: Any) -> None:
        """Ingest live Cider track when RoomSync Desktop isn't running."""
        title = getattr(track, "title", None)
        artist = getattr(track, "artist", None)
        pb_state = str(getattr(track, "state", None) or "idle")
        pos_s = float(getattr(track, "current_time_s", None) or 0.0)
        dur_ms = getattr(track, "duration_ms", None)
        dur_s = float(dur_ms) / 1000.0 if dur_ms else 0.0
        artwork_url = track.formatted_artwork_url() if hasattr(track, "formatted_artwork_url") else None
        art_key = self.artwork_cache.ensure_cached(artwork_url)
        matched_song_id = match_catalog_song(self.catalog, artist, title)

        # Render authentic album-art ambient lighting for standalone Cider listening
        if self._ambient is None:
            self._ambient = AmbientScene()
            self._palette_loader = PaletteLoader()
        art_sig = (str(title or ""), str(artwork_url or ""))
        if art_sig != self._last_art_sig and self._palette_loader is not None:
            self._last_art_sig = art_sig
            try:
                self._ambient.palette = self._palette_loader.load(track)
            except Exception:
                self._ambient.palette = FALLBACK

        colors, levels, upper = self._ambient.frame(time.perf_counter(), quiet=(pb_state != "playing"), bright=True)
        h6_low = list(colors.get("h6076", FALLBACK.dominant))
        h6_hi = list(upper)
        h6_segs = [h6_low, h6_low, h6_low, h6_hi, h6_hi, h6_hi, h6_hi]
        h1_col = list(colors.get("h617a", FALLBACK.secondary))
        zg_col = list(colors.get("zengge", FALLBACK.accent))

        with self._lock:
            self._live_state = {
                "source": "cider_direct",
                "app_url": self.app_url or "",
                "lighting_mode": "album-art-ambient" if pb_state == "playing" else "paused",
                "mode_label": "Cider Live · Maestro" if matched_song_id else "Cider Live · Album-Art",
                "power_enabled": True,
                "master_brightness": 100,
                "chill": False,
                "selected_mode": "concert",
                "show_selected": None,
                "show_revision": "6.0" if matched_song_id else None,
                "show_active": bool(matched_song_id),
                "generation": {
                    "enabled": False,
                    "state": None,
                    "stage": None,
                    "active_title": None,
                    "last_outcome": None,
                },
                "playback": {
                    "title": title,
                    "artist": artist,
                    "state": pb_state,
                    "position_s": round(pos_s, 3),
                    "duration_s": round(dur_s, 3),
                    "clock_source": "cider",
                    "artwork_url": artwork_url,
                    "artwork_key": art_key,
                    "matched_song_id": matched_song_id,
                    "_anchor_mono": time.perf_counter(),
                },
                "h6076": {
                    "color": h6_low,
                    "brightness": int(levels.get("h6076", 45)),
                    "segments": h6_segs,
                    "connected": True,
                    "send_count": 0,
                    "mask_updates": 0,
                },
                "h617a": {
                    "color": h1_col,
                    "brightness": int(levels.get("h617a", 45)),
                    "segments": [list(h1_col) for _ in range(15)],
                    "connected": True,
                    "send_count": 0,
                    "mask_updates": 0,
                },
                "zengge": {
                    "color": zg_col,
                    "brightness": int(levels.get("zengge", 45)),
                    "segments": [list(zg_col)],
                    "connected": True,
                    "send_count": 0,
                    "mask_updates": 0,
                },
                "telemetry": {
                    "active_section": "Cider Live Ambient",
                    "active_cue_label": f"{artist or ''} — {title or ''}".strip(" —"),
                    "is_transitioning": False,
                    "is_effect_active": False,
                    "active_effect_type": "",
                    "active_effect_label": "",
                    "cues_executed": 0,
                    "frames_dispatched": 0,
                    "total_packets": 0,
                },
                "sections": [],
                "events": [],
                "revision": int(self._live_state.get("revision", 0)) + 1,
            }

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            snap = dict(self._live_state)
            pb = dict(snap["playback"])
        anchor = float(pb.pop("_anchor_mono", 0.0) or 0.0)
        if pb.get("state") == "playing" and anchor > 0.0:
            dt = max(0.0, min(1.5, time.perf_counter() - anchor))
            dur = float(pb.get("duration_s") or 0.0)
            pos = float(pb.get("position_s") or 0.0) + dt
            pb["position_s"] = round(min(dur, pos) if dur > 0.0 else pos, 3)
        snap["playback"] = pb
        return snap


class DesktopConsoleTailer:
    """Tails ~/.roomsync/desktop.log and translates raw lines into structured, human-friendly events."""

    _TS_PREFIX = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\]\s*(.*)$")
    _SESSION_RE = re.compile(r"^---\s*RoomSync Desktop session started\s*\(([^)]+)\)\s*---$")
    _BLE_FOUND_RE = re.compile(r"^\*\s*Found\s+(.+?):\s*(.+)$")
    _BLE_ADDR_RE = re.compile(r"^\*\s*(.+?):\s*Using address\s*(\[[^\]]+\])$")
    _CACHE_RE = re.compile(r"^Provisional cache:\s*(\d+)\s*recordings ready;\s*(\d+)\s*rejected\.$")
    _CLOCK_KEPT_RE = re.compile(r"^Kept live effects during clock change\s*\(([^)]+)\)\.?$")
    _DISCARD_STALE_RE = re.compile(r"^Error updating .+?: Discarded command from previous playback state\.$")

    def __init__(self, log_path: Optional[Path] = None, max_entries: int = 240) -> None:
        self.log_path = Path(log_path) if log_path is not None else (Path.home() / ".roomsync" / "desktop.log")
        self.max_entries = max(32, int(max_entries))
        self._lock = threading.Lock()
        self._entries: List[Dict[str, Any]] = []
        self._seq: int = 0
        self._file_offset: int = 0
        self._last_poll: float = 0.0
        self._cleared_seq: int = 0
        self._in_troubleshoot_block: bool = False
        self._bootstrap()

    @property
    def seq(self) -> int:
        return self._seq

    def _bootstrap(self) -> None:
        if not self.log_path.is_file():
            return
        try:
            raw_bytes = self.log_path.read_bytes()
            self._file_offset = len(raw_bytes)
            text = raw_bytes.decode("utf-8", errors="replace")
            lines = text.splitlines()
            # Start from the latest Desktop session header (or last 80 lines if none).
            start_idx = 0
            for idx in range(len(lines) - 1, -1, -1):
                if lines[idx].strip().startswith("--- RoomSync Desktop session started"):
                    start_idx = idx
                    break
            else:
                start_idx = max(0, len(lines) - 80)
            for ln in lines[start_idx:]:
                self._ingest_line(ln)
        except OSError:
            pass

    def poll(self, force: bool = False) -> bool:
        now = time.perf_counter()
        if not force and (now - self._last_poll) < 0.25:
            return False
        self._last_poll = now
        if not self.log_path.is_file():
            return False
        changed = False
        try:
            size = self.log_path.stat().st_size
            with self._lock:
                if size < self._file_offset:
                    self._file_offset = 0
                if size == self._file_offset:
                    return False
                with self.log_path.open("rb") as fh:
                    fh.seek(self._file_offset)
                    chunk = fh.read(min(size - self._file_offset, 256 * 1024))
                    self._file_offset += len(chunk)
            text = chunk.decode("utf-8", errors="replace")
            for ln in text.splitlines():
                if self._ingest_line(ln):
                    changed = True
        except OSError:
            pass
        return changed

    @classmethod
    def parse_line(cls, raw_line: str) -> Optional[Dict[str, Any]]:
        line = raw_line.strip()
        if not line:
            return None
        # Skip indented troubleshooting bullet lines after a BLE failure
        if line in ("Troubleshooting:",) or line.startswith(
            ("•", "â€¢", "- Check that", "- Ensure", "- Check Windows")
        ):
            return None

        ts = ""
        m_ts = cls._TS_PREFIX.match(line)
        if m_ts:
            ts, body = m_ts.group(1), m_ts.group(2).strip()
        else:
            body = line

        def ev(
            category: str,
            level: str,
            title: str,
            detail: str = "",
            *,
            noisy: bool = False,
            dedup_key: Optional[str] = None,
        ) -> Dict[str, Any]:
            return {
                "ts": ts,
                "category": category,
                "level": level,
                "title": title,
                "detail": detail,
                "raw": line,
                "noisy": noisy,
                "dedup_key": dedup_key,
            }

        m = cls._SESSION_RE.match(body)
        if m:
            stamp = m.group(1).strip()
            tpart = stamp.split()[-1] if " " in stamp else ""
            res = ev("system", "info", "RoomSync Desktop started", stamp)
            if not res["ts"] and len(tpart) == 8:
                res["ts"] = tpart
            return res

        if body.startswith("RoomSync Autopilot |"):
            on = "ON" in body
            return ev(
                "autopilot",
                "ok" if on else "muted",
                "Autopilot learning enabled" if on else "Autopilot learning paused",
                "Automatically builds Maestro shows from full listens"
                if on
                else "Plays existing shows and album-art ambience",
            )

        if body.startswith("[SCAN]"):
            return ev(
                "lights", "info", "Scanning for nearby Bluetooth lights…", "Looking for Govee H6076, H617A, and ZENGGE"
            )

        m = cls._BLE_FOUND_RE.match(body)
        if m:
            return ev("lights", "ok", f"Found {m.group(1)}", m.group(2))

        m = cls._BLE_ADDR_RE.match(body)
        if m:
            return ev(
                "lights",
                "muted",
                f"Connecting to {m.group(1)} by address",
                f"Not advertising yet · {m.group(2)}",
                noisy=True,
            )

        if body.startswith("Failed to connect "):
            rest = body[len("Failed to connect ") :]
            name, _, reason = rest.partition(":")
            short_reason = "Out of Bluetooth range or powered off" if "not found" in reason.lower() else reason.strip()
            return ev("lights", "warn", f"{name.strip()} offline", short_reason)

        if body.startswith("[H6076 BLE] Attempt ") or body.startswith("[H617A BLE] Attempt "):
            return ev("lights", "muted", "Retrying Bluetooth connection…", body, noisy=True)

        m = cls._CACHE_RE.match(body)
        if m:
            n_ok, n_rej = int(m.group(1)), int(m.group(2))
            det = f"{n_rej} invalid file(s) skipped" if n_rej else "All cached shows verified"
            return ev("autopilot", "ok", f"Loaded {n_ok} saved light show{'s' if n_ok != 1 else ''}", det)

        if body.startswith("Capture ready."):
            return ev("cider", "ok", "Cider audio capture armed", "Ready to sync shows and learn new songs")

        if body.startswith("Now playing:"):
            song = body[len("Now playing:") :].strip()
            if song.lower() == "waiting for cider":
                return ev(
                    "cider",
                    "muted",
                    "Waiting for Cider",
                    "Open Cider and play a track to begin",
                    dedup_key="wait-cider",
                )
            pretty = song.replace(" - ", " — ", 1)
            return ev("playback", "info", pretty, "Now playing in Cider")

        if body.startswith("Lighting:"):
            mode_txt = body[len("Lighting:") :].strip()
            low = mode_txt.lower()
            if "with content synchronization" in low:
                return ev(
                    "concert", "ok", "Audio-locked concert active", "Locked directly to Cider's live audio stream"
                )
            if "provisional choreography playing" in low:
                return ev("concert", "ok", "Concert show started", "Syncing to live audio in the background…")
            if "verified choreography playing" in low:
                return ev("concert", "ok", "Verified concert playing", "Running exact authored Maestro timeline")
            if "album-art ambience" in low:
                return ev("lights", "info", "Album-art ambience", "Palette extracted live from cover artwork")
            if low == "paused":
                return ev("playback", "muted", "Playback paused", "Holding current room scene", dedup_key="paused")
            if "waiting for cider" in low:
                return ev(
                    "cider",
                    "muted",
                    "Waiting for Cider connection",
                    "Launch Cider whenever you're ready",
                    dedup_key="wait-cider-conn",
                )
            return ev("lights", "info", f"Lighting: {mode_txt}")

        if body.startswith("Content synchronization locked."):
            return ev("concert", "ok", "Audio fingerprint locked", "Waiting for a smooth clock handoff")

        if body.startswith("Timing handoff complete:"):
            return ev(
                "concert", "ok", "Zero-drift audio clock engaged", "Choreography now follows Cider's audio directly"
            )

        m = cls._CLOCK_KEPT_RE.match(body)
        if m:
            return ev(
                "concert", "ok", f"Seamless clock handoff ({m.group(1)})", "Live effects continued without interruption"
            )

        if body.startswith("Recording ") and " in RAM." in body:
            track_name = body[len("Recording ") : body.index(" in RAM.")].replace(" - ", " — ", 1)
            return ev("autopilot", "info", f"Recording {track_name}", "Capturing audio in RAM to build a Maestro show")

        if body.startswith("Generating choreography for "):
            track_name = body[len("Generating choreography for ") :].split(".")[0].replace(" - ", " — ", 1)
            return ev(
                "autopilot",
                "info",
                f"Building Maestro show for {track_name}…",
                "Analyzing song structure, beats, and harmonies",
            )

        if body.startswith("Show saved for "):
            track_name = body[len("Show saved for ") :].split(".")[0].replace(" - ", " — ", 1)
            return ev("autopilot", "ok", f"Show ready for {track_name}!", "Saved and ready to play immediately")

        if body.startswith("Discarded "):
            rest = body[len("Discarded ") :]
            who, _, why = rest.partition(":")
            why_clean = why.split(". Waiting")[0].strip().capitalize()
            return ev("autopilot", "muted", f"Skipped recording {who.replace(' - ', ' — ', 1)}", why_clean)

        if body.startswith("Generation:"):
            gtxt = body[len("Generation:") :].strip()
            low = gtxt.lower()
            if "waiting for cider" in low:
                return ev(
                    "cider",
                    "muted",
                    "Waiting for Cider to open",
                    "Audio capture will arm automatically",
                    dedup_key="gen-wait-cider",
                )
            if "capture armed" in low:
                return ev(
                    "autopilot",
                    "muted",
                    "Capture armed · Listening for full songs",
                    "Songs started mid-track are skipped until played from 0:00",
                    dedup_key="gen-armed",
                )
            if "preparing or recovering" in low:
                return ev("cider", "info", "Connecting to Cider audio stream…", "", dedup_key="gen-prep")
            if "recording " in low:
                return ev("autopilot", "info", gtxt, "", dedup_key="gen-rec")
            if "generating a completed" in low:
                return ev("autopilot", "info", "Generating light show in background…", "", dedup_key="gen-busy")
            return ev("autopilot", "info", gtxt)

        if body.startswith("Provisional playback stopped:"):
            reason = body[len("Provisional playback stopped:") :].strip().rstrip(".")
            return ev("concert", "warn", "Concert paused for resync", reason.capitalize())

        if body.startswith("Playback position is advancing again.") or body.startswith(
            "Audio capture stream recovered."
        ):
            return ev("concert", "info", body.split(".")[0], "Re-locking audio synchronization automatically")

        if body.startswith("Capture recovering:"):
            reason = body[len("Capture recovering:") :].split(".")[0].strip()
            return ev("cider", "warn", "Audio capture reconnecting", reason.capitalize())

        if body.startswith("Generation safeguard:"):
            detail = body[len("Generation safeguard:") :].strip()
            return ev("cider", "warn", "Cider audio check waiting", detail)

        if body.startswith("RoomSync:"):
            err = body[len("RoomSync:") :].strip()
            if err in ("URLError", "CiderConnectionError", "ConnectionRefusedError"):
                return ev(
                    "cider", "muted", "Cider is closed", "Polling quietly until Cider starts", dedup_key="cider-closed"
                )
            if err == "TimeoutError":
                return ev(
                    "cider",
                    "warn",
                    "Cider took a moment to respond",
                    "Waiting for Cider's player to finish loading",
                    dedup_key="cider-timeout",
                )
            return ev("system", "warn", f"Engine notice: {err}")

        if cls._DISCARD_STALE_RE.match(body):
            return ev(
                "lights", "muted", "Dropped stale frame during transition", body, noisy=True, dedup_key="stale-frame"
            )

        if body.startswith("Recording receipt:") or body.startswith("Last recording:"):
            return ev("autopilot", "muted", body.split(":")[0], body.split(":", 1)[1].strip(), noisy=True)

        if body.startswith("Error ") or "Exception" in body or "Traceback" in body:
            return ev("system", "error", body[:120], body[120:] if len(body) > 120 else "")

        return ev("system", "muted", body)

    def _ingest_line(self, raw_line: str) -> bool:
        parsed = self.parse_line(raw_line)
        if parsed is None:
            return False
        if not parsed["ts"]:
            parsed["ts"] = time.strftime("%H:%M:%S")
        with self._lock:
            dk = parsed.get("dedup_key")
            if dk and self._entries and self._entries[-1].get("dedup_key") == dk:
                last = self._entries[-1]
                last["count"] = int(last.get("count", 1)) + 1
                last["ts"] = parsed["ts"]
                last["raw"] = parsed["raw"]
                self._seq += 1
                last["seq"] = self._seq
                return True
            self._seq += 1
            entry = {
                "id": self._seq,
                "seq": self._seq,
                "ts": parsed["ts"],
                "category": parsed["category"],
                "level": parsed["level"],
                "title": parsed["title"],
                "detail": parsed["detail"],
                "raw": parsed["raw"],
                "noisy": bool(parsed["noisy"]),
                "count": 1,
                "dedup_key": dk,
            }
            self._entries.append(entry)
            if len(self._entries) > self.max_entries:
                self._entries = self._entries[-self.max_entries :]
            return True

    def clear(self) -> int:
        with self._lock:
            self._entries.clear()
            self._seq += 1
            self._cleared_seq = self._seq
            return self._seq

    def snapshot(self, since: int = 0) -> Dict[str, Any]:
        self.poll()
        with self._lock:
            if since > 0 and since >= self._cleared_seq:
                items = [{k: v for k, v in e.items() if k != "dedup_key"} for e in self._entries if e["seq"] > since]
            else:
                items = [{k: v for k, v in e.items() if k != "dedup_key"} for e in self._entries]
            return {
                "seq": self._seq,
                "cleared_seq": self._cleared_seq,
                "log_path": str(self.log_path),
                "entries": items,
            }


class DualConcertSimulationEngine:
    """
    Runs Maestro through RoomSync's actual playback engine in real time
    while mirroring a live RoomSync Desktop / Cider session at 30 Hz over SSE.
    """

    def __init__(
        self,
        root: Path = REPO_ROOT,
        *,
        app_url: Optional[str] = "http://127.0.0.1:8765",
        enable_live_mirror: bool = True,
        enable_cider_fallback: bool = True,
        initial_mode: str = "live",
        pairs_dirs: Optional[List[Path]] = None,
    ) -> None:
        self.root = root
        self._pairs_dirs = pairs_dirs
        self.catalog = discover_song_catalog(root, extra_pairs_dirs=pairs_dirs)
        self._catalog_version: int = 1
        self._last_catalog_scan: float = 0.0
        self._pair_sig: Tuple[Tuple[str, float], ...] = self._scan_pair_signature()
        self.clock = MasterSimClock(duration_s=180.0)
        self.rig_v6 = _EngineRig("v6")
        self.critic = DressRehearsalCritic()
        self.analyzer = MusicalScoreAnalyzer()

        self.initial_mode = initial_mode if initial_mode in ("live", "solo") else "live"
        self.enable_live_mirror = bool(enable_live_mirror)
        self.sync_cider: bool = True
        self.mirror = LiveAppMirror(
            self.catalog,
            app_url=app_url,
            enable_cider_fallback=enable_cider_fallback,
        )
        self.console = DesktopConsoleTailer()

        self._cache: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self._current_bundle: Optional[Dict[str, Any]] = None
        self._current_song_id: str = ""
        self._current_palette: str = "auto"
        self._current_density: str = "concert"
        self._auto_loading_song: Optional[str] = None

        self._subscribers_lock = threading.Lock()
        self._subscribers: List[queue.Queue] = []

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._load_lock = threading.Lock()
        self._last_step_t: float = -1.0
        self._last_seek_gen: int = -1

    def start(self, initial_song: Optional[str] = None) -> None:
        ready = threading.Event()

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            loop.run_until_complete(self._async_init())
            ready.set()
            loop.run_until_complete(self._tick_loop())
            loop.close()

        self._thread = threading.Thread(target=_runner, name="maestro-sim-loop", daemon=True)
        self._thread.start()
        ready.wait(timeout=10.0)

        if self.enable_live_mirror:
            self.mirror.start()

        if self.catalog:
            pick = initial_song or self.catalog[0].song_id
            if not any(e.song_id == pick for e in self.catalog):
                pick = self.catalog[0].song_id
            self.load_song(pick, palette="auto", density="concert")

    def stop(self) -> None:
        self._stop_event.set()
        self.mirror.stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    async def _async_init(self) -> None:
        await self.rig_v6.connect()

    async def _step_both(self, t: float, force_while_paused: bool = False) -> None:
        if force_while_paused:
            self.clock.set_scrub_step(True)
        try:
            await self.rig_v6.step_at(t)
        finally:
            if force_while_paused:
                self.clock.set_scrub_step(False)

    def _sync_compare_to_live_playback(self, live_snap: Dict[str, Any]) -> None:
        """Lock Maestro clock to live Cider playback when a catalog song matches."""
        if not self.sync_cider:
            return
        if live_snap.get("source") == "offline":
            return
        pb = live_snap.get("playback") or {}
        matched = pb.get("matched_song_id")
        pb_state = pb.get("state")
        if not matched or pb_state not in ("playing", "paused"):
            return
        if matched != self._current_song_id:
            if self._auto_loading_song != matched:
                self._auto_loading_song = matched

                def _bg_load(sid: str) -> None:
                    try:
                        self.load_song(sid, palette=self._current_palette, density=self._current_density)
                    except Exception as exc:
                        logger.warning("Background simulator song load failed for %s: %s", sid, exc)
                    finally:
                        if self._auto_loading_song == sid:
                            self._auto_loading_song = None

                threading.Thread(target=_bg_load, args=(matched,), name="sim-auto-load", daemon=True).start()
            return
        self.clock.sync_external_time(float(pb.get("position_s") or 0.0), playing=(pb_state == "playing"))

    def _compose_live_room_frame(self, live_snap: Dict[str, Any]) -> Dict[str, Any]:
        """If Cider-direct is playing a known catalog song, drive live_room with Maestro."""
        if live_snap.get("source") == "cider_direct":
            pb = live_snap.get("playback") or {}
            if pb.get("matched_song_id") and pb.get("matched_song_id") == self._current_song_id:
                v6 = self.rig_v6.frame_snapshot()
                merged = dict(live_snap)
                merged["h6076"] = v6["h6076"]
                merged["h617a"] = v6["h617a"]
                merged["zengge"] = v6["zengge"]
                merged["telemetry"] = v6["telemetry"]
                merged["lighting_mode"] = "cached-concert"
                return merged
        return live_snap

    def _scan_pair_signature(self) -> Tuple[Tuple[str, float], ...]:
        dirs = self._pairs_dirs if self._pairs_dirs is not None else _resolve_simulator_pairs_dirs(self.root)
        rows: List[Tuple[str, float]] = []
        for pdir in dirs:
            if pdir.is_dir():
                for pp in sorted(pdir.glob("*.json")):
                    try:
                        rows.append((str(pp.resolve()), pp.stat().st_mtime))
                    except OSError:
                        continue
        return tuple(rows)

    def refresh_catalog_if_changed(self, force: bool = False) -> bool:
        """Hot-reload newly learned Autopilot shows without restarting."""
        now = time.perf_counter()
        if not force and (now - self._last_catalog_scan) < 2.0:
            return False
        self._last_catalog_scan = now
        sig = self._scan_pair_signature()
        if sig == self._pair_sig:
            return False
        self._pair_sig = sig
        new_catalog = discover_song_catalog(self.root, extra_pairs_dirs=self._pairs_dirs)
        with self._load_lock:
            self.catalog = new_catalog
            self.mirror.catalog = new_catalog
            self._catalog_version += 1
        return True

    async def _tick_loop(self) -> None:
        while not self._stop_event.is_set():
            t0 = time.perf_counter()
            self.refresh_catalog_if_changed()
            live_snap = self.mirror.snapshot()
            self._sync_compare_to_live_playback(live_snap)
            if self._current_bundle is not None:
                t = self.clock.current_time()
                paused = self.clock.is_actually_paused()
                sgen = self.clock.seek_generation()
                needs_step = (not paused) or (sgen != self._last_seek_gen) or (abs(t - self._last_step_t) > 1e-4)
                if needs_step:
                    self._last_seek_gen = sgen
                    self._last_step_t = t
                    try:
                        await self._step_both(t, force_while_paused=paused)
                    except Exception as exc:
                        logger.warning("Simulator step error at t=%.3fs: %s", t, exc)
                try:
                    self._broadcast_frame(t, paused, live_snap)
                except Exception as exc:
                    print(f"[Simulator] Broadcast error: {exc}", flush=True)
            elapsed = time.perf_counter() - t0
            await asyncio.sleep(max(0.008, (1.0 / 30.0) - elapsed))

    def _broadcast_frame(self, t: float, paused: bool, live_snap: Optional[Dict[str, Any]] = None) -> None:
        self.console.poll()
        snap = self._compose_live_room_frame(live_snap if live_snap is not None else self.mirror.snapshot())
        payload = {
            "time_s": round(t, 3),
            "duration_s": round(self.clock.duration_s, 3),
            "paused": paused,
            "speed": round(self.clock.speed, 2),
            "song_id": self._current_song_id,
            "catalog_version": self._catalog_version,
            "console_seq": self.console.seq,
            "sync_cider": self.sync_cider,
            "v6": self.rig_v6.frame_snapshot(),
            "live_room": snap,
        }
        encoded = f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode("utf-8")
        with self._subscribers_lock:
            dead: List[queue.Queue] = []
            for q in self._subscribers:
                try:
                    if q.qsize() >= 3:
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            pass
                    q.put_nowait(encoded)
                except Exception:
                    dead.append(q)
            for d in dead:
                if d in self._subscribers:
                    self._subscribers.remove(d)

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=6)
        with self._subscribers_lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._subscribers_lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    # -----------------------------------------------------------------------
    # Song loading and Maestro compilation
    # -----------------------------------------------------------------------

    def load_song(
        self,
        song_id: str,
        palette: str = "auto",
        density: str = "concert",
    ) -> Dict[str, Any]:
        entry = next((e for e in self.catalog if e.song_id == song_id), None)
        if entry is None:
            raise ValueError(f"Unknown song_id '{song_id}'")

        pal = (palette or "auto").strip().lower()
        dens = (density or "concert").strip().lower()
        if dens not in ("sparse", "concert", "dense"):
            dens = "concert"

        # Learned bundles contain a finished show, not the profiles needed to
        # recompose it. Keep one cache entry and preserve the last editable preset.
        learned = entry.pair_path is not None
        cache_key = (entry.song_id, "", "") if learned else (entry.song_id, pal, dens)
        with self._load_lock:
            bundle = self._cache.get(cache_key)
            if bundle is None:
                bundle = self._compile_song_bundle(entry, pal, dens)
                self._cache[cache_key] = bundle

            self._current_bundle = bundle
            self._current_song_id = entry.song_id
            if not learned:
                self._current_palette = pal
                self._current_density = dens

            self.clock.reset_duration(bundle["duration_s"])
            self.rig_v6.attach_timeline(bundle["tl_v6"], self.clock)
            self.rig_v6.scorecard = bundle["scorecard_v6"]
            self._last_step_t = -1.0

            # Immediately step player to t=0.0 so the UI gets instant opening state
            if self._loop is not None:
                fut = asyncio.run_coroutine_threadsafe(
                    self._step_both(0.0, force_while_paused=True),
                    self._loop,
                )
                fut.result(timeout=5.0)
                self._last_step_t = 0.0
                self._last_seek_gen = self.clock.seek_generation()

        return self.full_state_snapshot()

    def _compile_song_bundle(
        self,
        entry: SongCatalogEntry,
        palette: str,
        density: str,
    ) -> Dict[str, Any]:
        if entry.pair_path is not None:
            pair = json.loads(entry.pair_path.read_text(encoding="utf-8"))
            tl_v6 = ChoreographyTimeline.from_dict(pair["timeline_v6"])
            landmarks = self._build_landmarks(tl_v6)
            return {
                "song": entry.to_dict(),
                "duration_s": round(float(pair.get("duration_s") or tl_v6.duration_s), 3),
                "bpm": round(float(pair.get("bpm") or 120.0), 2),
                "tempo_source": str(pair.get("tempo_source") or "ml_rhythm"),
                "key_name": str(pair.get("key_name") or "Auto"),
                "dynamic_range_db": round(float(pair.get("dynamic_range_db") or 12.0), 1),
                "beats": list(pair.get("beats") or []),
                "downbeats": list(pair.get("downbeats") or []),
                "waveform": pair.get("waveform")
                or {"energy": [0.5] * 240, "bass": [0.5] * 240, "brightness": [0.5] * 240},
                "markers": [],
                "landmarks": landmarks,
                "tl_v6": tl_v6,
                "v6_summary": self._summarize_timeline(
                    tl_v6,
                    str(pair.get("v6_palette_name") or "maestro_v6"),
                    0.0,
                ),
                "scorecard_v6": pair["scorecard_v6"],
            }

        profile = SongFeatureProfile.load_json(str(entry.feature_path))
        rich = RichFeatureProfile.load_json(str(entry.rich_path)) if entry.rich_path else None
        rhythm = RhythmProfile.load_json(str(entry.rhythm_path)) if entry.rhythm_path else None

        t_v6_0 = time.perf_counter()
        gen = MaestroConcertGenerator(
            MaestroConfig(
                palette_key=palette,
                density=density,
                enable_breathing=True,
                include_scorecard_in_metadata=True,
            )
        )
        res = gen.generate(
            profile=profile,
            rich_profile=rich,
            rhythm_profile=rhythm,
            song_id=profile.track_id or sanitize_filename(f"{profile.artist}_{profile.title}"),
            song_name=profile.title,
            artist=profile.artist,
            palette_key=palette,
        )
        ms_v6 = (time.perf_counter() - t_v6_0) * 1000.0
        tl_v6 = res.timeline
        musical_map = res.musical_map
        sc_v6 = res.scorecard.to_dict()

        # Optional human markers
        markers: List[Dict[str, Any]] = []
        if entry.markers_path and entry.markers_path.is_file():
            try:
                m_raw = json.loads(entry.markers_path.read_text(encoding="utf-8"))
                raw_list = m_raw.get("markers", m_raw if isinstance(m_raw, list) else [])
                for m in raw_list:
                    if isinstance(m, dict) and "time_s" in m:
                        markers.append(
                            {
                                "time_s": round(float(m["time_s"]), 3),
                                "event_type": str(m.get("event_type", "")),
                                "label": str(m.get("label", "")),
                            }
                        )
            except Exception as exc:
                logger.warning("Failed to load markers from %s: %s", entry.markers_path, exc)

        # Downsampled 240-bin waveform & tonal strip for UI scrubber
        n_bins = 240
        edb = musical_map.energy_db_norm
        bass = musical_map.bass_drive_norm
        bri = musical_map.brightness_norm
        if len(edb) >= 4:
            idx = np.linspace(0, len(edb) - 1, n_bins)
            wf_energy = [round(float(v), 3) for v in np.interp(idx, np.arange(len(edb)), edb)]
            wf_bass = [round(float(v), 3) for v in np.interp(idx, np.arange(len(bass)), bass)]
            wf_bright = [round(float(v), 3) for v in np.interp(idx, np.arange(len(bri)), bri)]
        else:
            wf_energy = [0.5] * n_bins
            wf_bass = [0.5] * n_bins
            wf_bright = [0.5] * n_bins

        landmarks = self._build_landmarks(tl_v6)

        return {
            "song": entry.to_dict(),
            "duration_s": round(float(musical_map.duration_s), 3),
            "bpm": round(float(musical_map.grid.bpm), 2),
            "tempo_source": musical_map.grid.source,
            "key_name": f"{musical_map.dna.tonic_name} {musical_map.dna.mode}",
            "dynamic_range_db": round(float(musical_map.dna.dynamic_range_db), 1),
            "beats": [round(float(b), 3) for b in musical_map.grid.beats],
            "downbeats": [round(float(db), 3) for db in musical_map.grid.downbeats],
            "waveform": {"energy": wf_energy, "bass": wf_bass, "brightness": wf_bright},
            "markers": markers,
            "landmarks": landmarks,
            "tl_v6": tl_v6,
            "v6_summary": self._summarize_timeline(tl_v6, res.color_story.name, ms_v6),
            "scorecard_v6": sc_v6,
        }

    @staticmethod
    def _summarize_timeline(tl: ChoreographyTimeline, palette_name: str, gen_ms: float) -> Dict[str, Any]:
        sections = [
            {
                "name": s.name,
                "start_s": round(s.start_s, 3),
                "end_s": round(s.end_s, 3),
                "description": s.description,
                "palette_name": s.palette_name,
            }
            for s in tl.sections
        ]
        cues = []
        for c in tl.cues:
            eff_type = c.effect_config.type if c.effect_config else ""
            cues.append(
                {
                    "time_s": round(c.time_s, 3),
                    "target_hit_time_s": round(c.target_hit_time_s, 3) if c.target_hit_time_s is not None else None,
                    "cue_type": c.cue_type,
                    "effect_type": eff_type,
                    "is_overlay": c.is_overlay,
                    "label": c.label,
                    "section": c.section,
                    "transition_s": round(c.transition_s, 3),
                    "h6076_color": list(c.devices["h6076"].color) if "h6076" in c.devices else None,
                    "h617a_color": list(c.devices["h617a"].color) if "h617a" in c.devices else None,
                    "zengge_color": list(c.devices["zengge"].color) if "zengge" in c.devices else None,
                }
            )
        return {
            "version": tl.version,
            "executed_path": tl.metadata.get("executed_director_path", ""),
            "palette_name": palette_name,
            "generation_ms": round(gen_ms, 1),
            "sections": sections,
            "cues": cues,
            "color_story": tl.metadata.get("color_story"),
        }

    @staticmethod
    def _build_landmarks(tl_v6: ChoreographyTimeline) -> List[Dict[str, Any]]:
        picks: List[Dict[str, Any]] = []
        sec_summaries = tl_v6.metadata.get("sections_summary", [])
        seen_roles: Dict[str, int] = {}
        for s in sec_summaries:
            role = str(s.get("role", ""))
            t = float(s.get("start_s", 0.0))
            if role in ("buildup", "chorus", "breakdown", "solo", "bridge", "climax", "outro"):
                cnt = seen_roles.get(role, 0) + 1
                seen_roles[role] = cnt
                if role == "climax":
                    lbl = "Climax"
                    jump_t = max(0.0, t - 3.5)  # Start right on the pre-climax riser!
                elif role == "chorus":
                    lbl = f"Chorus {cnt}"
                    jump_t = max(0.0, t - 2.0)
                elif role == "breakdown":
                    lbl = f"Breakdown {cnt}" if cnt > 1 else "Breakdown"
                    jump_t = max(0.0, t - 1.0)
                elif role == "solo":
                    lbl = "Solo Spotlight"
                    jump_t = max(0.0, t - 1.0)
                elif role == "outro":
                    lbl = "Curtain Call"
                    jump_t = max(0.0, t - 1.5)
                elif role == "buildup":
                    continue  # Chorus/Climax jumps already include pre-roll into the buildup!
                else:
                    lbl = role.title()
                    jump_t = t
                picks.append({"label": lbl, "role": role, "time_s": round(jump_t, 2), "exact_s": round(t, 2)})
        return picks[:8]

    # -----------------------------------------------------------------------
    # Transport Controls & Full State API
    # -----------------------------------------------------------------------

    def handle_transport(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        action = str(payload.get("action", "")).strip().lower()
        if action in ("play", "pause", "toggle", "seek", "step_delta", "speed"):
            if payload.get("detach_cider", True) and action != "sync_time":
                self.sync_cider = False
        if action == "play":
            self.clock.play()
        elif action == "pause":
            self.clock.pause()
        elif action == "toggle":
            if self.clock.is_actually_paused():
                self.clock.play()
            else:
                self.clock.pause()
        elif action == "seek":
            t = float(payload.get("time_s", 0.0))
            self.clock.seek(t)
        elif action == "step_delta":
            delta = float(payload.get("delta_s", 5.0))
            self.clock.seek(self.clock.current_time() + delta)
        elif action == "speed":
            self.clock.set_speed(float(payload.get("speed", 1.0)))
        elif action == "sync_time":
            self.clock.sync_external_time(
                float(payload.get("time_s", 0.0)),
                bool(payload.get("playing", False)),
            )
        else:
            raise ValueError(f"Unsupported transport action '{action}'")

        t = self.clock.current_time()
        return {
            "time_s": round(t, 3),
            "paused": self.clock.is_actually_paused(),
            "speed": round(self.clock.speed, 2),
            "sync_cider": self.sync_cider,
        }

    def handle_sync_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if "sync_cider" in payload:
            self.sync_cider = bool(payload["sync_cider"])
        if "app_url" in payload:
            self.mirror.set_app_url(str(payload["app_url"] or ""))
        return {
            "sync_cider": self.sync_cider,
            "app_url": self.mirror.app_url or "",
        }

    def full_state_snapshot(self) -> Dict[str, Any]:
        b = self._current_bundle
        learned = bool(b and b["song"]["source"] == "learned")
        t = self.clock.current_time()
        live_room = self._compose_live_room_frame(self.mirror.snapshot())
        base = {
            "initial_mode": self.initial_mode,
            "catalog_version": self._catalog_version,
            "console_seq": self.console.seq,
            "sync_cider": self.sync_cider,
            "app_url": self.mirror.app_url or "",
            "songs": [e.to_dict() for e in self.catalog],
            "palettes": [
                "auto",
                "concert_standard",
                "indie_twilight",
                "dreamy_ethereal",
                "warm_nostalgia",
                "cyber_neon",
                "velvet_noir",
                "solar_euphoria",
            ],
            "densities": ["sparse", "concert", "dense"],
            "active_song_id": self._current_song_id,
            "can_recompose": not learned,
            "active_palette": b["v6_summary"]["palette_name"] if learned else self._current_palette,
            "active_density": b["tl_v6"].metadata.get("density") if learned else self._current_density,
            "preview_defaults": {"palette": self._current_palette, "density": self._current_density},
            "transport": {
                "time_s": round(t, 3),
                "duration_s": round(self.clock.duration_s, 3),
                "paused": self.clock.is_actually_paused(),
                "speed": round(self.clock.speed, 2),
            },
            "live": {
                "v6": self.rig_v6.frame_snapshot(),
            },
            "live_room": live_room,
        }
        if b is not None:
            base["loaded"] = {
                "song": b["song"],
                "duration_s": b["duration_s"],
                "bpm": b["bpm"],
                "tempo_source": b["tempo_source"],
                "key_name": b["key_name"],
                "dynamic_range_db": b["dynamic_range_db"],
                "beats": b["beats"],
                "downbeats": b["downbeats"],
                "waveform": b["waveform"],
                "markers": b["markers"],
                "landmarks": b["landmarks"],
                "v6": b["v6_summary"],
                "scorecard_v6": b["scorecard_v6"],
            }
        return base


# ---------------------------------------------------------------------------
# HTTP + SSE Server (Zero External Dependencies)
# ---------------------------------------------------------------------------


def create_simulator_server(
    engine: DualConcertSimulationEngine,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """Create a threaded HTTP + SSE server exposing the dual-engine simulator."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep terminal clean unless debugging
            pass

        def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path) -> None:
            if not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Not found")
                return
            mime, _ = mimetypes.guess_type(str(path))
            if path.suffix == ".js":
                mime = "application/javascript; charset=utf-8"
            elif path.suffix == ".css":
                mime = "text/css; charset=utf-8"
            elif path.suffix == ".html":
                mime = "text/html; charset=utf-8"
            elif path.suffix == ".woff2":
                mime = "font/woff2"
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            route = parsed.path

            if route in ("/", "/index.html"):
                self._send_file(WEB_DIR / "index.html")
                return
            if route.startswith("/static/fonts/"):
                fname = route[len("/static/fonts/") :].lstrip("/")
                fonts_dir = (PKG_ROOT / "_ui" / "fonts").resolve()
                if not fonts_dir.is_dir():
                    fonts_dir = (REPO_ROOT / "ui" / "public" / "fonts").resolve()
                target = (fonts_dir / fname).resolve()
                if fonts_dir not in target.parents:
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                self._send_file(target)
                return
            if route.startswith("/static/"):
                rel = route[len("/static/") :].lstrip("/")
                target = (WEB_DIR / rel).resolve()
                if WEB_DIR.resolve() not in target.parents and target != WEB_DIR.resolve():
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                self._send_file(target)
                return
            if route == "/api/console":
                qs = parse_qs(parsed.query)
                try:
                    since = int((qs.get("since") or ["0"])[0])
                except ValueError:
                    since = 0
                self._send_json(engine.console.snapshot(since=since))
                return
            if route == "/api/songs":
                self._send_json({"songs": [e.to_dict() for e in engine.catalog]})
                return
            if route == "/api/state":
                self._send_json(engine.full_state_snapshot())
                return
            if route == "/api/artwork":
                qs = parse_qs(parsed.query)
                key = (qs.get("key") or [""])[0]
                item = engine.mirror.artwork_cache.get(key) if key else None
                if item is None:
                    self.send_error(HTTPStatus.NOT_FOUND, "Artwork not ready")
                    return
                img_bytes, ctype = item
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(img_bytes)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                self.wfile.write(img_bytes)
                return
            if route == "/api/stream":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                q = engine.subscribe()
                try:
                    # Push immediate snapshot first
                    init_frame = {
                        "time_s": round(engine.clock.current_time(), 3),
                        "duration_s": round(engine.clock.duration_s, 3),
                        "paused": engine.clock.is_actually_paused(),
                        "speed": round(engine.clock.speed, 2),
                        "song_id": engine._current_song_id,
                        "catalog_version": engine._catalog_version,
                        "sync_cider": engine.sync_cider,
                        "v6": engine.rig_v6.frame_snapshot(),
                        "live_room": engine._compose_live_room_frame(engine.mirror.snapshot()),
                    }
                    self.wfile.write(f"data: {json.dumps(init_frame, separators=(',', ':'))}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while not engine._stop_event.is_set():
                        try:
                            chunk = q.get(timeout=1.0)
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    engine.unsubscribe(q)
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            route = parsed.path
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(min(length, 1024 * 1024)) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._send_json({"error": "invalid_json"}, HTTPStatus.BAD_REQUEST)
                return

            try:
                if route == "/api/load":
                    song_id = str(payload.get("song_id") or engine._current_song_id)
                    palette = str(payload.get("palette") or "auto")
                    density = str(payload.get("density") or "concert")
                    state = engine.load_song(song_id=song_id, palette=palette, density=density)
                    self._send_json(state)
                    return
                if route == "/api/transport":
                    res = engine.handle_transport(payload)
                    self._send_json(res)
                    return
                if route == "/api/sync":
                    res = engine.handle_sync_settings(payload)
                    self._send_json(res)
                    return
                if route == "/api/console/clear":
                    seq = engine.console.clear()
                    self._send_json({"seq": seq})
                    return
                if route == "/api/dev/virtual-lights":
                    enabled = bool(payload.get("enabled", False))
                    res = engine.mirror.set_dev_virtual_lights(enabled)
                    self._send_json(res)
                    return
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self.send_error(HTTPStatus.NOT_FOUND)

    class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

        def handle_error(self, request: Any, client_address: Any) -> None:
            import sys

            exc = sys.exc_info()[1]
            if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
                return
            super().handle_error(request, client_address)

    return _ReusableThreadingHTTPServer((host, port), Handler)


def _find_open_port(preferred: int) -> int:
    for p in (preferred, preferred + 1, preferred + 2, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
                return int(s.getsockname()[1])
            except OSError:
                continue
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="RoomSync Photorealistic Bedroom Concert Simulator (Live Room Mirror + Maestro)"
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument(
        "--port", type=int, default=8766, help="HTTP port (default: 8766; avoids RoomSync Desktop port 8765)"
    )
    parser.add_argument(
        "--app-url",
        default="http://127.0.0.1:8765",
        help="Running RoomSync Desktop StateAPI URL (default: http://127.0.0.1:8765)",
    )
    parser.add_argument("--mode", choices=["live", "solo"], default="live", help="Initial view mode (default: live)")
    parser.add_argument("--song", default="estranged", help="Initial preview song ID (default: estranged)")
    parser.add_argument("--no-cider", action="store_true", help="Disable direct Cider fallback polling")
    parser.add_argument(
        "--strict-port", action="store_true", help="Require the requested port when launched by the State API"
    )
    parser.add_argument("--no-browser", action="store_true", help="Do not automatically open system browser")
    args = parser.parse_args(argv)

    port = args.port if args.strict_port else _find_open_port(args.port)
    engine = DualConcertSimulationEngine(
        app_url=args.app_url,
        enable_live_mirror=True,
        enable_cider_fallback=not args.no_cider,
        initial_mode=args.mode,
    )
    engine.start(initial_song=args.song)
    server = create_simulator_server(engine, host=args.host, port=port)
    url = f"http://{args.host}:{server.server_address[1]}/"
    print(f"[RoomSync Bedroom Concert Simulator] Running at {url}", flush=True)
    print(f"  Live Mirror : {args.app_url} (auto-connects to RoomSync Desktop + Cider)", flush=True)
    print(f"  Preview Rig : {engine._current_song_id} ({len(engine.catalog)} songs available, Maestro)", flush=True)

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        engine.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
