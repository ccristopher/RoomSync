"""Bounded live Cider / MOCK fixtures evaluation using the existing scheduler."""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from dataclasses import asdict


class MockReplay:
    """No physical device can be selected here; no replacement scheduler."""

    def __init__(self, bundle):
        self.bundle = bundle
        self.items = queue.Queue(maxsize=16)
        self.stopped = threading.Event()
        self.failure = None
        self.steps = []
        self.cues = []
        self.thread = threading.Thread(target=self._run, daemon=True, name="approximate-mock-concert")

    def observe(self, observation):
        if self.thread.ident is None:
            self.thread.start()
        if self.failure:
            raise RuntimeError("mock_replay_failed")
        self.items.put_nowait(observation)

    def _run(self):
        try:
            asyncio.run(self._play())
        except Exception as exc:
            self.failure = type(exc).__name__

    async def _play(self):
        from roomsync.engine.cache import TrackIdentity
        from roomsync.engine.choreography import ChoreographyPlayer, ChoreographyTimeline, CiderTimelineClock
        from roomsync.hardware.unified import MockUnifiedLight, UnifiedLightingController

        controller = UnifiedLightingController(
            [
                MockUnifiedLight(name, "mock-only", short_name=name, sim_latency_ms=0)
                for name in ("h6076", "h617a", "zengge")
            ]
        )
        clock = CiderTimelineClock()
        timeline = ChoreographyTimeline.from_dict(self.bundle["timeline"])

        def cue_callback(cue):
            if len(self.cues) >= 3000:
                raise RuntimeError("cue_evidence_bound")
            self.cues.append(
                dict(
                    cue_song_s=cue.time_s,
                    label=cue.label,
                    received_perf_s=time.perf_counter(),
                    clock_song_s=clock.current_time(),
                )
            )

        player = ChoreographyPlayer(timeline, controller, clock=clock, transition_hz=4, on_cue=cue_callback)
        await controller.connect_all()
        last_step = 0.0
        active = False
        try:
            while not self.stopped.is_set():
                while not self.items.empty():
                    observation = self.items.get_nowait()
                    identity = TrackIdentity.from_track(observation.track)
                    if identity is None or asdict(identity) != self.bundle["identity"]:
                        raise ValueError("mock_replay_recording_mismatch")
                    clock.update_from_track(observation.track, now_perf=observation.received)
                    active = True
                now = time.perf_counter()
                if active and now - last_step >= 0.25:
                    if len(self.steps) >= 1500:
                        raise RuntimeError("scheduler_evidence_bound")
                    telemetry = await player.step()
                    self.steps.append(
                        dict(
                            perf_s=now,
                            clock_song_s=clock.current_time(),
                            batch_dispatches=telemetry.total_batch_dispatches,
                            cue=telemetry.active_cue_label,
                        )
                    )
                    last_step = now
                await asyncio.sleep(0.01)
        finally:
            player.stop()
            await controller.disconnect_all()

    def stop(self):
        self.stopped.set()
        if self.thread.ident is not None:
            self.thread.join(3)
        if self.thread.is_alive():
            self.failure = "worker_did_not_join"

    def evidence(self):
        return dict(
            mode="live Cider / mock fixtures only",
            physical_hardware_test=False,
            existing_scheduler="ChoreographyPlayer, 4Hz, unmodified CiderTimelineClock",
            worker_joined=not self.thread.is_alive(),
            failure=self.failure,
            steps=self.steps,
            cue_callbacks=self.cues,
        )
