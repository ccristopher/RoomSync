"""Timeline integrity shared by DSP and harmonic profiles. No audio reconstruction."""

from __future__ import annotations

import math


def validate_profile(profile, min_coverage_pct=100.0, max_gap_s=0.0, max_trailing_void_s=0.0, max_leading_void_s=0.0):
    from roomsync.audio.feature_recorder import ProfileValidationReport

    reasons, warnings = [], []
    duration, dt = profile.duration_s, profile.time_step_s
    times, valid = profile.times, profile.valid
    info = profile.integrity
    alignment = info.get("alignment", "unknown (legacy or manually constructed profile)")
    if not math.isfinite(duration) or duration <= 0 or not math.isfinite(dt) or dt <= 0:
        return ProfileValidationReport(
            False,
            profile.title,
            profile.artist,
            duration,
            0,
            0,
            len(times),
            0,
            0,
            reasons=["Duration and time step must be finite and positive."],
        )
    expected = math.ceil(duration / dt)
    if len(times) != expected:
        reasons.append(f"Timeline length {len(times)} does not match duration ({expected} bins expected).")
    if len(valid) != len(times):
        reasons.append("Validity mask length does not match timestamps.")
    if any(type(v) is not bool for v in valid):
        reasons.append("Validity mask must contain explicit booleans.")
    if any(not math.isfinite(t) or abs(t - i * dt) > 0.00011 for i, t in enumerate(times)):
        reasons.append("Discontinuous, duplicate, out-of-range, or nonuniform timestamps.")
    names = (
        ("rms", "peak", "bass", "mid", "high")
        if hasattr(profile, "bass")
        else ("rms", "peak", "spectral_flux", "chroma_flux", "chroma", "mel_bands")
    )
    for name in names:
        values = getattr(profile, name)
        if len(values) != len(times):
            reasons.append(f"Channel '{name}' length does not match timestamps.")
        for value in values:
            row = value if isinstance(value, list) else [value]
            width = 12 if name == "chroma" else profile.n_mels if name == "mel_bands" else 1
            if len(row) != width or any(not math.isfinite(v) for v in row):
                reasons.append(f"Channel '{name}' contains invalid values or vector dimensions.")
                break
    # Use the catalog-bounded grid as denominator, never len(valid) or PCM length.
    mask = [
        i < len(valid)
        and valid[i] is True
        and i < len(times)
        and math.isfinite(times[i])
        and abs(times[i] - i * dt) <= 0.00011
        for i in range(expected)
    ]
    intervals, start = [], None
    for i in range(expected + 1):
        missing = i < expected and not mask[i]
        if missing and start is None:
            start = i * dt
        elif not missing and start is not None:
            intervals.append((round(start, 6), round(min(duration, i * dt), 6)))
            start = None
    usable = sum(min(dt, duration - i * dt) for i, v in enumerate(mask) if v)
    coverage = min(100.0, 100 * usable / duration)
    first = next((i for i, v in enumerate(mask) if v), expected)
    last = next((i for i in range(expected - 1, -1, -1) if mask[i]), -1)
    leading = min(duration, first * dt)
    trailing = max(0, duration - (last + 1) * dt)
    gaps = [(a, b, round(b - a, 6)) for a, b in intervals if a > 0 and b < duration and b - a > max_gap_s + 1e-6]
    if coverage + 1e-6 < min_coverage_pct:
        reasons.append(f"Coverage of {coverage:.2f}% is below minimum required {min_coverage_pct:.1f}%.")
    if leading > max_leading_void_s + 1e-6:
        reasons.append(f"Leading unrecorded void of {leading:.3f}s exceeds {max_leading_void_s}s.")
    if trailing > max_trailing_void_s + 1e-6:
        reasons.append(f"Trailing unrecorded void of {trailing:.3f}s exceeds {max_trailing_void_s}s.")
    if gaps:
        reasons.append(f"Found {len(gaps)} suspicious interior gaps exceeding {max_gap_s}s.")
    if info.get("source") == "legacy":
        reasons.append("Legacy capture has no packet timing/identity provenance; recapture for full-song analysis.")
    if info.get("source") == "wasapi":
        if not profile.track_id or not info.get("catalog_duration_s"):
            reasons.append("Verified catalog track ID and duration are required.")
        if info.get("track_id") != profile.track_id or abs(info.get("catalog_duration_s", 0) - duration) > 0.001:
            reasons.append("Capture identity or catalog duration differs from profile metadata.")
        if info.get("diagnostic_partial"):
            reasons.append("Capture was explicitly marked partial diagnostic.")
        reasons.extend(info.get("errors", []))
    if not info:
        warnings.append("No acquisition provenance: suitable only as a constructed/synthetic test profile.")
    report = ProfileValidationReport(
        not reasons,
        profile.title,
        profile.artist,
        duration,
        round(coverage, 4),
        sum(mask),
        expected,
        leading,
        trailing,
        intervals,
        gaps,
        reasons,
    )
    report.usable_duration_s = round(usable, 6)
    report.track_id = profile.track_id
    report.alignment = alignment
    # Synthetic profiles can be useful for generation tests without being
    # eligible for automatic replay against an identified recording.
    report.full_song_suitable = bool(
        report.is_valid and info.get("source") == "wasapi" and isinstance(alignment, dict) and alignment.get("method")
    )
    report.warnings = warnings
    report.frame_states = {state: profile.frame_states.count(state) for state in ("valid", "missing", "unobserved")}
    return report


def require_profile(profile, allow_partial=False):
    from roomsync.audio.feature_recorder import IncompleteProfileError

    report = validate_profile(profile)
    if not report.is_valid and not allow_partial:
        raise IncompleteProfileError(
            report.summary() + "\nRecapture from the beginning with roomsync.reliable_capture. "
            "Use allow_partial=True only for explicit diagnostics."
        )
    return report


def main():
    import argparse
    import json
    from dataclasses import asdict
    from pathlib import Path

    from roomsync.audio.feature_recorder import SongFeatureProfile
    from roomsync.audio.rhythm_analyzer import RhythmProfile
    from roomsync.audio.rich_feature_recorder import RichFeatureProfile

    parser = argparse.ArgumentParser(description="Audit saved acquisition evidence without Cider or playback.")
    parser.add_argument("profiles", nargs="+")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    results = []
    for filename in args.profiles:
        data = json.loads(Path(filename).read_text(encoding="utf-8"))
        if "beats" in data:
            p = RhythmProfile.from_dict(data)
            result = dict(
                path=filename,
                title=p.title,
                artist=p.artist,
                duration_s=p.duration_s,
                capture_duration_s=p.capture_duration_s,
                is_valid=p.validate_completeness(),
                alignment=p.integrity.get("alignment", "unknown legacy capture origin"),
            )
            if not args.json:
                print(result)
        else:
            cls = RichFeatureProfile if "chroma" in data.get("channels", {}) else SongFeatureProfile
            report = cls.from_dict(data).validate_completeness()
            result = dict(path=filename, **asdict(report))
            if not args.json:
                print(report.summary())
        results.append(result)
    if args.json:
        print(json.dumps(results, indent=2))
    return 0 if all(r["is_valid"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
