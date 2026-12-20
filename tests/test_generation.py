"""RoomSync generation tests."""

import json
import queue
import tempfile
import threading
import time
import unittest
from array import array
from collections import deque
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from roomsync.audio.acquisition import MAX_SONG_DURATION_S, MAX_SONG_S, AcquisitionExperiment, Observation
from roomsync.audio.approx_acquisition import ProvisionalAcquisition, acquire, estimated_crop
from roomsync.audio.approx_alignment import MAX_FINGERPRINT_WORDS, compare, fingerprint
from roomsync.audio.approx_generation import analyze_provisional, load_bundle, store_bundle, supervised_analysis
from roomsync.audio.auto_generation import AutomaticGeneration, ReadyAcquisition
from roomsync.audio.cider import CiderTrack
from roomsync.audio.content_sync import ContentClock
from roomsync.audio.continuity import ProcessAudioPacket, ProcessSource
from roomsync.audio.provisional_playback import ProvisionalCache, handoff_safety
from roomsync.audio.rhythm_analyzer import RhythmProfile
from roomsync.engine.autopilot import Autopilot
from roomsync.engine.cache import ShowCache, TrackIdentity, compatible_timeline
from roomsync.engine.choreography import ChoreographyPlayer, ChoreographyTimeline
from roomsync.hardware.unified import MockUnifiedLight, UnifiedLightingController

from tests.fixtures import show, track
from tests.test_audio_capture import fill, observe, packet
from tests.test_content_sync import authored, bundle


def completed():
    signal = authored(23, 189)
    e = ProvisionalAcquisition(max_song_s=300)
    source = ProcessSource("authored-189", 10, 123)

    def fill(start, end):
        for i in range(start, end):
            e.ingest(
                ProcessAudioPacket(
                    array("f", signal[i * 480 : (i + 1) * 480]),
                    source,
                    100_000_000 + i * 100000,
                    0,
                    0,
                    10 + i * 0.01 + 0.012,
                )
            )

    fill(0, 20)
    e.observe(Observation(10.09, 10.1, track(duration_ms=20000, state="paused")))
    e.observe(Observation(10.19, 10.2, track(duration_ms=20000)))
    fill(20, 2250)
    for second in range(1, 21):
        stamp = 10.2 + second
        e.observe(Observation(stamp - 0.01, stamp, track(duration_ms=20000, current_time_s=float(second))))
    e.observe(Observation(30.29, 30.3, track(duration_ms=20000, current_time_s=20.0, state="paused")))
    e.observe(Observation(31.29, 31.3, track(duration_ms=20000, current_time_s=20.0, state="paused")))
    e.observe(Observation(32.29, 32.3, track(duration_ms=20000, current_time_s=20.0, state="paused")))
    e.tick(32.4)
    assert e.done and not e.failure, e.failure
    return e


def fake_analyzer(samples, identity, provenance, *, cancel_event):
    entry = bundle()
    timeline = entry["timeline"]
    timeline.update(title=identity["title"], artist=identity["artist"], duration_s=identity["duration_ms"] / 1000)
    timeline["metadata"].update(
        track_id=identity["track_id"],
        album=identity["album"],
        approximate_acquisition=provenance,
        input_integrity=dict(full_song_suitable=False, alignment=provenance),
    )
    return dict(timeline=timeline, metrics=dict(authored_control=True, cues=2), worker=dict(mock=True))


