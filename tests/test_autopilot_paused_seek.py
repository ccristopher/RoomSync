"""Intentional seeks must start a new cue traversal, without reusing a lock."""
from copy import deepcopy
import time
import unittest

from roomsync.supervised_acquisition import Observation
from tests import test_autopilot_pause_resume as pause
from tests import test_provisional_playback as fixtures


class PausedSeek(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(fixtures.Lifecycle.setUpClass.__func__)
    asyncSetUp = pause.PauseResume.asyncSetUp
    asyncTearDown = pause.PauseResume.asyncTearDown
    observe = fixtures.Lifecycle.observe
    start_locked = pause.PauseResume.start_locked

    async def paused(self, position):
        await self.observe(track_id='provisional', duration_ms=20000,
                           current_time_s=position, state='paused')

    async def relock(self, position):
        session = self.runner.content_session
        now = time.perf_counter()
        session.lock(position, now)
        self.assertTrue(session.active)
        await self.runner.render_step(now)
        await self.runner.render_step(now+.7)
        self.assertIsNotNone(self.runner.player)
        self.assertIs(self.runner.player.clock, session.clock)
        self.assertAlmostEqual(self.runner.player.clock.current_time(), position)
        return session

    async def test_locked_backward_seek_reconstructs_then_revisited_cue_fires_again(self):
        cue = deepcopy(self.entry['timeline']['cues'][-1])
        cue.update(time_s=5., label='revisited')
        self.entry['timeline']['cues'].append(cue)
        first = await self.start_locked()
        first.clock.now = lambda: first.report['lock']['acquired_perf_s']+1.2
        await self.runner.render_step()
        self.assertEqual([r['cue_song_s'] for r in self.runner.cue_callbacks], [5.])
        await self.paused(5.1)
        counts = [d.send_count for d in self.devices]
        await self.paused(4.)
        await self.paused(1.)  # last target wins
        self.assertEqual([d.send_count for d in self.devices], counts)
        self.assertTrue(self.runner.clock.is_paused())
        self.assertEqual(self.runner.clock.current_time(), 1.)
        self.assertFalse(self.runner.clock.current_clock_state.is_seek)
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=1.)
        self.assertIsNone(self.runner.player)  # fresh evidence still required
        second = await self.relock(1.03)
        self.assertTrue(first.stopped)
        self.assertEqual(self.runner.player._last_cue_idx, 0)
        self.assertEqual(self.devices[0].last_color, (100, 50, 20))
        self.assertFalse(self.runner.player._active_effects)
        for position in (2.1, 3.1, 4.1, 5.1):
            second.clock.now = lambda position=position: second.clock.origin+position
            await self.runner.render_step()
        self.assertEqual([r['cue_song_s'] for r in self.runner.cue_callbacks], [5., 3., 5.])
        self.assertEqual(fixtures.FakeSession.peak, 1)

    async def test_locked_forward_seek_waits_for_lock_and_skips_elapsed_cues(self):
        first = await self.start_locked()
        await self.paused(4.)
        counts = [d.send_count for d in self.devices]
        await self.paused(9.)
        self.assertEqual([d.send_count for d in self.devices], counts)
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=9.)
        self.assertIsNone(self.runner.player)
        await self.relock(9.03)
        self.assertTrue(first.stopped)
        self.assertEqual(self.runner.player._last_cue_idx, 1)
        self.assertEqual(list(self.runner.cue_callbacks), [])

    async def test_cider_owned_backward_seek_drops_only_old_traversal_floor(self):
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.)
        await self.paused(4.)
        await self.paused(1.)
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=1.)
        self.assertIsNotNone(self.runner.player)
        self.assertIs(self.runner.player.clock, self.runner.clock)
        self.assertEqual(self.runner.player._last_cue_idx, 0)

    async def test_active_backward_and_forward_seeks_retire_content_and_reconstruct(self):
        await self.start_locked()
        for target, index in ((1., 0), (9., 1)):
            session = self.runner.content_session
            await self.observe(track_id='provisional', duration_ms=20000, current_time_s=target)
            self.assertTrue(session.stopped)
            self.assertIsNot(session, self.runner.content_session)
            self.assertIsNotNone(self.runner.player)
            self.assertIs(self.runner.player.clock, self.runner.clock)
            self.assertEqual(self.runner.player._last_cue_idx, index)
        self.assertEqual(list(self.runner.cue_callbacks), [])
        self.assertEqual(fixtures.FakeSession.peak, 1)

    async def test_seek_first_reported_on_resume_also_starts_a_new_traversal(self):
        await self.start_locked()
        for target in (1., 9.):
            await self.paused(4.)
            # No poll saw the seek target while paused. A backward change, or a
            # forward jump beyond possible progress, is still discontinuous.
            await self.observe(track_id='provisional', duration_ms=20000, current_time_s=target)
            self.assertIsNone(self.runner.player)
            await self.relock(target+.03)

    async def test_small_paused_jitter_and_ordinary_resume_preserve_consumption_floor(self):
        await self.start_locked()
        await self.paused(4.)
        floor = self.runner._provisional_resume['position_s']
        await self.paused(3.96)
        self.assertEqual(self.runner._provisional_resume['position_s'], floor)
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.1)
        self.assertEqual(self.runner._provisional_resume['position_s'], floor)
        now = time.perf_counter()
        self.runner.content_session.lock(3.99, now)
        await self.runner.render_step(now)
        self.assertIsNone(self.runner.player)

    async def test_small_drag_steps_accumulate_into_an_observed_paused_seek(self):
        await self.start_locked()
        await self.paused(4.)
        await self.paused(3.94)
        await self.paused(3.88)
        self.assertEqual(self.runner._provisional_resume['position_s'], 0.)
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=3.88)
        await self.relock(3.88)

    async def test_invalid_paused_observations_cannot_release_consumption_floor(self):
        await self.start_locked()
        await self.paused(4.)
        floor = self.runner._provisional_resume['position_s']
        for position, rate, error, delay in ((1., 2, None, 0), (2., 1, 'failed', 0),
                                             (3., 1, None, 1), (float('nan'), 1, None, 0)):
            track = fixtures.track(track_id='provisional', duration_ms=20000,
                                   current_time_s=position, state='paused')
            now = time.perf_counter()
            obs = Observation(now-delay, now, track, rate=rate, error=error)
            self.runner.observe(track, now, observation=obs)
            await self.runner.render_step(now)
            self.assertEqual(self.runner._provisional_resume['position_s'], floor)

    async def test_seek_while_waiting_for_resume_lock_retires_pending_session(self):
        await self.start_locked()
        await self.paused(4.)
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.)
        pending = self.runner.content_session
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=1.)
        self.assertTrue(pending.stopped)
        self.assertIsNone(self.runner.player)
        await self.relock(1.03)
        self.assertEqual(self.runner.player._last_cue_idx, 0)

    async def test_failed_lock_after_paused_seek_stays_ambient(self):
        await self.start_locked()
        await self.paused(4.)
        await self.paused(1.)
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=1.)
        session = self.runner.content_session
        session.revoke('held_out_rejected')
        for _ in range(3):
            await self.observe(track_id='provisional', duration_ms=20000, current_time_s=1.)
        self.assertIs(self.runner.content_session, session)
        self.assertIsNone(self.runner.player)
        self.assertEqual(self.runner.mode, 'album-art-ambient')

    async def test_verified_paused_seeks_reuse_player_and_reconstruct_on_resume(self):
        await self.observe(current_time_s=4.)
        player = self.runner.player
        for target, index in ((1., 0), (8., 1)):
            await self.observe(current_time_s=4., state='paused')
            counts = [d.send_count for d in self.devices]
            await self.observe(current_time_s=target, state='paused')
            self.assertEqual([d.send_count for d in self.devices], counts)
            await self.observe(current_time_s=target)
            self.assertIs(self.runner.player, player)
            self.assertEqual(player._last_cue_idx, index)
        self.assertEqual(list(self.runner.cue_callbacks), [])


if __name__ == '__main__':
    unittest.main()
