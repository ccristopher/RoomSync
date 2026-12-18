"""
tests.test_concert_generator
~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Comprehensive test suite for RoomSync Maestro (Concert Generator V6) and
its runtime lighting engine upgrades (smooth brightness transitions, sculpted
base segment gradients, riser/pulse/cascade effects, ember_pinch, directional
spatial impacts, OKLCH color stories, and Autopilot/Director integration).
"""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
import tempfile
import unittest
from typing import List, Tuple

import numpy as np

from roomsync.approximate_alignment import fingerprint
from roomsync.approximate_generation import (
    ENGINE_V6,
    analyze_provisional,
    load_bundle,
    store_bundle,
)
from roomsync.autopilot_cache import TrackIdentity
from roomsync.choreography import ChoreographyPlayer, SimulatedClock
from roomsync.concert_generator import (
    ColorStoryEngine,
    MaestroConcertGenerator,
    MaestroConfig,
    MusicalScoreAnalyzer,
    generate_concert_show,
    oklab_distance,
    oklch_to_rgb,
    rgb_to_oklch,
)
from roomsync.effects import (
    ActiveCascadeEffect,
    ActiveImpactEffect,
    ActivePulseEffect,
    ActiveRiserEffect,
    ActiveTwinkleEffect,
    EFFECT_CASCADE,
    EFFECT_IMPACT,
    EFFECT_PULSE,
    EFFECT_RISER,
    EFFECT_TWINKLE,
    EffectConfig,
    create_active_effect,
)
from roomsync.feature_recorder import SongFeatureProfile
from roomsync.provisional_playback import ProvisionalCache, validate_reference
from roomsync.rhythm_analyzer import RhythmProfile
from roomsync.rich_feature_recorder import RichFeatureProfile
from roomsync.score_preview import build_score_preview
from roomsync.show_model import (
    ChoreographyCue,
    ChoreographyTimeline,
    DeviceLightingTarget,
)
from roomsync.spatial import strip_effect_frame
from roomsync.unified import MockUnifiedLight, UnifiedLightingController

REPO_ROOT = Path(__file__).resolve().parents[1]

REAL_SONGS = [
    (
        "Estranged",
        REPO_ROOT / "features" / "beabadoobee_Estranged.json",
        REPO_ROOT / "features_rich" / "beabadoobee_Estranged.json",
        REPO_ROOT / "features_rhythm" / "beabadoobee_Estranged.json",
    ),
]


def _assert_valid_strip_masks(masks: List[Tuple[Tuple[int, int, int], int]], max_mask: int = 0x7FFF) -> None:
    assert 1 <= len(masks) <= 3, f"Expected 1..3 mask groups, got {len(masks)}"
    seen = 0
    for rgb, m in masks:
        assert len(rgb) == 3 and all(0 <= ch <= 255 for ch in rgb)
        assert m > 0 and (m & ~max_mask) == 0, f"Invalid mask {hex(m)} for ceiling {hex(max_mask)}"
        assert (m & seen) == 0, f"Overlapping masks detected: {masks}"
        seen |= m


# ---------------------------------------------------------------------------
# 1. Runtime Engine Upgrades (Smooth Brightness, Sculpted Segments, New Effects)
# ---------------------------------------------------------------------------

