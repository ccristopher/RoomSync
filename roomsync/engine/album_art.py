"""Brightness-only presentation of a verified show; no clock, task or output I/O."""

from roomsync.engine.choreography import resolve_easing
from roomsync.engine.effects import ActiveBloomEffect


KEYS = ("h6076", "h617a", "zengge")


def scene_levels(timeline, position):
    """Evaluate authored scene brightness with the existing cue easing functions.

    Sparse brightness targets inherit their previous level. Overlays and RGB
    (including RGB blackouts) never become persistent brightness targets.
    """
    levels = {}
    transitions = {}

    def evaluate(key, at):
        start, end, time, duration, easing = transitions[key]
        p = min(1.0, max(0.0, (at - time) / duration))
        return start + (end - start) * easing(p)

    for cue in timeline.cues:
        if cue.time_s > position:
            break
        if cue.is_overlay:
            continue
        for key in KEYS:
            target = cue.devices.get(key)
            if target is None or target.brightness is None:
                target = cue.devices.get("all")
            if target is None or target.brightness is None:
                continue
            start = evaluate(key, cue.time_s) if key in transitions else target.brightness
            # Cuts are presented as gentle fades at the same musical coordinate.
            duration = max(1.5, cue.transition_s)
            easing = resolve_easing(cue.easing if cue.easing.lower() != "instant" else "smoothstep")
            transitions[key] = (start, target.brightness, cue.time_s, duration, easing)
    for key in transitions:
        levels[key] = evaluate(key, position)
    return levels


def musical_levels(timeline, position, fallback):
    """Read scene levels and only slow bloom envelopes; discard all effect colors."""
    base = scene_levels(timeline, position)
    raw = dict(base)
    for cue in timeline.cues:
        if cue.time_s > position:
            break
        config = cue.effect_config
        if config is None or config.type != "bloom" or cue.is_accent:
            continue
        duration = config.duration
        attack = duration * config.attack_ratio
        release = duration - attack - duration * config.hold_ratio
        if (
            attack < 0.75
            or release < 0.75
            or config.attack_curve.lower() in ("instant", "cut")
            or config.release_curve.lower() in ("instant", "cut")
            or not cue.time_s <= position < cue.time_s + duration
        ):
            continue
        initial = scene_levels(timeline, cue.time_s)
        effect = ActiveBloomEffect(config, cue.time_s, {}, initial)
        frame = effect.evaluate(position, {}, base)
        for key, level in frame.whole_device_brightness.items():
            # Overlapping blooms do not stack, and cannot dim the base scene.
            raw[key] = max(raw.get(key, initial.get(key, 30)), level)
    # Compress Concert's range into an ambient envelope. No musical blackout.
    return {key: 14 + 0.30 * max(0, min(100, raw[key])) if key in raw else fallback[key] for key in fallback}


class AlbumArtBrightness:
    """Final presentation slew limit, called only by Autopilot's render loop."""

    def __init__(self):
        self.last_time = None
        self.levels = {}

    def frame(self, timeline, position, now, fallback, current):
        targets = musical_levels(timeline, position, fallback)
        dt = 0 if self.last_time is None else min(0.25, max(0, now - self.last_time))
        self.last_time = now
        for key, target in targets.items():
            previous = self.levels.get(key, current.get(key, fallback[key]))
            self.levels[key] = previous + max(-6 * dt, min(6 * dt, target - previous))
        return {key: round(level) for key, level in self.levels.items()}
