"""
roomsync.concert_generator
~~~~~~~~~~~~~~~~~~~~~~~~~~
RoomSync Maestro — Concert Generator V6.

Transforms audio feature profiles (`SongFeatureProfile`, optional
`RichFeatureProfile`, optional `RhythmProfile`, optional artwork or semantic
palette) into a museum-grade, multi-fixture choreographed light show designed
with the musicality, headroom discipline, spatial depth, and perceptual color
craft of a world-class live lighting director.

Pure Python + NumPy + SciPy. 100% deterministic. Zero hardware/driver imports.
Zero network or model downloads.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from roomsync.concert_generator.analyzer import (
    BarFrame,
    MetricGrid,
    MusicalHit,
    MusicalScoreAnalyzer,
    SongDNA,
    SongMusicalMap,
    StopTimePocket,
)
from roomsync.concert_generator.color_engine import (
    ChapterPalette,
    ColorStory,
    ColorStoryEngine,
    oklab_distance,
    oklch_to_rgb,
    rgb_to_oklch,
)
from roomsync.concert_generator.composer import (
    MaestroComposer,
    MaestroComposerConfig,
)
from roomsync.concert_generator.critic import (
    DressRehearsalCritic,
    ShowQualityScorecard,
)
from roomsync.concert_generator.structure import (
    MusicalSection,
    SongStructurePlan,
    StructureDramaturgyPlanner,
)
from roomsync.feature_recorder import SongFeatureProfile
from roomsync.rhythm_analyzer import RhythmProfile
from roomsync.rich_feature_recorder import RichFeatureProfile
from roomsync.show_model import ChoreographyTimeline


@dataclass
class MaestroConfig:
    """Top-level configuration for the Maestro Concert Generator (V6)."""
    palette_key: str = "auto"        # "auto" (Musical Synesthesia), or curated archetype key
    density: str = "concert"         # "sparse", "concert", "dense"
    enable_segment_sculpting: bool = True
    enable_kinetic_pulse: bool = True
    enable_stop_time_pockets: bool = True
    enable_breathing: bool = True
    enable_curtain_call: bool = True
    include_scorecard_in_metadata: bool = True


@dataclass
class MaestroShowResult:
    """Full output of a Maestro Concert Generator run."""
    timeline: ChoreographyTimeline
    musical_map: SongMusicalMap
    structure_plan: SongStructurePlan
    color_story: ColorStory
    scorecard: ShowQualityScorecard
    polish_notes: List[str] = field(default_factory=list)


class MaestroConcertGenerator:
    """
    End-to-end concert generator pipeline:
      1. MusicalScoreAnalyzer -> SongMusicalMap (bar grid, DNA, pockets, timbre hits)
      2. StructureDramaturgyPlanner -> SongStructurePlan (roles, themes, climax, headroom)
      3. ColorStoryEngine -> ColorStory (7-chapter OKLCH palette + sculpted gradients)
      4. MaestroComposer -> 5-layer ChoreographyTimeline
      5. DressRehearsalCritic -> Polished timeline + quantitative ShowQualityScorecard
    """

    def __init__(self, config: Optional[MaestroConfig] = None) -> None:
        self.config = config or MaestroConfig()
        self.analyzer = MusicalScoreAnalyzer()
        self.planner = StructureDramaturgyPlanner()
        self.color_engine = ColorStoryEngine()
        self.composer = MaestroComposer(
            MaestroComposerConfig(
                density=self.config.density,
                enable_segment_sculpting=self.config.enable_segment_sculpting,
                enable_kinetic_pulse=self.config.enable_kinetic_pulse,
                enable_stop_time_pockets=self.config.enable_stop_time_pockets,
                enable_breathing=self.config.enable_breathing,
                enable_curtain_call=self.config.enable_curtain_call,
            )
        )
        self.critic = DressRehearsalCritic()

    def generate(
        self,
        profile: SongFeatureProfile,
        rich_profile: Optional[RichFeatureProfile] = None,
        rhythm_profile: Optional[RhythmProfile] = None,
        song_id: str = "",
        song_name: str = "",
        artist: str = "",
        palette_key: Optional[str] = None,
        dynamic_palette: Optional[Dict[str, Any]] = None,
        artwork_rgb: Optional[Sequence[Any]] = None,
    ) -> MaestroShowResult:
        # 1. Deep Musical Analysis
        musical_map = self.analyzer.analyze(
            profile=profile,
            rich_profile=rich_profile,
            rhythm_profile=rhythm_profile,
        )

        # 2. Global Structural Segmentation & Concert Dramaturgy
        structure_plan = self.planner.plan(musical_map)

        # 3. OKLCH Perceptual Color Story
        effective_palette = palette_key if palette_key is not None else self.config.palette_key
        color_story = self.color_engine.compose_story(
            score=musical_map,
            palette_key=effective_palette,
            dynamic_palette=dynamic_palette,
            artwork_rgb=artwork_rgb,
        )

        # 4. 5-Layer Concert Composition
        eff_song_id = song_id or getattr(profile, "track_id", "") or getattr(profile, "song_id", "") or "maestro_show"
        eff_song_name = song_name or getattr(profile, "title", "") or getattr(profile, "song_name", "") or eff_song_id
        eff_artist = artist or getattr(profile, "artist", "") or ""

        timeline = self.composer.compose(
            score=musical_map,
            plan=structure_plan,
            story=color_story,
            song_id=eff_song_id,
            song_name=eff_song_name,
            artist=eff_artist,
        )

        # 5. Automated Dress-Rehearsal Polish & Objective Quality Scorecard
        timeline, polish_notes = self.critic.polish(
            timeline=timeline,
            score=musical_map,
            plan=structure_plan,
        )
        scorecard = self.critic.evaluate(
            timeline=timeline,
            score=musical_map,
            plan=structure_plan,
        )

        if self.config.include_scorecard_in_metadata:
            timeline.metadata["maestro_scorecard"] = scorecard.to_dict()
            if polish_notes:
                timeline.metadata["polish_notes"] = list(polish_notes)

        return MaestroShowResult(
            timeline=timeline,
            musical_map=musical_map,
            structure_plan=structure_plan,
            color_story=color_story,
            scorecard=scorecard,
            polish_notes=polish_notes,
        )


def generate_concert_show(
    profile: SongFeatureProfile,
    rich_profile: Optional[RichFeatureProfile] = None,
    rhythm_profile: Optional[RhythmProfile] = None,
    *,
    song_id: str = "",
    song_name: str = "",
    artist: str = "",
    palette_key: str = "auto",
    density: str = "concert",
    dynamic_palette: Optional[Dict[str, Any]] = None,
    artwork_rgb: Optional[Sequence[Any]] = None,
) -> MaestroShowResult:
    """Convenience one-shot entry point for generating a Maestro V6 concert show."""
    gen = MaestroConcertGenerator(
        MaestroConfig(palette_key=palette_key, density=density)
    )
    return gen.generate(
        profile=profile,
        rich_profile=rich_profile,
        rhythm_profile=rhythm_profile,
        song_id=song_id,
        song_name=song_name,
        artist=artist,
        dynamic_palette=dynamic_palette,
        artwork_rgb=artwork_rgb,
    )


__all__ = [
    "BarFrame",
    "ChapterPalette",
    "ColorStory",
    "ColorStoryEngine",
    "DressRehearsalCritic",
    "MaestroComposer",
    "MaestroComposerConfig",
    "MaestroConcertGenerator",
    "MaestroConfig",
    "MaestroShowResult",
    "MetricGrid",
    "MusicalHit",
    "MusicalScoreAnalyzer",
    "MusicalSection",
    "ShowQualityScorecard",
    "SongDNA",
    "SongMusicalMap",
    "SongStructurePlan",
    "StopTimePocket",
    "StructureDramaturgyPlanner",
    "generate_concert_show",
    "oklab_distance",
    "oklch_to_rgb",
    "rgb_to_oklch",
]
