"""Provisional pause regressions; no audio, Cider transport, or BLE access."""
import time
import unittest
from copy import deepcopy
from unittest.mock import Mock

from roomsync.live_content_sync import ContentClock
from tests import test_provisional_playback as fixtures


class ContentFreeze(unittest.TestCase):
    def test_revocation_freezes_position_and_cannot_be_undone(self):
        now = [100.]
        clock = ContentClock(90., None, now=lambda: now[0])
        clock.revoked = True
        now[0] += 120
        self.assertEqual(clock.current_time(), 10.)
        clock.revoked = False
        self.assertTrue(clock.is_paused())
        self.assertFalse(clock.is_track_matched())


class PauseResume(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(fixtures.Lifecycle.setUpClass.__func__)
    observe = fixtures.Lifecycle.observe

    async def asyncSetUp(self):
        await fixtures.Lifecycle.asyncSetUp(self)
        self.runner.client = Mock()

    async def asyncTearDown(self):
        self.assertEqual(self.runner.client.mock_calls, [])
        await fixtures.Lifecycle.asyncTearDown(self)

    async def start_locked(self):
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.)
        session = self.runner.content_session
        now = time.perf_counter()
        session.lock(4.03, now)
        await self.runner.render_step()
        self.assertIs(self.runner.player.clock, session.clock)
        return session

    async def test_locked_resume_waits_for_fresh_lock_and_never_rewinds_cue(self):
        for position in (5., 7.):
            cue = deepcopy(self.entry['timeline']['cues'][-1])
            cue.update(time_s=position, label=f'cue {position}')
            self.entry['timeline']['cues'].append(cue)
        first = await self.start_locked()
        first.clock.now = lambda: first.report['lock']['acquired_perf_s'] + 1.2
        await self.runner.render_step()
        self.assertEqual([r['cue_song_s'] for r in self.runner.cue_callbacks], [5.])
        callbacks = list(self.runner.cue_callbacks)
        counts = [d.send_count for d in self.devices]
        await self.observe(track_id='provisional', duration_ms=20000,
                           current_time_s=4.99, state='paused')
        self.assertTrue(first.stopped)
        self.assertEqual([d.send_count for d in self.devices], counts)
        frozen = first.clock.current_time()
        first.clock.now = lambda: time.perf_counter() + 120
        self.assertEqual(first.clock.current_time(), frozen)
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.99)
        second = self.runner.content_session
        self.assertIsNot(first, second)
        self.assertIsNone(self.runner.player)
        self.assertEqual(self.runner.mode, 'album-art-ambient')
        # A fresh accepted clock behind the consumed cue must also wait.
        now = time.perf_counter()
        second.lock(4.99, now)
        await self.runner.render_step(now)
        self.assertIsNone(self.runner.player)
        second.lock(6., now)
        await self.runner.render_step(now)
        await self.runner.render_step(now + .7)
        self.assertIs(self.runner.player.clock, second.clock)
        self.assertEqual(self.runner.player._last_cue_idx, 2)
        self.assertEqual(list(self.runner.cue_callbacks), callbacks)
        self.assertFalse(self.runner.player._active_effects)
        second.clock.now = lambda: now + 1.1
        await self.runner.render_step()
        self.assertEqual([r['cue_song_s'] for r in self.runner.cue_callbacks], [5., 7.])
        self.assertEqual(fixtures.FakeSession.peak, 1)

    async def test_pause_before_lock_holds_output_and_cider_resume_skips_backlog(self):
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.)
        counts = [d.send_count for d in self.devices]
        await self.observe(track_id='provisional', duration_ms=20000,
                           current_time_s=4., state='paused')
        self.assertEqual([d.send_count for d in self.devices], counts)
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.2)
        self.assertIs(self.runner.player.clock, self.runner.clock)
        self.assertEqual(list(self.runner.cue_callbacks), [])

    async def test_pause_resume_between_render_ticks_still_requires_fresh_content(self):
        first = await self.start_locked()
        # No renderer tick while paused: observe must capture ownership itself.
        self.runner.observe(fixtures.track(track_id='provisional', duration_ms=20000,
                                           current_time_s=4., state='paused'))
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.)
        self.assertTrue(first.stopped)
        self.assertIsNone(self.runner.player)
        self.assertEqual(self.runner.mode, 'album-art-ambient')

    async def test_failed_relock_stays_closed_and_track_change_clears_resume_floor(self):
        await self.start_locked()
        await self.observe(track_id='provisional', duration_ms=20000,
                           current_time_s=4., state='paused')
        await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.)
        failed = self.runner.content_session
        failed.revoke('held_out_rejected')
        for _ in range(3):
            await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.)
        self.assertIs(self.runner.content_session, failed)
        self.assertIsNone(self.runner.player)
        await self.observe()  # verified recording wins immediately
        self.assertEqual(self.runner.mode, 'cached-concert')
        self.assertIs(self.runner.player.clock, self.runner.clock)
        self.assertIsNone(self.runner._provisional_resume)

    async def test_repeated_pause_during_relock_keeps_content_ownership_requirement(self):
        await self.start_locked()
        for _ in range(2):
            await self.observe(track_id='provisional', duration_ms=20000,
                               current_time_s=4., state='paused')
            counts = [d.send_count for d in self.devices]
            await self.runner.render_step(time.perf_counter()+120)
            self.assertEqual([d.send_count for d in self.devices], counts)
            await self.observe(track_id='provisional', duration_ms=20000, current_time_s=4.)
            self.assertIsNone(self.runner.player)
            self.assertTrue(self.runner._provisional_resume['content_owned'])
        self.assertEqual(fixtures.FakeSession.peak, 1)

    async def test_verified_pause_resume_keeps_player_and_never_controls_transport(self):
        self.runner.client = Mock()
        await self.observe(current_time_s=4.)
        player = self.runner.player
        await self.observe(current_time_s=4., state='paused')
        self.assertIs(self.runner.player, player)
        frozen = self.runner.clock.current_time()
        self.assertEqual(self.runner.clock.current_time(now_perf=time.perf_counter()+120), frozen)
        await self.observe(current_time_s=4.1)
        self.assertIs(self.runner.player, player)
        self.assertEqual(self.runner.show_starts, 1)
        self.assertEqual(self.runner.client.mock_calls, [])


if __name__ == '__main__':
    unittest.main()
