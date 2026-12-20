"""RoomSync desktop tests."""

from __future__ import annotations

import asyncio
import ctypes as ct
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from concurrent.futures import Future
from ctypes import wintypes as wt
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from roomsync.desktop.app import DesktopSupervisor, _is_pid_in_tree, ensure_frontend_dist
from roomsync.desktop.preferences import (
    load_preferences,
    save_preferences,
    snapshot_autopilot_preferences,
)
from roomsync.desktop.state_api import DEFAULT_STATIC_DIR, StateAPI, collect
from roomsync.desktop.window_frame import _Caption, _WindowPos
from roomsync.engine.autopilot import Autopilot, async_main
from roomsync.hardware.unified import MockUnifiedLight, UnifiedLightingController

from tests.fixtures import track


class _DummyCache:
    imported = 0
    rejected = 0

    def get(self, identity):
        return None

    def import_existing(self, directories):
        return None


class StateAPIStaticTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.dist = root / "dist"
        (self.dist / "assets").mkdir(parents=True)
        (self.dist / "index.html").write_text("<!doctype html><html><body>RoomSync</body></html>", encoding="utf-8")
        (self.dist / "assets" / "app.js").write_text('console.log("ok");', encoding="utf-8")
        (root / "secret.txt").write_text("outside-dist", encoding="utf-8")

        self.owner = Autopilot(
            UnifiedLightingController([MockUnifiedLight("Lamp", "SIM", short_name="H6076")]),
            _DummyCache(),
        )
        self.api = StateAPI(0, static_dir=self.dist)
        await self.api.publish(self.owner)
        self.api.thread.start()
        self.base = f"http://127.0.0.1:{self.api.server.server_port}"

    async def asyncTearDown(self):
        await asyncio.to_thread(self.api.close)

    def _get(self, path: str, host: str | None = None):
        headers = {"Host": host} if host else {}
        req = urllib.request.Request(self.base + path, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=2) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, dict(exc.headers), exc.read()

    async def test_serves_static_bundle_and_blocks_traversal(self):
        status, headers, body = await asyncio.to_thread(self._get, "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertIn(b"RoomSync", body)

        status, headers, body = await asyncio.to_thread(self._get, "/assets/app.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers.get("Content-Type", ""))
        self.assertEqual(body, b'console.log("ok");')

        status, _, _ = await asyncio.to_thread(self._get, "/?runtime=live")
        self.assertEqual(status, 200)

        for escape in ("/../secret.txt", "/..%2Fsecret.txt", "/assets/../../secret.txt", "/api/v1/unknown"):
            status, _, _ = await asyncio.to_thread(self._get, escape)
            self.assertEqual(status, 404, f"Expected 404 for {escape}")

        status, _, _ = await asyncio.to_thread(self._get, "/", "evil.example:8765")
        self.assertEqual(status, 403)

        status, _, body = await asyncio.to_thread(self._get, "/api/v1/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["schema_version"], 1)


class PreferencesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.prefs_path = self.root / "preferences.json"

    def test_load_validation_and_corrupt_resilience(self):
        self.assertEqual(load_preferences(self.prefs_path), {})
        self.prefs_path.write_text("{not valid json", encoding="utf-8")
        self.assertEqual(load_preferences(self.prefs_path), {})

        self.prefs_path.write_text(
            json.dumps(
                {
                    "autopilot": True,
                    "selected_mode": "invalid-mode",
                    "chill": "yes",
                    "master_brightness": 150,
                    "fixture_trims": {"h6076": 42, "unknown": 50, "zengge": -1},
                    "fixture_color_locks": {"h617a": [10, 20, 30], "h6076": [300, 0, 0]},
                }
            ),
            encoding="utf-8",
        )
        loaded = load_preferences(self.prefs_path)
        self.assertEqual(
            loaded,
            {
                "autopilot": True,
                "fixture_trims": {"h6076": 42},
                "fixture_color_locks": {"h617a": [10, 20, 30]},
            },
        )

    def test_save_and_round_trip(self):
        payload = {
            "autopilot": True,
            "selected_mode": "album-art",
            "chill": True,
            "master_brightness": 64,
            "fixture_trims": {"h6076": 80, "h617a": 55},
            "fixture_color_locks": {"h6076": [255, 100, 20], "zengge": None},
        }
        self.assertTrue(save_preferences(self.prefs_path, payload))
        self.assertEqual(load_preferences(self.prefs_path), payload)

    async def test_autopilot_persists_control_changes_and_restores_on_startup(self):
        controller = UnifiedLightingController(
            [
                MockUnifiedLight("Lamp", "SIM", short_name="H6076"),
                MockUnifiedLight("Strip", "SIM", short_name="H617A"),
            ]
        )
        generation = Mock(enabled=False)
        generation.set_enabled = lambda value: setattr(generation, "enabled", bool(value))
        runner = Autopilot(
            controller,
            _DummyCache(),
            automatic_generation=generation,
            preferences_file=self.prefs_path,
        )

        async def send(intent_payload):
            future = Future()
            runner.pending_mode_commands.append((intent_payload, future))
            await runner.render_step()
            res = future.result()
            self.assertEqual(res["status"], "acknowledged")

        await send({"request_id": "1", "intent": "set-autopilot", "autopilot": True})
        await send({"request_id": "2", "intent": "select-mode", "mode": "album-art"})
        await send({"request_id": "3", "intent": "set-chill", "chill": True})
        await send({"request_id": "4", "intent": "set-master", "master_brightness": 55})
        await send({"request_id": "5", "intent": "set-fixture-trim", "fixture": "h6076", "trim": 70})
        await send({"request_id": "6", "intent": "set-fixture-color", "fixture": "h617a", "color_lock": [12, 34, 56]})

        saved = load_preferences(self.prefs_path)
        self.assertTrue(saved["autopilot"])
        self.assertEqual(saved["selected_mode"], "album-art")
        self.assertTrue(saved["chill"])
        self.assertEqual(saved["master_brightness"], 55)
        self.assertEqual(saved["fixture_trims"], {"h6076": 70})
        self.assertEqual(saved["fixture_color_locks"], {"h617a": [12, 34, 56]})

        # Verify async_main restores saved preferences on startup.
        observed = []

        async def fake_run(owner, **kwargs):
            observed.append(snapshot_autopilot_preferences(owner))

        args = SimpleNamespace(
            state_api_port=0,
            experimental_provisional_playback=False,
            experimental_generation=False,
            preferences_file=self.prefs_path,
            cache_dir=self.root / "verified",
            provisional_cache_dir=self.root / "approximate-v1",
            json_status=True,
            dry_run=True,
            provisional_duration_exceptions=None,
            generation_evidence_dir=self.root / "receipts",
            evidence_output=None,
            provisional_startup="immediate",
            duration=0,
            stop_file=None,
        )
        provisional_cache = Mock(entries={}, rejected=[])
        api = Mock()
        api.publish = AsyncMock()
        api.thread = Mock()
        with (
            patch("roomsync.engine.autopilot.create_concert_controller", new=AsyncMock(return_value=controller)),
            patch("roomsync.engine.autopilot.ShowCache", return_value=_DummyCache()),
            patch("roomsync.audio.provisional_playback.ProvisionalCache", return_value=provisional_cache),
            patch("roomsync.desktop.state_api.StateAPI", return_value=api),
            patch("roomsync.engine.autopilot.Autopilot.run", new=fake_run),
        ):
            await async_main(args)

        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0], saved)


class DesktopSupervisorTests(unittest.TestCase):
    def test_build_command_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sup = DesktopSupervisor(
                port=8765,
                dry_run=True,
                preferences_file=root / "prefs.json",
                stop_file=root / "stop.flag",
                log_file=root / "desktop.log",
                python_exe=Path(sys.executable),
            )
            cmd = sup.build_command()
            self.assertIn("--state-api-port", cmd)
            self.assertIn("8765", cmd)
            self.assertIn("--dry-run", cmd)
            self.assertIn("--preferences-file", cmd)
            self.assertIn("--stop-file", cmd)

    def test_supervisor_real_dry_run_lifecycle_and_clean_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prefs_path = root / "prefs.json"
            log_path = root / "desktop.log"
            sup = DesktopSupervisor(
                port=0,
                dry_run=True,
                preferences_file=prefs_path,
                log_file=log_path,
            )
            try:
                proc = sup.start()
                snapshot = sup.wait_until_ready(timeout_s=15.0)
                self.assertTrue(_is_pid_in_tree(proc.pid, snapshot["session"]["pid"]))
                self.assertEqual(snapshot["schema_version"], 1)
                url = f"http://127.0.0.1:{sup.port}/"
                # Python-only CI runs the supervisor before the separate Vite build.
                if (DEFAULT_STATIC_DIR / "index.html").is_file():
                    with urllib.request.urlopen(url, timeout=2) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn("RoomSync", resp.read().decode("utf-8"))
                else:
                    with self.assertRaises(urllib.error.HTTPError) as missing:
                        urllib.request.urlopen(url, timeout=2)
                    self.assertEqual(missing.exception.code, 404)
            finally:
                rc = sup.stop(timeout_s=8.0)
            self.assertEqual(rc, 0)
            self.assertFalse(sup.stop_file.exists())

    def test_ensure_frontend_dist_raises_actionable_error_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "pnpm --dir ui"):
                ensure_frontend_dist(Path(tmp) / "missing-ui")

    def test_build_parser_supports_headless_smoke_test(self):
        from roomsync.desktop.app import build_parser

        args = build_parser().parse_args(["--dry-run", "--port", "0", "--smoke-test", "--headless"])
        self.assertTrue(args.dry_run)
        self.assertEqual(args.port, 0)
        self.assertTrue(args.smoke_test)
        self.assertTrue(args.headless)

    def test_fixture_trim_persists_across_mute_restart_and_unmute(self):
        from roomsync.desktop.preferences import (
            apply_preferences_to_autopilot,
            load_preferences,
            save_preferences,
            snapshot_autopilot_preferences,
        )
        from roomsync.engine.autopilot import Autopilot
        from roomsync.hardware.unified import UnifiedLightingController

        with tempfile.TemporaryDirectory() as tmp:
            prefs_path = Path(tmp) / "preferences.json"
            ap = Autopilot(UnifiedLightingController([]), None, client=None)
            ap.fixture_trims["h6076"] = 25
            saved = snapshot_autopilot_preferences(ap)
            saved["fixture_trims"]["h6076"] = 25
            self.assertTrue(save_preferences(prefs_path, saved))

            # Restart with persisted 25% fixture limit
            restarted = Autopilot(UnifiedLightingController([]), None, client=None)
            apply_preferences_to_autopilot(restarted, load_preferences(prefs_path))
            self.assertEqual(restarted.fixture_trims["h6076"], 25)

            # Mute master -> restart -> unmute restores 25% fixture limit
            restarted.master_brightness = 0
            self.assertTrue(save_preferences(prefs_path, snapshot_autopilot_preferences(restarted)))
            restarted_muted = Autopilot(UnifiedLightingController([]), None, client=None)
            apply_preferences_to_autopilot(restarted_muted, load_preferences(prefs_path))
            self.assertEqual(restarted_muted.master_brightness, 0)
            self.assertEqual(restarted_muted.fixture_trims["h6076"], 25)
            restarted_muted.master_brightness = 100
            self.assertEqual(restarted_muted.fixture_trims["h6076"], 25)