class TestRuntimeEngineUpgrades(unittest.TestCase):
    def test_smooth_brightness_interpolation_in_reconstruct_scene_at(self) -> None:
        c0 = ChoreographyCue(
            time_s=0.0,
            devices={"h6076": DeviceLightingTarget(color=(20, 40, 120), brightness=20)},
            transition_s=0.0,
            easing="instant",
        )
        c1 = ChoreographyCue(
            time_s=2.0,
            cue_type="scene_transition",
            devices={"h6076": DeviceLightingTarget(color=(220, 120, 60), brightness=80)},
            transition_s=2.0,
            easing="linear",
        )
        tl = ChoreographyTimeline(title="SmoothBri", duration_s=6.0, cues=[c0, c1])
        _, b_before = tl.reconstruct_scene_at(1.0, ["h6076"])
        _, b_mid = tl.reconstruct_scene_at(3.0, ["h6076"])
        _, b_after = tl.reconstruct_scene_at(4.5, ["h6076"])
        self.assertEqual(b_before["h6076"], 20)
        self.assertGreater(b_mid["h6076"], 35)
        self.assertLess(b_mid["h6076"], 65)
        self.assertEqual(b_after["h6076"], 80)

    def test_segment_groups_roundtrip_and_player_dispatch(self) -> None:
        h6_segs = [((10, 20, 100), 0x0003), ((40, 80, 200), 0x001C), ((200, 180, 255), 0x0060)]
        h1_segs = [((20, 10, 80), 0x7007), ((100, 40, 180), 0x0C38), ((255, 160, 200), 0x03C0)]
        c0 = ChoreographyCue(
            time_s=0.0,
            devices={
                "h6076": DeviceLightingTarget(color=(40, 80, 200), brightness=60, segment_groups=h6_segs),
                "h617a": DeviceLightingTarget(color=(100, 40, 180), brightness=55, segment_groups=h1_segs),
                "zengge": DeviceLightingTarget(color=(30, 60, 150), brightness=50),
            },
            transition_s=0.0,
            easing="instant",
        )
        tl = ChoreographyTimeline(title="SegRoundtrip", duration_s=5.0, cues=[c0])
        rt = ChoreographyTimeline.from_dict(tl.to_dict())
        self.assertEqual(rt.cues[0].devices["h6076"].segment_groups, h6_segs)
        self.assertEqual(rt.cues[0].devices["h617a"].segment_groups, h1_segs)
        reconstructed = rt.reconstruct_segment_groups_at(1.0, ["h6076", "h617a", "zengge"])
        self.assertEqual(reconstructed["h6076"], h6_segs)
        self.assertEqual(reconstructed["h617a"], h1_segs)
        self.assertNotIn("zengge", reconstructed)

        # Verify ChoreographyPlayer interpolates brightness smoothly during gradual transition
        c_fade = ChoreographyCue(
            time_s=1.0,
            cue_type="scene_transition",
            devices={
                "h6076": DeviceLightingTarget(color=(220, 140, 80), brightness=95, segment_groups=h6_segs),
                "h617a": DeviceLightingTarget(color=(200, 100, 160), brightness=90, segment_groups=h1_segs),
                "zengge": DeviceLightingTarget(color=(120, 40, 180), brightness=85),
            },
            transition_s=2.0,
            easing="linear",
        )
        tl2 = ChoreographyTimeline(title="SmoothPlayer", duration_s=5.0, cues=[c0, c_fade])

        async def _run() -> List[int]:
            h6 = MockUnifiedLight("Govee H6076 Floor Lamp", "LAN", short_name="H6076", sim_latency_ms=0.0)
            h1 = MockUnifiedLight("Govee H617A LED Strip", "BLE", short_name="H617A", sim_latency_ms=0.0)
            zg = MockUnifiedLight("ZENGGE Sunset Projector", "BLE", short_name="ZENGGE", sim_latency_ms=0.0)
            ctrl = UnifiedLightingController([h6, h1, zg])
            await ctrl.connect_all()
            clk = SimulatedClock(0.0)
            player = ChoreographyPlayer(tl2, ctrl, clock=clk, transition_hz=10.0)
            seen_bri: List[int] = []
            for k in range(20):
                t_now = k * 0.25
                clk.set_time(t_now)
                await player.step(t_now)
                seen_bri.append(int(player._current_brightness["h6076"]))
            return seen_bri

        bri_trace = asyncio.run(_run())
        # Must include intermediate brightness values strictly between 60 and 95!
        self.assertTrue(any(62 <= b <= 92 for b in bri_trace), f"Expected smooth intermediate brightness, got {bri_trace}")
        self.assertEqual(bri_trace[-1], 95)

    def test_new_effects_riser_pulse_cascade_ember_pinch_and_spatial_shapes(self) -> None:
        base_c = {"h6076": (40, 60, 180), "h617a": (30, 80, 160), "zengge": (50, 30, 120)}
        base_b = {"h6076": 50, "h617a": 45, "zengge": 40}

        # 1. Riser: H6076 climbs vertically & H617A runs converging Tension Pinch
        riser_cfg = EffectConfig(
            type=EFFECT_RISER,
            duration=3.0,
            intensity=90,
            target_devices=["h6076", "h617a", "zengge"],
            color=(255, 200, 120),
            params={"strip_mode": "converge"},
        )
        riser = create_active_effect(riser_cfg, 10.0, base_c, base_b)
        self.assertIsInstance(riser, ActiveRiserEffect)
        f_early = riser.evaluate(10.5, base_c, base_b)
        f_late = riser.evaluate(12.6, base_c, base_b)
        self.assertIn("h6076", f_early.segment_masks)
        self.assertGreater(f_late.whole_device_brightness["h6076"], f_early.whole_device_brightness["h6076"])
        s_frame = strip_effect_frame(riser, 11.5, base_c, base_b, f_early)
        s_masks = s_frame.segment_masks.get("h617a")
        self.assertIsNotNone(s_masks)
        _assert_valid_strip_masks(s_masks)

        # 2. Pulse: all 4 kinetic styles with beat_times + BLE-safe H617A strip masks
        for style in ("dialogue", "comet", "blinder", "horizon_wave"):
            pulse_cfg = EffectConfig(
                type=EFFECT_PULSE,
                duration=4.0,
                intensity=85,
                target_devices=["h6076", "h617a", "zengge"],
                params={"style": style, "accent_color": [0, 230, 255], "beat_times": [20.0, 20.5, 21.0, 21.5, 22.0]},
            )
            pulse = create_active_effect(pulse_cfg, 20.0, base_c, base_b)
            self.assertIsInstance(pulse, ActivePulseEffect)
            pf = pulse.evaluate(21.1, base_c, base_b)
            self.assertFalse(pf.is_complete)
            pm = strip_effect_frame(pulse, 21.1, base_c, base_b, pf).segment_masks.get("h617a")
            self.assertIsNotNone(pm)
            _assert_valid_strip_masks(pm)

        # 3. Cascade: top-down waterfall release
        cas_cfg = EffectConfig(type=EFFECT_CASCADE, duration=2.4, intensity=80, target_devices=["h6076", "h617a", "zengge"])
        cas = create_active_effect(cas_cfg, 30.0, base_c, base_b)
        self.assertIsInstance(cas, ActiveCascadeEffect)
        cf = cas.evaluate(31.0, base_c, base_b)
        self.assertIn("h6076", cf.segment_masks)
        cm = strip_effect_frame(cas, 31.0, base_c, base_b, cf).segment_masks.get("h617a")
        self.assertIsNotNone(cm)
        _assert_valid_strip_masks(cm)

        # 4. Impact ember_pinch & directional spatial shapes
        imp_cfg = EffectConfig(
            type=EFFECT_IMPACT,
            duration=1.4,
            intensity=95,
            target_devices=["h6076", "h617a", "zengge"],
            params={
                "anticipate_blackout": True,
                "blackout_duration": 0.30,
                "hold_duration": 0.20,
                "decay_duration": 0.90,
                "dip_mode": "ember_pinch",
                "ember_color": [220, 90, 40],
            },
        )
        imp = create_active_effect(imp_cfg, 40.0, base_c, base_b)
        self.assertIsInstance(imp, ActiveImpactEffect)
        dip_frame = imp.evaluate(40.15, base_c, base_b)
        em = strip_effect_frame(imp, 40.15, base_c, base_b, dip_frame).segment_masks.get("h617a")
        self.assertIsNotNone(em)
        _assert_valid_strip_masks(em)

        for shape in ("split_left", "split_right", "crown"):
            sh_cfg = EffectConfig(
                type=EFFECT_IMPACT,
                duration=0.45,
                intensity=85,
                target_devices=["h6076", "h617a"],
                params={"blackout_duration": 0.0, "hold_duration": 0.12, "decay_duration": 0.33, "spatial_shape": shape},
            )
            sh = create_active_effect(sh_cfg, 50.0, base_c, base_b)
            sf = sh.evaluate(50.06, base_c, base_b)
            if shape == "crown":
                self.assertIn("h6076", sf.segment_masks)
            else:
                sm = strip_effect_frame(sh, 50.06, base_c, base_b, sf).segment_masks.get("h617a")
                self.assertIsNotNone(sm)
                _assert_valid_strip_masks(sm)

        # 5. Twinkle: default twinkle does NOT animate H617A; explicit strip_mode='twinkle' DOES!
        tw_default = create_active_effect(EffectConfig(type=EFFECT_TWINKLE, duration=4.0), 60.0, base_c, base_b)
        self.assertIsInstance(tw_default, ActiveTwinkleEffect)
        self.assertNotIn("h617a", strip_effect_frame(tw_default, 61.0, base_c, base_b, tw_default.evaluate(61.0, base_c, base_b)).segment_masks)

        tw_strip = create_active_effect(
            EffectConfig(
                type=EFFECT_TWINKLE,
                duration=4.0,
                params={"strip_mode": "twinkle", "star_colors": [[255, 240, 220], [180, 220, 255]]},
            ),
            60.0,
            base_c,
            base_b,
        )
        tm = strip_effect_frame(tw_strip, 61.0, base_c, base_b, tw_strip.evaluate(61.0, base_c, base_b)).segment_masks.get("h617a")
        self.assertIsNotNone(tm)
        _assert_valid_strip_masks(tm)


