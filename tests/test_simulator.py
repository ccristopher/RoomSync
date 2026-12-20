"""
Unit and integration tests for `roomsync.simulator.server`.

Verifies:
  - `SimulatorLightAdapter` exact `UnifiedLight` + `H617ABleLight` dict segment contract
    and full-spectrum [0, 255] RGB handling on ZENGGE (no gamut clamping).
  - `MasterSimClock` play/pause/seek/speed/scrub-step/external-audio lock.
  - `DualConcertSimulationEngine` running TWO real `ChoreographyPlayer` +
    `UnifiedLightingController` instances (Legacy + Maestro) in lockstep.
  - HTTP + SSE endpoints exposed by `create_simulator_server`.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import numpy as np
from roomsync.audio.approx_generation import (
    SIMULATOR_PAIR_SCHEMA,
    analyze_provisional,
    save_simulator_pair,
)
from roomsync.desktop.app import build_parser as build_desktop_parser
from roomsync.engine.choreography import ChoreographyPlayer
from roomsync.hardware.unified import UnifiedLightingController
from roomsync.simulator.server import (
    DualConcertSimulationEngine,
    LiveAppMirror,
    MasterSimClock,
    SimulatorLightAdapter,
    create_simulator_server,
    discover_song_catalog,
    match_catalog_song,
)


class TestSimulatorLightAdapter(unittest.TestCase):
    def test_set_color_updates_all_segments_and_zengge_full_spectrum(self) -> None:
        h6076 = SimulatorLightAdapter(
            "h6076", "Lamp", "H6076", "SIM-LAN", segment_count=7, segment_control_enabled=True
        )
        zengge = SimulatorLightAdapter(
            "zengge", "Sunset", "ZENGGE", "SIM-BLE", segment_count=1, segment_control_enabled=False
        )

        asyncio.run(h6076.set_color(300, -10, 128))
        self.assertEqual(h6076.color, [255, 0, 128])
        self.assertEqual(len(h6076.segments), 7)
        self.assertTrue(all(h6076.segments[i] == (255, 0, 128) for i in range(7)))
        self.assertEqual(h6076.color_updates, 1)

        # Full-spectrum RGB policy: ZENGGE must accept cool/blue/cyan/violet verbatim.
        for rgb in [(0, 255, 255), (0, 0, 255), (120, 20, 255), (0, 210, 140)]:
            asyncio.run(zengge.set_color(*rgb))
            self.assertEqual(zengge.color, list(rgb))
            self.assertEqual(zengge.segments[0], rgb)

    def test_set_color_mask_and_h617a_dict_contract(self) -> None:
        h617a = SimulatorLightAdapter(
            "h617a", "LED Strip", "H617A", "SIM-BLE", segment_count=15, segment_control_enabled=True
        )
        # Must expose a dict with .get(i) matching H617ABleLight used by choreography._send_strip_masks
        self.assertIsInstance(h617a.segments, dict)
        self.assertEqual(h617a.segments.get(0), (0, 0, 0))
        self.assertEqual(h617a.segments.get(14), (0, 0, 0))

        asyncio.run(h617a.set_color_mask(240, 60, 20, 0b000_0000_0000_0111))  # segs 0..2
        asyncio.run(h617a.set_color_mask(30, 180, 255, 0b111_0000_0000_0000))  # segs 12..14

        self.assertEqual(h617a.segments[0], (240, 60, 20))
        self.assertEqual(h617a.segments[2], (240, 60, 20))
        self.assertEqual(h617a.segments[7], (0, 0, 0))
        self.assertEqual(h617a.segments[12], (30, 180, 255))
        self.assertEqual(h617a.segments[14], (30, 180, 255))
        self.assertEqual(h617a.mask_updates, 2)

        snap = h617a.snapshot()
        self.assertEqual(len(snap["segments"]), 15)
        self.assertEqual(snap["segments"][0], [240, 60, 20])
        self.assertEqual(snap["segments"][14], [30, 180, 255])

    def test_brightness_and_power_off(self) -> None:
        dev = SimulatorLightAdapter("h6076", "Lamp", "H6076", "SIM-LAN", segment_count=7, segment_control_enabled=True)
        asyncio.run(dev.set_color(100, 150, 200))
        asyncio.run(dev.set_brightness(145))
        self.assertEqual(dev.brightness, 100)
        asyncio.run(dev.set_brightness(-5))
        self.assertEqual(dev.brightness, 0)
        asyncio.run(dev.set_brightness(72))
        self.assertEqual(dev.brightness, 72)

        asyncio.run(dev.power_off())
        self.assertFalse(dev.is_powered_on)
        self.assertEqual(dev.brightness, 0)
        self.assertEqual(dev.color, [0, 0, 0])


class TestMasterSimClock(unittest.TestCase):
    def test_play_pause_seek_speed_and_scrub_step(self) -> None:
        clk = MasterSimClock(duration_s=120.0)
        self.assertTrue(clk.is_paused())
        self.assertTrue(clk.is_actually_paused())
        self.assertEqual(clk.current_time(), 0.0)

        # Scrub step lets ChoreographyPlayer.step() evaluate while UI remains paused
        clk.set_scrub_step(True)
        self.assertFalse(clk.is_paused())
        self.assertTrue(clk.is_actually_paused())
        clk.set_scrub_step(False)
        self.assertTrue(clk.is_paused())

        gen0 = clk.seek_generation()
        self.assertEqual(clk.seek(42.5), 42.5)
        self.assertEqual(clk.seek_generation(), gen0 + 1)
        self.assertEqual(clk.seek(999.0), 120.0)
        self.assertEqual(clk.seek(-10.0), 0.0)

        clk.set_speed(2.0)
        clk.play()
        self.assertFalse(clk.is_actually_paused())
        time.sleep(0.08)
        t_after = clk.pause()
        self.assertTrue(clk.is_actually_paused())
        self.assertGreater(t_after, 0.08)

    def test_sync_external_time_aligns_cleanly(self) -> None:
        clk = MasterSimClock(duration_s=180.0)
        clk.seek(10.0)
        gen_before = clk.seek_generation()

        # Small drift under 0.25s while state matches should not bump seek_generation
        clk.sync_external_time(10.12, playing=False)
        self.assertAlmostEqual(clk.current_time(), 10.12, places=2)
        self.assertEqual(clk.seek_generation(), gen_before)

        # Large jump (>0.25s) bumps seek_generation
        clk.sync_external_time(45.0, playing=True)
        self.assertFalse(clk.is_actually_paused())
        self.assertEqual(clk.seek_generation(), gen_before + 1)


class TestDualConcertSimulationEngineAndServer(unittest.TestCase):
    engine: DualConcertSimulationEngine
    server: object
    server_thread: threading.Thread
    base_url: str
    port: int

    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = DualConcertSimulationEngine(
            enable_live_mirror=False,
            enable_cider_fallback=False,
        )
        cls.engine.start(initial_song="afterglow")
        cls.server = create_simulator_server(cls.engine, host="127.0.0.1", port=0)
        cls.port = int(cls.server.server_address[1])
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.engine.stop()

    def _get_json(self, path: str) -> dict:
        with urlopen(f"{self.base_url}{path}", timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def _post_json(self, path: str, payload: dict) -> dict:
        data = json.dumps(payload).encode("utf-8")
        req = Request(
            f"{self.base_url}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=20) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_01_catalog_and_real_choreography_players(self) -> None:
        song_ids = [e.song_id for e in self.engine.catalog]
        self.assertIn("afterglow", song_ids)

        # Confirm rig runs RoomSync's actual ChoreographyPlayer + UnifiedLightingController
        self.assertIsInstance(self.engine.rig_v6.player, ChoreographyPlayer)
        self.assertIsInstance(self.engine.rig_v6.controller, UnifiedLightingController)

        self.assertTrue(self.engine.rig_v6.h617a.segment_control_enabled)
        self.assertEqual(self.engine.rig_v6.h6076.segment_count, 7)
        self.assertEqual(self.engine.rig_v6.h617a.segment_count, 15)

        state = self.engine.full_state_snapshot()
        loaded = state["loaded"]
        self.assertGreaterEqual(loaded["scorecard_v6"]["overall_score"], 90.0)
        self.assertGreater(len(loaded["landmarks"]), 0)
        self.assertEqual(len(loaded["waveform"]["energy"]), 240)

    def test_02_dual_real_player_stepping_drives_multizone_effects(self) -> None:
        """Step both live ChoreographyPlayers through Chorus 1 drop & Climax."""
        self.engine.clock.pause()
        h6076_multi_seg_seen = False
        h617a_multi_seg_seen = False
        zengge_colors_seen = set()

        # Step across key dramatic moments on Afterglow via the engine's real asyncio loop
        sample_times = (
            [round(35.5 + i * 0.125, 3) for i in range(80)]  # Pre-chorus riser -> Blackout -> Chorus 1
            + [round(147.5 + i * 0.125, 3) for i in range(64)]  # Pre-climax -> Song Climax
            + [round(170.0 + i * 0.25, 3) for i in range(28)]  # Curtain Call cascade
        )

        async def _walk() -> None:
            nonlocal h6076_multi_seg_seen, h617a_multi_seg_seen
            for t in sample_times:
                await self.engine._step_both(t, force_while_paused=True)
                s6 = self.engine.rig_v6.frame_snapshot()
                if len({tuple(c) for c in s6["h6076"]["segments"]}) > 1:
                    h6076_multi_seg_seen = True
                if len({tuple(c) for c in s6["h617a"]["segments"]}) > 1:
                    h617a_multi_seg_seen = True
                zengge_colors_seen.add(tuple(s6["zengge"]["color"]))

        fut = asyncio.run_coroutine_threadsafe(_walk(), self.engine._loop)
        fut.result(timeout=15.0)

        snap_v6 = self.engine.rig_v6.frame_snapshot()

        self.assertGreaterEqual(snap_v6["telemetry"]["cues_executed"], 5)
        self.assertGreater(snap_v6["telemetry"]["total_packets"], 40)
        self.assertTrue(h6076_multi_seg_seen, "Expected real 7-segment H6076 spatial variation in Maestro")
        self.assertTrue(h617a_multi_seg_seen, "Expected real 15-segment H617A spatial variation in Maestro")
        self.assertGreater(len(zengge_colors_seen), 2)

    def test_03_http_static_and_rest_api(self) -> None:
        # HTML & static frontend assets
        with urlopen(f"{self.base_url}/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            html = resp.read().decode("utf-8")
            self.assertIn("roomsync", html)
        self.assertIn("Activity Console", html)

        for asset, expected_mime in [
            ("/static/renderer.js", "javascript"),
            ("/static/app.js", "javascript"),
            ("/static/styles.css", "text/css"),
            ("/static/audio_preview.js", "javascript"),
        ]:
            with urlopen(f"{self.base_url}{asset}", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(expected_mime, resp.headers.get("Content-Type", ""))

        # Traversal protection
        with self.assertRaises(HTTPError) as ctx:
            urlopen(f"{self.base_url}/static/../concert_simulator.py", timeout=5)
        self.assertIn(ctx.exception.code, (403, 404))
        ctx.exception.close()

        # REST endpoints
        songs = self._get_json("/api/songs")
        self.assertGreaterEqual(len(songs["songs"]), 1)

        state = self._get_json("/api/state")
        self.assertEqual(state["active_song_id"], "afterglow")
        self.assertIn("v6", state["live"])

        # Transport seek while paused
        tr = self._post_json("/api/transport", {"action": "pause"})
        self.assertTrue(tr["paused"])
        tr = self._post_json("/api/transport", {"action": "seek", "time_s": 40.0})
        self.assertAlmostEqual(tr["time_s"], 40.0, places=1)
        self.assertTrue(tr["paused"])

        # Let 30 Hz background loop step both players to t=40.0s
        time.sleep(0.12)
        state_after = self._get_json("/api/state")
        self.assertTrue(state_after["transport"]["paused"])
        self.assertTrue(bool(state_after["live"]["v6"]["telemetry"]["active_section"]))

        # Invalid transport action returns 400
        with self.assertRaises(HTTPError) as ctx_bad:
            self._post_json("/api/transport", {"action": "warp_drive"})
        self.assertEqual(ctx_bad.exception.code, 400)
        ctx_bad.exception.close()

    def test_04_sse_stream_emits_live_dual_rig_frames(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/api/stream")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))

            # Read first SSE frame
            raw_line = resp.readline().decode("utf-8")
            while not raw_line.startswith("data: "):
                raw_line = resp.readline().decode("utf-8")
            frame = json.loads(raw_line[len("data: ") :])
            self.assertIn("v6", frame)
            self.assertIn("live_room", frame)
            self.assertIn("sync_cider", frame)
            self.assertEqual(len(frame["v6"]["h6076"]["segments"]), 7)
            self.assertEqual(len(frame["v6"]["h617a"]["segments"]), 15)
            self.assertEqual(len(frame["v6"]["zengge"]["color"]), 3)
        finally:
            conn.close()

    def test_05_reload_song_with_alternate_palette_via_api(self) -> None:
        res = self._post_json("/api/load", {"song_id": "afterglow", "palette": "cyber_neon", "density": "dense"})
        self.assertEqual(res["active_song_id"], "afterglow")
        self.assertEqual(res["active_palette"], "cyber_neon")
        self.assertEqual(res["active_density"], "dense")
        self.assertGreater(res["loaded"]["scorecard_v6"]["overall_score"], 60.0)
        self.assertTrue(res["can_recompose"])
        sparse = self._post_json("/api/load", {"song_id": "afterglow", "palette": "cyber_neon", "density": "sparse"})
        warm = self._post_json("/api/load", {"song_id": "afterglow", "palette": "warm_nostalgia", "density": "sparse"})
        self.assertLess(len(sparse["loaded"]["v6"]["cues"]), len(res["loaded"]["v6"]["cues"]))
        self.assertNotEqual(sparse["loaded"]["v6"]["palette_name"], warm["loaded"]["v6"]["palette_name"])
        self.assertNotEqual(
            [c["h617a_color"] for c in sparse["loaded"]["v6"]["cues"]],
            [c["h617a_color"] for c in warm["loaded"]["v6"]["cues"]],
        )

    def test_06_sync_api_and_artwork_proxy(self) -> None:
        res = self._post_json("/api/sync", {"sync_cider": False})
        self.assertFalse(res["sync_cider"])
        res2 = self._post_json("/api/sync", {"sync_cider": True})
        self.assertTrue(res2["sync_cider"])

        # Seed artwork proxy cache and verify GET /api/artwork serves bytes + 404 on miss
        with self.engine.mirror.artwork_cache._lock:
            self.engine.mirror.artwork_cache._items["deadbeef1234"] = (b"\x89PNG\r\n\x1a\n", "image/png")
        with urlopen(f"{self.base_url}/api/artwork?key=deadbeef1234", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "image/png")
            self.assertTrue(resp.read().startswith(b"\x89PNG"))

        with self.assertRaises(HTTPError) as ctx:
            urlopen(f"{self.base_url}/api/artwork?key=nonexistent", timeout=5)
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()


class TestLiveAppMirrorAndDesktopFlags(unittest.TestCase):
    def test_ingest_roomsync_state_mirrors_segments_power_and_cider_match(self) -> None:
        catalog = discover_song_catalog()
        self.assertEqual(match_catalog_song(catalog, "RoomSync", "Afterglow"), "afterglow")

        mirror = LiveAppMirror(catalog, app_url="http://127.0.0.1:8765", enable_cider_fallback=False)
        h6_segs = [
            [255, 100, 40],
            [240, 110, 50],
            [220, 120, 60],
            [180, 90, 120],
            [140, 80, 160],
            [100, 70, 200],
            [60, 50, 240],
        ]
        h1_segs = [[20 + i * 15, 180 - i * 8, 255 - i * 10] for i in range(15)]

        state_snap = {
            "schema_version": 1,
            "session": {"revision": 42},
            "control": {
                "selected_mode": "concert",
                "master_brightness": 95,
                "chill": False,
                "power": {"enabled": True},
            },
            "playback": {
                "title": "Afterglow",
                "artist": "RoomSync",
                "state": "paused",
                "position_s": 42.0,
                "duration_s": 178.34,
                "clock_source": "content",
                "artwork_url": None,
            },
            "lighting": {
                "mode": "provisional-concert",
                "fixtures": [
                    {
                        "id": "h6076",
                        "connected": True,
                        "color": [180, 90, 120],
                        "brightness": 92,
                        "segment_colors": h6_segs,
                    },
                    {
                        "id": "h617a",
                        "connected": True,
                        "color": [120, 120, 180],
                        "brightness": 84,
                        "segment_colors": h1_segs,
                    },
                    # Full-spectrum cyan on ZENGGE must pass through untouched
                    {
                        "id": "zengge",
                        "connected": True,
                        "color": [0, 240, 255],
                        "brightness": 78,
                        "segment_colors": None,
                    },
                ],
            },
            "show": {
                "selected": "provisional",
                "revision": "6.0",
                "active": True,
                "sections": [{"name": "7. Chorus 1", "start_s": 38.0, "end_s": 62.0}],
                "events": [{"time_s": 39.0, "label": "Chorus 1 — Kinetic Dialogue"}],
            },
            "generation": {"enabled": True, "status": {"state": "watching", "generation_stage": None}},
        }

        mirror.ingest_app_state(state_snap)
        snap = mirror.snapshot()
        self.assertEqual(snap["source"], "roomsync_app")
        self.assertEqual(snap["mode_label"], "Concert · Maestro")
        self.assertEqual(snap["playback"]["matched_song_id"], "afterglow")
        self.assertEqual(snap["telemetry"]["active_section"], "7. Chorus 1")
        self.assertEqual(snap["telemetry"]["active_cue_label"], "Chorus 1 — Kinetic Dialogue")
        self.assertEqual(snap["h6076"]["segments"], h6_segs)
        self.assertEqual(snap["h617a"]["segments"], h1_segs)
        self.assertEqual(snap["zengge"]["color"], [0, 240, 255])
        self.assertEqual(snap["zengge"]["brightness"], 78)

        # Single fixture disconnected -> only that fixture blacks out
        state_snap["lighting"]["fixtures"][2]["connected"] = False
        mirror.ingest_app_state(state_snap)
        snap_disc = mirror.snapshot()
        self.assertEqual(snap_disc["zengge"]["brightness"], 0)
        self.assertFalse(snap_disc["zengge"]["connected"])
        self.assertEqual(snap_disc["h6076"]["brightness"], 92)

        # Master Power OFF -> all 3 virtual fixtures black out cleanly
        state_snap["lighting"]["fixtures"][2]["connected"] = True
        state_snap["control"]["power"]["enabled"] = False
        mirror.ingest_app_state(state_snap)
        snap_off = mirror.snapshot()
        self.assertEqual(snap_off["mode_label"], "Power Off")
        self.assertEqual(snap_off["h6076"]["brightness"], 0)
        self.assertEqual(snap_off["h617a"]["brightness"], 0)
        self.assertEqual(snap_off["zengge"]["brightness"], 0)

    def test_desktop_cli_accepts_simulator_flags(self) -> None:
        parser = build_desktop_parser()
        args = parser.parse_args(["--dry-run", "--simulator", "--simulator-port", "8770"])
        self.assertTrue(args.dry_run)
        self.assertTrue(args.simulator)
        self.assertEqual(args.simulator_port, 8770)

    def test_autopilot_learned_song_auto_pairs_and_hot_reloads_in_simulator(self) -> None:
        from roomsync.audio.rhythm_analyzer import RhythmProfile

        sr = 48000
        dur_s = 12.0
        t = np.linspace(0.0, dur_s, int(sr * dur_s), endpoint=False, dtype=np.float32)
        # Synthetic pop groove with clear verse -> chorus energy lift
        env = np.where(t < 6.0, 0.18, 0.72).astype(np.float32)
        samples = (env * (0.6 * np.sin(2 * np.pi * 110.0 * t) + 0.4 * np.sin(2 * np.pi * 440.0 * t))).astype(np.float32)
        identity = {
            "track_id": "sim-pair-test-999",
            "title": "Thinking About You",
            "artist": "Faye Webster",
            "album": "Underdressed at the Symphony",
            "duration_ms": int(dur_s * 1000),
        }
        provenance = {
            "schema": "approximate-boundary-v1",
            "experimental": True,
            "independently_certified_complete_song": False,
            "absolute_boundary_error_bound_s": None,
            "selected_frames": len(samples),
            "crop_start_frame_in_window": 0,
            "first_selected_sample_qpc_s": 1.0,
            "method": "unit_test",
        }

        def fake_rhythm(sig, rate, *, artist, title, album, duration_s):
            beats = [round(i * 0.5, 3) for i in range(int(duration_s * 2))]
            downbeats = beats[::4]
            return RhythmProfile(
                artist=artist,
                title=title,
                album=album,
                duration_s=duration_s,
                beats=beats,
                downbeats=downbeats,
                estimated_bpm=120.0,
                median_ibi_s=0.5,
                is_complete=False,
            )

        pair_out = {}
        tl_dict, metrics = analyze_provisional(
            samples,
            identity,
            provenance,
            rhythm_analyzer=fake_rhythm,
            director_version=6,
            pair_out=pair_out,
        )
        self.assertEqual(metrics["executed_director_path"], "v6")
        self.assertEqual(pair_out.get("schema"), SIMULATOR_PAIR_SCHEMA)
        self.assertIn("timeline_v6", pair_out)
        self.assertEqual(len(pair_out["waveform"]["energy"]), 240)
        self.assertNotIn("samples", pair_out)

        with tempfile.TemporaryDirectory() as tmp:
            pairs_dir = Path(tmp) / "simulator-pairs"
            engine = DualConcertSimulationEngine(
                enable_live_mirror=False,
                enable_cider_fallback=False,
                pairs_dirs=[pairs_dir],
            )
            engine.start(initial_song="afterglow")
            try:
                v0 = engine._catalog_version
                self.assertIsNone(match_catalog_song(engine.catalog, "Faye Webster", "Thinking About You"))

                # Save newly learned Maestro entry and confirm hot-reload discovers it live
                saved_path = save_simulator_pair(pair_out, pairs_dir)
                self.assertTrue(saved_path.is_file())
                changed = engine.refresh_catalog_if_changed(force=True)
                self.assertTrue(changed)
                self.assertGreater(engine._catalog_version, v0)

                matched_id = match_catalog_song(engine.catalog, "Faye Webster", "Thinking About You")
                self.assertIsNotNone(matched_id)
                engine.load_song("afterglow", palette="cyber_neon", density="dense")
                loaded = engine.load_song(matched_id)
                self.assertFalse(loaded["can_recompose"])
                self.assertEqual(loaded["active_palette"], pair_out["v6_palette_name"])
                self.assertEqual(loaded["active_density"], "concert")
                self.assertEqual(loaded["preview_defaults"], {"palette": "cyber_neon", "density": "dense"})
                replay = engine.load_song(matched_id, palette="indie_twilight", density="sparse")
                self.assertEqual(replay["loaded"]["v6"], loaded["loaded"]["v6"])
                self.assertEqual(replay["active_density"], loaded["active_density"])
                self.assertEqual(sum(k[0] == matched_id for k in engine._cache), 1)
                self.assertTrue(engine.load_song("afterglow")["can_recompose"])
                self.assertEqual(loaded["active_song_id"], matched_id)
                self.assertEqual(loaded["loaded"]["song"]["source"], "learned")
                self.assertGreater(len(loaded["loaded"]["v6"]["cues"]), 0)
            finally:
                engine.stop()

    def test_activity_console_tailer_and_hidden_simulator_endpoint(self) -> None:
        import urllib.error
        import urllib.request
        from unittest.mock import patch

        from roomsync.desktop.state_api import StateAPI
        from roomsync.simulator.server import DesktopConsoleTailer

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "desktop.log"
            log.write_text(
                "\n".join(
                    [
                        "--- RoomSync Desktop session started (2026-12-17 16:00:00) ---",
                        "RoomSync Autopilot | Experimental generation ON (uncertified)",
                        "  * Found Govee H617A BLE: Govee_H617A_0002 [02:00:00:00:00:02]",
                        "Provisional cache: 10 recordings ready; 0 rejected.",
                        "[16:00:05] Now playing: No Vacation - Sad Valentine",
                        "[16:00:05] Lighting: provisional choreography playing with content synchronization",
                        "Kept live effects during clock change (-18 ms).",
                        "Generation: Capture armed; waiting for an eligible complete song. A song already in progress is skipped.",
                        "Generation: Capture armed; waiting for an eligible complete song. A song already in progress is skipped.",
                        "Error updating Govee H617A LED Strip to RGB(0,0,0): Discarded command from previous playback state.",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            tailer = DesktopConsoleTailer(log_path=log)
            snap = tailer.snapshot()
            entries = snap["entries"]
            cats = [e["category"] for e in entries]
            self.assertIn("system", cats)
            self.assertIn("lights", cats)
            self.assertIn("playback", cats)
            self.assertIn("concert", cats)
            # Duplicate heartbeats collapse cleanly into count == 2
            armed = [e for e in entries if "Capture armed" in e["title"]]
            self.assertEqual(len(armed), 1)
            self.assertEqual(armed[0]["count"], 2)
            # Noisy stale-frame discards are marked noisy=True
            stale = [e for e in entries if "stale frame" in e["title"].lower()]
            self.assertEqual(len(stale), 1)
            self.assertTrue(stale[0]["noisy"])

            # Clear resets entries and increments cleared_seq
            seq_after_clear = tailer.clear()
            self.assertEqual(tailer.snapshot()["entries"], [])
            self.assertEqual(tailer.snapshot()["cleared_seq"], seq_after_clear)

        # Verify hidden POST /api/v1/dev/simulator enforces token + intent auth
        api = StateAPI(0)
        api.thread.start()
        try:
            port = api.server.server_port
            origin = f"http://127.0.0.1:{port}"
            boot_req = urllib.request.Request(
                f"{origin}/api/v1/control-session",
                data=b"{}",
                method="POST",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": origin,
                    "Content-Type": "application/json",
                    "X-RoomSync-Intent": "open-simulator",
                },
            )
            with urllib.request.urlopen(boot_req, timeout=3) as resp:
                cap = json.loads(resp.read().decode("utf-8"))

            # Unauthenticated call must be rejected with 403
            bad_req = urllib.request.Request(
                f"{origin}/api/v1/dev/simulator",
                data=json.dumps(
                    {"session_id": cap["session_id"], "request_id": "r1", "intent": "open-simulator"}
                ).encode(),
                method="POST",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": origin,
                    "Content-Type": "application/json",
                    "X-RoomSync-Intent": "open-simulator",
                },
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()

            # Authenticated call invokes ensure_dev_simulator_open and returns 200 acknowledged
            with patch.object(api, "ensure_dev_simulator_open", return_value="http://127.0.0.1:8766/") as mock_open:
                ok_req = urllib.request.Request(
                    f"{origin}/api/v1/dev/simulator",
                    data=json.dumps(
                        {"session_id": cap["session_id"], "request_id": "r2", "intent": "open-simulator"}
                    ).encode(),
                    method="POST",
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Origin": origin,
                        "Content-Type": "application/json",
                        "X-RoomSync-Intent": "open-simulator",
                        "Authorization": f"Bearer {cap['token']}",
                    },
                )
                with urllib.request.urlopen(ok_req, timeout=3) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["status"], "acknowledged")
                self.assertEqual(body["url"], "http://127.0.0.1:8766/")
                mock_open.assert_called_once()
        finally:
            api.close()

    def test_catalog_skips_malformed_json_and_keeps_valid_radio_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            feat = root / "features"
            feat.mkdir()
            (feat / "broken.json").write_text("{not valid json", encoding="utf-8")
            (feat / "radio_1_live.json").write_text(
                json.dumps({"title": "Radio 1 Live", "artist": "Session", "duration_s": 120.0}),
                encoding="utf-8",
            )
            catalog = discover_song_catalog(root=root, extra_pairs_dirs=[])
            ids = [e.song_id for e in catalog]
            self.assertIn("afterglow", ids)
            self.assertIn("radio_1_live", ids)


if __name__ == "__main__":
    unittest.main()
