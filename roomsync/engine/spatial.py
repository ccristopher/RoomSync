"""Musical H617A projections of existing effect frames; no clock or scheduler.

15 logical segments, at most three color groups. The 250 ms sampling interval
leaves headroom over the measured ~116 ms three-color-plus-brightness batch.
"""

import math
from dataclasses import replace

from roomsync.engine.effects import (
    ActiveBloomEffect,
    ActiveCascadeEffect,
    ActiveImpactEffect,
    ActivePulseEffect,
    ActiveRiserEffect,
    ActiveSweepEffect,
    ActiveTwinkleEffect,
)
from roomsync.engine.transition import interpolate_color, smoothstep

STRIP_COUNT = 15
STRIP_MASK = 0x7FFF
STRIP_FRAME_INTERVAL = 0.25


def _sample(elapsed):
    return math.floor(max(0.0, elapsed) / STRIP_FRAME_INTERVAL + 1e-8) * STRIP_FRAME_INTERVAL


def _groups(core, shoulder, base, center, radius, fringe=0):
    """Disjoint complete partition, equal colors merged; accent groups first."""
    masks = {}
    for index in range(STRIP_COUNT):
        distance = abs(index - center)
        color = core if distance <= radius else shoulder if distance <= radius + fringe else base
        masks[color] = masks.get(color, 0) | (1 << index)
    order = dict.fromkeys((core, shoulder, base))
    return [(color, masks[color]) for color in order if color in masks]


