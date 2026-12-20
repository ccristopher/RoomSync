"""Shared synthetic track and show fixtures for hardware-free tests."""

from roomsync.audio.cider import CiderTrack


def track(**kwargs):
    data = dict(
        track_id="catalog-1",
        title="Song",
        artist="Artist",
        album="Album",
        duration_ms=10000,
        current_time_s=0.0,
        state="playing",
    )
    return CiderTrack(**dict(data, **kwargs))


def show():
    return dict(
        title="Song",
        artist="Artist",
        duration_s=10.0,
        version="8.0",
        metadata=dict(
            track_id="catalog-1",
            album="Album",
            diagnostic_partial=False,
            input_integrity=dict(full_song_suitable=True, coverage_pct=100.0, alignment=dict(method="test QPC")),
        ),
        cues=[
            dict(time_s=0, label="intro", devices={"h6076": dict(color=[100, 50, 20], brightness=25)}, transition_s=0),
            dict(time_s=3, label="later", devices={"h6076": dict(color=[20, 50, 100], brightness=30)}, transition_s=0),
        ],
    )
