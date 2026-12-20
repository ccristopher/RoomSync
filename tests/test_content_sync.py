"""RoomSync content sync tests."""

from dataclasses import asdict, replace
from array import array
import unittest
from unittest.mock import patch
import numpy as np
from roomsync.audio.approx_alignment import RATE, fingerprint
from roomsync.audio.fast_sync import (
    Candidate,
    pcm_frames,
    stride_frames,
    short_match,
    extract,
    clock_at,
    candidate_evidence,
    independent_validation_start,
)
from roomsync.audio.content_sync import TimingGuard, observed_identity
from roomsync.audio.cider import CiderTrack
from roomsync.engine.cache import TrackIdentity
from roomsync.audio.acquisition import Observation
from roomsync.audio.continuity import ProcessAudioPacket, ProcessSource
from pathlib import Path
from contextlib import contextmanager
import tempfile
from unittest.mock import MagicMock
from roomsync.audio.content_sync import (
    PCM_FRAMES,
    ContentClock,
    SessionLock,
    discover_bundle,
    match_window,
    validate_prior_evidence,
    LivePlaybackEvents,
)
import asyncio
from copy import deepcopy
import json
import queue
import time
from roomsync.engine.autopilot import Autopilot
from roomsync.engine.cache import ShowCache, digest
from roomsync.audio.approx_generation import store_bundle
from roomsync.audio.provisional_playback import ProvisionalCache, ProvisionalSession, handoff_safety
from roomsync.engine.choreography import ChoreographyTimeline, ChoreographyPlayer
from roomsync.hardware.unified import MockUnifiedLight, UnifiedLightingController
from tests.fixtures import track, show

# --- test_fast_content_sync ---

"""Authored controls for fast content sync; simulated sample coordinates are not live data."""


def authored(seconds, seed):
    rng = np.random.default_rng(seed)
    t = np.arange(round(seconds * RATE)) / RATE
    signal = rng.normal(0, 0.01, len(t))
    for i in range(15):
        signal += (
            0.03 * np.sin(2 * np.pi * ((70 + i * 87 + seed) * t + (i + 1) * t * t)) * (1 + 0.8 * np.sin((i + 1) * t))
        )
    return signal.astype(np.float32)


class ShortFingerprints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.signal = authored(20, 187)
        cls.signs = fingerprint(cls.signal)

    def test_all_lengths_match_known_distinctive_position_without_gain_calibration(self):
        for span in (150, 200, 300, 600):
            row = short_match(self.signs, self.signal[5 * RATE : 5 * RATE + pcm_frames(span)] * 0.35, 4.8, span)
            self.assertTrue(row["accepted"], row)
            self.assertEqual(row["reference_start_s"], 5.0)
            self.assertLess(row["bit_mismatch_fraction"], 0.001)

    def test_silence_low_energy_and_fixed_tone_rejected_at_every_length(self):
        for span in (150, 200, 300, 600):
            n = pcm_frames(span)
            for query in (
                np.zeros(n, dtype=np.float32),
                self.signal[:n] * 0.00001,
                np.sin(2 * np.pi * 200 * np.arange(n) / RATE).astype(np.float32),
            ):
                row = short_match(self.signs, query, 5.0, span)
                self.assertFalse(row["accepted"], row)
                self.assertEqual(row["reason"], "low_information")

    def test_repeated_rhythm_and_phrases_need_longer_context(self):
        motif = self.signal[2 * RATE : 6 * RATE]
        reference_signal = np.concatenate(
            (
                self.signal[: 2 * RATE],
                motif,
                self.signal[10 * RATE : 14 * RATE],
                motif,
                self.signal[15 * RATE : 19 * RATE],
            )
        )
        reference = fingerprint(reference_signal)
        for span in (150, 200):
            row = short_match(reference, reference_signal[3 * RATE : 3 * RATE + pcm_frames(span)], 3.0, span)
            self.assertFalse(row["accepted"], row)
            self.assertIn(row["reason"], ("ambiguous", "stronger_distant_position", "short_margin_insufficient"))
        long = short_match(reference, reference_signal[3 * RATE : 3 * RATE + pcm_frames(600)], 3.0, 600)
        self.assertTrue(long["accepted"], long)

    def test_wrong_authored_recording_and_distant_position_do_not_force_match(self):
        other = authored(7, 9187)
        for span in (150, 200, 300, 600):
            self.assertFalse(short_match(self.signs, other[: pcm_frames(span)], 5.0, span)["accepted"])
            self.assertFalse(
                short_match(self.signs, self.signal[12 * RATE : 12 * RATE + pcm_frames(span)], 3.0, span)["accepted"]
            )

    def test_short_margin_is_stricter_than_baseline(self):
        row = dict(accepted=True, local_margin=0.02, global_margin=0.02, reason=None)
        with patch("roomsync.audio.fast_sync.match_window", return_value=row.copy()):
            self.assertEqual(short_match({}, [], 0, 150)["reason"], "short_margin_insufficient")
        with patch("roomsync.audio.fast_sync.match_window", return_value=row.copy()):
            self.assertTrue(short_match({}, [], 0, 600)["accepted"])