# ---------------------------------------------------------------------------
# 2. OKLCH Color Story Engine & Full-Spectrum ZENGGE Policy
# ---------------------------------------------------------------------------

class TestOKLCHColorStoryEngine(unittest.TestCase):
    def test_oklch_roundtrip_and_gamut_mapping(self) -> None:
        for rgb in [(255, 0, 0), (0, 225, 255), (30, 50, 210), (240, 190, 95), (170, 65, 235), (255, 255, 255)]:
            L, C, H = rgb_to_oklch(rgb)
            back = oklch_to_rgb(L, C, H)
            self.assertLessEqual(max(abs(a - b) for a, b in zip(rgb, back)), 1)
        # Extreme out-of-gamut chroma smoothly maps without throwing or clipping out of [0..255]
        mapped = oklch_to_rgb(0.65, 0.50, 240.0)
        self.assertTrue(all(0 <= ch <= 255 for ch in mapped))
        # Must remain distinctly blue (B > R)
        self.assertGreater(mapped[2], mapped[0])

    def test_zengge_full_spectrum_no_gamut_clamping(self) -> None:
        """Strictly enforces ZENGGE Full-Spectrum RGB Policy across all color modes."""
        p = SongFeatureProfile.load_json(str(REAL_SONGS[0][1]))
        r = RichFeatureProfile.load_json(str(REAL_SONGS[0][2]))
        rh = RhythmProfile.load_json(str(REAL_SONGS[0][3]))
        score = MusicalScoreAnalyzer().analyze(p, r, rh)
        ce = ColorStoryEngine()

        # 1. Autonomous synesthesia on Estranged must yield cool blue/indigo/cyan ZENGGE hues
        story = ce.compose_story(score, palette_key="auto")
        z_colors = [ch.zengge for ch in story.chapters.values()]
        self.assertTrue(
            any(c[2] > c[0] + 40 for c in z_colors),
            f"Expected cool full-spectrum blues on ZENGGE without clamping, got {z_colors}",
        )

        # 2. Cool cyan/blue artwork must preserve cool blue/cyan on ZENGGE identically to H6076/H617A
        art_story = ce.compose_story(score, artwork_rgb=[(10, 195, 245), (35, 85, 240), (15, 160, 190)])
        art_z = [ch.zengge for ch in art_story.chapters.values()]
        self.assertTrue(
            any(c[2] > 150 and c[2] > c[0] for c in art_z),
            f"ZENGGE must honor cool cyan/blue artwork without warm-only steering, got {art_z}",
        )

        # 3. Every chapter must maintain perceptual figure-ground contrast & valid 3-zone segment masks
        for ch_name, ch in story.chapters.items():
            self.assertGreaterEqual(oklab_distance(ch.h6076, ch.h617a), 0.12, f"Weak separation in {ch_name}")
            _assert_valid_strip_masks(list(ch.h6076_segments), max_mask=0x7F)
            _assert_valid_strip_masks(list(ch.h617a_segments), max_mask=0x7FFF)
            self.assertEqual(sum(m for _, m in ch.h6076_segments), 0x7F)
            self.assertEqual(sum(m for _, m in ch.h617a_segments), 0x7FFF)

    def test_four_color_tiers_and_song_uniqueness(self) -> None:
        an = MusicalScoreAnalyzer()
        ce = ColorStoryEngine()
        sc_est = an.analyze(
            SongFeatureProfile.load_json(str(REAL_SONGS[0][1])),
            RichFeatureProfile.load_json(str(REAL_SONGS[0][2])),
            RhythmProfile.load_json(str(REAL_SONGS[0][3])),
        )
        # Synthesize a contrasting high-brightness electronic profile to verify synesthetic uniqueness
        times = [round(i * 0.05, 3) for i in range(400)]
        alt_prof = SongFeatureProfile(
            title="Bright Synth Contrast",
            artist="Unit Test",
            album="Synthetic",
            track_id="synth-contrast-1",
            duration_s=20.0,
            time_step_s=0.05,
            times=times,
            rms=[0.65] * len(times),
            bass=[0.25] * len(times),
            mid=[0.55] * len(times),
            high=[0.85] * len(times),
            valid=[True] * len(times),
        )
        sc_alt = an.analyze(alt_prof)
        st_est = ce.compose_story(sc_est, palette_key="auto")
        st_alt = ce.compose_story(sc_alt, palette_key="auto")
        self.assertNotEqual(st_est.name, st_alt.name)
        self.assertEqual(st_est.source, "synesthesia")

        st_cur = ce.compose_story(sc_est, palette_key="cyber_neon")
        self.assertEqual(st_cur.source, "curated:cyber_neon")

        st_dyn = ce.compose_story(sc_est, dynamic_palette={"base": [20, 120, 230], "high": [240, 150, 40], "accent": [210, 40, 170]})
        self.assertEqual(st_dyn.source, "dynamic_palette")

        st_muq = ce.compose_story(
            sc_est,
            dynamic_palette={
                "name": "Dynamic Procedural (Test)",
                "verse": {"h6076": [40, 110, 225], "h617a": [95, 35, 185], "zengge": [30, 80, 195]},
                "drop": {"h6076": [255, 130, 40], "h617a": [230, 240, 255], "zengge": [240, 95, 130]},
            },
        )
        self.assertEqual(st_muq.source, "dynamic_palette")
        self.assertEqual(st_muq.name, "Dynamic Procedural (Test)")


