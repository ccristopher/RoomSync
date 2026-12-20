"""Read-only base-scene overview; never constructs a player or evaluates effects."""

import math


def spectral_activity(fingerprint):
    """Older shows retain band ordering, so measure timbral change, not volume."""
    if not fingerprint or fingerprint.get("schema") != "spectral-order-signs-10ms-v1":
        return None
    words = fingerprint.get("words", [])
    if len(words) < 1200:
        return None
    # Compare adjacent 100 ms intervals, averaging changes over each display bar.
    changes = [(words[i] ^ words[i - 10]).bit_count() for i in range(10, len(words))]
    n = len(changes)
    return [sum(changes[i * n // 120 : (i + 1) * n // 120]) / ((i + 1) * n // 120 - i * n // 120) for i in range(120)]


def score_activity(values):
    if (
        not isinstance(values, list)
        or len(values) != 120
        or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in values)
    ):
        return None
    ordered = sorted(values)
    low, high = ordered[5], ordered[-6]
    if high <= low:
        return None
    return [round(100 * max(0, min(1, (v - low) / (high - low))), 2) for v in values]


class ScorePreviewCache:
    def __init__(self):
        self.source = None
        self.duration = None
        self.preview = None
        self.bpm_source = None
        self.bpm = None

    def get(self, timeline, duration, fingerprint=None):
        # Loaded timelines are immutable during observation. Hold the source object
        # so a new show (even with the same version) invalidates the preview.
        if timeline is not self.source or duration != self.duration:
            self.source, self.duration = timeline, duration
            self.preview = build_score_preview(timeline, duration)
            if self.preview:
                activity = score_activity(timeline.metadata.get("score_rms"))
                if activity is None:
                    activity = score_activity(spectral_activity(fingerprint))
                if activity:
                    for sample, value in zip(self.preview["samples"], activity):
                        sample["activity"] = value
        return self.preview

    def get_bpm(self, source):
        if source is not self.bpm_source:
            self.bpm_source = source
            self.bpm = extract_timeline_bpm(source)
        return self.bpm


def extract_timeline_bpm(source):
    """Extract track BPM from timeline metadata or rhythm-aligned bar/beat anchors."""
    if source is None:
        return None
    if hasattr(source, "metadata"):
        meta = source.metadata
    elif isinstance(source, dict):
        inner = source.get("timeline")
        container = inner if isinstance(inner, dict) else source
        meta = container.get("metadata")
    else:
        return None
    if not isinstance(meta, dict):
        return None
    raw_bpm = meta.get("bpm")
    if isinstance(raw_bpm, (int, float)) and not isinstance(raw_bpm, bool) and math.isfinite(raw_bpm):
        val = float(raw_bpm)
        if 40.0 <= val <= 240.0:
            return round(val, 1)
    ra = meta.get("rhythm_alignment")
    if not isinstance(ra, dict):
        return None
    events = ra.get("aligned_events")
    if not isinstance(events, list):
        return None
    aligned = [
        e
        for e in events
        if isinstance(e, dict)
        and isinstance(e.get("bar_index"), int)
        and not isinstance(e.get("bar_index"), bool)
        and isinstance(e.get("target_time_s"), (int, float))
        and not isinstance(e.get("target_time_s"), bool)
        and math.isfinite(float(e["target_time_s"]))
        and float(e["target_time_s"]) >= 0
    ]
    candidates = []
    for i in range(len(aligned)):
        bar_i = aligned[i]["bar_index"]
        raw_beat_i = aligned[i].get("beat_in_bar")
        beat_i = raw_beat_i if isinstance(raw_beat_i, int) and not isinstance(raw_beat_i, bool) else 0
        time_i = float(aligned[i]["target_time_s"])
        for j in range(i + 1, min(len(aligned), i + 16)):
            bar_j = aligned[j]["bar_index"]
            raw_beat_j = aligned[j].get("beat_in_bar")
            beat_j = raw_beat_j if isinstance(raw_beat_j, int) and not isinstance(raw_beat_j, bool) else 0
            beats = (bar_j - bar_i) * 4 + beat_j - beat_i
            dt = float(aligned[j]["target_time_s"]) - time_i
            if beats >= 4 and dt > 1.0:
                bpm = 60.0 * beats / dt
                if 40.0 <= bpm <= 240.0:
                    candidates.append(bpm)
    if not candidates:
        return None
    candidates.sort()
    return round(candidates[len(candidates) // 2], 1)


def build_score_preview(timeline, duration):
    if timeline is None or not duration or not math.isfinite(duration) or duration <= 0 or len(timeline.cues) > 2048:
        return None
    keys = sorted({key for cue in timeline.cues if not cue.is_overlay for key in cue.devices if key != "all"})
    if not keys:
        return None
    samples = []
    for i in range(120):
        at = duration * i / 119
        colors, levels = timeline.reconstruct_scene_at(at, keys)
        # Missing brightness is unknown, not an invented default intensity.
        if any(key not in levels for key in keys):
            return None
        rgb = [round(sum(colors[key][channel] for key in keys) / len(keys)) for channel in range(3)]
        level = sum(levels[key] for key in keys) / len(keys)
        if any(not 0 <= c <= 255 for c in rgb) or not 0 <= level <= 100:
            return None
        samples.append(dict(color="#{:02x}{:02x}{:02x}".format(*rgb), level=round(level, 3)))
    return dict(duration_s=duration, semantics="authored_base_scene_fixture_mean", samples=samples)