class IndependenceAndFallback(unittest.TestCase):
    def row(self, span, start, accepted=True, origin=98.0):
        return dict(
            accepted=accepted,
            reason=None if accepted else "low_information",
            query_start_qpc_s=start,
            query_end_qpc_s=start + pcm_frames(span) / RATE,
            reference_start_s=start - origin,
            uncorrected_minus_content_s=-0.25,
        )

    def test_fast_spacing_excludes_fft_tail_and_baseline_still_uses_eight_seconds(self):
        for span in (150, 200, 300):
            self.assertGreaterEqual(stride_frames(span), pcm_frames(span))
            self.assertLess(stride_frames(span) - pcm_frames(span), 480)
        self.assertEqual(stride_frames(600), 8 * RATE)
        self.assertAlmostEqual((stride_frames(150) + pcm_frames(150)) / RATE, 3.155333333333333)

    def test_rejected_intro_does_not_lock_then_two_disjoint_passages_can_lock(self):
        candidate = Candidate(150)
        candidate.consider(self.row(150, 100, False), 102)
        self.assertIsNone(candidate.lock.origin)
        candidate.consider(self.row(150, 101.58), 104)
        self.assertIsNone(candidate.lock.origin)
        candidate.consider(self.row(150, 103.16), 105)
        self.assertEqual(candidate.lock.origin, 98.0)
        self.assertEqual(candidate.attempts, 3)

    def test_short_ambiguity_leaves_longer_method_available(self):
        fast, long = Candidate(150), Candidate(600)
        fast.consider(self.row(150, 100, False), 102)
        long.consider(self.row(600, 100), 107)
        long.consider(self.row(600, 108), 115)
        self.assertIsNone(fast.lock.origin)
        self.assertEqual(long.lock.origin, 98.0)
        self.assertEqual(long.next_start, 16 * RATE)

    def test_overlapping_supports_and_inconsistent_origins_cannot_confirm(self):
        candidate = Candidate(200)
        candidate.consider(self.row(200, 100), 103)
        overlapping = self.row(200, 101)
        candidate.consider(overlapping, 104)
        self.assertFalse(overlapping["accepted"])
        inconsistent = self.row(200, 104.16, origin=98.2)
        candidate.consider(inconsistent, 107)
        self.assertFalse(inconsistent["accepted"])
        self.assertIsNone(candidate.lock.origin)

    def test_held_out_evidence_does_not_refit_or_include_training_overlap(self):
        candidate = Candidate(150)
        candidate.consider(self.row(150, 100), 102)
        candidate.consider(self.row(150, 101.58), 104)
        later = [self.row(600, 102), self.row(600, 120, origin=98.01)]
        evidence = candidate_evidence(candidate, later, 100, 99.98)
        self.assertEqual(evidence["corrected"]["count"], 1)
        self.assertAlmostEqual(evidence["corrected"]["mean_s"], 0.01)
        self.assertEqual(candidate.lock.origin, 98.0)

    def test_late_fallback_delays_held_out_until_beyond_complete_training_support(self):
        training = [dict(start_frame=16 * RATE, span_words=600), dict(start_frame=24 * RATE, span_words=600)]
        start = independent_validation_start(20 * RATE, training)
        self.assertEqual(start, round(30.08 * RATE))
        self.assertGreater(start, 24 * RATE + pcm_frames(600))
        self.assertEqual(independent_validation_start(40 * RATE, training), 40 * RATE)


class CaptureCoordinates(unittest.TestCase):
    def test_acquired_subpacket_slice_and_missing_support_rejection(self):
        source = ProcessSource("AUTHORED-SIMULATION", 1, 1)
        packets = [
            ProcessAudioPacket(array("f", [float(i)] * 480), source, 100000000 + i * 100000, 0, 0, 10 + i * 0.01)
            for i in range(3)
        ]
        result = extract(packets, 0, 400, 600)
        np.testing.assert_array_equal(result, np.array([0.0] * 80 + [1.0] * 480 + [2.0] * 40))
        with self.assertRaises(RuntimeError):
            extract(packets, 0, 1000, 500)
        with self.assertRaises(RuntimeError):
            extract(packets, 0, -1, 10)

    def test_midpoint_observation_is_preceding_bounded_and_same_domain(self):
        rows = [dict(received_perf_s=100.0, clock_position_s=5.0)]
        self.assertEqual(clock_at(rows, 100.2), (5.200000000000003, 0.20000000000000284))
        self.assertEqual(clock_at(rows, 100.4), (None, None))
        self.assertEqual(clock_at(rows, 99.9), (None, None))

    def test_wrong_catalog_version_and_duration_change_remain_rejected(self):
        track = CiderTrack(
            "blue",
            "yung kai",
            "blue - Single",
            "playing",
            duration_ms=214357,
            current_time_s=0.0,
            track_id="1776246888",
        )
        reference = asdict(TrackIdentity.from_track(track))
        expected = observed_identity(reference, 214405)
        guard = TimingGuard(expected)
        self.assertIsNone(guard.observe(Observation(100, 100.01, replace(track, duration_ms=214405))))
        for changed in (
            replace(track, duration_ms=214406),
            replace(track, track_id="other-version", duration_ms=214405),
        ):
            self.assertEqual(guard.observe(Observation(101, 101.01, changed)), "track_changed")
        self.assertEqual(reference["duration_ms"], 214357)


# --- test_live_content_sync ---

"""Authored deterministic synchronization cases; never presented as live evidence."""


BLUE_REFERENCE = Path("experimental_cache/approximate-v1/c1fcee86afaf2f987a7d-9326d05772dd4c69a5525a870d2b0023.json")
HAS_LIVE_REFERENCE = BLUE_REFERENCE.is_file()


@contextmanager
def single_blue_reference():
    # Autopilot now publishes multiple shows. The historical standalone helper
    # intentionally requires one selected reference; isolate its exact blue file.
    with tempfile.TemporaryDirectory() as directory:
        (Path(directory) / "blue.json").write_bytes(BLUE_REFERENCE.read_bytes())
        yield discover_bundle(directory)