class WindowFrameTests(unittest.TestCase):
    def setUp(self):
        self.frame = object.__new__(_Caption)
        self.frame.user = Mock()
        self.frame.user.IsZoomed.return_value = False
        self.frame.comctl = Mock()
        self.frame.hwnd = 1
        self.frame._restoring = None

    def test_caption_respects_maximized_border(self):
        def native_frame(hwnd, msg, wp, lp):
            rect = wt.RECT.from_address(lp)
            rect.left += 8
            rect.top += 31
            return 0

        self.frame.comctl.DefSubclassProc.side_effect = native_frame
        for maximized, top in [(False, 1), (True, 8)]:
            self.frame.user.IsZoomed.return_value = maximized
            rect = wt.RECT(-100, -50, 1000, 600)
            self.frame._message(1, 0x83, 1, ct.addressof(rect), 1, 0)
            self.assertEqual((rect.left, rect.top), (-92, -50 + top))

    def test_restore_does_not_grow_by_caption_height(self):
        self.frame._caption_height = 30
        restored = _WindowPos(width=1266, height=780, flags=0x8000)
        resize = _WindowPos(width=1266, height=810)

        def native_resize(hwnd, msg, wp, lp):
            if msg == 0x47:
                self.frame._message(1, 0x46, 0, ct.addressof(resize), 1, 0)
            return 0

        self.frame.comctl.DefSubclassProc.side_effect = native_resize
        self.frame._message(1, 0x47, 0, ct.addressof(restored), 1, 0)
        self.assertEqual(resize.height, 780)
        # A user's subsequent resize to the same dimensions must still work.
        resize.height = 810
        self.frame._message(1, 0x46, 0, ct.addressof(resize), 1, 0)
        self.assertEqual(resize.height, 810)


