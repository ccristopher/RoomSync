"""Desktop startup and enabling select existing shows without song navigation."""
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,Mock,patch

from roomsync.autopilot import async_main
from roomsync.automatic_generation import AutomaticGeneration
from tests import test_provisional_playback as fixtures


class MidSongStartup(unittest.IsolatedAsyncioTestCase):
    setUpClass=classmethod(fixtures.Lifecycle.setUpClass.__func__)
    asyncSetUp=fixtures.Lifecycle.asyncSetUp
    asyncTearDown=fixtures.Lifecycle.asyncTearDown
    observe=fixtures.Lifecycle.observe

    async def test_desktop_launch_selects_current_cached_show_with_generation_off(self):
        root=Path(self.temp.name)
        args=SimpleNamespace(state_api_port=8765,experimental_provisional_playback=False,
            experimental_generation=False,cache_dir=root/'verified',provisional_cache_dir=root/'approximate-v1',
            json_status=False,dry_run=True,provisional_duration_exceptions=None,generation_evidence_dir=root/'receipts',
            evidence_output=None,provisional_startup='immediate',duration=0,stop_file=None)
        self.index.entries={'authored':self.entry};self.index.rejected=[]
        observed=[]
        async def run(owner,**kwargs):
            owner.observe(fixtures.track(track_id='provisional',duration_ms=20000,current_time_s=4.))
            await owner.render_step()
            self.assertIs(owner.provisional,self.entry)
            self.assertEqual(owner.mode,'provisional-startup')
            self.assertIsNotNone(owner.player)
            self.assertGreaterEqual(owner.player.clock.current_time(),4.)
            self.assertEqual(list(owner.cue_callbacks),[])
            self.assertFalse(owner.automatic_generation.enabled)
            self.assertIsNone(owner.automatic_generation.thread.ident)
            observed.append(owner)
        api=Mock();api.publish=AsyncMock()
        with patch('roomsync.autopilot.create_concert_controller',new=AsyncMock(return_value=self.controller)),\
             patch('roomsync.autopilot.ShowCache',return_value=self.cache),\
             patch.object(self.cache,'import_existing'),\
             patch('roomsync.provisional_playback.ProvisionalCache',return_value=self.index),\
             patch('roomsync.state_api.StateAPI',return_value=api),\
             patch('roomsync.autopilot.Autopilot.run',new=run):
            await async_main(args)
        self.assertEqual(len(observed),1)

    async def test_enabling_during_a_song_selects_its_already_saved_show(self):
        service=AutomaticGeneration(self.index,evidence_dir=Path(self.temp.name)/'receipts')
        service.set_enabled(False);service.ready=True
        self.runner.automatic_generation=service
        self.runner.provisional_playback_enabled=False
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=4.)
        self.assertIsNone(self.runner.player)
        result=Future()
        self.runner.pending_mode_commands.append((dict(intent='set-autopilot',autopilot=True,request_id='enable'),result))
        self.runner.apply_mode_commands()
        self.assertEqual(result.result()['status'],'acknowledged')
        await self.observe(track_id='provisional',duration_ms=20000,current_time_s=4.1)
        self.assertIs(self.runner.provisional,self.entry)
        self.assertIsNotNone(self.runner.player)
        self.assertEqual(self.runner.player._last_cue_idx,1)
        self.assertEqual(list(self.runner.cue_callbacks),[])


if __name__=='__main__':unittest.main()