class Fingerprints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Time-varying spectral envelope, plus noise; not a recording.
        rng = np.random.default_rng(186)
        cls.signal = rng.normal(0, 0.02, 20 * RATE).astype(np.float32)
        t = np.arange(len(cls.signal)) / RATE
        for i in range(12):
            cls.signal += (
                0.02 * np.sin(2 * np.pi * ((80 + i * 91) * t + (i + 1) * t * t)) * (1 + 0.8 * np.sin((i + 1) * t))
            ).astype(np.float32)
        cls.signs = fingerprint(cls.signal)

    def test_local_match_qpc_and_gain_invariance(self):
        query = self.signal[5 * RATE : 5 * RATE + PCM_FRAMES] * 0.4
        row = match_window(self.signs, query, 4.7)
        self.assertTrue(row["accepted"], row)
        self.assertEqual(row["reference_start_s"], 5.0)
        self.assertLess(row["bit_mismatch_fraction"], 0.001)
        # QPC at the FIRST sample, not completion/receipt or window end.
        lock = SessionLock()
        for qpc in (100.0, 108.0):
            matched = dict(
                row, query_start_qpc_s=qpc, query_end_qpc_s=qpc + PCM_FRAMES / RATE, reference_start_s=qpc - 95.0
            )
            lock.consider(matched, qpc + 7)
        self.assertEqual(lock.origin, 95.0)

    def test_silence_and_stationary_tone_remain_unlocked(self):
        for query in (
            np.zeros(PCM_FRAMES, dtype=np.float32),
            np.sin(2 * np.pi * 200 * np.arange(PCM_FRAMES) / RATE).astype(np.float32),
        ):
            row = match_window(self.signs, query, 5.0)
            self.assertFalse(row["accepted"])
            self.assertEqual(row["reason"], "low_information")

    def test_distant_identical_section_is_ambiguous(self):
        repeated = np.tile(self.signal[: 8 * RATE], 3)
        row = match_window(fingerprint(repeated), repeated[RATE : RATE + PCM_FRAMES], 1.0)
        self.assertFalse(row["accepted"])
        self.assertIn(row["reason"], ("ambiguous", "stronger_distant_position"))

    def test_wrong_position_cannot_win_just_by_being_best_locally(self):
        row = match_window(self.signs, self.signal[12 * RATE : 12 * RATE + PCM_FRAMES], 3.0)
        self.assertFalse(row["accepted"])


class Locking(unittest.TestCase):
    def row(self, qpc, reference):
        return dict(
            accepted=True, query_start_qpc_s=qpc, query_end_qpc_s=qpc + PCM_FRAMES / RATE, reference_start_s=reference
        )

    def test_held_out_never_refits_and_outlier_revokes(self):
        lock = SessionLock()
        lock.consider(self.row(100, 2.0), 107)
        self.assertIsNone(lock.origin)
        lock.consider(self.row(108, 10.02), 115)
        frozen = lock.origin
        held = self.row(130, 32.0)
        lock.consider(held, 137)
        self.assertEqual(held["role"], "held_out")
        self.assertAlmostEqual(held["corrected_minus_content_s"], 0.01)
        self.assertEqual(lock.origin, frozen)
        lock.consider(self.row(142, 45.0), 149)
        self.assertEqual(lock.revoked, "held_out_content_disagreement")
        self.assertEqual(lock.origin, frozen)

    def test_overlapping_or_inconsistent_training_rejected(self):
        for row, reason in (
            (self.row(105, 7), "overlapping_training"),
            (self.row(108, 10.1), "inconsistent_training_origin"),
        ):
            lock = SessionLock()
            lock.consider(self.row(100, 2), 107)
            lock.consider(row, 115)
            self.assertFalse(row["accepted"])
            self.assertEqual(row["reason"], reason)
            self.assertIsNone(lock.origin)

    def test_adapter_skips_old_cues_reconstructs_once_and_revokes(self):
        clock = ContentClock(90.0, None, now=lambda: 110.0)
        self.assertEqual(clock.current_time(), 20.0)
        self.assertTrue(clock.has_seeked())
        self.assertFalse(clock.has_seeked())
        clock.revoked = True
        self.assertTrue(clock.is_paused())
        self.assertFalse(clock.is_track_matched())