# ---------------------------------------------------------------------------
# 3. Analyzer, Structure & Maestro V6 vs V5 Real-Song Verification
# ---------------------------------------------------------------------------

class TestMaestroRealSongsAndBenchmark(unittest.TestCase):
    def test_estranged_matches_human_markers_and_headroom_arc(self) -> None:
        p = SongFeatureProfile.load_json(str(REAL_SONGS[0][1]))
        r = RichFeatureProfile.load_json(str(REAL_SONGS[0][2]))
        rh = RhythmProfile.load_json(str(REAL_SONGS[0][3]))
        res = generate_concert_show(p, r, rh)
        secs = res.structure_plan.sections

        # Key ground-truth landmarks on Estranged:
        # ~6.76s intro lift, ~34.7s buildup, ~38.25s Chorus 1, ~63.0s breakdown, ~87.0s Chorus 2, ~152s Climax, outro
        starts = [s.start_s for s in secs]
        self.assertTrue(any(abs(t - 6.76) < 0.8 for t in starts), f"Missed 6.76s guitar entrance: {starts}")
        self.assertTrue(any(s.role == "buildup" and abs(s.start_s - 34.7) < 1.2 for s in secs))
        self.assertTrue(any(s.role == "chorus" and abs(s.start_s - 38.25) < 0.8 for s in secs))
        self.assertTrue(any(s.role == "breakdown" and abs(s.start_s - 63.0) < 1.2 for s in secs))
        self.assertTrue(any(s.role == "chorus" and abs(s.start_s - 87.0) < 1.0 for s in secs))
        self.assertTrue(any(s.role == "climax" and 145.0 <= s.start_s <= 160.0 for s in secs))
        self.assertEqual(secs[-1].role, "outro")

        # Strict single earned Climax unlocking 100% headroom while Chorus 1 stays below 100%
        climaxes = [s for s in secs if s.role == "climax"]
        self.assertEqual(len(climaxes), 1)
        self.assertEqual(climaxes[0].brightness_ceiling, 100)
        first_chorus = next(s for s in secs if s.role == "chorus")
        self.assertLess(first_chorus.brightness_ceiling, 100)

    def test_determinism_density_presets_and_player_playback(self) -> None:
        p = SongFeatureProfile.load_json(str(REAL_SONGS[0][1]))
        r = RichFeatureProfile.load_json(str(REAL_SONGS[0][2]))
        rh = RhythmProfile.load_json(str(REAL_SONGS[0][3]))

        r1 = generate_concert_show(p, r, rh, density="concert")
        r2 = generate_concert_show(p, r, rh, density="concert")
        self.assertEqual(json.dumps(r1.timeline.to_dict(), sort_keys=True), json.dumps(r2.timeline.to_dict(), sort_keys=True))

        r_sparse = generate_concert_show(p, r, rh, density="sparse")
        r_dense = generate_concert_show(p, r, rh, density="dense")
        self.assertLessEqual(len(r_sparse.timeline.cues), len(r1.timeline.cues))
        self.assertLessEqual(len(r1.timeline.cues), len(r_dense.timeline.cues))

        # Verify ScorePreview compatibility & full 4 Hz playback simulation (0.25s steps)
        preview = build_score_preview(r1.timeline, r1.timeline.duration_s)
        self.assertIsNotNone(preview)

        async def _sim() -> None:
            lights = [
                MockUnifiedLight("h6076", "LAN", sim_latency_ms=0.0),
                MockUnifiedLight("h617a", "BLE", sim_latency_ms=0.0),
                MockUnifiedLight("zengge", "BLE", sim_latency_ms=0.0),
            ]
            ctrl = UnifiedLightingController(lights)
            await ctrl.connect_all()
            clk = SimulatedClock(0.0)
            player = ChoreographyPlayer(r1.timeline, ctrl, clock=clk)
            player._running = True
            for step in range(0, int(r1.timeline.duration_s * 4) + 1):
                clk.set_time(step * 0.25)
                await player.step()
            self.assertEqual(player.telemetry.cues_executed, len(r1.timeline.cues))
            self.assertGreater(player.telemetry.frames_dispatched, 100)

        asyncio.run(_sim())

    def test_maestro_artistic_baselines(self) -> None:
        """Freeze authored sections and cues independently of diagnostic metadata."""
        import hashlib

        _, fp, rp, rhp = REAL_SONGS[0]
        for density, grid, expected in (
            ("sparse", True, "fe8768720d1d9336ac4b3b3c3f4d9857277f66f889d1c13e9e3731db4cb1e1ad"),
            ("concert", True, "c015dc4cf30dab700cea906409fd17fe692a1ffe70c39bdacce581e64a864108"),
            ("dense", True, "dac5544f73316f1f7125de1929e6ab2dfdbfaa0d02df19cee1253b44830c0005"),
            ("concert", False, "b88495dcc3eb4a73bdd85b2820aeaf649f145d0d1381175b4a229b33f719bab8"),
        ):
            with self.subTest(density=density, grid=grid):
                generator = MaestroConcertGenerator(MaestroConfig(palette_key="auto", density=density))
                result = generator.generate(
                    profile=SongFeatureProfile.load_json(str(fp)),
                    rich_profile=RichFeatureProfile.load_json(str(rp)),
                    rhythm_profile=RhythmProfile.load_json(str(rhp)) if grid else None,
                )
                show = result.timeline.to_dict()
                data = json.dumps([show["sections"], show["cues"]], sort_keys=True)
                self.assertEqual(hashlib.sha256(data.encode()).hexdigest(), expected)

    def test_maestro_v6_quality_invariants_on_real_songs(self) -> None:
        """Verify Maestro V6 quality, cleanliness, and size invariants across real songs."""
        gen = MaestroConcertGenerator(MaestroConfig(palette_key="auto", density="concert"))
        for name, fp, rp, rhp in REAL_SONGS:
            p = SongFeatureProfile.load_json(str(fp))
            r = RichFeatureProfile.load_json(str(rp))
            rh = RhythmProfile.load_json(str(rhp)) if rhp else None

            res = gen.generate(profile=p, rich_profile=r, rhythm_profile=rh)
            v6_sc = res.scorecard

            self.assertGreaterEqual(v6_sc.overall_score, 90.0, f"{name} V6 score too low: {v6_sc.overall_score}")
            self.assertEqual(v6_sc.metrics["overlay_collisions"], 0, f"{name} had overlay collisions")
            self.assertEqual(v6_sc.metrics["breathing_clobbers"], 0, f"{name} had breathing clobbers")
            self.assertLessEqual(v6_sc.metrics["serialized_kb"], 60.0, f"{name} metadata bloat detected")
            self.assertEqual(v6_sc.warnings, [], f"{name} unexpected critic warnings: {v6_sc.warnings}")

    def test_synthetic_stop_time_pocket_is_detected_and_choreographed(self) -> None:
        # 24s song at 120 BPM with a razor-sharp 0.35s stop-time silence at 11.65s..12.00s
        dt = 0.02
        dur = 24.0
        n = int(dur / dt)
        times = [round(i * dt, 4) for i in range(n)]
        rms, bass, mid, high = [], [], [], []
        for t in times:
            if 11.65 <= t < 11.98:
                val = 0.008  # crisp silence pocket
            elif t >= 12.0:
                val = 0.85   # explosive band return!
            else:
                val = 0.35 + 0.08 * math.sin(2.0 * math.pi * 2.0 * t)
            rms.append(val)
            bass.append(val * 0.7)
            mid.append(val * 0.6)
            high.append(val * 0.5)
        prof = SongFeatureProfile(
            title="PocketTest",
            artist="Maestro",
            album="Unit",
            track_id="pocket-1",
            duration_s=dur,
            time_step_s=dt,
            times=times,
            rms=rms,
            bass=bass,
            mid=mid,
            high=high,
            valid=[True] * n,
        )
        score = MusicalScoreAnalyzer().analyze(prof)
        self.assertTrue(
            any(11.4 <= pk.start_s <= 11.8 and 11.9 <= pk.end_s <= 12.3 for pk in score.pockets),
            f"Expected stop-time pocket around 11.65..12.0s, got {score.pockets}",
        )
        res = generate_concert_show(prof)
        impact_hits = [
            c.target_hit_time_s
            for c in res.timeline.cues
            if c.is_overlay and c.effect_config and c.effect_config.type == EFFECT_IMPACT and c.effect_config.blackout_duration > 0.1
        ]
        self.assertTrue(
            any(h is not None and abs(h - 12.0) <= 0.4 for h in impact_hits),
            f"Expected blackout impact locked onto stop-time return ~12.0s, got {impact_hits}",
        )


