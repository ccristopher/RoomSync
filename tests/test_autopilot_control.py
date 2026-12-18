"""V6E.1 control integration: mocked API, authored audio; no hardware."""
import asyncio
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock

from roomsync.automatic_generation import AutomaticGeneration
from roomsync.provisional_playback import ProvisionalCache
from roomsync.state_api import collect
from tests import test_mode_control as modes
from tests.test_automatic_generation import completed, fake_analyzer
from tests.test_autopilot_cache import track, show
from roomsync.choreography import ChoreographyTimeline

class Commands(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = modes.Commands.asyncSetUp
    asyncTearDown = modes.Commands.asyncTearDown
    post = modes.Commands.post

    def service(self):
        service=Mock(enabled=False)
        service.status.return_value={"enabled":False}
        service.set_enabled.side_effect=lambda value:setattr(service,"enabled",value)
        self.owner.automatic_generation=service
        return service

    def request(self,value=True,request_id="auto"):
        return dict(session_id=self.api.session,request_id=request_id,intent="set-autopilot",autopilot=value)

    def auth(self):
        return dict(self.headers,**{"X-RoomSync-Intent":"set-autopilot"},Authorization="Bearer "+self.api.token)

    async def test_authenticated_idempotent_and_authoritative(self):
        service=self.service()
        self.assertFalse(collect(self.owner,"s",1)["generation"]["enabled"])
        for i,value in enumerate((True,False,True,False)):
            req=self.request(value,str(i))
            self.assertEqual((await self.post("/api/v1/autopilot",req,self.auth()))[0],200)
            self.assertEqual(service.enabled,value)
            self.assertEqual((await self.post("/api/v1/autopilot",req,self.auth()))[0],200)
        self.assertEqual(service.set_enabled.call_count,4)
        self.assertEqual((await self.post("/api/v1/autopilot",self.request(True,"3"),self.auth()))[1]["reason"],"request_id_conflict")
        await self.api.publish(self.owner)
        state=json.loads(self.api.body)
        self.assertFalse(state["generation"]["enabled"])
        self.assertFalse(state["generation"]["enabled_at_startup"])
        self.assertTrue(state["generation"]["controllable"])

    async def test_validation_auth_restart_unavailable(self):
        for value in (1,0,"on",None,[],{}):
            self.assertEqual((await self.post("/api/v1/autopilot",self.request(value),self.auth()))[0],400)
        for headers in (self.headers,dict(self.auth(),Origin="https://evil.example"),dict(self.auth(),Host="evil.example")):
            self.assertEqual((await self.post("/api/v1/autopilot",self.request(),headers))[0],403)
        req=self.request();req["session_id"]="old"
        self.assertEqual((await self.post("/api/v1/autopilot",req,self.auth()))[1]["reason"],"engine_restarted")
        self.assertEqual((await self.post("/api/v1/autopilot",self.request(),self.auth()))[1]["reason"],"generation_unavailable")

    async def test_timeout_cannot_apply_late_and_closed_rejects(self):
        service=self.service()
        self.running=False;await self.render
        self.assertEqual((await self.post("/api/v1/autopilot",self.request(),self.auth()))[1]["reason"],"engine_timeout")
        await self.owner.render_step()
        service.set_enabled.assert_not_called()
        self.owner.closed=True
        self.assertEqual((await self.post("/api/v1/autopilot",self.request(False,"closed"),self.auth()))[1]["reason"],"engine_stopped")

    async def test_verified_player_and_controls_survive_toggles(self):
        self.service()
        self.owner.cache.value=ChoreographyTimeline.from_dict(show())
        self.owner.observe(track(current_time_s=4));await self.owner.render_step()
        player,clock,epoch=self.owner.player,self.owner.clock,self.owner.epoch
        self.owner.chill=True;self.owner.master_brightness=61
        self.owner.fixture_trims["h6076"]=32
        for i,value in enumerate((True,False,True,False)):
            await self.post("/api/v1/autopilot",self.request(value,str(i)),self.auth())
            self.assertIs(self.owner.player,player)
            self.assertIs(self.owner.clock,clock)
            self.assertEqual(self.owner.epoch,epoch)
            self.assertTrue(self.owner.chill)
            self.assertEqual(self.owner.master_brightness,61)
            self.assertEqual(self.owner.fixture_trims["h6076"],32)

class Cancellation(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name)
        self.service=AutomaticGeneration(ProvisionalCache(root/"approximate-v1"),evidence_dir=root/"receipts",analyzer=fake_analyzer)

    def test_off_on_does_not_revive_recording_or_submit_it(self):
        service=self.service;take=service._fresh();old=take.autopilot_cancel
        service.set_enabled(False);service.set_enabled(True)
        self.assertTrue(old.is_set());self.assertFalse(service.acquisition_cancel.is_set())
        worker=Mock()
        self.assertIsNone(service.finish_take(take,None,worker))
        worker.submit.assert_not_called()
        self.assertEqual(take.pcm_bytes,0)

    def test_disable_during_analysis_cannot_publish_even_after_reenable(self):
        service=self.service
        def analyze(*args,**kwargs):
            token=kwargs["cancel_event"]
            service.set_enabled(False);service.set_enabled(True)
            self.assertTrue(token.is_set())
            return fake_analyzer(*args,**kwargs)
        service.analyzer=analyze
        take=completed();take.autopilot_cancel=service.acquisition_cancel
        record=service._generate(take)
        self.assertEqual(record["generation_failure"],"autopilot_disabled")
        self.assertNotIn("published_path",record)
        self.assertTrue(service.publications.empty());self.assertFalse(service.published)
        self.assertEqual(list(service.cache.directory.glob("*.json")),[])
        self.assertEqual(take.pcm_bytes,0)

    def test_off_prevents_generation_and_tags_queued_metadata(self):
        service=self.service
        service.feed("old",True)
        token=service.metadata.get_nowait()[2]
        service.set_enabled(False)
        self.assertTrue(token.is_set())
        take=completed()
        result=service._generate(take)
        self.assertEqual(result["generation_failure"],"autopilot_disabled")
        self.assertTrue(service.publications.empty())

    def test_reenable_requires_fresh_beginning_observations(self):
        from roomsync.supervised_acquisition import Observation
        service=self.service
        service.set_enabled(False);service.set_enabled(True)
        prior=Observation(service.enabled_since-2,service.enabled_since-1,track(state="paused"))
        take=service._fresh(previous=prior)
        self.assertIsNone(take.previous)
        self.assertIs(take.autopilot_cancel,service.acquisition_cancel)

class LazyStartup(unittest.IsolatedAsyncioTestCase):
    async def test_off_does_not_start_capture_or_queue_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            service=AutomaticGeneration(ProvisionalCache(Path(directory)/"approximate-v1"),evidence_dir=Path(directory)/"receipts")
            service.set_enabled(False)
            service.start=Mock(side_effect=AssertionError("native capture must stay unstarted"))
            owner=modes.Modes().owner()
            owner.automatic_generation=service
            worker=asyncio.create_task(owner.generation_worker())
            try:
                service.feed(None,True)
                await asyncio.sleep(.03)
                self.assertTrue(service.metadata.empty())
                service.start.assert_not_called()
            finally:
                owner.closed=True
                await worker