class Guarding(unittest.TestCase):
    def setUp(self):
        from roomsync.engine.cache import TrackIdentity
        from dataclasses import asdict

        self.track = CiderTrack(
            "Test", "Artist", "Album", "playing", duration_ms=60000, current_time_s=10.0, track_id="test"
        )
        self.guard = TimingGuard(asdict(TrackIdentity.from_track(self.track)))
        self.first = Observation(99.99, 100.0, self.track)
        self.assertIsNone(self.guard.observe(self.first))

    def test_track_state_rate_and_counter_discontinuities(self):
        cases = [
            (replace(self.track, track_id="different"), 1, "track_changed"),
            (replace(self.track, state="paused"), 1, "playback_not_playing"),
            (replace(self.track, current_time_s=0), 1, "backward_seek_or_restart"),
            (replace(self.track, current_time_s=20), 1, "forward_seek"),
            (replace(self.track, current_time_s=float("nan")), 1, "invalid_playback_observation"),
            (self.track, 2, "invalid_playback_observation"),
        ]
        for obs_track, rate, reason in cases:
            self.assertEqual(self.guard.observe(Observation(100.09, 100.1, obs_track, rate=rate)), reason)

    def test_duplicate_ticks_do_not_hide_forward_seek_or_stall(self):
        self.assertIsNone(self.guard.observe(Observation(100.89, 100.9, self.track)))
        self.assertEqual(
            self.guard.observe(Observation(101.99, 102.0, replace(self.track, current_time_s=13.0))), "forward_seek"
        )
        self.assertEqual(self.guard.observe(Observation(102.59, 102.6, self.track)), "stalled_counter")

    @unittest.skipUnless(HAS_LIVE_REFERENCE, "local-only generated reference bundle")
    def test_actual_reference_discovery_and_evidence(self):
        with single_blue_reference() as (path, bundle):
            evidence = validate_prior_evidence(path, bundle, "reports/cache_evidence.json")
        self.assertEqual(evidence["identity"]["track_id"], "1776246888")
        self.assertFalse(evidence["verified_cache_eligible"])

    def test_duration_discrepancy_requires_explicit_value_and_preserves_reference(self):
        from dataclasses import asdict
        from roomsync.engine.cache import TrackIdentity

        saved = asdict(TrackIdentity.from_track(self.track))
        self.assertEqual(observed_identity(saved), saved)
        live = observed_identity(saved, 60048)
        self.assertEqual(saved["duration_ms"], 60000)
        self.assertEqual(live["track_id"], saved["track_id"])
        self.assertEqual(
            TimingGuard(saved).observe(Observation(100, 100.01, replace(self.track, duration_ms=60048))),
            "track_changed",
        )
        self.assertIsNone(TimingGuard(live).observe(Observation(100, 100.01, replace(self.track, duration_ms=60048))))
        with self.assertRaises(ValueError):
            observed_identity(saved, 61000)

    def test_idle_event_poll_timeout_keeps_control_timeout_and_byte_bound(self):
        events = LivePlaybackEvents()
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b"2"
        with patch("roomsync.audio.content_sync.urllib.request.urlopen", return_value=response) as opened:
            self.assertEqual(events._request("/socket.io/?EIO=4&transport=polling"), "2")
            self.assertEqual(opened.call_args.kwargs["timeout"], 30)
            events._request("/socket.io/?EIO=4&transport=polling", b"3")
            self.assertEqual(opened.call_args.kwargs["timeout"], 3)
            response.__enter__.return_value.read.return_value = b"x" * (1024 * 1024 + 1)
            with self.assertRaises(ValueError):
                events._request("/socket.io/?EIO=4")


@unittest.skipUnless(HAS_LIVE_REFERENCE, "local-only generated reference bundle")
class MockPlayer(unittest.IsolatedAsyncioTestCase):
    async def test_first_locked_step_reconstructs_and_revocation_stops_output(self):
        from roomsync.engine.choreography import ChoreographyTimeline, ChoreographyPlayer
        from roomsync.hardware.unified import MockUnifiedLight, UnifiedLightingController

        with single_blue_reference() as (_, bundle):
            pass
        track = CiderTrack(
            "blue",
            "yung kai",
            "blue - Single",
            "playing",
            duration_ms=214405,
            current_time_s=30.0,
            track_id="1776246888",
        )
        clock = ContentClock(100.0, track, now=lambda: 130.0)
        controller = UnifiedLightingController(
            [MockUnifiedLight(n, "mock-only", short_name=n, sim_latency_ms=0) for n in ("h6076", "h617a", "zengge")]
        )
        callbacks = []
        player = ChoreographyPlayer(
            ChoreographyTimeline.from_dict(bundle["timeline"]), controller, clock=clock, on_cue=callbacks.append
        )
        await controller.connect_all()
        try:
            telemetry = await player.step()
            self.assertEqual(callbacks, [])  # No backlog of earlier dramatic cues.
            self.assertGreater(telemetry.cues_skipped_seek, 0)
            self.assertGreater(telemetry.total_batch_dispatches, 0)  # Base scene rebuilt.
            dispatched = telemetry.total_batch_dispatches
            clock.revoked = True
            await player.step()
            self.assertEqual(telemetry.total_batch_dispatches, dispatched)
            self.assertEqual(callbacks, [])
        finally:
            player.stop()
            await controller.disconnect_all()


# --- test_provisional_playback ---

"""Deterministic provisional playback lifecycle, exact-cache, and in-place handoff controls."""


def bundle():
    identity = asdict(TrackIdentity.from_track(track(duration_ms=20000)))
    provenance = dict(
        schema="approximate-boundary-v1",
        experimental=True,
        independently_certified_complete_song=False,
        absolute_boundary_error_bound_s=None,
        selected_frames=20 * RATE,
        first_selected_sample_qpc_s=100.0,
        crop_start_frame_in_window=0,
        method="authored test input, no real capture claim",
    )
    data = show()
    data.update(duration_s=20.0, version="5.0")
    for cue in data["cues"]:
        cue["devices"] = {k: deepcopy(cue["devices"]["h6076"]) for k in ("h6076", "h617a", "zengge")}
    data["metadata"].update(
        experimental=True,
        diagnostic_partial=True,
        executed_director_path="v5",
        timing_quality="estimated-unverified",
        approximate_acquisition=provenance,
        input_integrity=dict(full_song_suitable=False, alignment=provenance),
    )
    entry = dict(identity=identity, provenance=provenance, timeline=data, fingerprint=fingerprint(authored(20, 188)))
    return entry


class Discovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.entry = bundle()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name) / "approximate-v1"
        e = self.entry
        self.path = store_bundle(e["identity"], e["timeline"], e["fingerprint"], e["provenance"], self.directory)
        self.identity = TrackIdentity(**e["identity"])

    def tearDown(self):
        self.temp.cleanup()

    def test_exact_read_only_discovery_and_no_verified_promotion(self):
        before = self.path.read_bytes()
        cache = ProvisionalCache(self.directory)
        self.assertIsNotNone(cache.get(self.identity))
        self.assertEqual(before, self.path.read_bytes())
        verified = ShowCache(Path(self.temp.name) / "verified")
        verified.import_existing([self.directory])
        self.assertIsNone(verified.get(self.identity))
        for change in (dict(track_id="other"), dict(title="Song live"), dict(album="deluxe"), dict(duration_ms=20001)):
            self.assertIsNone(cache.get(replace(self.identity, **change)))

    def test_duration_exception_is_full_identity_exact_and_logged_separately(self):
        exception = dict(reference_identity=asdict(self.identity), observed_duration_ms=20048)
        cache = ProvisionalCache(self.directory, [exception])
        observed = replace(self.identity, duration_ms=20048)
        result = cache.get(observed)
        self.assertEqual(result["identity"]["duration_ms"], 20000)
        self.assertIsNone(cache.get(replace(observed, duration_ms=20049)))
        self.assertIsNone(cache.get(replace(observed, album="other")))
        for invalid in (
            dict(reference_identity=asdict(self.identity), observed_duration_ms=20101),
            dict(track_id="catalog-1", observed_duration_ms=20048),
        ):
            with self.assertRaises((ValueError, TypeError)):
                ProvisionalCache(self.directory, [invalid])

    def test_all_bundle_contracts_fail_closed_even_with_recomputed_checksums(self):
        original = json.loads(self.path.read_text())
        changes = [
            lambda b: b.update(engine="other"),
            lambda b: b.update(schema="other"),
            lambda b: b.update(experimental=False),
            lambda b: b.update(independently_certified_complete_song=True),
            lambda b: b["timeline"].update(version="99.0"),
            lambda b: b["timeline"].update(cues=[]),
            lambda b: b["timeline"]["metadata"].update(executed_director_path="v8"),
            lambda b: b["identity"].update(track_id="other"),
            lambda b: b["provenance"].update(experimental=False),
            lambda b: b["provenance"].update(absolute_boundary_error_bound_s=0),
            lambda b: b["fingerprint"].update(words=[]),
            lambda b: b["fingerprint"].update(bits=32),
            lambda b: b["fingerprint"]["words"].__setitem__(0, -1),
            lambda b: b["timeline"]["metadata"]["input_integrity"].update(alignment={}),
        ]
        for change in changes:
            entry = deepcopy(original)
            change(entry)
            entry["timeline_sha256"] = digest(entry["timeline"])
            entry.pop("bundle_sha256")
            entry["bundle_sha256"] = digest(entry)
            self.path.write_text(json.dumps(entry))
            cache = ProvisionalCache(self.directory)
            self.assertIsNone(cache.get(self.identity))
            self.assertEqual(len(cache.rejected), 1)

    def test_corrupt_checksum_missing_fingerprint_and_duplicate_are_rejected(self):
        original = self.path.read_bytes()
        data = json.loads(original)
        data["fingerprint"]["words"][0] ^= 1
        self.path.write_text(json.dumps(data))
        self.assertFalse(ProvisionalCache(self.directory).entries)
        data = json.loads(original)
        data.pop("fingerprint")
        data.pop("bundle_sha256")
        data["bundle_sha256"] = digest(data)
        self.path.write_text(json.dumps(data))
        self.assertFalse(ProvisionalCache(self.directory).entries)
        self.path.write_bytes(original)
        (self.directory / "duplicate.json").write_bytes(original)
        cache = ProvisionalCache(self.directory)
        self.assertIsNone(cache.get(self.identity))

    def test_no_per_notification_scans_or_generation(self):
        cache = ProvisionalCache(self.directory)
        with patch("roomsync.audio.provisional_playback.load_bundle", side_effect=AssertionError("rescan")):
            for _ in range(100):
                self.assertIsNotNone(cache.get(self.identity))
        with self.assertRaises(ValueError):
            ProvisionalCache(self.directory.parent)


