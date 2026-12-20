"""
roomsync.engine.transition
~~~~~~~~~~~~~~~~~~~
Smooth Lighting Transitions & Reusable Animation Foundation.

Provides a lightweight, reusable lighting transition engine that smoothly
blends between RGB colors across heterogeneous devices (UDP LAN, BLE GATT Request,
BLE GATT Command).

Architecture Separation:
------------------------
1. Color Target Selection:
   Supplied by higher-level callers (e.g. Cider album art, future concert choreography).
2. Transition Scheduling (this module):
   Interpolates colors with smoothstep easing, samples state against a monotonic clock,
   supports interruption/redirection, skips redundant frames, prevents backlogs.
3. Device Output:
   Dispatches through UnifiedLightingController or any async callable.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import time
from typing import Any, Awaitable, Callable, Optional, Union, TYPE_CHECKING

if TYPE_CHECKING:
    from roomsync.hardware.unified import UnifiedLightingController, DeviceUpdateResult
else:
    UnifiedLightingController = Any  # type: ignore
    DeviceUpdateResult = Any  # type: ignore

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Easing Functions
# ---------------------------------------------------------------------------


def smoothstep(t: float) -> float:
    """
    Hermite / smoothstep ease-in / ease-out: S(t) = 3t^2 - 2t^3.

    Monotonic on [0.0, 1.0] with zero first derivative at boundaries (t=0 and t=1),
    producing smooth acceleration from the start color and smooth deceleration into
    the target color without sharp velocity discontinuities.
    """
    t = max(0.0, min(1.0, float(t)))
    return t * t * (3.0 - 2.0 * t)


def smootherstep(t: float) -> float:
    """
    Ken Perlin's smootherstep: S(t) = 6t^5 - 15t^4 + 10t^3.
    Zero 1st and 2nd derivatives at boundaries.
    """
    t = max(0.0, min(1.0, float(t)))
    return t * t * t * (t * (t * 6.0 - 15.0) + 10.0)


def linear(t: float) -> float:
    """Linear progression without easing."""
    return max(0.0, min(1.0, float(t)))


def cubic_ease_in_out(t: float) -> float:
    """Cubic ease-in and ease-out."""
    t = max(0.0, min(1.0, float(t)))
    if t < 0.5:
        return 4.0 * t * t * t
    p = 2.0 * t - 2.0
    return 0.5 * p * p * p + 1.0


# ---------------------------------------------------------------------------
# Color Interpolation Helper
# ---------------------------------------------------------------------------


def interpolate_color(
    start: tuple[int, int, int],
    target: tuple[int, int, int],
    t: float,
    easing: Optional[Callable[[float], float]] = None,
) -> tuple[int, int, int]:
    """
    Interpolate between two RGB colors (0-255 per channel) at progress t in [0.0, 1.0].

    Guarantees:
    - Exact start color when t <= 0.0.
    - Exact target color when t >= 1.0.
    - Output channels are always integers clamped to [0, 255].
    """
    if t >= 1.0:
        return (
            max(0, min(255, int(target[0]))),
            max(0, min(255, int(target[1]))),
            max(0, min(255, int(target[2]))),
        )
    if t <= 0.0:
        return (
            max(0, min(255, int(start[0]))),
            max(0, min(255, int(start[1]))),
            max(0, min(255, int(start[2]))),
        )

    eased_t = easing(t) if easing is not None else smoothstep(t)
    eased_t = max(0.0, min(1.0, float(eased_t)))

    r = round(start[0] + (target[0] - start[0]) * eased_t)
    g = round(start[1] + (target[1] - start[1]) * eased_t)
    b = round(start[2] + (target[2] - start[2]) * eased_t)

    return (
        max(0, min(255, r)),
        max(0, min(255, g)),
        max(0, min(255, b)),
    )


# ---------------------------------------------------------------------------
# Transition Statistics
# ---------------------------------------------------------------------------


@dataclass
class TransitionStats:
    """Metrics and counters for transition execution."""

    transitions_started: int = 0
    transitions_completed: int = 0
    interruptions: int = 0
    frames_dispatched: int = 0
    frames_skipped_redundant: int = 0
    overruns: int = 0
    last_dispatch_latency_ms: float = 0.0


# ---------------------------------------------------------------------------
# Lighting Transition Engine
# ---------------------------------------------------------------------------


class LightingTransitionEngine:
    """
    Lightweight, reusable lighting transition engine.

    Features:
    - Time-based interpolation using monotonic clock (time.monotonic) so transitions
      never depend on loop iteration count or drift over time.
    - Configurable duration (default 2.0s) and update frequency (default 4.0 Hz).
    - Smooth ease-in / ease-out color blending (default smoothstep).
    - Interruption support: if a new target arrives while transitioning, the engine
      smoothly redirects from the current interpolated color to the new target
      without visual popping or jumping.
    - Strictly non-overlapping dispatches: writes are awaited sequentially before
      the next tick is scheduled.
    - Backlog prevention: if hardware write latency exceeds frame interval, outdated
      frames are skipped and the next frame is calculated for the current monotonic time.
    - Redundant update skipping: skips over-the-air writes when rounded RGB integer
      has not changed, while guaranteeing exact final target delivery.
    - Decoupled architecture: operates via any async dispatch callable or UnifiedLightingController.
    - Preserves BLE keepalive tasks by idling when transitions complete.
    - Clean task cancellation and shutdown.
    """

    def __init__(
        self,
        target: Union[UnifiedLightingController, Callable[[int, int, int], Awaitable[Any]]],
        default_duration: float = 2.0,
        default_hz: float = 4.0,
        initial_color: tuple[int, int, int] = (0, 0, 0),
        easing: Callable[[float], float] = smoothstep,
    ) -> None:
        if hasattr(target, "set_color_all"):
            self._dispatch_fn = target.set_color_all  # type: ignore
        elif callable(target):
            self._dispatch_fn = target
        else:
            raise TypeError("target must be a UnifiedLightingController or async callable(r, g, b)")

        self.default_duration = max(0.0, float(default_duration))
        self.default_hz = max(0.1, float(default_hz))
        self.easing = easing

        # Active transition state
        self._start_color: tuple[int, int, int] = initial_color
        self._target_color: tuple[int, int, int] = initial_color
        self._last_dispatched_color: tuple[int, int, int] = initial_color
        self._start_time: float = 0.0
        self._duration: float = self.default_duration
        self._hz: float = self.default_hz

        self._is_active: bool = False
        self._stopped: bool = False

        # Async coordination
        self._trigger_event: asyncio.Event = asyncio.Event()
        self._interrupt_event: asyncio.Event = asyncio.Event()
        self._completed_event: asyncio.Event = asyncio.Event()
        self._worker_task: Optional[asyncio.Task] = None
        self._lock: asyncio.Lock = asyncio.Lock()

        # Telemetry
        self.stats = TransitionStats()

    # -----------------------------------------------------------------------
    # Lifecycle
    # -----------------------------------------------------------------------

    def start(self) -> None:
        """Start the background transition worker task."""
        if self._worker_task is None or self._worker_task.done():
            self._stopped = False
            self._completed_event.set()
            self._worker_task = asyncio.create_task(self._worker_loop())

    async def stop(self) -> None:
        """Cleanly cancel and await background worker task."""
        self._stopped = True
        self._is_active = False
        self._trigger_event.set()
        self._interrupt_event.set()
        self._completed_event.set()

        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except (asyncio.CancelledError, Exception):
                pass
            self._worker_task = None

    async def __aenter__(self) -> LightingTransitionEngine:
        self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.stop()

    # -----------------------------------------------------------------------
    # State Inspection
    # -----------------------------------------------------------------------

    @property
    def is_transitioning(self) -> bool:
        """True if a transition is currently in progress."""
        return self._is_active and not self._stopped

    @property
    def current_target(self) -> tuple[int, int, int]:
        """Current target RGB color."""
        return self._target_color

    @property
    def last_dispatched_color(self) -> tuple[int, int, int]:
        """Last RGB color successfully dispatched to device(s)."""
        return self._last_dispatched_color

    def get_current_color(self, now: Optional[float] = None) -> tuple[int, int, int]:
        """
        Calculate the exact interpolated RGB color at the specified monotonic time.
        If no transition is active, returns the last dispatched color.
        """
        if not self._is_active:
            return self._last_dispatched_color
        if now is None:
            now = time.monotonic()
        if self._duration <= 0.0:
            return self._target_color

        elapsed = now - self._start_time
        progress = min(1.0, max(0.0, elapsed / self._duration))
        return interpolate_color(self._start_color, self._target_color, progress, self.easing)

    # -----------------------------------------------------------------------
    # Transition Commands
    # -----------------------------------------------------------------------

    async def transition_to(
        self,
        target_rgb: tuple[int, int, int],
        duration: Optional[float] = None,
        hz: Optional[float] = None,
    ) -> None:
        """
        Initiate a smooth transition to target_rgb.

        If a transition is already in progress, smoothly redirects from the current
        interpolated color to the new target without abrupt jumping or visual popping.
        If target_rgb is already active and reached, skips restarting.
        If duration is 0, performs an instant change.
        """
        if self._stopped:
            raise RuntimeError("Cannot initiate transition on stopped engine")

        self.start()

        target_rgb = (
            max(0, min(255, int(target_rgb[0]))),
            max(0, min(255, int(target_rgb[1]))),
            max(0, min(255, int(target_rgb[2]))),
        )

        eff_duration = self.default_duration if duration is None else max(0.0, float(duration))
        eff_hz = self.default_hz if hz is None else max(0.1, float(hz))

        now = time.monotonic()

        # Check redundant target request:
        # If target matches current target and we are either finished or already moving to it
        if target_rgb == self._target_color:
            if not self._is_active:
                logger.debug("[TransitionEngine] Target %s already active; skipping", target_rgb)
                return
            # Already transitioning towards this exact target; do not restart
            logger.debug("[TransitionEngine] Target %s already in progress; keeping course", target_rgb)
            return

        # Instant change path (duration = 0)
        if eff_duration <= 0.0:
            await self.set_immediate(*target_rgb)
            return

        # Interruption check: calculate where the lights currently are
        if self._is_active:
            current_interpolated = self.get_current_color(now)
            self.stats.interruptions += 1
            logger.info(
                "[TransitionEngine] Interrupted transition towards %s at %s; redirecting to %s (%.1fs)",
                self._target_color,
                current_interpolated,
                target_rgb,
                eff_duration,
            )
            start_color = current_interpolated
        else:
            start_color = self._last_dispatched_color
            logger.info(
                "[TransitionEngine] Starting transition from %s to %s (duration: %.1fs, %.1f Hz)",
                start_color,
                target_rgb,
                eff_duration,
                eff_hz,
            )

        # Update state
        self._start_color = start_color
        self._target_color = target_rgb
        self._start_time = now
        self._duration = eff_duration
        self._hz = eff_hz
        self._is_active = True
        self.stats.transitions_started += 1

        self._completed_event.clear()
        self._interrupt_event.set()
        self._trigger_event.set()

    async def set_immediate(self, r: int, g: int, b: int) -> Any:
        """
        Immediately set color without transition (instant mode).
        Cancels any active transition in progress.
        """
        self.start()

        target_rgb = (
            max(0, min(255, int(r))),
            max(0, min(255, int(g))),
            max(0, min(255, int(b))),
        )

        # Cancel active transition
        self._is_active = False
        self._start_color = target_rgb
        self._target_color = target_rgb
        self._interrupt_event.set()
        self._completed_event.set()

        t0 = time.perf_counter()
        async with self._lock:
            try:
                res = await self._dispatch_fn(target_rgb[0], target_rgb[1], target_rgb[2])
                self._last_dispatched_color = target_rgb
                self.stats.frames_dispatched += 1
                self.stats.last_dispatch_latency_ms = (time.perf_counter() - t0) * 1000.0
                return res
            except Exception as exc:
                logger.warning("[TransitionEngine] Immediate dispatch error: %s", exc)
                raise

    async def wait_for_completion(self, timeout: Optional[float] = None) -> bool:
        """
        Wait until the currently active transition completes.
        Returns True if completed, False if timed out.
        """
        if not self._is_active:
            return True
        try:
            await asyncio.wait_for(self._completed_event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    # -----------------------------------------------------------------------
    # Worker Loop
    # -----------------------------------------------------------------------

    async def _dispatch_frame(self, rgb: tuple[int, int, int]) -> None:
        """Dispatch RGB frame using non-overlapping lock."""
        async with self._lock:
            t0 = time.perf_counter()
            try:
                await self._dispatch_fn(rgb[0], rgb[1], rgb[2])
                self._last_dispatched_color = rgb
                self.stats.frames_dispatched += 1
            except Exception as exc:
                logger.warning("[TransitionEngine] Frame dispatch error: %s", exc)
            finally:
                self.stats.last_dispatch_latency_ms = (time.perf_counter() - t0) * 1000.0

    async def _worker_loop(self) -> None:
        """
        Background scheduler loop.

        Operates on monotonic clock, maintaining target frame rate without drift.
        Skips redundant frames where rounded RGB is unchanged.
        Ensures exact target color is always delivered on final frame.
        Prevents queue backlog when hardware writes run long.
        """
        logger.debug("[TransitionEngine] Worker loop started.")
        while not self._stopped:
            # Idle wait when no transition is active
            if not self._is_active:
                self._trigger_event.clear()
                try:
                    await self._trigger_event.wait()
                except asyncio.CancelledError:
                    break
                if self._stopped:
                    break

            # Begin transition phase
            interval = 1.0 / self._hz if self._hz > 0 else 0.25
            next_tick_time = time.monotonic()

            while self._is_active and not self._stopped:
                now = time.monotonic()
                elapsed = now - self._start_time
                progress = min(1.0, elapsed / self._duration) if self._duration > 0 else 1.0
                is_final = progress >= 1.0

                # Compute interpolated color
                if is_final:
                    color = self._target_color
                else:
                    color = interpolate_color(self._start_color, self._target_color, progress, self.easing)

                # Frame dispatch / redundant update skipping
                if color != self._last_dispatched_color or is_final:
                    await self._dispatch_frame(color)
                else:
                    self.stats.frames_skipped_redundant += 1

                # Check completion
                if is_final:
                    self._is_active = False
                    self.stats.transitions_completed += 1
                    self._completed_event.set()
                    logger.debug(
                        "[TransitionEngine] Transition complete: RGB(%d,%d,%d)",
                        color[0],
                        color[1],
                        color[2],
                    )
                    break

                # Schedule next tick using monotonic boundary
                next_tick_time += interval
                now_after_dispatch = time.monotonic()
                sleep_time = next_tick_time - now_after_dispatch

                if sleep_time > 0:
                    self._interrupt_event.clear()
                    try:
                        # Sleep until next frame boundary, or wake early on interruption
                        await asyncio.wait_for(self._interrupt_event.wait(), timeout=sleep_time)
                        # Interrupted! Loop immediately to evaluate new target
                        logger.debug("[TransitionEngine] Interrupted during sleep; evaluating redirect")
                        break
                    except asyncio.TimeoutError:
                        # Normal frame tick reached
                        pass
                    except asyncio.CancelledError:
                        break
                else:
                    # Write latency exceeded frame interval (Overrun / Hardware delay)
                    self.stats.overruns += 1
                    logger.debug(
                        "[TransitionEngine] Overrun by %.1f ms; advancing schedule without queuing backlog",
                        (-sleep_time) * 1000.0,
                    )
                    # Resync next_tick_time to wall clock to prevent burst backlog catch-up
                    next_tick_time = now_after_dispatch
                    # Yield briefly to cooperate with other asyncio tasks
                    await asyncio.sleep(0)

        logger.debug("[TransitionEngine] Worker loop stopped.")
