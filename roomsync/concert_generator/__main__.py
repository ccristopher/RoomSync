"""
CLI for RoomSync Maestro Concert Generator (V6).

Example usage:
  python -m roomsync.concert_generator ^
    --profile features/beabadoobee_Estranged.json ^
    --rich-profile features_rich/beabadoobee_Estranged.json ^
    --rhythm-profile features_rhythm/beabadoobee_Estranged.json ^
    --output timelines/estranged_maestro.json
"""

from __future__ import annotations

import argparse
import sys
from typing import Optional

from roomsync.concert_generator import MaestroConfig, MaestroConcertGenerator
from roomsync.feature_recorder import SongFeatureProfile
from roomsync.show_model import save_timeline_json
from roomsync.rhythm_analyzer import RhythmProfile
from roomsync.rich_feature_recorder import RichFeatureProfile


def _print_scorecard(title: str, sc) -> None:
    alignment = "N/A" if sc.musical_alignment_score is None else f"{sc.musical_alignment_score:.1f}"
    percentage = sc.metrics["beat_alignment_pct"]
    beats = "N/A" if percentage is None else f"{percentage:.0f}%"
    print(f"--- {title}: Overall {sc.overall_score:5.1f} / 100 ---")
    print(
        f"  Arc={sc.dynamic_arc_score:4.1f}  Align={alignment}  "
        f"Spatial={sc.spatial_choreography_score:4.1f}  Color={sc.color_craft_score:4.1f}  "
        f"Pacing={sc.expressive_pacing_score:4.1f}  HW={sc.hardware_cleanliness_score:4.1f}"
    )
    m = sc.metrics
    print(
        f"  Cues={m['total_cues']} ({m['base_cues']} base, {m['overlay_cues']} fx)  "
        f"Range={m['brightness_p10_p95'][0]:.0f}%..{m['brightness_p10_p95'][1]:.0f}%  "
        f"SegSculpt={m['segment_sculpted_base_pct']:.0f}%  "
        f"BeatAlign={beats}  "
        f"Collisions={m['overlay_collisions']}  Clobbers={m['breathing_clobbers']}  "
        f"Size={m['serialized_kb']:.1f} KB"
    )
    print(f"  Effects: {', '.join(m['effect_types']) or 'none'}")
    for w in sc.warnings:
        print(f"  [!] {w}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="RoomSync Maestro Concert Generator (V6)")
    parser.add_argument("--profile", required=True, help="Path to SongFeatureProfile JSON")
    parser.add_argument("--rich-profile", default=None, help="Optional path to RichFeatureProfile JSON")
    parser.add_argument("--rhythm-profile", default=None, help="Optional path to RhythmProfile JSON")
    parser.add_argument("--palette", default="auto", help="Color palette key or 'auto' for Musical Synesthesia")
    parser.add_argument("--density", choices=["sparse", "concert", "dense"], default="concert", help="Hit density preset")
    parser.add_argument("--output", default=None, help="Optional path to save generated ChoreographyTimeline JSON")
    args = parser.parse_args(argv)

    profile = SongFeatureProfile.load_json(args.profile)
    rich = RichFeatureProfile.load_json(args.rich_profile) if args.rich_profile else None
    rhythm = RhythmProfile.load_json(args.rhythm_profile) if args.rhythm_profile else None

    gen = MaestroConcertGenerator(MaestroConfig(palette_key=args.palette, density=args.density))
    res = gen.generate(profile=profile, rich_profile=rich, rhythm_profile=rhythm)

    print(f"=== Maestro V6: {res.timeline.title} ({res.musical_map.duration_s:.1f}s) ===")
    print(
        f"  DNA: {res.musical_map.dna.tonic_name} {res.musical_map.dna.mode} | "
        f"{res.musical_map.grid.bpm:.1f} BPM ({res.musical_map.grid.source}) | "
        f"DR={res.musical_map.dna.dynamic_range_db:.1f} dB"
    )
    print(f"  Color World: {res.color_story.name} [{res.color_story.source}]")
    print(f"  Sections ({len(res.structure_plan.sections)}):")
    for s in res.structure_plan.sections:
        print(f"    {s.start_s:6.2f}-{s.end_s:6.2f}s  {s.role:11s}  ceil={s.brightness_ceiling:3d}%  {s.label}")
    _print_scorecard("Maestro V6", res.scorecard)

    if args.output:
        save_timeline_json(res.timeline, args.output)
        print(f"Saved timeline to {args.output}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