class FakeSession:
    live = 0
    peak = 0
    instances = []

    def __init__(self, bundle, observation):
        self.bundle = bundle
        self.clock = None
        self.reason = None
        self.valid = True
        self.report = {}
        self.observation = observation
        self.stopped = False
        self.__class__.instances.append(self)

    @property
    def active(self):
        return self.valid and self.clock is not None

    def feed(self, obs):
        self.observation = obs

    def start(self):
        self.__class__.live += 1
        self.__class__.peak = max(self.live, self.peak)

    def revoke(self, reason):
        self.reason = reason
        self.valid = False
        if self.clock:
            self.clock.revoked = True

    def stop(self):
        time.sleep(0.005)
        if not self.stopped:
            self.__class__.live -= 1
        self.stopped = True
        self.report.update(native_joined=True, events_joined=True)
        return True

    def evidence(self):
        return dict(self.report, reason=self.reason, session_worker_joined=self.stopped)

    def lock(self, position, now):
        self.clock = ContentClock(now - position, self.observation.track, now=lambda: now)
        self.report["lock"] = dict(acquired_perf_s=now, origin_qpc_s=now - position)


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.entry = bundle()

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        path = Path(self.temp.name)
        self.cache = ShowCache(path / "verified")
        self.cache._store_existing(show(), "test")
        self.entry = deepcopy(self.entry)
        self.entry["identity"]["track_id"] = "provisional"
        self.entry["timeline"]["metadata"]["track_id"] = "provisional"

        class Index:
            def get(_, identity):
                return self.entry if identity and identity.track_id == "provisional" else None

        self.index = Index()
        self.devices = [
            MockUnifiedLight(k, "mock", short_name=k, sim_latency_ms=0) for k in ("h6076", "h617a", "zengge")
        ]
        self.controller = UnifiedLightingController(self.devices)
        await self.controller.connect_all()
        FakeSession.live = FakeSession.peak = 0
        FakeSession.instances = []
        self.runner = Autopilot(self.controller, self.cache, provisional_cache=self.index, session_factory=FakeSession)
        self.task = asyncio.create_task(self.runner.content_worker())

    async def asyncTearDown(self):
        self.runner.closed = True
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        await self.controller.disconnect_all()
        self.temp.cleanup()

    async def observe(self, **kw):
        self.runner.observe(track(**kw))
        deadline = time.perf_counter() + 2
        while True:
            desired = self.runner.desired_content_key()
            ready = (
                (self.runner.content_session is not None and self.runner.content_key == desired)
                if desired
                else self.runner.content_session is None
            )
            if ready:
                break
            self.assertLess(
                time.perf_counter(), deadline, "simulated content owner failed to reach the requested lifecycle state"
            )
            await asyncio.sleep(0.001)
        await self.runner.render_step()

    async def test_verified_precedence_default_off_and_immediate_start_before_lock(self):
        await self.observe()
        self.assertEqual(self.runner.mode, "cached-concert")
        self.assertFalse(FakeSession.instances)
        await self.observe(track_id="provisional", duration_ms=20000)
        self.assertEqual(self.runner.mode, "provisional-startup")
        self.assertIs(self.runner.player.clock, self.runner.clock)
        self.assertIsNotNone(self.runner.player)
        self.assertEqual(self.runner.player._last_cue_idx, 0)
        self.assertEqual(self.devices[0].last_color, (100, 50, 20))
        default = Autopilot(self.controller, self.cache)
        default.observe(track(track_id="provisional"))
        await default.render_step()
        self.assertEqual(default.mode, "album-art-ambient")

    async def test_same_player_handoff_no_duplicate_or_skipped_cue(self):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        player = self.runner.player
        session = self.runner.content_session
        now = time.perf_counter()
        session.lock(player.clock.current_time() + 0.03, now)
        await self.runner.render_step(now)
        self.assertIs(player, self.runner.player)
        self.assertIs(player.clock, session.clock)
        handoff = session.report["handoff"]
        self.assertEqual(handoff["consumed_cue_idx"], handoff["reconstructed_cue_idx"])
        self.assertLessEqual(handoff["maximum_color_channel_step"], 24)
        self.assertEqual(len({r["cue_song_s"] for r in self.runner.cue_callbacks}), len(self.runner.cue_callbacks))
        self.assertEqual(self.runner.show_starts, 1)

    async def test_close_clocks_keep_live_strip_scene_without_seek(self):
        self.runner.disconnected_fixtures.update(("h6076", "zengge"))
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        player = self.runner.player
        session = self.runner.content_session
        self.runner.scene_colors["h617a"] = (255, 0, 0)
        now = time.perf_counter()
        session.lock(player.clock.current_time() + 0.055, now)
        with patch.object(player, "_handle_seek", side_effect=AssertionError("would erase live scene")):
            await self.runner.render_step(now)
            await self.runner.render_step(now + 0.05)
        self.assertTrue(session.report["handoff"]["continuous"])
        self.assertEqual(session.report["handoff_check"]["reason"], "large_scene_discontinuity")
        self.assertIs(player.clock, session.clock)
        self.assertEqual(self.runner.scene_colors["h617a"], (255, 0, 0))
        self.assertFalse(self.runner.cue_callbacks)

    async def test_joining_mid_song_reconstructs_without_past_callbacks(self):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        self.assertEqual(self.runner.player._last_cue_idx, 1)
        self.assertEqual(list(self.runner.cue_callbacks), [])
        self.assertEqual(self.devices[0].last_color, (20, 50, 100))

    async def test_backward_across_consumed_cue_waits_and_does_not_replay(self):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=3.1)
        player = self.runner.player
        session = self.runner.content_session
        now = time.perf_counter()
        session.lock(2.9, now)
        await self.runner.render_step(now)
        self.assertIs(player.clock, self.runner.clock)
        self.assertEqual(session.report["handoff_check"]["reason"], "cue_cursor_would_change")
        self.assertNotIn("handoff", session.report)

    async def test_persistent_cider_lag_fades_to_audio_without_replaying_cues(self):
        self.runner.disconnected_fixtures.update(("h6076", "zengge"))
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=2.0)
        session = self.runner.content_session
        now = time.perf_counter()
        session.lock(3.2, now)
        session.report["lock"]["acquired_perf_s"] = now - 11
        await self.runner.render_step(now)
        self.assertIsNone(self.runner.player)
        self.assertTrue(session.active)
        await self.runner.render_step(now + 0.05)
        await self.runner.render_step(now + 0.35)
        self.assertIsNone(self.runner.player)
        await self.runner.render_step(now + 0.7)
        self.assertIs(self.runner.player.clock, session.clock)
        self.assertEqual(self.devices[1].last_color, (20, 50, 100))
        self.assertFalse(self.runner.cue_callbacks)

    async def test_unsafe_handoff_fails_to_ambient_instead_of_forcing_jump(self):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        session = self.runner.content_session
        now = time.perf_counter()
        session.lock(7.0, now)
        session.report["lock"]["acquired_perf_s"] = now - 11
        await self.runner.render_step(now)
        await self.runner.render_step(now + 0.01)
        self.assertEqual(self.runner.mode, "album-art-ambient")
        self.assertIsNone(self.runner.player)
        self.assertEqual(session.reason, "unsafe_timing_handoff")

    async def test_verified_provisional_unknown_verified_and_no_capture_overlap(self):
        for ident in ("catalog-1", "provisional", "unknown", "catalog-1", "provisional", "unknown"):
            await self.observe(track_id=ident, duration_ms=20000 if ident == "provisional" else 10000)
        self.assertEqual(FakeSession.peak, 1)
        self.assertEqual(FakeSession.live, 0)

    async def test_duplicates_do_not_restart_then_pause_resume_retire_and_reacquire(self):
        await self.observe(track_id="provisional", duration_ms=20000)
        first = self.runner.content_session
        player = self.runner.player
        for _ in range(8):
            await self.observe(track_id="provisional", duration_ms=20000)
        self.assertIs(first, self.runner.content_session)
        self.assertIs(player, self.runner.player)
        await self.observe(track_id="provisional", duration_ms=20000, state="paused")
        self.assertTrue(first.stopped)
        self.assertIsNone(self.runner.player)
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=2.0)
        self.assertIsNot(first, self.runner.content_session)
        self.assertEqual(FakeSession.peak, 1)

    async def test_seek_restart_and_skip_close_old_capture(self):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        now = time.perf_counter()
        self.runner.content_session.lock(self.runner.clock.current_time() + 0.02, now)
        await self.runner.render_step(now)
        self.assertIs(self.runner.player.clock, self.runner.content_session.clock)
        for position in (10.0, 0.0):
            previous = self.runner.content_session
            old_player = self.runner.player
            await self.observe(track_id="provisional", duration_ms=20000, current_time_s=position)
            self.assertTrue(previous.stopped)
            self.assertIsNot(previous, self.runner.content_session)
            self.assertIsNot(self.runner.player, old_player)
            self.assertIs(self.runner.player.clock, self.runner.clock)
        self.assertEqual(FakeSession.peak, 1)

    async def test_capture_or_confidence_failure_is_latched_until_new_lifecycle(self):
        await self.observe(track_id="provisional", duration_ms=20000)
        previous = self.runner.content_session
        previous.revoke("native_failure")
        for _ in range(5):
            await self.observe(track_id="provisional", duration_ms=20000)
        self.assertIs(previous, self.runner.content_session)
        self.assertEqual(self.runner.mode, "album-art-ambient")
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=8.0)
        self.assertTrue(previous.stopped)
        self.assertIsNot(previous, self.runner.content_session)

    async def test_disconnection_and_duration_change_revoke_immediately(self):
        await self.observe(track_id="provisional", duration_ms=20000)
        first = self.runner.content_session
        self.runner.observe(None)
        self.assertFalse(first.valid)
        await self.runner.render_step()
        self.assertIsNone(self.runner.player)
        await asyncio.sleep(0.03)
        self.assertTrue(first.stopped)

    async def test_stale_lease_cannot_dispatch_after_sync_loss_and_fixture_recovers(self):
        await self.observe(track_id="provisional", duration_ms=20000)
        self.runner.content_session.revoke("held_out_rejected")
        result = await self.runner.lease.set_colors({"h6076": (255, 255, 255)})
        self.assertFalse(result[0].success)
        await self.runner.render_step()
        self.assertEqual(self.runner.mode, "album-art-ambient")
        original = self.devices[0].set_color_mask

        async def fail(*args):
            raise OSError("absent")

        self.devices[0].set_color_mask = fail
        await self.runner.render_step(time.perf_counter() + 1)
        self.assertGreater(self.runner.hardware_failures, 0)
        self.devices[0].set_color_mask = original
        await self.runner.render_step(time.perf_counter() + 2)
        self.assertTrue(self.devices[0].send_count > 0)

    async def test_ambient_startup_option_waits_for_lock(self):
        self.runner.provisional_startup = "ambient"
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.0)
        self.assertIsNone(self.runner.player)
        self.assertEqual(self.runner.mode, "album-art-ambient")
        now = time.perf_counter()
        self.runner.content_session.lock(4.0, now)
        await self.runner.render_step(now)
        self.assertIsNone(self.runner.player)
        await self.runner.render_step(now + 0.7)
        self.assertIsNotNone(self.runner.player)
        self.assertIs(self.runner.player.clock, self.runner.content_session.clock)