class Cache:
    def get(self, identity):
        return None


class StateTests(unittest.IsolatedAsyncioTestCase):
    def owner(self):
        return Autopilot(UnifiedLightingController([MockUnifiedLight("Lamp", "SIM", short_name="H6076")]), Cache())

    async def test_schema_transition_and_missing(self):
        o = self.owner()
        s = collect(o, "test", 1)
        self.assertIsNone(s["playback"]["position_s"])
        self.assertIsNone(s["lighting"]["fixtures"][0]["color"])
        o.observe(track())
        a = collect(o, "test", 2)
        self.assertEqual(a["playback"]["clock_source"], "cider")
        self.assertEqual(a["playback"]["identity"]["track_id"], "catalog-1")
        o.observe(track(track_id="next", state="paused", current_time_s=3))
        b = collect(o, "test", 3)
        self.assertGreater(b["session"]["epoch"], a["session"]["epoch"])
        self.assertEqual(b["playback"]["state"], "paused")
        o.observe(None)
        self.assertIsNone(collect(o, "test", 4)["show"]["identity"])

    async def test_http_reads_and_lifecycle(self):
        o = self.owner()
        o.observe(track())
        api = StateAPI(0)
        await api.publish(o)
        api.thread.start()
        url = f"http://127.0.0.1:{api.server.server_port}/api/v1/state"

        def get():
            with urllib.request.urlopen(url, timeout=2) as r:
                return json.load(r)

        try:
            with patch.object(o.controller, "set_colors", side_effect=AssertionError("write")):
                a = await asyncio.to_thread(get)
                b = await asyncio.to_thread(get)
            self.assertEqual(a, b)
            await api.publish(o)
            self.assertEqual(json.loads(api.body)["session"]["revision"], 2)
            request = urllib.request.Request(url, data=b"{}", method="POST")
            with self.assertRaises(urllib.error.HTTPError) as error:
                await asyncio.to_thread(urllib.request.urlopen, request)
            self.assertEqual(error.exception.code, 404)
            error.exception.close()
            self.assertFalse(a["lighting"]["fixtures"][0]["physically_measured"])
            with self.assertRaises(OSError):
                StateAPI(api.server.server_port)
            o.closed = True
            await api.publish(o)
            self.assertTrue(json.loads(api.body)["session"]["shutdown"])
        finally:
            await asyncio.to_thread(api.close)
        self.assertFalse(api.thread.is_alive())

    async def test_content_clock_and_stale_player(self):
        from types import SimpleNamespace

        o = self.owner()
        o.observe(track())
        o.player_signature = o.signature
        o.player = SimpleNamespace(timeline=None, clock=SimpleNamespace(current_time=lambda: 7.5))
        self.assertEqual(collect(o, "s", 1)["playback"]["position_s"], 7.5)
        self.assertEqual(collect(o, "s", 1)["playback"]["clock_source"], "content")
        o.observe(track(track_id="different"))
        self.assertEqual(collect(o, "s", 2)["playback"]["clock_source"], "cider")

    async def test_collection_failure_isolated(self):
        o = self.owner()
        api = StateAPI(0)
        api.thread.start()
        try:
            with patch("roomsync.desktop.state_api.collect", side_effect=ValueError("bad")):
                task = asyncio.create_task(api.observe(o))
                await asyncio.sleep(0.02)
                o.closed = True
                await task
            self.assertEqual(api.error, "ValueError")
        finally:
            await asyncio.to_thread(api.close)

    async def test_fixture_output_error_detail_reported(self):
        o = self.owner()
        o.observe(track())
        o._record_output_failure("h6076", RuntimeError("Device not connected"))
        snap = collect(o, "s", 1)
        self.assertEqual(snap["lighting"]["failures"], 1)
        self.assertEqual(snap["lighting"]["last_output_error"], "RuntimeError")
        self.assertIn("h6076", snap["lighting"]["last_output_error_detail"])
        self.assertIn("Device not connected", snap["lighting"]["last_output_error_detail"])
        self.assertEqual(snap["lighting"]["fixtures"][0]["error_count"], 1)
        self.assertIn("Device not connected", snap["lighting"]["fixtures"][0]["last_error"])

    async def test_show_bpm_exposed_from_metadata_or_rhythm_alignment(self):
        from roomsync.engine.score_preview import extract_timeline_bpm

        self.assertIsNone(extract_timeline_bpm(None))
        self.assertEqual(extract_timeline_bpm({"metadata": {"bpm": 124.4}}), 124.4)
        self.assertIsNone(extract_timeline_bpm({"metadata": {"bpm": True}}))
        # Derive BPM from rhythm_alignment bar/beat anchors when metadata['bpm'] is None.
        anchored = {
            "timeline": {
                "metadata": {
                    "bpm": None,
                    "rhythm_alignment": {
                        "aligned_events": [
                            {"bar_index": 2, "beat_in_bar": 0, "target_time_s": 4.0},
                            {"bar_index": 6, "beat_in_bar": 0, "target_time_s": 12.0},
                            {"bar_index": 10, "beat_in_bar": 0, "target_time_s": 20.0},
                        ]
                    },
                }
            }
        }
        self.assertEqual(extract_timeline_bpm(anchored), 120.0)
        o = self.owner()
        o.observe(track())
        self.assertIsNone(collect(o, "s", 1)["show"]["bpm"])
        o.provisional = anchored
        self.assertEqual(collect(o, "s", 2)["show"]["bpm"], 120.0)

    async def test_animated_artwork_isolated_and_cancelled_across_rapid_skips(self):
        import threading

        from roomsync.audio.cider import AnimatedArtworkResolver, CiderClient

        o = self.owner()
        calls = []
        aborted = []
        entered = threading.Event()
        exited = threading.Event()

        class StubResolver(AnimatedArtworkResolver):
            def __init__(self):
                super().__init__(CiderClient(token="dummy"))

            def resolve(self, tr, abort_event=None):
                calls.append((tr.track_id, abort_event))
                if tr.track_id == "slow-a":
                    entered.set()
                    abort_event.wait(1.0)
                    aborted.append(abort_event.is_set())
                    exited.set()
                    return "https://mvod.itunes.apple.com/stale_a.mp4"
                url = f"https://mvod.itunes.apple.com/{tr.track_id}.mp4"
                self._store_cache(self.cache_key(tr), url)
                return url

        resolver = StubResolver()
        o = Autopilot(
            UnifiedLightingController([MockUnifiedLight("Lamp", "SIM", short_name="H6076")]),
            Cache(),
            motion_artwork_resolver=resolver,
        )
        worker = asyncio.create_task(o.motion_artwork_worker())
        try:
            tr_a1 = track(
                track_id="slow-a",
                catalog_id="101",
                album_url="https://music.apple.com/us/album/a/1001?i=101",
                artwork_url="https://is1-ssl.mzstatic.com/a.jpg",
            )
            tr_b = track(
                track_id="fast-b",
                catalog_id="202",
                album_url="https://music.apple.com/us/album/b/2002?i=202",
                artwork_url="https://is1-ssl.mzstatic.com/b.jpg",
            )
            tr_c = track(
                track_id="fast-c",
                catalog_id="303",
                album_url="https://music.apple.com/us/album/c/3003?i=303",
                artwork_url="https://is1-ssl.mzstatic.com/c.jpg",
            )
            tr_c2 = track(
                track_id="fast-c2",
                catalog_id="304",
                album_url="https://music.apple.com/us/album/c/3003?i=304",
                artwork_url="https://is1-ssl.mzstatic.com/c.jpg",
            )

            o.observe(tr_a1)
            for _ in range(40):
                if entered.is_set():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(entered.is_set(), "slow-a lookup should start in worker thread")
            o.observe(tr_b)
            await asyncio.sleep(0.03)  # Rapid skip before debounce finishes
            o.observe(tr_c)
            for _ in range(40):
                if exited.is_set() and o.animated_artwork_url == "https://mvod.itunes.apple.com/fast-c.mp4":
                    break
                await asyncio.sleep(0.02)

            self.assertTrue(exited.is_set())
            self.assertEqual(aborted, [True])
            self.assertEqual(o.animated_artwork_url, "https://mvod.itunes.apple.com/fast-c.mp4")
            self.assertFalse(any(cid == "fast-b" for cid, _ in calls))
            self.assertEqual(
                collect(o, "s", 1)["playback"]["animated_artwork_url"], "https://mvod.itunes.apple.com/fast-c.mp4"
            )
            # Same-album track switch preserves animated artwork synchronously via cache without extra resolve calls
            call_count_before = len(calls)
            o.observe(tr_c2)
            self.assertEqual(o.animated_artwork_url, "https://mvod.itunes.apple.com/fast-c.mp4")
            await asyncio.sleep(0.20)
            self.assertEqual(len(calls), call_count_before)
            # Idle clears animated_artwork_url cleanly
            o.observe(track(title="", artist="", album="", state="stopped", artwork_url=None))
            self.assertIsNone(collect(o, "s", 2)["playback"]["animated_artwork_url"])
        finally:
            o.closed = True
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
