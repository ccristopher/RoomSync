"""Single output owner, mock fixtures only, gated by the M18.6 frozen lock."""
import asyncio
import threading
import time


class ContentMockReplay:
    def __init__(self,bundle,clock):
        self.bundle,self.clock = bundle,clock
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run,name='content-lock-mock',daemon=True)
        self.steps,self.cues = [],[]
        self.failure = None

    def start(self): self.thread.start()

    def _run(self):
        try: asyncio.run(self._play())
        except Exception as exc: self.failure = str(exc)

    async def _play(self):
        from roomsync.choreography import ChoreographyTimeline, ChoreographyPlayer
        from roomsync.unified import MockUnifiedLight, UnifiedLightingController
        controller = UnifiedLightingController([
            MockUnifiedLight(name,'mock-only',short_name=name,sim_latency_ms=0)
            for name in ('h6076','h617a','zengge')])
        def on_cue(cue):
            if len(self.cues) >= 3000: raise RuntimeError('mock_cue_bound')
            self.cues.append(dict(cue_song_s=cue.time_s,label=cue.label,
                received_perf_s=time.perf_counter(),corrected_song_s=self.clock.current_time()))
        player = ChoreographyPlayer(ChoreographyTimeline.from_dict(self.bundle['timeline']),
            controller,clock=self.clock,transition_hz=20,on_cue=on_cue)
        await controller.connect_all()
        try:
            while not self.stopped.is_set() and not self.clock.revoked:
                if len(self.steps) >= 6500: raise RuntimeError('mock_steps_bound')
                telemetry = await player.step()
                self.steps.append(dict(perf_s=time.perf_counter(),corrected_song_s=self.clock.current_time(),
                    batch_dispatches=telemetry.total_batch_dispatches,
                    cues_skipped_seek=telemetry.cues_skipped_seek,active_cue=telemetry.active_cue_label))
                await asyncio.sleep(.05)
        finally:
            player.stop()
            await controller.disconnect_all()

    def stop(self):
        self.clock.revoked = True
        self.stopped.set()
        if self.thread.ident is not None: self.thread.join(3)
        if self.thread.is_alive(): self.failure = 'mock_worker_did_not_join'

    def evidence(self):
        return dict(mode='content-locked mock fixtures only',physical_hardware_test=False,
            existing_scheduler='unchanged ChoreographyPlayer; 20Hz experimental dispatch; frozen content adapter',
            failure=self.failure,worker_joined=not self.thread.is_alive(),
            steps=self.steps,cue_callbacks=self.cues)