class HandoffGates(unittest.IsolatedAsyncioTestCase):
    async def test_active_effect_color_and_large_time_change_are_not_forced(self):
        controller = UnifiedLightingController([])
        timeline = ChoreographyTimeline.from_dict(show())
        old = ContentClock(0, None, now=lambda: 4.0)
        new = ContentClock(0, None, now=lambda: 4.03)
        player = ChoreographyPlayer(timeline, controller, old)
        await player.step()
        colors, levels = timeline.reconstruct_scene_at(4.03)
        self.assertTrue(handoff_safety(player, new, colors, levels)["safe"])
        player._active_effects.append(object())
        self.assertEqual(handoff_safety(player, new, {}, {})["reason"], "dramatic_overlay_active")
        player._active_effects.clear()
        self.assertEqual(
            handoff_safety(player, new, dict(colors, h6076=(255, 255, 255)), levels)["reason"],
            "large_scene_discontinuity",
        )
        new.now = lambda: 5.0
        self.assertEqual(handoff_safety(player, new, {}, {})["reason"], "large_clock_discontinuity")


class WorkerCleanup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.entry = bundle()

    def session(self, **kw):
        entry = dict(self.entry, bundle_sha256="authored", timeline_sha256="authored")
        now = time.perf_counter()
        obs = Observation(now, now, track(duration_ms=20000))
        return ProvisionalSession(
            entry, obs, domain_check=lambda: {"simulated": True}, root_selector=lambda: None, **kw
        )

    def test_native_start_failure_stops_events_joins_and_releases_pcm(self):
        class Events:
            failure = None
            items = queue.Queue()

            def start(self):
                pass

            def stop(self):
                self.joined = True
                return True

        class Capture:
            failure = "capture_failed"

            def __init__(self, *a):
                pass

            def start(self):
                raise RuntimeError(self.failure)

            def stop(self):
                return True

            def evidence(self):
                return {}

        session = self.session(events_factory=Events, capture_factory=Capture)
        session.start()
        self.assertTrue(session.finished.wait(2))
        self.assertTrue(session.stop())
        self.assertEqual(session.reason, "capture_failed")
        self.assertTrue(session.report["events_joined"])
        self.assertTrue(session.report["pcm_released"])
        self.assertFalse(session.valid)

    def test_source_mode_event_revokes_and_joins_every_owner(self):
        class Events:
            failure = None

            def __init__(self):
                self.items = queue.Queue()
                self.items.put((time.perf_counter(), dict(type="audioStatus.mode")))

            def start(self):
                pass

            def stop(self):
                return True

        class Capture:
            failure = None

            def __init__(self, *a):
                self.items = queue.Queue()

            def start(self):
                pass

            def stop(self):
                return True

            def evidence(self):
                return {}

        session = self.session(events_factory=Events, capture_factory=Capture)
        session.start()
        self.assertTrue(session.finished.wait(2))
        self.assertTrue(session.stop())
        self.assertTrue(session.reason.startswith("source_or_transition_event:"))
        self.assertTrue(session.report["native_joined"])
        self.assertTrue(session.report["events_joined"])

    def test_native_gap_is_not_repaired_and_cannot_lock(self):
        class Events:
            failure = None

            def __init__(self):
                self.items = queue.Queue()

            def start(self):
                pass

            def stop(self):
                return True

        class Capture:
            failure = None

            def __init__(self, *a):
                self.items = queue.Queue()
                source = ProcessSource("authored-gap", 10, 123)
                now = time.perf_counter()
                for delta in (0, 200000):
                    self.items.put(
                        ProcessAudioPacket(array("f", [0.1]) * 480, source, round(now * 1e7) + delta, 0, 0, now)
                    )

            def start(self):
                pass

            def stop(self):
                return True

            def evidence(self):
                return {}

        session = self.session(events_factory=Events, capture_factory=Capture)
        session.start()
        self.assertTrue(session.finished.wait(2))
        self.assertTrue(session.stop())
        self.assertEqual(session.reason, "qpc_gap_or_overlap")
        self.assertIsNone(session.clock)
        self.assertTrue(session.report["pcm_released"])

    def test_bounded_metadata_queue_fails_closed(self):
        session = self.session()
        now = time.perf_counter()
        for _ in range(20):
            session.feed(Observation(now, now, track(duration_ms=20000)))
        self.assertEqual(session.reason, "metadata_queue_overflow")
        self.assertLessEqual(session.observations.qsize(), 16)

    def test_slow_event_setup_does_not_spend_the_first_packet_deadline(self):
        class Events:
            failure = None

            def __init__(self):
                self.items = queue.Queue()

            def start(self):
                time.sleep(0.55)

            def stop(self):
                return True

        class Capture:
            failure = None

            def __init__(self, *a):
                self.items = queue.Queue()

            def start(self):
                pass

            def stop(self):
                return True

            def evidence(self):
                return {}

        session = self.session(events_factory=Events, capture_factory=Capture)
        session.start()
        # One metadata owner continues supplying valid observations during setup.
        for _ in range(7):
            now = time.perf_counter()
            session.feed(Observation(now, now, track(duration_ms=20000)))
            time.sleep(0.1)
        self.assertIsNone(session.reason)
        self.assertTrue(session.stop())
        self.assertTrue(session.report["native_joined"])

    def test_metadata_rate_identity_seek_and_pause_revoke_without_native_start(self):
        for values, rate in (
            (dict(state="paused"), 1),
            (dict(track_id="other"), 1),
            ({}, 2),
            (dict(current_time_s=10), 1),
        ):
            session = self.session()
            now = time.perf_counter()
            problem = session.feed(Observation(now, now, track(duration_ms=20000, **values), rate=rate))
            self.assertIsNotNone(problem)
            self.assertFalse(session.valid)

    def test_actual_authored_fingerprint_worker_locks_and_stops(self):
        class Events:
            failure = None

            def __init__(self):
                self.items = queue.Queue()

            def start(self):
                pass

            def stop(self):
                return True

        first = time.perf_counter() - 3.3
        samples = authored(5, 188)[2400 : 2400 + 4 * RATE]
        source = ProcessSource("authored", 10, 123)

        class Capture:
            failure = None

            def __init__(self, *a):
                self.items = queue.Queue()
                self.items.put(
                    ProcessAudioPacket(array("f", samples), source, round(first * 1e7), 0, 0, time.perf_counter())
                )

            def start(self):
                pass

            def stop(self):
                return True

            def evidence(self):
                return {"simulated": True}

        entry = dict(self.entry, bundle_sha256="authored", timeline_sha256="authored")
        obs = Observation(first, first, track(duration_ms=20000, current_time_s=0.05))
        session = ProvisionalSession(
            entry,
            obs,
            domain_check=lambda: {},
            root_selector=lambda: None,
            events_factory=Events,
            capture_factory=Capture,
        )
        for i in range(1, 15):
            stamp = first + i * 3.3 / 14
            session.feed(Observation(stamp, stamp, track(duration_ms=20000, current_time_s=stamp - first + 0.05)))
        session.start()
        deadline = time.perf_counter() + 1
        while not session.clock and not session.finished.is_set() and time.perf_counter() < deadline:
            time.sleep(0.005)
        self.assertIsNotNone(session.clock, session.evidence())
        self.assertEqual(session.report["lock"]["span_words"], 150)
        self.assertTrue(session.stop())
        self.assertTrue(session.report["pcm_released"])
        self.assertLessEqual(session.report["max_outstanding_match_jobs"], 2)
        self.assertEqual(len(session.rows), 2)


if __name__ == "__main__":
    unittest.main()