class Publication(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cache = ProvisionalCache(self.root / "approximate-v1")
        self.service = AutomaticGeneration(self.cache, evidence_dir=self.root / "receipts", analyzer=fake_analyzer)

    def tearDown(self):
        self.temp.cleanup()

    def test_acquired_payload_publishes_derived_only_then_live_admit(self):
        e = completed()
        record = self.service._generate(e)
        self.assertNotIn("generation_failure", record)
        self.assertTrue(record["pcm_released"])
        self.assertFalse(e.window)
        path = Path(record["published_path"])
        saved = load_bundle(path)
        self.assertFalse(saved["independently_certified_complete_song"])
        self.assertIsNone(saved["provenance"]["absolute_boundary_error_bound_s"])
        self.assertIsNone(self.cache.get(e.identity))
        self.assertTrue(self.cache.admit_path(path))
        self.assertFalse(self.cache.admit_path(path))
        self.assertIsNotNone(self.cache.get(e.identity))
        native = json.loads(Path(record["native_evidence"]).read_text())
        self.assertIn("qpc_100ns", native["packets"][0])
        self.assertEqual(native["packets"][0]["device_position_raw"], 0)
        self.assertFalse(native["pcm_saved"])
        self.assertFalse(any(p.suffix in (".wav", ".pcm", ".npy") for p in self.root.rglob("*")))

    def test_duplicate_analysis_cannot_publish_another_bundle(self):
        first = self.service._generate(completed())
        second = self.service._generate(completed())
        self.assertIn("published_path", first)
        self.assertEqual(second["generation_failure"], "recording_already_published")
        self.assertEqual(len(list(self.cache.directory.glob("*.json"))), 1)

    def test_analysis_failure_does_not_publish_and_releases_pcm(self):
        def fail(*args, **kw):
            raise RuntimeError("authored worker failure")

        self.service.analyzer = fail
        record = self.service._generate(completed())
        self.assertIn("worker failure", record["generation_failure"])
        self.assertTrue(record["pcm_released"])
        self.assertEqual(list(self.cache.directory.glob("*.json")), [])

    def test_cancelled_work_cannot_publish(self):
        self.service.stopped.set()
        e = completed()
        record = self.service._generate(e)
        self.assertEqual(record["generation_failure"], "analysis_cancelled")
        self.assertFalse(e.window)

    def test_incomplete_take_is_not_repaired(self):
        e = completed()
        e.fail("seek_or_replay")
        record = self.service._generate(e)
        self.assertEqual(record["generation_failure"], "candidate_not_eligible")
        self.assertTrue(record["pcm_released"])

    def test_capacity_or_verified_precedence_prevents_analyzer_launch(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("must not analyze")

        self.service.analyzer = forbidden
        self.cache.namespace_count = self.service.max_cache_count
        record = self.service._generate(completed())
        self.assertEqual(record["generation_failure"], "provisional_cache_capacity")
        self.cache.namespace_count = 0
        self.cache.namespace_bytes = self.service.max_cache_bytes + 1
        record = self.service._generate(completed())
        self.assertEqual(record["generation_failure"], "provisional_cache_capacity")
        self.cache.namespace_bytes = 0

        class Verified:
            def get(self, identity):
                return object()

        self.service.verified_cache = Verified()
        record = self.service._generate(completed())
        self.assertEqual(record["generation_failure"], "verified_show_available")

    def test_rejected_outgoing_take_does_not_discard_real_incoming_zero(self):
        e = Readiness().prepared()
        old = track(track_id="old", title="old", duration_ms=20000, current_time_s=3.0)
        prior = Observation(13.19, 13.2, old)
        e.identity = TrackIdentity.from_track(old)
        e.previous = prior
        self.service._roll = deque(p for _, p in e.window)
        incoming = Observation(13.29, 13.3, track(duration_ms=20000, current_time_s=0.02))
        fresh = self.service.consider(e, incoming, True, False, prior)
        self.assertEqual(self.service.records[-1]["failure"], "early_track_change_or_skip")
        self.assertFalse(e.window)
        self.assertIsNone(fresh.failure)
        fresh.observe(Observation(13.39, 13.4, track(duration_ms=20000, current_time_s=0.03)))
        self.assertEqual(fresh.identity.track_id, "catalog-1")
        self.assertIs(fresh.start_pair[0], prior)

    def test_busy_analyzer_does_not_block_next_complete_beginning(self):
        e = Readiness().prepared()
        before = Observation(13.19, 13.2, track(duration_ms=20000, state="paused"))
        e.wait_observation(before)
        first = Observation(13.29, 13.3, track(duration_ms=20000))
        self.service.consider(e, first, True, True, before)
        self.assertIsNotNone(e.identity)
        self.assertIsNone(e.failure)
        self.assertIs(e.start_pair[1], first)

    def test_completed_take_backpressure_releases_pcm_without_executor_queue(self):
        from concurrent.futures import Future

        class Forbidden:
            def submit(self, *args):
                raise AssertionError("no queued analysis")

        busy = Future()
        take = completed()
        self.assertIs(self.service.finish_take(take, busy, Forbidden()), busy)
        self.assertFalse(take.window)
        self.assertEqual(self.service.records[-1]["generation_failure"], "analysis_busy_backpressure")

    def test_incoming_zero_is_observed_while_outgoing_end_stabilizes(self):
        outgoing = Readiness().prepared()
        prior = Observation(13.19, 13.2, track(track_id="old", title="old", duration_ms=20000, current_time_s=20.0))
        outgoing.identity = TrackIdentity.from_track(prior.track)
        outgoing.previous = prior
        first = Observation(13.29, 13.3, track(duration_ms=20000, current_time_s=0.0))
        outgoing.observe(first)
        self.assertIsNotNone(outgoing.pending_handoff)
        self.service._roll = deque(p for _, p in outgoing.window)
        incoming = self.service.begin_incoming(outgoing, first, True, prior)
        second = Observation(13.39, 13.4, track(duration_ms=20000, current_time_s=0.01))
        outgoing.observe(second)
        incoming.observe(second)
        self.assertIsNotNone(outgoing.end_pair)
        self.assertIsNone(incoming.failure)
        self.assertEqual(incoming.identity.track_id, "catalog-1")
        self.assertIs(incoming.start_pair[1], first)
        self.assertIs(outgoing.end_pair[1], first)
        self.assertTrue(outgoing.window)
        self.assertTrue(incoming.window)

    def test_blocked_analyzer_and_next_acquisition_have_independent_pcm_ownership(self):
        from concurrent.futures import ThreadPoolExecutor

        entered = threading.Event()
        release = threading.Event()
        original = self.service.analyzer

        def slow(*args, **kwargs):
            entered.set()
            release.wait(3)
            return original(*args, **kwargs)

        self.service.analyzer = slow
        first = completed()
        with ThreadPoolExecutor(max_workers=1) as worker:
            future = self.service.finish_take(first, None, worker)
            try:
                self.assertTrue(entered.wait(2))
                second = Readiness().prepared()
                before = Observation(13.19, 13.2, track(state="paused", duration_ms=20000))
                second.wait_observation(before)
                self.service.consider(second, Observation(13.29, 13.3, track(duration_ms=20000)), True, True, before)
                self.assertIsNotNone(second.identity)
                self.assertTrue(second.window)
                self.assertFalse(future.done())
            finally:
                release.set()
            self.assertIn("published_path", future.result(timeout=3))
            self.assertFalse(first.window)
            self.assertTrue(second.window)

    def test_invalid_numeric_evidence_cannot_stop_the_next_valid_generation(self):
        take = completed()
        take.fail("metadata_missing_or_invalid")
        take.events.append(dict(kind="invalid_metadata", raw_position_s=float("nan")))
        self.service._record(self.service._generate(take))
        json.dumps(self.service.evidence(), allow_nan=False)
        self.assertEqual(self.service.records[-1]["events"][-1]["raw_position_s"], {"raw_nonfinite": "nan"})
        following = self.service._generate(completed())
        self.assertIn("published_path", following)
        self.assertTrue(following["pcm_released"])


class Readiness(unittest.TestCase):
    def prepared(self):
        e = ReadyAcquisition(max_song_s=300)
        for i in range(340):
            e.ingest(
                ProcessAudioPacket(
                    array("f", [0.1]) * 480,
                    ProcessSource("ready", 10, 123),
                    100_000_000 + i * 100000,
                    0,
                    0,
                    10 + i * 0.01 + 0.012,
                )
            )
        return e

    def test_idle_other_recording_to_playing_zero_uses_real_preroll(self):
        e = self.prepared()
        e.wait_observation(Observation(13.19, 13.2, track(track_id="old", state="stopped", duration_ms=20000)))
        e.observe(Observation(13.29, 13.3, track(duration_ms=20000)))
        self.assertIsNone(e.failure)
        self.assertEqual(e.identity.track_id, "catalog-1")
        self.assertIn("idle-zero", e.start_kind)

    def test_missing_opening_is_rejected_even_with_valid_identity(self):
        e = self.prepared()
        e.window.clear()
        e.pcm_bytes = 0
        e.wait_observation(Observation(13.19, 13.2, track(state="paused", duration_ms=20000)))
        e.observe(Observation(13.29, 13.3, track(duration_ms=20000)))
        self.assertEqual(e.failure, "no_audio_preroll")

    def test_natural_end_or_distinct_recording_zero_can_start_a_fresh_take(self):
        for final, accepted in ((19.6, True), (4.0, True)):
            e = self.prepared()
            for i, position in enumerate((final - 3, final - 2, final - 1, final)):
                stamp = 10.2 + i
                e.wait_observation(
                    Observation(stamp - 0.01, stamp, track(track_id="old", duration_ms=20000, current_time_s=position))
                )
            e.observe(Observation(13.29, 13.3, track(duration_ms=20000)))
            self.assertEqual(e.failure is None, accepted)

    def test_same_recording_seek_to_zero_is_not_a_new_recording(self):
        e = self.prepared()
        e.wait_observation(Observation(13.19, 13.2, track(duration_ms=20000, current_time_s=19.9)))
        e.observe(Observation(13.29, 13.3, track(duration_ms=20000)))
        self.assertIsNotNone(e.failure)

    def test_stale_incoming_counter_is_unassigned_until_real_zero_and_confirmation(self):
        e = self.prepared()
        prior = Observation(13.19, 13.2, track(track_id="old", duration_ms=20000, current_time_s=3.0))
        e.wait_observation(prior)
        e.observe(Observation(13.29, 13.3, track(duration_ms=20000, current_time_s=4.066)))
        self.assertIsNone(e.identity)
        e.observe(Observation(13.49, 13.5, track(duration_ms=20000, current_time_s=0.0)))
        self.assertIsNone(e.identity)
        e.observe(Observation(13.59, 13.6, track(duration_ms=20000, current_time_s=0.0)))
        self.assertIsNone(e.failure)
        self.assertIs(e.start_pair[0], prior)
        self.assertEqual(e.start_pair[1].track.current_time_s, 0.0)

    def test_new_recording_without_observed_zero_remains_ineligible(self):
        e = self.prepared()
        e.wait_observation(Observation(13.19, 13.2, track(track_id="old", duration_ms=20000, current_time_s=3.0)))
        e.observe(Observation(13.29, 13.3, track(duration_ms=20000, current_time_s=4.0)))
        e.tick(15.31)
        self.assertEqual(e.failure, "incoming_zero_not_observed")
        self.assertIsNone(e.identity)

    def test_crossfade_still_rejects_an_otherwise_ready_zero_start(self):
        e = self.prepared()
        e.wait_observation(Observation(13.19, 13.2, track(track_id="old", state="stopped", duration_ms=20000)))
        e.source_event(
            13.21,
            dict(
                type="playbackStatus.transitionStarted", data=dict(mode="crossfade", to="catalog-1", **{"from": "old"})
            ),
        )
        e.observe(Observation(13.29, 13.3, track(duration_ms=20000)))
        self.assertEqual(e.failure, "candidate_participated_in_overlapping_transition")

    def at_end(self):
        e = ReadyAcquisition(max_song_s=300)
        source = ProcessSource("end", 10, 123)

        def fill(start, end):
            for i in range(start, end):
                e.ingest(
                    ProcessAudioPacket(
                        array("f", [0.1]) * 480, source, 100_000_000 + i * 100000, 0, 0, 10 + i * 0.01 + 0.012
                    )
                )

        fill(0, 120)
        e.observe(Observation(11.09, 11.1, track(duration_ms=20000, state="paused")))
        e.observe(Observation(11.19, 11.2, track(duration_ms=20000)))
        fill(120, 2500)
        for i in range(1, 21):
            e.observe(Observation(11.19 + i, 11.2 + i, track(duration_ms=20000, current_time_s=float(i))))
        return e

    def next_obs(self, stamp, position=20.0, state="paused", identity="next"):
        return Observation(
            stamp - 0.01,
            stamp,
            track(track_id=identity, title=identity, duration_ms=30000, current_time_s=position, state=state),
        )

    def test_exact_paused_stale_counter_can_wait_for_two_real_zero_observations(self):
        e = self.at_end()
        first = self.next_obs(31.3)
        e.observe(first)
        for stamp in (31.6, 32.0, 32.5, 33.0, 34.0):
            e.observe(self.next_obs(stamp))
            e.tick(stamp)
        self.assertIsNone(e.failure)
        self.assertEqual(e.handoff_wait_limit_s(), 5.0)
        e.observe(self.next_obs(34.05, 20.0, state="playing"))
        self.assertIsNone(e.failure)
        self.assertIsNone(e.end_pair)
        e.observe(self.next_obs(34.1, 0.0))
        self.assertIsNone(e.end_pair)
        e.observe(self.next_obs(34.2, 0.0))
        e.tick(34.3)
        self.assertTrue(e.done)
        self.assertIsNone(e.failure)
        self.assertIs(e.end_pair[1], first)

    def test_stale_wait_still_rejects_changed_playing_and_timed_out_metadata(self):
        for obs, reason in (
            (self.next_obs(32.0, 19.0), "changed_stale_handoff_counter"),
            (self.next_obs(32.0, 20.01, "playing"), "changed_stale_handoff_counter"),
            (self.next_obs(32.0, 20.0, identity="other"), "handoff_identity_or_metadata_changed"),
        ):
            e = self.at_end()
            e.observe(self.next_obs(31.3))
            e.observe(obs)
            self.assertEqual(e.failure, reason)
        e = self.at_end()
        e.observe(self.next_obs(31.3))
        e.tick(36.31)
        self.assertEqual(e.failure, "next_track_metadata_did_not_stabilize")


class Events:
    failure = None

    def __init__(self):
        self.items = queue.Queue()

    def start(self):
        pass

    def stop(self):
        return True


class Captures:
    count = 0

    def __init__(self, *args):
        self.items = queue.Queue()
        self.failure = None
        self.closed = False
        Captures.count += 1

    def start(self):
        pass

    def stop(self):
        self.closed = True
        return True

    def evidence(self):
        return dict(mock=True, closed=self.closed)


class CaptureOwnership(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.cache = ProvisionalCache(root / "approximate-v1")
        Captures.count = 0
        self.capture = None

        def factory(*args):
            self.capture = Captures()
            return self.capture

        self.service = AutomaticGeneration(
            self.cache,
            evidence_dir=root / "receipts",
            capture_factory=factory,
            events_factory=Events,
            root_selector=lambda: None,
            domain_check=lambda: None,
            analyzer=fake_analyzer,
        )
        self.service.start()
        self.wait(lambda: self.service.ready)

    def tearDown(self):
        self.assertTrue(self.service.stop())
        self.temp.cleanup()

    def wait(self, predicate):
        end = time.perf_counter() + 2
        while not predicate():
            self.assertLess(time.perf_counter(), end)
            time.sleep(0.002)

    def packet(self, index):
        return ProcessAudioPacket(
            array("f", [0.1]) * 480,
            ProcessSource("test-189", 10, 123),
            100_000_000 + index * 100000,
            0,
            0,
            time.perf_counter(),
        )

    def test_two_readers_share_exact_packets_and_one_native_capture(self):
        first = self.service.capture_subscription()
        second = self.service.capture_subscription()
        first.start()
        second.start()
        self.capture.items.put(self.packet(0))
        self.assertEqual(first.items.get(timeout=1).qpc_100ns, second.items.get(timeout=1).qpc_100ns)
        self.assertEqual(Captures.count, 1)
        first.stop()
        self.assertFalse(self.capture.closed)
        second.stop()

    def test_waiting_ring_is_bounded_without_retaining_whole_songs(self):
        for i in range(900):
            self.capture.items.put(self.packet(i))
        self.wait(lambda: self.service.peak_pcm_bytes > 0 and self.capture.items.empty())
        self.assertLessEqual(self.service.peak_pcm_bytes, 3.03 * 48000 * 4)

    def test_qpc_gap_retires_the_epoch_and_invalidates_readers(self):
        reader = self.service.capture_subscription()
        reader.start()
        self.capture.items.put(self.packet(0))
        self.capture.items.put(self.packet(2))
        self.wait(lambda: self.service.failure is not None)
        self.assertEqual(self.service.failure, "qpc_gap_or_overlap")
        self.assertIsNotNone(reader.failure)
        self.assertTrue(self.capture.closed)
        reader.stop()

    def test_metadata_overflow_is_bounded_and_fails_closed(self):
        stamp = time.perf_counter()
        obs = Observation(stamp, stamp, track())
        for _ in range(40):
            self.service.feed(obs, False)
        self.assertLessEqual(self.service.metadata.qsize(), 32)
        self.wait(lambda: bool(self.service.events))

    def test_in_progress_unknown_has_no_candidate(self):
        self.capture.items.put(self.packet(0))
        stamp = time.perf_counter()
        self.service.feed(Observation(stamp, stamp, track(current_time_s=5.0)), True)
        time.sleep(0.02)
        self.assertIsNone(self.service.active_identity)


class DiscoveryLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_slow_generation_does_not_block_verified_rendering_or_metadata(self):
        import asyncio

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = ProvisionalCache(root / "approximate-v1")
            started = threading.Event()
            release = threading.Event()

            def slow(*args, **kwargs):
                started.set()
                if not release.wait(3):
                    raise RuntimeError("mock analysis release timeout")
                return fake_analyzer(*args, **kwargs)

            service = AutomaticGeneration(cache, evidence_dir=root / "receipts", analyzer=slow)
            verified = ShowCache(root / "verified")
            verified._store_existing(show(), "authored")
            device = MockUnifiedLight("h6076", "mock", short_name="h6076", sim_latency_ms=0)
            controller = UnifiedLightingController([device])
            await controller.connect_all()
            runner = Autopilot(controller, verified, provisional_cache=cache)
            take = await asyncio.to_thread(completed)
            work = asyncio.create_task(asyncio.to_thread(service._generate, take))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                for _ in range(5):
                    runner.observe(track())
                    await runner.render_step()
                self.assertEqual(runner.mode, "cached-concert")
                self.assertEqual(runner.show_starts, 1)
                self.assertGreater(device.send_count, 0)
                self.assertFalse(work.done())
            finally:
                release.set()
                await work
                await controller.disconnect_all()

    async def test_large_phase_transfer_requires_identical_known_scene_and_same_cue(self):
        data = bundle()["timeline"]
        timeline = ChoreographyTimeline.from_dict(data)
        old = ContentClock(0, None, now=lambda: 4.0)
        target = ContentClock(0, None, now=lambda: 5.12)
        player = ChoreographyPlayer(timeline, UnifiedLightingController([]), old)
        await player.step()
        colors, levels = timeline.reconstruct_scene_at(5.12)
        check = handoff_safety(player, target, colors, levels)
        self.assertTrue(check["safe"])
        self.assertTrue(check["large_phase_identical_scene"])
        shifted = dict(colors)
        shifted["h6076"] = tuple(v + 1 for v in colors["h6076"])
        self.assertEqual(handoff_safety(player, target, shifted, levels)["reason"], "large_clock_discontinuity")
        target.now = lambda: 2.99
        self.assertEqual(handoff_safety(player, target, colors, levels)["reason"], "cue_cursor_would_change")

    async def test_stop_request_uses_normal_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stop = root / "request"
            stop.write_text("stop")
            device = MockUnifiedLight("h6076", "mock", short_name="h6076", sim_latency_ms=0)
            controller = UnifiedLightingController([device])
            runner = Autopilot(controller, ShowCache(root / "verified"))
            await runner.run(duration=1, stop_file=stop)
            self.assertTrue(runner.closed)
            self.assertFalse(device.is_connected)
            self.assertEqual(device.last_brightness, 20)

    async def test_publication_hot_swaps_into_current_song_without_replaying_past_cues(self):
        import asyncio

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = ProvisionalCache(root / "approximate-v1")
            service = AutomaticGeneration(cache, evidence_dir=root / "receipts", analyzer=fake_analyzer)
            verified = ShowCache(root / "verified")
            device = MockUnifiedLight("h6076", "mock", short_name="h6076", sim_latency_ms=0)
            controller = UnifiedLightingController([device])
            await controller.connect_all()
            runner = Autopilot(controller, verified, provisional_cache=cache, automatic_generation=service)
            runner.observe(track(duration_ms=20000, current_time_s=4.0))
            await runner.render_step()
            self.assertEqual(runner.mode, "album-art-ambient")
            result = await asyncio.to_thread(service._generate, completed())
            await asyncio.to_thread(cache.admit_path, result["published_path"])
            # Returning to / staying on the track while generation finishes adopts the show live.
            now = time.perf_counter()
            runner.observe(track(duration_ms=20000, current_time_s=5.0), now=now)
            self.assertEqual(runner.mode, "provisional-startup")
            # First render starts smooth 0.6s crossfade; after 0.7s player starts cleanly at 5s.
            await runner.render_step(now)
            await runner.render_step(now + 0.7)
            self.assertIsNotNone(runner.player)
            self.assertEqual(runner.show_starts, 1)
            await controller.disconnect_all()


class Cancellation(unittest.TestCase):
    def test_cancel_closes_job_before_waiting_on_child_pipes(self):
        import subprocess

        cancelled = threading.Event()
        order = []

        class Process:
            returncode = None
            _handle = 123

            def poll(self):
                return self.returncode

            def communicate(self, input=None, timeout=None):
                if input is not None:
                    cancelled.set()
                    raise subprocess.TimeoutExpired("mock", 0.2)
                order.append("pipes_joined")
                return b"", b""

            def kill(self):
                order.append("kill")
                self.returncode = -9

        process = Process()

        class Kernel:
            def CloseHandle(self, handle):
                order.append("job_closed")
                process.returncode = -9

        with (
            patch("roomsync.audio.approx_generation._resolve_ml_python", return_value=Path(__file__)),
            patch("roomsync.audio.approx_generation.subprocess.Popen", return_value=process),
            patch("roomsync.audio.approx_generation.analysis_job", return_value=(Kernel(), 1)),
        ):
            with self.assertRaisesRegex(RuntimeError, "analysis_cancelled"):
                supervised_analysis(array("f", [0.1]) * 480, {}, {}, cancel_event=cancelled)
        self.assertEqual(order, ["job_closed", "pipes_joined"])


class CacheCompactionAndBounds(unittest.TestCase):
    def test_provisional_cache_allows_more_than_48_songs_and_24mb_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = ProvisionalCache(Path(directory) / "approximate-v1")
            self.assertGreaterEqual(cache.max_count, 512)
            self.assertGreaterEqual(cache.max_bytes, 256 * 1024 * 1024)
            service = AutomaticGeneration(cache, evidence_dir=Path(directory) / "receipts")
            cache.namespace_count = 48
            cache.namespace_bytes = 25 * 1024 * 1024
            self.assertFalse(service._cache_full())


class InstalledGenerationTests(unittest.TestCase):
    def test_missing_model_or_dependencies_are_reported_before_worker_launch(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("roomsync.audio.approx_generation.INSTALLED", True),
            patch("roomsync.audio.approx_generation.Path.home", return_value=Path(directory)),
            patch("roomsync.audio.approx_generation.find_spec") as dependency,
            patch("roomsync.audio.approx_generation.subprocess.Popen") as launch,
        ):
            for found, reason in ((None, "beat_this_dependencies_missing"), (object(), "beat_this_model_missing")):
                dependency.return_value = found
                with self.assertRaisesRegex(RuntimeError, reason):
                    supervised_analysis(None, {}, {})
            launch.assert_not_called()


def candidate():
    e = ProvisionalAcquisition()
    fill(e, 0, 20)
    observe(e, 10.1, state="paused")
    observe(e, 10.2)
    fill(e, 20, 230)
    observe(e, 11.2, position=1.0)
    observe(e, 12.2, position=2.0)
    observe(e, 12.3, "B", position=0.0)
    fill(e, 230, 440)
    observe(e, 13.3, "B", position=1.0)
    observe(e, 14.3, "B", position=2.0)
    e.tick(14.4)
    return e


def signal(seconds=24, seed=7):
    rng = np.random.default_rng(seed)
    x = rng.normal(0, 0.04, int(seconds * 48000)).astype(np.float32)
    t = np.arange(len(x)) / 48000
    x += (0.1 * np.sin(2 * np.pi * (160 * t + 20 * t * t)) * (0.5 + 0.4 * np.sin(1.7 * t))).astype(np.float32)
    return x


class Acquisition(unittest.TestCase):
    def test_opt_in_required_before_any_system_access(self):
        with self.assertRaisesRegex(ValueError, "opt_in"):
            acquire()

    def test_bounded_duration(self):
        with self.assertRaises(ValueError):
            acquire(opt_in=True, deadline_s=2000)

    def test_estimate_is_declared_and_uncertified(self):
        e = candidate()
        samples, p = estimated_crop(e)
        self.assertEqual(len(samples), 96000)
        self.assertAlmostEqual(p["origin_perf_s"], 10.145)
        self.assertFalse(p["independently_certified_complete_song"])
        self.assertIsNone(p["absolute_boundary_error_bound_s"])
        self.assertGreater(p["context_after_s"], 2)

    def test_rejects_gap(self):
        e = candidate()
        e.done = False
        e.ingest(packet(441))
        with self.assertRaises(ValueError):
            estimated_crop(e)

    def test_rejects_source_epoch(self):
        e = candidate()
        e.done = False
        e.ingest(replace(packet(440), source=replace(packet(440).source, capture_epoch="new")))
        self.assertEqual(e.failure, "source_or_capture_epoch_changed")

    def test_requires_observed_zero(self):
        e = ProvisionalAcquisition()
        fill(e, 0, 20)
        observe(e, 10.1, "previous", position=1.0)
        observe(e, 10.2)
        self.assertIn("paused_zero", e.failure)

    def test_pause_rejected(self):
        e = ProvisionalAcquisition()
        fill(e, 0, 20)
        observe(e, 10.1, state="paused")
        observe(e, 10.2)
        observe(e, 10.3, position=0.1, state="paused")
        self.assertEqual(e.failure, "pause_or_stop_before_end")

    def test_overlap_rejected(self):
        e = candidate()
        e.end_pair = None
        e.done = False
        e.source_event(14.4, dict(type="playbackStatus.transitionStarted", data=dict(mode="crossfade")))
        self.assertEqual(e.failure, "ambiguous_or_overlapping_transition")

    def test_capture_setting_change_rejected(self):
        e = candidate()
        e.end_pair = None
        e.done = False
        e.source_event(14.4, dict(type="audioStatus.captureChanged", data=dict(mode="off")))
        self.assertEqual(e.failure, "capture_mode_or_gain_changed")

    def test_capture_change_in_tail_is_rejected(self):
        e = candidate()
        e.source_event(14.4, dict(type="audioStatus.captureChanged", data=dict(mode="off")))
        self.assertEqual(e.failure, "capture_mode_or_gain_changed")

    def test_inbound_overlap_seen_before_selection_is_rejected(self):
        e = ProvisionalAcquisition()
        fill(e, 0, 20)
        e.source_event(
            10.05,
            dict(type="playbackStatus.transitionStarted", data=dict(mode="crossfade", **{"from": "old", "to": "A"})),
        )
        observe(e, 10.1, state="paused")
        observe(e, 10.2)
        self.assertEqual(e.failure, "candidate_participated_in_overlapping_transition")

    def test_malformed_gapless_is_rejected(self):
        e = candidate()
        e.end_pair = None
        e.done = False
        e.source_event(14.4, dict(type="playbackStatus.transitionStarted", data=dict(mode="gapless")))
        self.assertEqual(e.failure, "ambiguous_or_overlapping_transition")

    def test_near_end_skip_still_requires_last_half_second(self):
        e = ProvisionalAcquisition()
        fill(e, 0, 20)
        observe(e, 10.1, state="paused", duration_ms=5000)
        observe(e, 10.2, duration_ms=5000)
        observe(e, 14.2, position=4.0, duration_ms=5000)
        observe(e, 14.3, "B")
        self.assertEqual(e.failure, "ending_not_observed_close_enough_to_catalog_end")

    def test_no_samples_fabricated(self):
        e = candidate()
        e.window.clear()
        with self.assertRaises(ValueError):
            estimated_crop(e)

    def test_repeat_waits_for_exact_recording(self):
        from roomsync.engine.cache import TrackIdentity

        e = ProvisionalAcquisition(expected_identity=TrackIdentity("A", "A", "Artist", "Album", 2000))
        fill(e, 0, 20)
        observe(e, 10.05, "unrelated", position=0.0)
        self.assertIsNone(e.identity)
        observe(e, 10.1, "A", state="paused")
        observe(e, 10.2, "A")
        self.assertEqual(e.identity.track_id, "A")

    def test_repeat_rejects_version_by_identity(self):
        from roomsync.engine.cache import TrackIdentity

        e = ProvisionalAcquisition(expected_identity=TrackIdentity("A", "A", "Artist", "Album", 2000))
        fill(e, 0, 20)
        observe(e, 10.1, "A", state="paused", album="Different version")
        observe(e, 10.2, "A", album="Different version")
        self.assertIsNone(e.identity)

    def test_stale_outgoing_counter_waits_for_coherent_next_track(self):
        e = ProvisionalAcquisition()
        fill(e, 0, 20)
        observe(e, 10.1, state="paused", duration_ms=5000)
        observe(e, 10.2, duration_ms=5000)
        observe(e, 15.2, position=5.03, duration_ms=5000)
        observe(e, 15.3, "B", position=5.03, state="paused", duration_ms=2000)
        self.assertIsNone(e.end_pair)
        self.assertIsNotNone(e.pending_handoff)
        observe(e, 15.4, "B", state="paused")
        self.assertIsNone(e.end_pair)
        observe(e, 15.5, "B", state="paused")
        self.assertIsNone(e.failure)
        self.assertEqual(e.end_pair[1].track.current_time_s, 5.03)
        self.assertEqual(e.events[-1]["reason"], "catalog-ended-stabilized-identity-handoff")

    def test_handoff_does_not_excuse_missing_target_end(self):
        e = ProvisionalAcquisition()
        fill(e, 0, 20)
        observe(e, 10.1, state="paused", duration_ms=5000)
        observe(e, 10.2, duration_ms=5000)
        observe(e, 14.9, position=4.7, duration_ms=5000)
        observe(e, 15.0, "B", position=4.7, state="paused")
        self.assertEqual(e.failure, "metadata_missing_or_invalid")

    def test_handoff_that_does_not_stabilize_is_rejected(self):
        e = ProvisionalAcquisition()
        fill(e, 0, 20)
        observe(e, 10.1, state="paused", duration_ms=5000)
        observe(e, 10.2, duration_ms=5000)
        observe(e, 15.2, position=5.03, duration_ms=5000)
        observe(e, 15.3, "B", position=5.03, state="paused")
        e.tick(16.9)
        self.assertEqual(e.failure, "next_track_metadata_did_not_stabilize")


class Fingerprints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.x = signal()
        cls.reference = fingerprint(cls.x)

    def test_known_relative_shift(self):
        query = fingerprint(self.x[6240:])  # known 130ms, authored synthetic only
        result = compare(self.reference, query, anchors=[5, 12], window_s=4)
        self.assertEqual(result["accepted_windows"], 2)
        for row in result["windows"]:
            self.assertAlmostEqual(row["reference_minus_query_s"], 0.13)

    def test_gain_insensitive(self):
        result = compare(self.reference, fingerprint(self.x * 0.3), anchors=[5], window_s=4)
        self.assertTrue(result["windows"][0]["accepted"])
        self.assertEqual(result["windows"][0]["reference_minus_query_s"], 0)

    def test_unrelated_rejected(self):
        result = compare(self.reference, fingerprint(signal(seed=123)), anchors=[5], window_s=4)
        self.assertFalse(result["windows"][0]["accepted"])

    def test_silence_ambiguous(self):
        signs = fingerprint(np.zeros(48000 * 12, dtype=np.float32))
        self.assertEqual(compare(signs, signs, anchors=[4], window_s=3)["accepted_windows"], 0)

    def test_no_spectral_magnitudes_or_samples(self):
        self.assertEqual(set(self.reference), {"schema", "hop_s", "window_s", "bits", "words", "scope"})
        self.assertTrue(all(type(x) is int and 0 <= x < 2**31 for x in self.reference["words"]))


class AnalysisAndCache(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.identity = dict(
            track_id="synthetic", title="Authored fixture", artist="RoomSync test", album="Synthetic", duration_ms=24000
        )
        _, cls.provenance = estimated_crop(candidate())
        cls.provenance["selected_frames"] = 24 * 48000

        def rhythm(x, sr, **kwargs):
            return RhythmProfile(
                artist=kwargs["artist"],
                title=kwargs["title"],
                album=kwargs["album"],
                duration_s=kwargs["duration_s"],
                beats=np.arange(0.5, 24, 0.5).tolist(),
                downbeats=np.arange(0.5, 24, 2).tolist(),
                capture_duration_s=24,
            )

        cls.timeline, cls.metrics = analyze_provisional(signal(), cls.identity, cls.provenance, rhythm_analyzer=rhythm)

    def test_strict_rejection_preserved(self):
        self.assertTrue(self.metrics["strict_dsp_rejected"])
        self.assertTrue(self.metrics["strict_rich_rejected"])
        self.assertTrue(self.metrics["strict_rhythm_rejected"])
        self.assertFalse(self.timeline["metadata"]["input_integrity"]["full_song_suitable"])

    def test_existing_director_v5_and_no_verified_cache_eligibility(self):
        self.assertEqual(self.metrics["executed_director_path"], "v6")
        self.assertFalse(compatible_timeline(self.timeline))
        self.assertTrue(self.timeline["metadata"]["diagnostic_partial"])

    def test_atomic_cache_roundtrip_and_never_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            a = store_bundle(self.identity, self.timeline, {}, self.provenance, temp)
            b = store_bundle(self.identity, self.timeline, {}, self.provenance, temp)
            self.assertNotEqual(a, b)
            self.assertEqual(load_bundle(a)["identity"], self.identity)
            self.assertFalse(list(Path(temp).glob(".pending-*")))

    def test_tampering_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            p = store_bundle(self.identity, self.timeline, {}, self.provenance, temp)
            value = json.loads(p.read_text())
            value["timeline"]["duration_s"] = 23
            p.write_text(json.dumps(value))
            with self.assertRaises(ValueError):
                load_bundle(p)

    def test_verified_output_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            verified = json.loads(json.dumps(self.timeline))
            verified["metadata"]["experimental"] = False
            with self.assertRaises(ValueError):
                store_bundle(self.identity, verified, {}, {}, temp)

    def test_missing_provisional_provenance_refused(self):
        with self.assertRaises(ValueError):
            analyze_provisional(signal(1), self.identity, {})

    def test_worker_entry_also_requires_opt_in(self):
        import contextlib
        import io

        from roomsync.audio.approx_generation import main

        with patch("sys.argv", ["approximate_generation", "--worker"]), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as result:
                main()
        self.assertEqual(result.exception.code, 2)

    def test_cache_identity_rejected_even_with_updated_checksum(self):
        from roomsync.engine.cache import digest

        with tempfile.TemporaryDirectory() as temp:
            p = store_bundle(self.identity, self.timeline, {}, self.provenance, temp)
            value = json.loads(p.read_text())
            value["identity"]["duration_ms"] += 1
            value.pop("bundle_sha256")
            value["bundle_sha256"] = digest(value)
            p.write_text(json.dumps(value))
            with self.assertRaises(ValueError):
                load_bundle(p)

    def test_incomplete_pcm_refused(self):
        with self.assertRaises(ValueError):
            analyze_provisional(signal(1), self.identity, self.provenance)

    def test_live_mock_scheduler_is_bounded_and_uses_strong_identity(self):
        import time

        from roomsync.audio.acquisition import Observation
        from roomsync.audio.approx_replay import MockReplay
        from roomsync.audio.cider import CiderTrack

        replay = MockReplay(dict(identity=self.identity, timeline=self.timeline))
        track = CiderTrack(
            title=self.identity["title"],
            artist=self.identity["artist"],
            album=self.identity["album"],
            track_id=self.identity["track_id"],
            duration_ms=24000,
            current_time_s=0.0,
            state="playing",
        )
        now = time.perf_counter()
        replay.observe(Observation(now, now, track))
        time.sleep(0.3)
        replay.stop()
        self.assertIsNone(replay.failure)
        self.assertTrue(replay.evidence()["worker_joined"])
        self.assertTrue(replay.steps)
        self.assertFalse(replay.evidence()["physical_hardware_test"])


def mock_rhythm(signal, sample_rate, artist, title, album, duration_s):
    times = [float(t) for t in np.arange(0.5, duration_s, 0.5)]
    db = [float(t) for t in np.arange(0.5, duration_s, 2.0)]
    return RhythmProfile(
        title=title,
        artist=artist,
        album=album,
        duration_s=duration_s,
        estimated_bpm=120.0,
        beats=times,
        downbeats=db,
        is_complete=True,
    )


class DurationBoundaryVerificationTests(unittest.TestCase):
    def test_constants_defined(self):
        self.assertEqual(MAX_SONG_DURATION_S, 480)
        self.assertEqual(MAX_SONG_S, 480.0)
        self.assertEqual(MAX_FINGERPRINT_WORDS, 48000)

    def test_acquisition_representative_durations(self):
        durations_to_test = [
            (299.0, True),  # 4:59 - previously supported
            (301.0, True),  # 5:01 - newly supported
            (450.0, True),  # 7:30 - newly supported
            (480.0, True),  # 8:00 - upper boundary
            (481.0, False),  # 8:01 - safely rejected
        ]
        for dur_s, should_accept in durations_to_test:
            with self.subTest(duration_s=dur_s):
                exp = AcquisitionExperiment()
                dur_ms = round(dur_s * 1000)
                ct_prev = CiderTrack(
                    title="Test",
                    artist="Artist",
                    album="Album",
                    track_id=f"track-{dur_ms}",
                    duration_ms=dur_ms,
                    state="paused",
                    current_time_s=0.0,
                )
                exp.observe(Observation(10.0, 10.05, ct_prev))
                ct_play = CiderTrack(
                    title="Test",
                    artist="Artist",
                    album="Album",
                    track_id=f"track-{dur_ms}",
                    duration_ms=dur_ms,
                    state="playing",
                    current_time_s=0.0,
                )
                exp.observe(Observation(10.1, 10.15, ct_play))
                if should_accept:
                    # Accepted as candidate (fails on no_audio_preroll because no packets fed, proving candidate selection passed duration gate)
                    self.assertEqual(exp.failure, "no_audio_preroll")
                    self.assertIsNotNone(exp.identity)
                    self.assertEqual(exp.identity.duration_ms, dur_ms)
                else:
                    self.assertEqual(exp.failure, "catalog_duration_exceeds_bound")

    def test_fingerprint_duration_boundaries(self):
        # 4:59 (299s)
        sig_299 = np.zeros(299 * 48000, dtype=np.float32)
        sig_299[100:200] = 0.5
        fp_299 = fingerprint(sig_299)
        self.assertLessEqual(len(fp_299["words"]), MAX_FINGERPRINT_WORDS)

        # 5:01 (301s)
        sig_301 = np.zeros(301 * 48000, dtype=np.float32)
        sig_301[100:200] = 0.5
        fp_301 = fingerprint(sig_301)
        self.assertLessEqual(len(fp_301["words"]), MAX_FINGERPRINT_WORDS)

        # 8:00 (480s)
        sig_480 = np.zeros(480 * 48000, dtype=np.float32)
        sig_480[100:200] = 0.5
        fp_480 = fingerprint(sig_480)
        self.assertLessEqual(len(fp_480["words"]), MAX_FINGERPRINT_WORDS)
        self.assertEqual(len(fp_480["words"]), (480 * 48000 - 4096) // 480 + 1)

        # 8:01 (481s) rejected
        sig_481 = np.zeros(481 * 48000, dtype=np.float32)
        with self.assertRaises(ValueError) as ctx:
            fingerprint(sig_481)
        self.assertEqual(str(ctx.exception), "fingerprint_input_bound_or_format")

    def test_provisional_analysis_duration_boundaries(self):
        # 481s is rejected
        ident_481 = dict(track_id="t481", title="Song", artist="Artist", album="Album", duration_ms=481000)
        prov_481 = dict(
            schema="approximate-boundary-v1",
            experimental=True,
            independently_certified_complete_song=False,
            selected_frames=481 * 48000,
        )
        sig_481 = np.zeros(481 * 48000, dtype=np.float32)
        sig_481[100:200] = 0.5
        with self.assertRaises(ValueError) as ctx:
            analyze_provisional(sig_481, ident_481, prov_481, rhythm_analyzer=mock_rhythm)
        self.assertEqual(str(ctx.exception), "provisional_pcm_shape_or_duration")

        # 480s succeeds
        ident_480 = dict(track_id="t480", title="Song", artist="Artist", album="Album", duration_ms=480000)
        prov_480 = dict(
            schema="approximate-boundary-v1",
            experimental=True,
            independently_certified_complete_song=False,
            selected_frames=480 * 48000,
        )
        sig_480 = np.zeros(480 * 48000, dtype=np.float32)
        sig_480[100:200] = 0.5
        tl, rep = analyze_provisional(sig_480, ident_480, prov_480, rhythm_analyzer=mock_rhythm)
        self.assertIsNotNone(tl)
        self.assertGreater(len(tl["cues"]), 0)
        self.assertEqual(tl["duration_s"], 480.0)


class ExtendedDurationShowGenerationTests(unittest.TestCase):
    def test_maestro_v6_path_at_480s(self):
        duration_s = 480.0
        frames = int(duration_s * 48000)
        sig = np.zeros(frames, dtype=np.float32)
        sig[1000:2000] = 0.5
        sig[frames // 2 : frames // 2 + 1000] = 0.8
        ident = dict(track_id="t-long-480", title="Long Song", artist="Band", album="Album", duration_ms=480000)
        prov = dict(
            schema="approximate-boundary-v1",
            experimental=True,
            independently_certified_complete_song=False,
            selected_frames=frames,
            first_selected_sample_qpc_s=100.0,
            crop_start_frame_in_window=0,
            method="test_midpoint",
        )

        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td) / "approximate-v1"

            tl_std, _ = analyze_provisional(sig, ident, prov, rhythm_analyzer=mock_rhythm)
            fp_std = fingerprint(sig)
            path_std = store_bundle(ident, tl_std, fp_std, prov, cache_dir)
            self.assertTrue(path_std.exists())

            cache_std = ProvisionalCache(cache_dir)
            bundle_std = cache_std.get(TrackIdentity("t-long-480", "Long Song", "Band", "Album", 480000))
            self.assertIsNotNone(bundle_std)
            self.assertEqual(bundle_std["timeline"]["duration_s"], 480.0)


class MemoryAndResourceBoundsTests(unittest.TestCase):
    def test_peak_pcm_memory_bounds(self):
        # 480s of audio: 480 * 48000 * 4 = 92,160,000 bytes (87.89 MiB)
        samples_480 = 480 * 48000
        pcm_bytes = samples_480 * 4
        self.assertEqual(pcm_bytes, 92_160_000)
        self.assertLess(pcm_bytes, 96 * 1024 * 1024)  # within 96 MiB per-take limit

        # Packet limit covers 480s at 100 packets/sec (48,000) + 5s buffer (500)
        expected_packets = 485 * 100
        exp = AcquisitionExperiment()
        self.assertEqual(exp.packet_limit, 60000)
        self.assertGreater(exp.packet_limit, expected_packets)

    def test_overlap_memory_and_cleanup_during_generation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            service = AutomaticGeneration(ProvisionalCache(root / "approximate-v1"), evidence_dir=root / "evidence")
            service.transition_stabilization_s = 0.01
            service.thread = Mock(ident=77777)

            # Create Take A (480s)
            take_a = ReadyAcquisition()
            take_a.identity = TrackIdentity("song-A", "Song A", "Artist", "Album", 480000)
            # Simulate a small window in unit test to verify lifecycle cleanup
            from tests.test_audio_capture import packet, source

            take_a.window = [(0, packet(index=i)) for i in range(100)]
            take_a.pcm_bytes = len(take_a.window) * 480 * 4
            take_a.start_pair = (Observation(100.0, 100.05, None, None, 1), Observation(100.05, 100.1, None, None, 1))
            take_a.end_pair = (Observation(580.0, 580.05, None, None, 1), Observation(580.05, 580.1, None, None, 1))
            take_a.observations = [
                {"identity": asdict(take_a.identity), "state": "playing", "position_s": 0, "received_perf_s": 100.1}
            ]
            take_a.source_events = []
            take_a.events = []
            take_a.done = True
            take_a.validator = Mock(failure=None, source=source(), evidence=lambda: {"state": "ok"})

            with patch.object(service, "analyzer", return_value={"timeline": {"cues": []}, "provenance": {}}):
                with patch("roomsync.audio.auto_generation.fingerprint", return_value={"schema": "test", "words": []}):
                    record = service._generate(take_a)

            self.assertTrue(record["pcm_released"])
            self.assertEqual(len(take_a.window), 0)
            self.assertEqual(take_a.pcm_bytes, 0)

    def test_load_bundle_accepts_maestro_v6_and_rejects_pre_maestro(self):
        from roomsync.audio.approx_generation import SUPPORTED_ENGINES, load_bundle
        from roomsync.engine.cache import digest

        self.assertIn("roomsync-maestro", SUPPORTED_ENGINES)
        self.assertIn("roomsync-maestro-v6", SUPPORTED_ENGINES)
        self.assertNotIn("milestone17-production-v5-preserve-drama", SUPPORTED_ENGINES)

        def write_bundle(path: Path, engine_name: str) -> None:
            timeline = dict(
                title="Song",
                artist="Artist",
                duration_s=10.0,
                version="8.0",
                cues=[dict(time_s=0.0, label="intro", devices={"h6076": dict(color=[20, 40, 80], brightness=50)})],
                metadata=dict(
                    track_id="t1",
                    album="Album",
                    experimental=True,
                    diagnostic_partial=True,
                    timing_quality="estimated-unverified",
                    executed_director_path="v6",
                    approximate_acquisition=dict(
                        schema="approximate-boundary-v1",
                        experimental=True,
                        independently_certified_complete_song=False,
                        selected_frames=480000,
                        absolute_boundary_error_bound_s=None,
                        crop_start_frame_in_window=0,
                        method="test",
                    ),
                    input_integrity=dict(
                        full_song_suitable=False,
                        alignment=dict(
                            schema="approximate-boundary-v1",
                            experimental=True,
                            independently_certified_complete_song=False,
                            selected_frames=480000,
                            absolute_boundary_error_bound_s=None,
                            crop_start_frame_in_window=0,
                            method="test",
                        ),
                    ),
                ),
            )
            payload = dict(
                schema="roomsync-approximate-show-v1",
                engine=engine_name,
                experimental=True,
                independently_certified_complete_song=False,
                identity=dict(track_id="t1", title="Song", artist="Artist", album="Album", duration_ms=10000),
                provenance=timeline["metadata"]["input_integrity"]["alignment"],
                timeline=timeline,
                timeline_sha256=digest(timeline),
                fingerprint=dict(schema="audio-fingerprint-v1"),
            )
            payload["bundle_sha256"] = digest(payload)
            path.write_text(json.dumps(payload), encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.json"
            write_bundle(path, "roomsync-maestro-v6")
            self.assertEqual(load_bundle(path)["engine"], "roomsync-maestro-v6")
            write_bundle(path, "milestone17-production-v5-preserve-drama")
            with self.assertRaises(ValueError):
                load_bundle(path)


if __name__ == "__main__":
    unittest.main()
