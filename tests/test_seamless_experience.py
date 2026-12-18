"""Regression tests for seamless startup, playback reliability, and live generation hot-swap."""
from __future__ import annotations

from array import array
import asyncio
from pathlib import Path
import queue
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from roomsync.automatic_generation import AutomaticGeneration
from roomsync.autopilot import Autopilot
from roomsync.autopilot_cache import ShowCache
from roomsync.cider import CiderClient
from roomsync.process_continuity import ProcessAudioPacket, ProcessSource
from roomsync.provisional_playback import ProvisionalCache
from roomsync.supervised_acquisition import Observation
from roomsync.unified import MockUnifiedLight, UnifiedLightingController
from tests import test_provisional_playback as m188
from tests.test_automatic_generation import completed, fake_analyzer, track


class SeamlessCiderParsingTests(unittest.TestCase):
    def test_negative_preroll_and_fallback_playback_time(self):
        payload = {
            "data": {
                "state": "playing",
                "time": {"currentTime": -0.012},
                "nowPlaying": {
                    "id": "t1",
                    "name": "Song",
                    "artistName": "Artist",
                    "albumName": "Album",
                    "durationInMillis": 180000,
                },
            }
        }
        parsed = CiderClient._parse_playback_payload(payload)
        self.assertEqual(parsed.current_time_s, 0.0)

        payload["data"]["time"] = {}
        payload["data"]["nowPlaying"]["currentPlaybackTime"] = 14.25
        parsed2 = CiderClient._parse_playback_payload(payload)
        self.assertEqual(parsed2.current_time_s, 14.25)


class SeamlessRecordingAndCaptureTests(unittest.TestCase):
    def test_win32_find_cider_root_runs_without_powershell(self):
        from roomsync import process_loopback
        with patch("roomsync.process_loopback.subprocess.run", side_effect=AssertionError("must not spawn powershell")):
            try:
                proc = process_loopback.find_cider_root()
                self.assertEqual(proc.name, "Cider.exe")
                self.assertGreater(proc.pid, 0)
            except RuntimeError as exc:
                self.assertIn("Expected one Cider host", str(exc))

    def test_waiting_for_cider_is_not_a_failure_and_wakes_instantly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = ProvisionalCache(root / "approximate-v1")
            cider_up = threading.Event()
            seen_capture = threading.Event()

            def selector():
                if not cider_up.is_set():
                    raise RuntimeError("Expected one Cider host; found 0. Capture unavailable.")
                return "mock-cider-root"

            class FakeEvents:
                failure = None
                def __init__(self): self.items = queue.Queue()
                def start(self): pass
                def stop(self): return True

            class FakeCapture:
                failure = None
                def __init__(self, r): self.items = queue.Queue()
                def start(self): seen_capture.set()
                def stop(self): return True
                def evidence(self): return {}

            svc = AutomaticGeneration(
                cache,
                evidence_dir=root / "receipts",
                capture_factory=FakeCapture,
                events_factory=FakeEvents,
                root_selector=selector,
                domain_check=lambda: {},
            )
            svc.start()
            try:
                deadline = time.perf_counter() + 2.0
                while svc.state != "waiting-for-cider" and time.perf_counter() < deadline:
                    time.sleep(0.01)
                self.assertEqual(svc.state, "waiting-for-cider")
                self.assertIsNone(svc.failure)

                # Cider launches -> notify wakes capture well under 0.3s (no 3s retry sleep)
                t0 = time.perf_counter()
                cider_up.set()
                svc.notify_cider_available()
                self.assertTrue(seen_capture.wait(0.5))
                self.assertLess(time.perf_counter() - t0, 0.4)
            finally:
                self.assertTrue(svc.stop())

    def test_idle_qpc_gap_reanchors_without_killing_capture_when_no_subscribers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = ProvisionalCache(root / "approximate-v1")
            cap_starts = 0
            cap_ref = {}

            class FakeEvents:
                failure = None
                def __init__(self): self.items = queue.Queue()
                def start(self): pass
                def stop(self): return True

            class FakeCapture:
                failure = None
                def __init__(self, r):
                    nonlocal cap_starts
                    cap_starts += 1
                    self.items = queue.Queue()
                    self.closed = False
                    cap_ref["cap"] = self
                def start(self): pass
                def stop(self):
                    self.closed = True
                    return True
                def evidence(self): return {}

            svc = AutomaticGeneration(
                cache,
                evidence_dir=root / "receipts",
                capture_factory=FakeCapture,
                events_factory=FakeEvents,
                root_selector=lambda: "mock-root",
                domain_check=lambda: {},
            )
            svc.start()
            try:
                deadline = time.perf_counter() + 2.0
                while not svc.ready and time.perf_counter() < deadline:
                    time.sleep(0.01)
                src = ProcessSource("idle-reanchor", 10, 123)
                p0 = ProcessAudioPacket(array("f", [0.0]) * 480, src, 100_000_000, 0, 0, time.perf_counter())
                p2 = ProcessAudioPacket(array("f", [0.0]) * 480, src, 100_200_000, 0, 0, time.perf_counter())
                cap_ref["cap"].items.put(p0)
                cap_ref["cap"].items.put(p2)
                deadline = time.perf_counter() + 2.0
                while not any(e.get("kind") == "idle_qpc_reanchor" for e in svc.events) and time.perf_counter() < deadline:
                    time.sleep(0.01)
                self.assertTrue(any(e.get("kind") == "idle_qpc_reanchor" for e in svc.events))
                self.assertIsNone(svc.failure)
                self.assertEqual(cap_starts, 1)
                self.assertFalse(cap_ref["cap"].closed)
            finally:
                self.assertTrue(svc.stop())


class SeamlessPlaybackAndHotSwapTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_absent_ble_fixture_does_not_delay_present_fixture_auto_connect(self):
        # Even if a present fixture missed the startup BLE scan, it still connects
        # automatically and clears disconnected_fixtures immediately while an absent
        # fixture is still timing out in parallel.
        present = MockUnifiedLight("Govee H617A LED Strip", "BLE", short_name="H617A", sim_latency_ms=0)
        present._found_in_scan = False
        absent_gate = asyncio.Event()
        absent = MockUnifiedLight("Govee H6076 Floor Lamp (BLE)", "BLE", short_name="H6076", sim_latency_ms=0)
        absent._found_in_scan = False

        async def slow_fail():
            await absent_gate.wait()
            raise RuntimeError("out of range")

        absent.connect = slow_fail

        with tempfile.TemporaryDirectory() as directory:
            controller = UnifiedLightingController([present, absent])
            runner = Autopilot(controller, ShowCache(Path(directory) / "verified"))
            runner.disconnected_fixtures.update({"h617a", "h6076"})
            task = asyncio.create_task(runner.connect_fixtures())
            deadline = time.perf_counter() + 1.0
            while not present.is_connected and time.perf_counter() < deadline:
                await asyncio.sleep(0.01)
            self.assertTrue(present.is_connected)
            self.assertNotIn("h617a", runner.disconnected_fixtures)
            self.assertIn("h6076", runner.disconnected_fixtures)
            self.assertFalse(task.done())
            absent_gate.set()
            await task
            self.assertIn("h6076", runner.disconnected_fixtures)
            self.assertFalse(absent.is_connected)
            await controller.disconnect_all()

    async def test_generation_worker_hot_swaps_show_live_for_returned_song(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = ProvisionalCache(root / "approximate-v1")
            service = AutomaticGeneration(cache, evidence_dir=root / "receipts", analyzer=fake_analyzer)
            verified = ShowCache(root / "verified")
            device = MockUnifiedLight("h6076", "mock", short_name="h6076", sim_latency_ms=0)
            controller = UnifiedLightingController([device])
            await controller.connect_all()
            runner = Autopilot(controller, verified, provisional_cache=cache, automatic_generation=service)

            # User went back to the track while generation is still running
            t0 = time.perf_counter()
            runner.observe(track(duration_ms=20000, current_time_s=6.0), now=t0)
            await runner.render_step(t0)
            self.assertEqual(runner.mode, "album-art-ambient")
            self.assertIsNone(runner.provisional)

            # Background generation finishes and publishes the bundle
            result = await asyncio.to_thread(service._generate, completed())
            path = Path(result["published_path"])
            await asyncio.to_thread(cache.admit_path, path)
            adopted = runner._adopt_published_provisional()
            self.assertTrue(adopted)
            self.assertIsNotNone(runner.provisional)
            self.assertEqual(runner.mode, "provisional-startup")

            # Smooth 0.6s crossfade completes into live concert player at 6s
            await runner.render_step(t0 + 0.1)
            await runner.render_step(t0 + 0.8)
            self.assertIsNotNone(runner.player)
            self.assertEqual(runner.show_starts, 1)
            await controller.disconnect_all()

    async def test_transient_bad_startup_poll_does_not_strand_provisional_playback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = ProvisionalCache(root / "approximate-v1")
            service = AutomaticGeneration(cache, evidence_dir=root / "receipts", analyzer=fake_analyzer)
            result = await asyncio.to_thread(service._generate, completed())
            await asyncio.to_thread(cache.admit_path, result["published_path"])

            verified = ShowCache(root / "verified")
            device = MockUnifiedLight("h6076", "mock", short_name="h6076", sim_latency_ms=0)
            controller = UnifiedLightingController([device])
            await controller.connect_all()

            created = []
            class TrackingSession(m188.FakeSession):
                def __init__(self, bundle, obs):
                    super().__init__(bundle, obs)
                    created.append(obs)

            runner = Autopilot(
                controller,
                verified,
                provisional_cache=cache,
                session_factory=TrackingSession,
            )
            worker = asyncio.create_task(runner.content_worker())
            try:
                t0 = time.perf_counter()
                # First Cider poll when song starts has rate=0 (buffering)
                bad_obs = Observation(t0, t0, track(duration_ms=20000, current_time_s=0.0), rate=0)
                runner.observe(bad_obs.track, t0, observation=bad_obs)
                await asyncio.sleep(0.04)
                # Must NOT spawn a DOA session on the buffering poll
                self.assertEqual(len(created), 0)

                # 100ms later Cider reports rate=1 -> session spawns & concert starts seamlessly!
                good_obs = Observation(t0 + 0.1, t0 + 0.1, track(duration_ms=20000, current_time_s=0.1), rate=1)
                runner.observe(good_obs.track, t0 + 0.1, observation=good_obs)
                deadline = time.perf_counter() + 1.0
                while runner.content_session is None and time.perf_counter() < deadline:
                    await asyncio.sleep(0.01)
                self.assertEqual(len(created), 1)
                self.assertEqual(runner.mode, "provisional-startup")
                await runner.render_step(t0 + 0.1)
                self.assertIsNotNone(runner.player)

                # Even if a transient startup transitionCompleted revokes the session, it auto-recovers!
                old_session = runner.content_session
                old_session.revoke("source_or_transition_event:playbackStatus.transitionCompleted")
                for dt in (0.2, 0.55):
                    obs = Observation(t0 + dt, t0 + dt, track(duration_ms=20000, current_time_s=dt), rate=1)
                    runner.observe(obs.track, t0 + dt, observation=obs)
                deadline = time.perf_counter() + 1.0
                while runner.content_session is old_session and time.perf_counter() < deadline:
                    await asyncio.sleep(0.01)
                self.assertIsNot(runner.content_session, old_session)
                self.assertGreaterEqual(runner._capture_recovery_attempts, 1)
            finally:
                runner.closed = True
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                await controller.disconnect_all()


if __name__ == "__main__":
    unittest.main()
