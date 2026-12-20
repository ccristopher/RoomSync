"""Engine-owned output policy; no playback clock, scheduler or driver access."""

import asyncio
import math

from roomsync.engine.spatial import STRIP_FRAME_INTERVAL


class ChillPolicy:
    def __init__(self):
        self.recording = False
        self.staging = False
        self.raw = {}
        self.signature = None
        self.last_frame = -math.inf
        self.levels = {}
        self.peaks = {}
        self.prior_levels = {}
        self.strip_last_frame = -math.inf
        self.strip_group_cursor = 0

    def begin(self, owner, stage):
        if self.signature != owner.signature:
            self.raw.clear()
            self.signature = owner.signature
        self.recording = True
        self.staging = stage
        self.prior_levels = {d.output_key: d.authored_level for d in owner.lease.devices} if stage else {}

    def end(self, owner):
        if self.staging:
            # Embedded effects use a raw brightness cache while the player runs.
            # Held-frame control refreshes must see the presented coordinate,
            # including when this render was inside the output rate limit.
            for light in owner.lease.devices:
                light.authored_level = owner.scene_brightness.get(
                    light.output_key, self.prior_levels.get(light.output_key)
                )
        self.recording = False
        self.staging = False

    def capture(self, light, method, args):
        key = light.output_key
        frame = self.raw.setdefault(key, dict(colors={}, level=None))
        if method == "set_brightness":
            frame["level"] = args[0]
        elif method in ("set_color", "set_color_mask"):
            mask = args[3] if method == "set_color_mask" else light.whole_device_mask
            frame["colors"].update({s: tuple(args[:3]) for s in range(light.segment_count) if mask & (1 << s)})
            if key == "zengge":
                frame["level"] = light.authored_level

    @staticmethod
    def rapid_scene_base(player, key, position):
        """Hold the preceding scene through runs of rapid authored scene cuts.

        This is a stateless view of existing cues, not a second cue cursor.
        A final target can settle once the run has been quiet for .75 seconds.
        """
        cues = [c for c in player.timeline.cues if not c.is_overlay and (key in c.devices or "all" in c.devices)]
        active = next((i - 1 for i, c in enumerate(cues) if c.time_s > position), len(cues) - 1)

        def is_cut(cue):
            return cue.transition_s <= 0.25 or cue.easing.lower() == "instant"

        if active < 0 or not is_cut(cues[active]):
            return None

        def connected(left, right):
            return (
                left >= 0
                and right < len(cues)
                and is_cut(cues[left])
                and is_cut(cues[right])
                and cues[right].time_s - cues[left].time_s < 0.75
            )

        if not (connected(active - 1, active) or connected(active, active + 1)):
            return None
        if position - cues[active].time_s >= 0.75:
            return None
        first = active
        while connected(first - 1, first):
            first -= 1
        anchor = cues[first].time_s - 1e-6 if first else cues[first].time_s
        return player.timeline.reconstruct_scene_at(anchor, [key])

    async def flush(self, owner, now, force=False):
        """Present staged output through the same lease, after the player steps."""
        if not force and now - self.last_frame < 0.125:
            return
        dt = 0.125 if not math.isfinite(self.last_frame) else min(0.25, max(0, now - self.last_frame))
        self.last_frame = now
        player = owner.player
        base_colors, base_levels = (
            ({}, {}) if player is None else player._get_current_base_state(player.clock.current_time())
        )
        frames = []
        for light in owner.lease.devices:
            key = light.output_key
            strip = key == "h617a" and light.segment_count == 15
            if strip and not force and now - self.strip_last_frame < STRIP_FRAME_INTERVAL:
                continue
            frame_dt = (
                (dt if not math.isfinite(self.strip_last_frame) else min(0.25, max(0, now - self.strip_last_frame)))
                if strip
                else dt
            )
            frame = self.raw.get(key, {})
            if not frame and key not in owner.scene_colors:
                continue
            colors = dict(frame.get("colors") or light.segments or {0: owner.scene_colors.get(key, (0, 0, 0))})
            level = frame.get("level")
            if level is None:
                level = owner.scene_brightness.get(key, 20)
            suppressed = False
            if owner.chill and player is not None:
                # A whitelist avoids passing future flash-like overlay types.
                suppressed = player._active_accent is not None and key in player._active_accent.accent_colors
                suppressed |= any(
                    e.targets_device(key) and (e.config.type not in ("bloom", "sweep") or e.duration < 2)
                    for e in player._active_effects
                )
            if suppressed:
                colors = dict.fromkeys(
                    range(light.segment_count), base_colors.get(key, owner.scene_colors.get(key, (0, 0, 0)))
                )
                level = base_levels.get(key, level)
            rapid = self.rapid_scene_base(player, key, player.clock.current_time()) if owner.chill and player else None
            if rapid is not None:
                rapid_colors, rapid_levels = rapid
                colors = dict.fromkeys(range(light.segment_count), rapid_colors[key])
                level = rapid_levels.get(key, level)
            if owner.chill:
                # Limit both the brightness coordinate and RGB-encoded intensity.
                # Hue and spatial choreography remain authored targets.
                previous = self.levels.get(key, owner.scene_brightness.get(key, level))
                level = previous + max(-18 * frame_dt, min(18 * frame_dt, level - previous))
                self.levels[key] = level
                for segment, rgb in colors.items():
                    peak = max(rgb)
                    prior = light.segments.get(segment, owner.scene_colors.get(key, rgb))
                    previous = max(prior) if strip else self.peaks.get((key, segment), max(prior))
                    shown = previous + max(-46 * frame_dt, min(46 * frame_dt, peak - previous))
                    self.peaks[key, segment] = shown
                    if peak:
                        colors[segment] = tuple(round(c * shown / peak) for c in rgb)
                    elif shown:
                        colors[segment] = tuple(round(c * shown / max(1, max(prior))) for c in prior)
            frames.append((key, colors, round(level)))

        async def present(frame):
            key, colors, level = frame
            # UnifiedLightingController contains adapter failures; subsequent
            # frames retry. Power gating and stale leases remain authoritative.
            light = owner.lease.get_device(key)
            if light is None:
                return
            if force or owner.scene_brightness.get(key) != level or light.sent_level != owner.output_level(key, level):
                await owner.lease.set_brightness_dict({key: level})
            if not colors:
                return
            if light.segment_count > 1:
                strip = key == "h617a" and light.segment_count == 15
                grouped = {}
                for segment, rgb in colors.items():
                    if (not force or strip) and light.segments.get(segment) == rgb:
                        continue
                    grouped[rgb] = grouped.get(rgb, 0) | (1 << segment)
                groups = list(grouped.items())
                if strip:
                    # Smoothing can create fifteen distinct intensities. Fairly
                    # share a three-write budget; unsent segments hold their
                    # actual prior frame and recompute from it next time.
                    self.strip_last_frame = now
                    if groups:
                        cursor = self.strip_group_cursor % len(groups)
                        groups = (groups[cursor:] + groups[:cursor])[:3]
                        self.strip_group_cursor = (cursor + len(groups)) % len(grouped)
                for rgb, mask in groups:
                    await owner.lease.set_device_color_mask(key, *rgb, mask)
            else:
                target_rgb = colors.get(0, next(iter(colors.values())))
                if force or owner.scene_colors.get(key) != target_rgb:
                    await owner.lease.set_colors({key: target_rgb})

        await asyncio.gather(*(present(frame) for frame in frames))