def strip_effect_frame(effect, t, base_colors, base_levels, frame):
    """Copy only the H617A contribution; preserve cue times and other fixtures."""
    if not effect.targets_device("h617a"):
        return frame
    base = base_colors.get("h617a", effect.base_colors.get("h617a", (0, 0, 0)))
    level = base_levels.get("h617a", effect.base_brightness.get("h617a", 40))
    elapsed = max(0.0, t - effect.start_track_time_s)
    masks = None
    if effect.is_complete(t):
        masks = [(base, STRIP_MASK)]
    elif isinstance(effect, ActiveSweepEffect):
        # A broad band crosses once over the authored sweep/buildup duration.
        p = min(1.0, _sample(elapsed) / max(0.1, effect.duration))
        width = max(2.0, min(4.0, effect.wave_width * STRIP_COUNT / 7 * 0.6))
        center = -width + (STRIP_COUNT - 1 + 2 * width) * p
        if effect.direction != "up":
            center = STRIP_COUNT - 1 - center
        core = effect.sweep_color
        shoulder = interpolate_color(base, core, 0.4, lambda p: p)
        masks = _groups(core, shoulder, base, center, width, 1.5)
        level = min(100, max(level, effect.config.intensity))
    elif isinstance(effect, ActiveBloomEffect) and effect.duration >= 1.5:
        # Open from the center, hold, then close into the current base scene.
        if elapsed < effect.attack_dur:
            p = min(1.0, _sample(elapsed) / max(0.01, effect.attack_dur))
            radius = 7 * effect.attack_ease(p)
            sampled_t = effect.start_track_time_s + _sample(elapsed)
        elif elapsed < effect.attack_dur + effect.hold_dur:
            radius = 7
            sampled_t = t
        else:
            release = _sample(elapsed - effect.attack_dur - effect.hold_dur)
            p = min(1.0, release / max(0.01, effect.release_dur))
            radius = 7 * (1 - effect.release_ease(p))
            sampled_t = effect.start_track_time_s + effect.attack_dur + effect.hold_dur + release
        bloom = effect.evaluate(sampled_t, base_colors, base_levels)
        core = bloom.whole_device_colors.get("h617a", base)
        level = bloom.whole_device_brightness.get("h617a", level)
        masks = _groups(core, interpolate_color(base, core, 0.45, lambda p: p), base, 7, radius, 1)
    elif isinstance(effect, ActiveImpactEffect):
        # Keep blackout and cue onset exact. Short hits stay compact; only a
        # longer authored decay has time for the center hit to open outward.
        if elapsed < effect.blackout_dur:
            if getattr(effect, "dip_mode", "blackout") == "ember_pinch":
                # Spotlight pinch: outer 12 segments black out, center 3 hold a dim ember
                ember = getattr(effect, "ember_color", (120, 80, 160))
                masks = [(ember, 0x01C0), ((0, 0, 0), STRIP_MASK & ~0x01C0)]
                level = 12
            else:
                masks = [((0, 0, 0), STRIP_MASK)]
                level = 0
        else:
            decay = elapsed - effect.blackout_dur - effect.hold_dur
            shape = getattr(effect, "spatial_shape", "full")
            if decay < 0:
                core = effect.impact_colors.get("h617a", base)
                level = effect.impact_brightness.get("h617a", level)
                if shape == "split_left":
                    shoulder = interpolate_color(base, core, 0.35, lambda p: p)
                    masks = _groups(core, shoulder, base, 3, 3, 1)
                elif shape == "split_right":
                    shoulder = interpolate_color(base, core, 0.35, lambda p: p)
                    masks = _groups(core, shoulder, base, 11, 3, 1)
                else:
                    radius = 2
                    masks = _groups(core, interpolate_color(base, core, 0.35, lambda p: p), base, 7, radius, 1)
            else:
                progress = min(1.0, _sample(decay) / max(0.01, effect.decay_dur))
                eased = effect.decay_ease(progress)
                core = interpolate_color(effect.impact_colors.get("h617a", base), base, progress, effect.decay_ease)
                peak = effect.impact_brightness.get("h617a", level)
                level = int(peak + (level - peak) * eased)
                if shape == "split_left":
                    masks = _groups(core, interpolate_color(base, core, 0.35, lambda p: p), base, 3 + 4 * eased, 3, 1)
                elif shape == "split_right":
                    masks = _groups(core, interpolate_color(base, core, 0.35, lambda p: p), base, 11 - 4 * eased, 3, 1)
                else:
                    radius = 2 + 5 * eased
                    masks = _groups(core, interpolate_color(base, core, 0.35, lambda p: p), base, 7, radius, 1)
    elif isinstance(effect, ActiveRiserEffect):
        # Tension Pinch: outer edges converge symmetrically inward onto center segment 7
        p = min(1.0, _sample(elapsed) / max(0.1, effect.duration))
        e = 0.45 * smoothstep(p) + 0.55 * (p * p)
        peak_c = effect.peak_colors.get("h617a", base)
        core = interpolate_color(base, peak_c, min(1.0, 0.35 + 0.65 * e), lambda u: u)
        shoulder = interpolate_color(base, core, 0.4, lambda u: u)
        sb = effect.start_brightness.get("h617a", level)
        pb = effect.peak_brightness.get("h617a", effect.config.intensity)
        level = max(1, min(100, int(round(sb + (pb - sb) * e))))
        if effect.strip_mode == "expand":
            masks = _groups(core, shoulder, base, 7, 1 + 6 * e, 1.5)
        else:
            # Converging wings: two bands traveling 0->7 and 14->7
            wing_pos = 7.0 * e
            band_masks = {}
            for index in range(STRIP_COUNT):
                d_left = abs(index - wing_pos)
                d_right = abs(index - (STRIP_COUNT - 1 - wing_pos))
                dist = min(d_left, d_right)
                col = core if dist <= 1.5 else shoulder if dist <= 2.8 else base
                band_masks[col] = band_masks.get(col, 0) | (1 << index)
            order = dict.fromkeys((core, shoulder, base))
            masks = [(c, band_masks[c]) for c in order if c in band_masks]
    elif isinstance(effect, ActivePulseEffect):
        sampled_t = effect.start_track_time_s + _sample(elapsed)
        cycle_idx, frac = effect.musical_phase(sampled_t)
        total_dur = max(0.2, effect.duration)
        fade_edge = min(0.6, total_dur * 0.18)
        env = 1.0
        if elapsed < fade_edge:
            env = smoothstep(elapsed / max(0.05, fade_edge))
        elif (total_dur - elapsed) < fade_edge:
            env = smoothstep((total_dur - elapsed) / max(0.05, fade_edge))
        wave = 0.5 * (1.0 + math.cos(2.0 * math.pi * frac))
        pulse_amt = wave * env
        accent_c = effect.secondary_color
        core = interpolate_color(base, accent_c, min(1.0, 0.75 * env), lambda u: u)
        shoulder = interpolate_color(base, core, 0.4, lambda u: u)
        level = min(100, int(round(level + 15 * pulse_amt)))
        if effect.style == "comet":
            # Ping-pong comet gliding back and forth across all 15 segments
            ping = (cycle_idx % 2) == 0
            pos = (frac * (STRIP_COUNT - 1)) if ping else ((1.0 - frac) * (STRIP_COUNT - 1))
            masks = _groups(core, shoulder, base, pos, 2.0, 1.5)
        elif effect.style == "blinder":
            # Alternating left stage (0..6) vs right stage (8..14)
            even = (cycle_idx % 2) == 0
            blinder_c = interpolate_color(base, accent_c, 0.75 * pulse_amt, lambda u: u)
            active_m = 0x007F if even else 0x7F00
            center_m = 0x0080
            rest_m = STRIP_MASK & ~(active_m | center_m)
            masks = [
                (blinder_c, active_m),
                (interpolate_color(base, blinder_c, 0.35, lambda u: u), center_m),
                (base, rest_m),
            ]
        elif effect.style == "dialogue":
            slot = cycle_idx % 4
            w = pulse_amt if slot in (2, 3) else 0.15 * env
            d_core = interpolate_color(base, accent_c, 0.75 * w, lambda u: u)
            masks = _groups(d_core, interpolate_color(base, d_core, 0.4, lambda u: u), base, 7, 1.5 + 5.0 * w, 1.5)
        else:
            # 'horizon_wave': breathing center-out halo
            masks = _groups(core, shoulder, base, 7, 1.5 + 5.0 * pulse_amt, 1.5)
    elif isinstance(effect, ActiveCascadeEffect):
        p = min(1.0, _sample(elapsed) / max(0.15, effect.duration))
        e = smoothstep(p)
        core = interpolate_color(effect.cascade_color, base, 0.3 + 0.7 * e, lambda u: u)
        shoulder = interpolate_color(base, core, 0.4, lambda u: u)
        start_b = max(level, min(95, effect.config.intensity))
        level = max(5, min(100, int(round(start_b + (level - start_b) * e))))
        # Center dissolves outward: inner cools to base while outer glow recedes
        inner_r = 7.0 * e
        band_masks = {}
        for index in range(STRIP_COUNT):
            dist_center = abs(index - 7)
            col = base if dist_center < inner_r else core if dist_center <= inner_r + 2.2 else shoulder
            band_masks[col] = band_masks.get(col, 0) | (1 << index)
        order = dict.fromkeys((core, shoulder, base))
        masks = [(c, band_masks[c]) for c in order if c in band_masks]
    elif isinstance(effect, ActiveTwinkleEffect) and effect.config.params.get("strip_mode") == "twinkle":
        # Opt-in delicate 2-cluster starlight shimmer across H617A
        step_idx = int(_sample(elapsed) / STRIP_FRAME_INTERVAL)
        seed = effect.random_seed + step_idx * 31
        star_a = (seed * 7) % STRIP_COUNT
        star_b = (seed * 13 + 5) % STRIP_COUNT
        star_c = effect.star_palette[step_idx % len(effect.star_palette)]
        soft_c = interpolate_color(base, star_c, 0.45, lambda u: u)
        star_mask = (1 << star_a) | (1 << star_b)
        halo_mask = 0
        for s in (star_a, star_b):
            if s > 0:
                halo_mask |= 1 << (s - 1)
            if s + 1 < STRIP_COUNT:
                halo_mask |= 1 << (s + 1)
        halo_mask &= ~star_mask
        rest_mask = STRIP_MASK & ~(star_mask | halo_mask)
        masks = [(star_c, star_mask)]
        if halo_mask:
            masks.append((soft_c, halo_mask))
        if rest_mask:
            masks.append((base, rest_mask))
    if masks is None:
        return frame  # Quiet twinkle and short blooms retain their authored behavior.
    return replace(
        frame,
        whole_device_colors={**frame.whole_device_colors, "h617a": base},
        whole_device_brightness={**frame.whole_device_brightness, "h617a": level},
        segment_masks={**frame.segment_masks, "h617a": masks},
    )
