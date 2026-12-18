"""RoomSync: Localized ambient lighting synchronization."""

from roomsync.transition import (
    LightingTransitionEngine,
    TransitionStats,
    smoothstep,
    smootherstep,
    linear,
    cubic_ease_in_out,
    interpolate_color,
)

__all__ = [
    "LightingTransitionEngine",
    "TransitionStats",
    "smoothstep",
    "smootherstep",
    "linear",
    "cubic_ease_in_out",
    "interpolate_color",
]