# ---------------------------------------------------------------------------
# 4. Director V6 & Autopilot / ProvisionalCache Integration
# ---------------------------------------------------------------------------

class TestMaestroAndAutopilotIntegration(unittest.TestCase):
    def test_maestro_generates_without_rhythm_using_dsp_tracker(self) -> None:
        p = SongFeatureProfile.load_json(str(REAL_SONGS[0][1]))
        r = RichFeatureProfile.load_json(str(REAL_SONGS[0][2]))
        res = generate_concert_show(p, r, rhythm_profile=None, palette_key="auto", density="concert")
        tl = res.timeline
        self.assertEqual(tl.version, "6.0")
        self.assertEqual(tl.metadata["tempo_source"], "dsp_tracker")
        self.assertIn("maestro_scorecard", tl.metadata)

    def test_provisional_v6_bundle_roundtrip_in_provisional_cache(self) -> None:
        sr = 48000
        dur = 20.0
        n = int(sr * dur)
        t = np.arange(n, dtype=np.float32) / sr
        # Two-section synthetic audio (quiet verse -> loud chorus at 10s)
        env = np.where(t < 10.0, 0.15, 0.72).astype(np.float32)
        sig = (env * (0.6 * np.sin(2 * np.pi * 220 * t) + 0.3 * np.sin(2 * np.pi * 440 * t))).astype(np.float32)

        identity = {
            "track_id": "maestro-prov-1",
            "title": "Synthetic Concert",
            "artist": "Test Artist",
            "album": "Test Album",
            "duration_ms": int(dur * 1000),
        }
        provenance = {
            "schema": "approximate-boundary-v1",
            "experimental": True,
            "independently_certified_complete_song": False,
            "absolute_boundary_error_bound_s": None,
            "selected_frames": n,
            "crop_start_frame_in_window": 0,
            "first_selected_sample_qpc_s": 1.0,
            "method": "unit_test",
        }

        def _fake_rhythm(samples, sample_rate, **kwargs):
            beats = [round(i * 0.5, 3) for i in range(int(dur / 0.5))]
            downbeats = [b for idx, b in enumerate(beats) if idx % 4 == 0]
            return RhythmProfile(
                title=kwargs["title"],
                artist=kwargs["artist"],
                album=kwargs["album"],
                duration_s=dur,
                beats=beats,
                downbeats=downbeats,
                estimated_bpm=120.0,
            )

        tl_dict, metrics = analyze_provisional(
            sig,
            identity,
            provenance,
            rhythm_analyzer=_fake_rhythm,
            director_version=6,
        )
        self.assertEqual(metrics["executed_director_path"], "v6")
        self.assertEqual(tl_dict["version"], "6.0")
        self.assertEqual(tl_dict["metadata"]["executed_director_path"], "v6")

        signs = fingerprint(sig)
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "approximate-v1"
            bundle_path = store_bundle(identity, tl_dict, signs, provenance, directory=cache_dir)
            loaded = load_bundle(bundle_path)
            self.assertEqual(loaded["engine"], ENGINE_V6)
            validated = validate_reference(bundle_path)
            self.assertEqual(validated["timeline"]["version"], "6.0")

            cache = ProvisionalCache(cache_dir)
            found = cache.get(TrackIdentity(**identity))
            self.assertIsNotNone(found)
            self.assertEqual(len(cache.rejected), 0)


if __name__ == "__main__":
    unittest.main()
