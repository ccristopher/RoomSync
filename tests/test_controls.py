"""RoomSync controls tests."""

import asyncio
import sys
from concurrent.futures import Future
import json
import time
import unittest
import urllib.request
import urllib.error
from unittest.mock import Mock
from roomsync.engine.autopilot import Autopilot
from roomsync.engine.choreography import ChoreographyTimeline
from roomsync.desktop.state_api import StateAPI, collect
from roomsync.hardware.unified import UnifiedLightingController, MockUnifiedLight
from tests.fixtures import track, show
from tests import test_content_sync as provisional_fixtures
from copy import deepcopy
from unittest.mock import AsyncMock
from roomsync.engine.autopilot import OutputLease, scale_brightness
from roomsync.engine.choreography import ChoreographyCue
from roomsync.engine.effects import EffectConfig
from roomsync.hardware.unified import ZenggeBleLight
from roomsync.engine.autopilot import StaleOutput
from roomsync.hardware.unified import (
    H6076BleLight,
    GoveeBleLight,
)
from tests import test_content_sync as provisional
from roomsync.engine.ambient import AmbientPalette
from unittest.mock import patch

mode_fixtures = fixtures = power = modes = master_fixtures = power_fixtures = sys.modules[__name__]

# --- test_mode_control ---

"""mocked metadata/output, no Cider, acquisition or fixture connections."""


class Cache:
    value = None

    def get(self, identity):
        return self.value


class Modes(unittest.IsolatedAsyncioTestCase):
    def owner(self):
        self.cache = Cache()
        self.client = Mock()
        return Autopilot(
            UnifiedLightingController([MockUnifiedLight("Lamp", "SIM", short_name="H6076")]),
            self.cache,
            client=self.client,
        )

    async def choose(self, owner, mode):
        future = Future()
        owner.pending_mode_commands.append((dict(request_id=mode, mode=mode), future))
        await owner.render_step()
        self.assertEqual(future.result()["status"], "acknowledged")

    async def test_artwork_suppresses_verified_and_intent_survives_track_changes(self):
        o = self.owner()
        self.cache.value = ChoreographyTimeline.from_dict(show())
        o.observe(track(current_time_s=4))
        await o.render_step()
        clock = o.clock
        self.assertEqual(o.mode, "cached-concert")
        self.assertEqual(o.player.transition_hz, 8)
        await self.choose(o, "album-art")
        self.assertIsNone(o.player)
        self.assertEqual(o.mode, "album-art-ambient")
        for t in (track(current_time_s=5), track(track_id="next", current_time_s=2)):
            o.observe(t)
            await o.render_step()
            self.assertEqual(o.mode, "album-art-ambient")
            self.assertIsNone(o.player)
            self.assertEqual(o.selected_mode, "album-art")
        self.assertIs(o.clock, clock)
        self.assertFalse(self.client.mock_calls)
        self.assertIsNone(o.automatic_generation)

    async def test_concert_fallback_then_new_verified_eligibility_at_current_clock(self):
        o = self.owner()
        o.observe(track(current_time_s=4))
        await o.render_step()
        self.assertEqual(o.selected_mode, "concert")
        self.assertEqual(o.mode, "album-art-ambient")
        self.cache.value = ChoreographyTimeline.from_dict(show())
        o.observe(track(current_time_s=5))
        await o.render_step()
        self.assertEqual(o.mode, "cached-concert")
        self.assertGreaterEqual(o.player.clock.current_time(), 5)
        self.assertTrue(collect(o, "s", 1)["show"]["active"])
        await self.choose(o, "album-art")
        await self.choose(o, "concert")
        self.assertGreaterEqual(o.player.clock.current_time(), 5)
        self.assertFalse(self.client.mock_calls)

    async def test_song_started_in_album_art_enters_concert_at_current_position(self):
        o = self.owner()
        self.cache.value = ChoreographyTimeline.from_dict(show())
        await self.choose(o, "album-art")
        o.observe(track(current_time_s=4))
        await o.render_step()
        clock = o.clock
        self.assertIsNone(o.player)
        await self.choose(o, "concert")
        player = o.player
        self.assertEqual(o.mode, "cached-concert")
        self.assertIs(player.clock, clock)
        self.assertGreaterEqual(player.clock.current_time(), 4)
        self.assertEqual(player._last_cue_idx, 1)
        self.assertEqual(o.scene_colors["h6076"], (20, 50, 100))
        await o.render_step()
        self.assertIs(o.player, player)
        self.assertEqual(o.show_starts, 1)
        self.assertFalse(self.client.mock_calls)

    async def test_mode_does_not_enable_provisional_or_generation(self):
        o = self.owner()
        o.observe(track(current_time_s=4))
        o.provisional = {"timeline": show()}  # Even accidental data cannot bypass opt-in.
        await self.choose(o, "album-art")
        self.assertIsNone(o.desired_content_key())
        o.provisional = None
        await self.choose(o, "concert")
        self.assertEqual(o.mode, "album-art-ambient")
        self.assertIsNone(o.automatic_generation)
        self.assertIsNone(o.content_session)

    async def test_command_waits_for_inflight_output_then_revokes_old_lease(self):
        o = self.owner()
        o.observe(track())
        device = o.controller.devices[0]
        await device.connect()
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocked(*args):
            entered.set()
            await release.wait()

        device.set_brightness = blocked
        rendering = asyncio.create_task(o.render_step())
        await asyncio.wait_for(entered.wait(), 2)
        f = Future()
        o.pending_mode_commands.append((dict(request_id="switch", mode="album-art"), f))
        self.assertFalse(f.done())
        self.assertEqual(o.selected_mode, "concert")
        release.set()
        await rendering
        self.assertFalse(f.done())
        epoch = o.epoch
        await o.render_step()
        self.assertGreater(o.epoch, epoch)
        self.assertEqual(f.result()["status"], "acknowledged")


class Commands(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = Autopilot(UnifiedLightingController([]), Cache())
        self.api = StateAPI(0)
        await self.api.publish(self.owner)
        self.api.thread.start()
        self.base = f"http://127.0.0.1:{self.api.server.server_port}"
        self.headers = {
            "Origin": "http://127.0.0.1:5173",
            "X-RoomSync-Intent": "select-mode",
            "Content-Type": "application/json",
        }
        self.running = True

        async def render():
            while self.running:
                await self.owner.render_step()
                await asyncio.sleep(0.01)

        self.render = asyncio.create_task(render())

    async def asyncTearDown(self):
        self.running = False
        await self.render
        await asyncio.to_thread(self.api.close)

    async def post(self, path, data, headers=None):
        def request():
            r = urllib.request.Request(
                self.base + path, data=json.dumps(data).encode(), headers=headers or self.headers, method="POST"
            )
            try:
                with urllib.request.urlopen(r, timeout=2) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, json.load(error)

        return await asyncio.to_thread(request)

    async def test_authorized_ack_snapshot_idempotency_and_restart(self):
        code, capability = await self.post("/api/v1/control-session", {})
        self.assertEqual(code, 200)
        headers = dict(self.headers, Authorization="Bearer " + capability["token"])
        request = dict(session_id=capability["session_id"], request_id="one", intent="select-mode", mode="album-art")
        code, ack = await self.post("/api/v1/mode", request, headers)
        self.assertEqual(code, 200)
        self.assertEqual(ack["status"], "acknowledged")
        await self.api.publish(self.owner)
        snapshot = json.loads(self.api.body)
        self.assertEqual(snapshot["control"]["selected_mode"], "album-art")
        self.assertEqual(snapshot["control"]["commands"][-1]["request_id"], "one")
        epoch = self.owner.epoch
        self.assertEqual((await self.post("/api/v1/mode", request, headers))[0], 200)
        self.assertEqual(self.owner.epoch, epoch)
        request["mode"] = "concert"
        self.assertEqual((await self.post("/api/v1/mode", request, headers))[1]["reason"], "request_id_conflict")
        request.update(request_id="two", session_id="old-process")
        self.assertEqual((await self.post("/api/v1/mode", request, headers))[1]["reason"], "engine_restarted")
        self.assertEqual(self.owner.selected_mode, "album-art")

    async def test_cross_origin_missing_auth_bad_host_and_generic_commands_rejected(self):
        for headers in (
            {"Content-Type": "application/json"},
            dict(self.headers, Origin="https://evil.example"),
            dict(self.headers, Host="evil.example"),
            dict(self.headers, **{"Sec-Fetch-Site": "cross-site"}),
        ):
            self.assertEqual((await self.post("/api/v1/control-session", {}, headers))[0], 403)
        request = dict(session_id=self.api.session, request_id="bad", intent="select-mode", mode="album-art")
        self.assertEqual((await self.post("/api/v1/mode", request))[0], 403)
        headers = dict(self.headers, Authorization="Bearer " + self.api.token)
        for bad_patch in (dict(intent="brightness"), dict(mode="power"), dict(extra=True)):
            self.assertEqual((await self.post("/api/v1/mode", dict(request, **bad_patch), headers))[0], 400)
        self.assertEqual(self.owner.selected_mode, "concert")

    async def test_timeout_cancels_unapplied_command_and_stopped_engine_rejects(self):
        self.running = False
        await self.render
        request = dict(session_id=self.api.session, request_id="late", intent="select-mode", mode="album-art")
        headers = dict(self.headers, Authorization="Bearer " + self.api.token)
        self.assertEqual((await self.post("/api/v1/mode", request, headers))[1]["reason"], "engine_timeout")
        await self.owner.render_step()
        self.assertEqual(self.owner.selected_mode, "concert")
        self.owner.closed = True
        request["request_id"] = "closed"
        self.assertEqual((await self.post("/api/v1/mode", request, headers))[1]["reason"], "engine_stopped")


class ProvisionalModes(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(provisional_fixtures.Lifecycle.setUpClass.__func__)
    asyncSetUp = provisional_fixtures.Lifecycle.asyncSetUp
    asyncTearDown = provisional_fixtures.Lifecycle.asyncTearDown
    observe = provisional_fixtures.Lifecycle.observe

    async def choose(self, mode):
        future = Future()
        self.runner.pending_mode_commands.append((dict(request_id=mode, mode=mode), future))
        await self.runner.render_step()
        self.assertEqual(future.result()["status"], "acknowledged")

    async def test_content_owned_mode_reentry_requires_fresh_safe_lock(self):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4)
        first = self.runner.content_session
        now = time.perf_counter()
        first.lock(4.03, now)
        await self.runner.render_step()
        self.assertIs(self.runner.player.clock, first.clock)
        clock = self.runner.clock
        await self.choose("album-art")
        self.assertFalse(first.valid)
        self.assertIsNone(self.runner.player)
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.1)
        self.assertTrue(first.stopped)
        self.assertIsNone(self.runner.content_session)
        await self.choose("concert")
        self.assertEqual(self.runner.mode, "album-art-ambient")
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4.2)
        second = self.runner.content_session
        self.assertIsNot(first, second)
        self.assertIsNone(self.runner.player)
        second.lock(4.3, now)
        await self.runner.render_step(now)
        await self.runner.render_step(now + 0.7)
        self.assertIs(self.runner.player.clock, second.clock)
        self.assertEqual(self.runner.selected_mode, "concert")
        self.assertIs(self.runner.clock, clock)
        self.assertEqual(provisional_fixtures.FakeSession.peak, 1)
        self.assertIsNone(self.runner.automatic_generation)

    async def test_disabled_provisional_remains_ambient_on_concert_selection(self):
        self.runner.provisional_cache = None
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4)
        await self.choose("album-art")
        await self.choose("concert")
        self.assertEqual(self.runner.mode, "album-art-ambient")
        self.assertFalse(provisional_fixtures.FakeSession.instances)

    async def test_album_art_while_paused_replaces_held_provisional_scene(self):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4)
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4, state="paused")
        self.assertIsNotNone(self.runner._provisional_resume)
        self.runner.ambient.frame = Mock(return_value=({"h6076": (12, 34, 56)}, {"h6076": 20}, (12, 34, 56)))
        await self.choose("album-art")
        self.runner.ambient.frame.assert_called_once()
        self.assertEqual(self.devices[0].last_color, (12, 34, 56))
        self.assertIsNone(self.runner.player)


# --- test_master_control ---

"""Master output policy with mocked adapters/metadata only; no native I/O."""


class _MasterCache:
    def __init__(self, timeline):
        self.timeline = timeline

    def get(self, identity):
        return self.timeline if identity and identity.track_id == "catalog-1" else None


class MasterOutput(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        data = deepcopy(show())
        for cue in data["cues"]:
            cue["devices"] = {
                key: dict(color=list(cue["devices"]["h6076"]["color"]), brightness=level)
                for key, level in zip(("h6076", "h617a", "zengge"), (80, 60, 40))
            }
        self.timeline = ChoreographyTimeline.from_dict(data)
        self.devices = [
            MockUnifiedLight(k, "mock", short_name=k, sim_latency_ms=0) for k in ("h6076", "h617a", "zengge")
        ]
        self.controller = UnifiedLightingController(self.devices)
        await self.controller.connect_all()
        self.owner = Autopilot(self.controller, _MasterCache(self.timeline), client=Mock())
        self.owner.observe(track())
        await self.owner.render_step()

    async def asyncTearDown(self):
        self.assertFalse(self.owner.client.mock_calls)
        await self.controller.disconnect_all()

    async def command(self, value):
        f = Future()
        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=value, request_id=f"master-{value}"), f)
        )
        await self.owner.render_step()
        self.assertEqual(f.result()["status"], "acknowledged")
        self.assertFalse(f.result()["physically_confirmed"])
        return f.result()

    def assert_scaled(self, master):
        for key, authored in self.owner.authored_brightness.items():
            self.assertEqual(self.owner.output_brightness[key], scale_brightness(authored, master))

    async def test_multiply_once_restore_authored_and_persist_across_mode_track_pause_seek(self):
        timeline_before = self.timeline.to_dict()
        player, clock = self.owner.player, self.owner.clock
        for value in (50, 0, 100, 33):
            await self.command(value)
            self.assert_scaled(value)
            self.assertIs(self.owner.player, player)
            self.assertIs(self.owner.clock, clock)
        self.assertEqual([d.last_brightness for d in self.devices], [26, 20, 13])
        for state, position in (("paused", 0), ("playing", 5), ("playing", 1)):
            self.owner.observe(track(state=state, current_time_s=position))
            await self.owner.render_step()
            self.assertEqual(self.owner.master_brightness, 33)
            self.assert_scaled(33)
            self.assertIs(self.owner.player, player)
        await player._handle_seek(6)
        self.assert_scaled(33)
        self.owner.pending_mode_commands.append((dict(mode="album-art", request_id="art"), Future()))
        await self.owner.render_step()
        self.assertEqual(self.owner.selected_mode, "album-art")
        self.assert_scaled(33)
        self.owner.observe(track(track_id="another"))
        await self.owner.render_step()
        self.assertEqual(self.owner.master_brightness, 33)
        self.assert_scaled(33)
        self.assertEqual(self.timeline.to_dict(), timeline_before)

    async def test_ambient_uses_authored_coordinates_across_zero_and_mode_reentry(self):
        self.owner.pending_mode_commands.append((dict(mode="album-art", request_id="art"), Future()))
        await self.owner.render_step()
        await self.command(50)
        self.assert_scaled(50)
        authored = dict(self.owner.authored_brightness)
        await self.command(0)
        self.assertTrue(all(v == 0 for v in self.owner.output_brightness.values()))
        await self.command(100)
        # Scene easing continues in authored coordinates; it was not multiplied twice.
        self.assertTrue(all(v > 0 for v in self.owner.output_brightness.values()))
        self.assert_scaled(100)
        self.assertTrue(all(self.owner.authored_brightness[k] >= min(v, 20) for k, v in authored.items()))

    async def test_legacy_color_only_show_establishes_nominal_baseline_before_color(self):
        data = deepcopy(show())
        for cue in data["cues"]:
            cue["devices"] = {key: dict(color=[12, 34, 56]) for key in ("h6076", "h617a", "zengge")}
        owner = Autopilot(self.controller, _MasterCache(ChoreographyTimeline.from_dict(data)), client=Mock())
        cached_projector = self.devices[2].current_brightness
        owner.observe(track())
        f = Future()
        owner.pending_mode_commands.append((dict(intent="set-master", master_brightness=50, request_id="first"), f))
        await owner.render_step()
        self.assertEqual(
            owner.output_brightness, dict(h6076=50, h617a=50, zengge=scale_brightness(cached_projector, 50))
        )
        self.assertTrue(f.done())
        self.assertIsNone(owner.automatic_generation)

    async def test_active_effects_and_reconstruction_never_escape_master(self):
        self.timeline.cues.append(
            ChoreographyCue(
                time_s=0.5,
                cue_type="effect",
                effect_config=EffectConfig(type="impact", duration=1.0, target_devices=["h6076", "h617a", "zengge"]),
            )
        )
        self.timeline.cues.sort(key=lambda c: c.time_s)
        position = [0.0]
        self.owner.clock.current_time = lambda: position[0]
        await self.command(50)
        for t in (0.1, 0.49, 0.5, 0.55, 0.65):
            position[0] = t
            await self.owner.render_step()
            self.assert_scaled(50)
        self.assertTrue(self.owner.player._active_effects)
        player = self.owner.player
        await self.command(0)
        self.assertIs(self.owner.player, player)
        self.assertTrue(player._active_effects)
        for t in (0.75, 1.0, 1.5, 2.0):
            position[0] = t
            await self.owner.render_step()
            self.assert_scaled(0)
        await player._handle_seek(4)
        self.assert_scaled(0)
        await self.command(100)
        self.assert_scaled(100)

    async def test_failed_write_acknowledges_policy_not_physical_output_and_retries_guarded(self):
        lamp = self.devices[0]
        previous = self.owner.output_brightness["h6076"]
        original = lamp.set_brightness
        lamp.set_brightness = AsyncMock(side_effect=RuntimeError("mock failure"))
        await self.command(0)
        self.assertEqual(self.owner.master_brightness, 0)
        self.assertEqual(self.owner.output_brightness["h6076"], previous)
        self.assertGreater(self.owner.hardware_failures, 0)
        snapshot = collect(self.owner, "s", 1)
        self.assertEqual(snapshot["control"]["master_brightness"], 0)
        self.assertFalse(snapshot["lighting"]["fixtures"][0]["physically_measured"])
        count = lamp.set_brightness.call_count
        await self.owner.render_step()
        self.assertEqual(lamp.set_brightness.call_count, count)
        lamp.set_brightness = original
        self.owner.lease.devices[0].last_brightness_attempt -= 1
        await self.owner.render_step()
        self.assertEqual(lamp.last_brightness, 0)

    async def test_inflight_frame_finishes_before_master_and_stale_lease_cannot_restore_brightness(self):
        entered, release = asyncio.Event(), asyncio.Event()
        lamp = self.devices[0]
        original = lamp.set_brightness

        async def blocked(value):
            entered.set()
            await release.wait()
            return await original(value)

        lamp.set_brightness = blocked
        old_lease = OutputLease(self.owner)
        writing = asyncio.create_task(self.owner.lease.set_brightness_dict({"h6076": 90}))
        await asyncio.wait_for(entered.wait(), 1)
        f = Future()
        self.owner.pending_mode_commands.append((dict(intent="set-master", master_brightness=0, request_id="zero"), f))
        self.assertFalse(f.done())
        self.assertEqual(self.owner.master_brightness, 100)
        release.set()
        await writing
        await self.owner.render_step()
        self.assertTrue(f.done())
        self.assertEqual(lamp.last_brightness, 0)
        results = await old_lease.set_brightness_dict({"h6076": 100})
        self.assertFalse(results[0].success)
        self.assertEqual(lamp.last_brightness, 0)

    async def test_shutdown_hold_respects_zero_and_restart_resets_session_default(self):
        await self.command(0)

        async def wait():
            while not self.owner.closed:
                await asyncio.sleep(0.01)

        self.owner.monitor = wait
        self.owner.artwork_worker = wait
        await self.owner.run(duration=0.06, reporter=Mock())
        self.assertTrue(self.owner.closed)
        self.assertTrue(all(d.last_brightness == 0 for d in self.devices))
        restarted = Autopilot(self.controller, _MasterCache(self.timeline), client=Mock())
        self.assertEqual(restarted.master_brightness, 100)

    async def test_real_zengge_adapter_embeds_scaled_effect_cache_and_preserves_rgb(self):
        adapter = ZenggeBleLight.__new__(ZenggeBleLight)
        adapter.name = adapter.short_name = "zengge"
        adapter.device_id = "mock-zengge"
        adapter.transport = "mock"
        adapter._current_brightness = 100
        adapter._device = Mock(
            is_connected=True, set_color=AsyncMock(return_value=0), set_brightness=AsyncMock(return_value=0)
        )
        owner = Autopilot(UnifiedLightingController([adapter]), _MasterCache(None), client=Mock())
        owner.master_brightness = 50
        light = owner.lease.devices[0]
        light.current_brightness = 83  # Production effect pipeline's embedded cache path.
        await owner.lease.set_colors({"zengge": (12, 34, 56)})
        adapter._device.set_color.assert_awaited_with(12, 34, 56, brightness=42)
        self.assertEqual(owner.authored_brightness["zengge"], 83)
        self.assertEqual(owner.output_brightness["zengge"], 42)
        owner.master_brightness = 0
        light.current_brightness = 100
        await owner.lease.set_colors({"zengge": (20, 30, 40)})
        adapter._device.set_color.assert_awaited_with(20, 30, 40, brightness=0)
        owner.epoch += 1
        light.current_brightness = 90
        result = await owner.lease.set_colors({"zengge": (255, 255, 255)})
        self.assertFalse(result[0].success)
        self.assertEqual(adapter.current_brightness, 0)


class MasterAPI(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = mode_fixtures.Commands.asyncSetUp
    asyncTearDown = mode_fixtures.Commands.asyncTearDown
    post = mode_fixtures.Commands.post

    async def test_auth_validation_ack_snapshot_dedup_conflict_and_restart(self):
        headers = dict(self.headers, Authorization="Bearer " + self.api.token)
        headers["X-RoomSync-Intent"] = "set-master"
        request = dict(session_id=self.api.session, request_id="one", intent="set-master", master_brightness=50)
        self.assertEqual((await self.post("/api/v1/master", request, self.headers))[0], 403)
        for value in (-1, 101, True, False, 50.0, 1.5, "50", None, [], {}):
            invalid = dict(request, master_brightness=value)
            self.assertEqual((await self.post("/api/v1/master", invalid, headers))[0], 400)
        for extra in ({"power": False}, {"mode": "concert"}, {"intent": "select-mode"}):
            self.assertEqual((await self.post("/api/v1/master", dict(request, **extra), headers))[0], 400)
        for change in ({"Origin": "https://evil.example"}, {"Host": "evil.example"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual((await self.post("/api/v1/master", request, dict(headers, **change)))[0], 403)
        code, ack = await self.post("/api/v1/master", request, headers)
        self.assertEqual(code, 200)
        self.assertEqual(ack["master_brightness"], 50)
        self.assertFalse(ack["physically_confirmed"])
        await self.api.publish(self.owner)
        self.assertEqual(json.loads(self.api.body)["control"]["master_brightness"], 50)
        epoch = self.owner.epoch
        self.assertEqual((await self.post("/api/v1/master", request, headers))[0], 200)
        self.assertEqual(self.owner.epoch, epoch)
        self.assertEqual(
            (await self.post("/api/v1/master", dict(request, master_brightness=0), headers))[1]["reason"],
            "request_id_conflict",
        )
        self.assertEqual(
            (await self.post("/api/v1/master", dict(request, request_id="restart", session_id="old"), headers))[1][
                "reason"
            ],
            "engine_restarted",
        )
        self.assertEqual(self.owner.master_brightness, 50)

    async def test_timeout_and_closed_engine_never_apply_command(self):
        self.running = False
        await self.render
        headers = dict(self.headers, Authorization="Bearer " + self.api.token)
        headers["X-RoomSync-Intent"] = "set-master"
        request = dict(session_id=self.api.session, request_id="timeout", intent="set-master", master_brightness=0)
        self.assertEqual((await self.post("/api/v1/master", request, headers))[1]["reason"], "engine_timeout")
        await self.owner.render_step()
        self.assertEqual(self.owner.master_brightness, 100)
        self.owner.closed = True
        self.assertEqual(
            (await self.post("/api/v1/master", dict(request, request_id="closed"), headers))[1]["reason"],
            "engine_stopped",
        )


class ProvisionalMaster(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(provisional_fixtures.Lifecycle.setUpClass.__func__)
    asyncSetUp = provisional_fixtures.Lifecycle.asyncSetUp
    asyncTearDown = provisional_fixtures.Lifecycle.asyncTearDown
    observe = provisional_fixtures.Lifecycle.observe

    async def test_scaled_handoff_uses_authored_levels_and_paused_master_keeps_position(self):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4)
        owner = self.runner

        def enqueue(value):
            f = Future()
            owner.pending_mode_commands.append(
                (dict(intent="set-master", master_brightness=value, request_id=str(value)), f)
            )
            return f

        f = enqueue(50)
        await owner.render_step()
        self.assertTrue(f.done())
        session, player = owner.content_session, owner.player
        session.lock(player.clock.current_time() + 0.03, time.perf_counter())
        await owner.render_step()
        self.assertIs(player.clock, session.clock)
        self.assertTrue(session.report["handoff_check"]["safe"])
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4, state="paused")
        frozen = owner.clock.current_time()
        f = enqueue(0)
        await owner.render_step()
        self.assertTrue(f.done())
        self.assertEqual(owner.clock.current_time(), frozen)
        self.assertTrue(all(d.last_brightness == 0 for d in self.devices))
        self.assertIsNone(owner.player)
        self.assertEqual(owner.master_brightness, 0)


# --- test_power_control ---

"""mocked power, playback and transport tests. No native connections."""


class Light(MockUnifiedLight):
    def __init__(self, key):
        super().__init__(key, "mock", short_name=key, sim_latency_ms=0)
        self.events = []
        self.powered = True

    async def turn_on(self):
        self.events.append(("on",))
        self.powered = True
        return 0

    async def turn_off(self):
        self.events.append(("off",))
        self.powered = False
        return 0

    async def set_brightness(self, value):
        self.events.append(("brightness", value))
        return await super().set_brightness(value)

    async def set_color(self, *rgb, brightness=None):
        self.events.append(("color", rgb))
        return await super().set_color(*rgb, brightness=brightness)

    async def set_color_mask(self, *args):
        self.events.append(("mask", args))
        return await super().set_color_mask(*args)


class Power(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        data = deepcopy(show())
        for cue in data["cues"]:
            rgb = cue["devices"]["h6076"]["color"]
            cue["devices"] = {
                k: dict(color=list(rgb), brightness=v) for k, v in zip(("h6076", "h617a", "zengge"), (80, 60, 40))
            }
        self.timeline = ChoreographyTimeline.from_dict(data)

        class Cache:
            def get(_, identity):
                return self.timeline if identity and identity.track_id == "catalog-1" else None

        self.lights = [Light(k) for k in ("h6076", "h617a", "zengge")]
        self.controller = UnifiedLightingController(self.lights)
        await self.controller.connect_all()
        self.owner = Autopilot(self.controller, Cache(), client=Mock())
        self.owner.observe(track())
        self.position = 0.0
        self.owner.clock.current_time = lambda: self.position
        await self.owner.render_step()

    async def asyncTearDown(self):
        self.assertFalse(self.owner.client.mock_calls)
        await self.controller.disconnect_all()

    def enqueue(self, power):
        f = Future()
        self.owner.pending_mode_commands.append(
            (dict(intent="set-power", power=power, request_id=f"{power}-{len(self.owner.mode_commands)}"), f)
        )
        return f

    async def choose(self, power):
        f = self.enqueue(power)
        await self.owner.render_step()
        self.assertEqual(f.result()["status"], "acknowledged")
        self.assertFalse(f.result()["physically_confirmed"])
        return f.result()

    async def on(self):
        await self.choose("on")
        await self.owner.render_step()
        self.assertEqual(self.owner.power_gate.phase, "completed")

    async def test_off_blocks_concert_and_seek_then_on_restores_current_scene_and_master(self):
        player, clock = self.owner.player, self.owner.clock
        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=50, request_id="master"), Future())
        )
        await self.owner.render_step()
        before = list(self.owner.output_colors.items())
        await self.choose("off")
        counts = [len(d.events) for d in self.lights]
        self.position = 5
        self.owner.observe(track(current_time_s=5))
        await self.owner.render_step()
        self.assertEqual([len(d.events) for d in self.lights], counts)
        self.assertEqual(list(self.owner.output_colors.items()), before)
        self.assertEqual(self.owner.scene_colors["h6076"], (20, 50, 100))
        self.assertIs(self.owner.player, player)
        self.assertIs(self.owner.clock, clock)
        self.assertEqual(self.owner.selected_mode, "concert")
        await self.on()
        self.assertTrue(all(d.powered for d in self.lights))
        self.assertEqual([d.last_brightness for d in self.lights], [40, 30, 20])
        self.assertEqual(self.lights[1].last_color, (20, 50, 100))
        self.assertIs(self.owner.player, player)
        self.assertEqual(self.position, 5)

    async def test_album_art_and_track_changes_while_off_keep_current_virtual_frame(self):
        self.owner.pending_mode_commands.append((dict(mode="album-art", request_id="art"), Future()))
        await self.owner.render_step()
        await self.choose("off")
        counts = [len(d.events) for d in self.lights]
        for identity in ("next", "another"):
            self.owner.observe(track(track_id=identity, current_time_s=2))
            await self.owner.render_step()
        self.assertEqual(counts, [len(d.events) for d in self.lights])
        await self.on()
        self.assertEqual(self.owner.identity.track_id, "another")
        self.assertEqual(self.owner.selected_mode, "album-art")
        self.assertIsNone(self.owner.player)
        self.assertEqual(self.lights[1].last_color, self.owner.scene_colors["h617a"])

    async def test_master_adjustment_while_off_changes_only_policy_then_scales_restore(self):
        await self.choose("off")
        counts = [len(d.events) for d in self.lights]
        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=25, request_id="dim"), Future())
        )
        await self.owner.render_step()
        self.assertEqual(counts, [len(d.events) for d in self.lights])
        self.assertFalse(self.owner.power_gate.enabled)
        await self.on()
        self.assertEqual([d.last_brightness for d in self.lights], [20, 15, 10])
        self.assertEqual(self.owner.master_brightness, 25)

    async def test_paused_seek_reconstructs_current_scene_without_mutating_cursor(self):
        await self.choose("off")
        self.position = 5
        self.owner.observe(track(state="paused", current_time_s=5))
        await self.owner.render_step()
        player = self.owner.player
        cursor = player._last_cue_idx
        await self.on()
        self.assertEqual(self.lights[1].last_color, (20, 50, 100))
        self.assertEqual(player._last_cue_idx, cursor)
        self.assertEqual(self.owner.clock.current_time(), 5)
        self.owner.observe(track(current_time_s=5))
        await self.owner.render_step()
        self.assertIs(self.owner.player, player)

    async def test_effects_advance_while_off_and_expired_effect_is_not_replayed(self):
        self.timeline.cues.append(
            ChoreographyCue(time_s=1.0, cue_type="effect", effect_config=EffectConfig(type="impact", duration=1.0))
        )
        self.timeline.cues.sort(key=lambda c: c.time_s)
        self.position = 1.0
        await self.owner.render_step()
        self.assertTrue(self.owner.player._active_effects)
        await self.choose("off")
        count = [len(d.events) for d in self.lights]
        for t in (1.2, 1.5, 2.0, 2.5):
            self.position = t
            await self.owner.render_step()
        self.assertEqual(count, [len(d.events) for d in self.lights])
        self.assertFalse(self.owner.player._active_effects)
        cursor = self.owner.player._last_cue_idx
        await self.on()
        self.assertEqual(self.owner.player._last_cue_idx, cursor)
        self.assertEqual(self.lights[1].last_color, (100, 50, 20))

    async def test_repeated_requests_skip_completed_native_dispatch_and_partial_failure_retries_only_failed(self):
        broken = self.lights[1]
        original = broken.turn_off
        broken.turn_off = AsyncMock(side_effect=RuntimeError("mock refusal"))
        await self.choose("off")
        self.assertEqual(self.owner.power_gate.phase, "partial_failure")
        snapshot = collect(self.owner, "s", 1)["control"]["power"]
        self.assertEqual(snapshot["policy"], "off")
        self.assertIsNone(snapshot["physically_verified"])
        self.assertTrue(any(f["error"] == "RuntimeError" for f in snapshot["fixtures"]))
        count = [len(d.events) for d in self.lights]
        await self.owner.render_step()
        self.assertEqual(count, [len(d.events) for d in self.lights])
        broken.turn_off = original
        await self.choose("off")
        await self.choose("off")
        self.assertEqual([sum(e[0] == "off" for e in d.events) for d in self.lights], [1, 1, 1])
        await self.on()
        await self.choose("on")
        self.assertEqual([sum(e[0] == "on" for e in d.events) for d in self.lights], [1, 1, 1])

    async def test_unsupported_native_power_is_explicit_and_never_substitutes_zero(self):
        self.lights[1].turn_off = None
        before = len(self.lights[1].events)
        await self.choose("off")
        record = self.owner.power_gate.devices["h617a"]
        self.assertEqual(record["status"], "unsupported")
        self.assertEqual(len(self.lights[1].events), before)

    async def test_deferred_double_send_adapter_is_rejected_as_not_power_safe(self):
        self.lights[0].double_send = True
        before = len(self.lights[0].events)
        await self.choose("off")
        self.assertEqual(self.owner.power_gate.devices["h6076"]["status"], "unsupported")
        self.assertEqual(self.owner.power_gate.devices["h6076"]["error"], "deferred_adapter_output_not_power_safe")
        self.assertEqual(len(self.lights[0].events), before)
        self.assertEqual(self.owner.power_gate.phase, "partial_failure")

    async def test_delayed_dispatch_ack_is_acceptance_and_old_lease_cannot_wake_fixture(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.lights[0].turn_off

        async def delayed():
            entered.set()
            await release.wait()
            return await original()

        self.lights[0].turn_off = delayed
        old = OutputLease(self.owner)
        f = self.enqueue("off")
        rendering = asyncio.create_task(self.owner.render_step())
        await asyncio.wait_for(entered.wait(), 1)
        self.assertTrue(f.done())
        self.assertEqual(self.owner.power_gate.phase, "pending")
        self.assertFalse(self.owner.power_gate.devices["h6076"]["native_dispatch_returned"])
        release.set()
        await rendering
        result = await old.set_colors({"h6076": (255, 255, 255)})
        self.assertFalse(result[0].success)
        with self.assertRaises(StaleOutput):
            await old.devices[0].power_write("turn_off", (), self.owner.epoch, self.owner.power_gate.revision)
        result = await self.owner.lease.turn_on_all()
        self.assertTrue(all(not row[0] for row in result.values()))
        self.assertTrue(all(not d.powered for d in self.lights))

    async def test_off_supersedes_delayed_on_without_a_following_old_scene(self):
        await self.choose("off")
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.lights[0].turn_on

        async def delayed():
            entered.set()
            await release.wait()
            return await original()

        self.lights[0].turn_on = delayed
        self.enqueue("on")
        rendering = asyncio.create_task(self.owner.render_step())
        await asyncio.wait_for(entered.wait(), 1)
        off = self.enqueue("off")
        self.assertFalse(off.done())
        release.set()
        await rendering
        await self.owner.render_step()
        self.assertTrue(off.done())
        self.assertFalse(self.owner.power_gate.enabled)
        count = [len(d.events) for d in self.lights]
        self.position = 5
        await self.owner.render_step()
        self.assertEqual(count, [len(d.events) for d in self.lights])
        self.assertTrue(all(not d.powered for d in self.lights))

    async def test_failed_restore_stays_gated_and_retry_does_not_repeat_native_on(self):
        await self.choose("off")
        await self.choose("on")
        original = self.lights[1].set_color
        self.lights[1].set_color = AsyncMock(side_effect=RuntimeError("restore failed"))
        await self.owner.render_step()
        self.assertEqual(self.owner.power_gate.phase, "partial_failure")
        self.assertEqual(self.lights[1].last_brightness, 0)
        self.position = 5
        await self.owner.render_step()
        self.assertEqual(self.lights[1].set_color.call_count, 1)
        self.lights[1].set_color = original
        await self.choose("on")
        self.assertEqual(self.owner.power_gate.phase, "completed")
        self.assertEqual(sum(e[0] == "on" for e in self.lights[1].events), 1)
        self.assertEqual(self.lights[1].last_color, (20, 50, 100))

    async def test_master_zero_is_not_power_off_and_shutdown_does_not_undo_off(self):
        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=0, request_id="zero"), Future())
        )
        await self.owner.render_step()
        self.assertTrue(self.owner.power_gate.enabled)
        self.assertTrue(all(not d.powered and d.last_brightness == 0 for d in self.lights))
        await self.choose("off")
        count = [len(d.events) for d in self.lights]

        async def wait():
            while not self.owner.closed:
                await asyncio.sleep(0.01)

        self.owner.monitor = wait
        self.owner.artwork_worker = wait
        await self.owner.run(duration=0.06, reporter=Mock())
        self.assertEqual(count, [len(d.events) for d in self.lights])
        self.assertTrue(all(not d.powered for d in self.lights))

    async def test_track_change_during_staging_keeps_zero_until_fresh_scene(self):
        await self.choose("off")
        await self.choose("on")
        original = self.lights[1].set_color

        async def changed(*args, **kwargs):
            self.owner.observe(track(track_id="unknown", current_time_s=4))
            return await original(*args, **kwargs)

        self.lights[1].set_color = changed
        await self.owner.render_step()
        self.assertEqual(self.owner.power_gate.devices["h617a"]["status"], "awaiting_scene")
        self.assertEqual(self.lights[1].last_brightness, 0)
        self.lights[1].set_color = original
        for _ in range(3):
            await self.owner.render_step()
        self.assertEqual(self.owner.power_gate.phase, "completed")
        self.assertIsNone(self.owner.player)
        self.assertEqual(self.owner.identity.track_id, "unknown")

    async def test_staging_crossing_cue_boundary_does_not_release_old_scene_brightness(self):
        await self.choose("off")
        self.position = 2.99
        await self.owner.render_step()
        await self.choose("on")
        original = self.lights[1].set_color

        async def crossing(*args, **kwargs):
            self.position = 3.01
            return await original(*args, **kwargs)

        self.lights[1].set_color = crossing
        await self.owner.render_step()
        self.assertEqual(self.owner.power_gate.devices["h617a"]["status"], "awaiting_scene")
        self.assertEqual(self.lights[1].last_brightness, 0)
        self.lights[1].set_color = original
        await self.owner.render_step()
        self.assertEqual(self.owner.power_gate.phase, "completed")
        self.assertEqual(self.lights[1].last_color, (20, 50, 100))

    async def test_master_zero_powers_off_silently_keeps_policy_on_and_wakes_flash_free(self):
        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=0, request_id="m0"), Future())
        )
        await self.owner.render_step()
        self.assertTrue(self.owner.power_gate.enabled)
        self.assertEqual(collect(self.owner, "s", 1)["control"]["power"]["policy"], "on")
        self.assertTrue(all(not d.powered and d.last_brightness == 0 for d in self.lights))
        for d in self.lights:
            last_off = len(d.events) - 1 - d.events[::-1].index(("off",))
            last_zero = len(d.events) - 1 - d.events[::-1].index(("brightness", 0))
            self.assertLess(last_zero, last_off)

        # Idle, playback, seek, chill, pause, and mode switches emit zero BLE traffic at 0% master.
        counts = [len(d.events) for d in self.lights]
        self.position = 5
        self.owner.observe(track(current_time_s=5))
        await self.owner.render_step()
        await self.owner.player._handle_seek(6)
        self.owner.pending_mode_commands.append((dict(intent="set-chill", chill=True, request_id="c1"), Future()))
        await self.owner.render_step()
        self.owner.pending_mode_commands.append((dict(mode="album-art", request_id="art"), Future()))
        await self.owner.render_step()
        self.owner.observe(track(state="paused", current_time_s=5))
        await self.owner.render_step()
        self.owner.pending_mode_commands.append((dict(mode="concert", request_id="con"), Future()))
        self.owner.pending_mode_commands.append((dict(intent="set-chill", chill=False, request_id="c0"), Future()))
        self.owner.observe(track(current_time_s=5))
        await self.owner.render_step()
        self.assertEqual([len(d.events) for d in self.lights], counts)
        self.assertTrue(all(not d.powered for d in self.lights))

        # Raising master wakes flash-free: brightness(0) -> on -> brightness(0) -> scene -> brightness(scaled).
        wake_from = [len(d.events) for d in self.lights]
        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=40, request_id="m40"), Future())
        )
        await self.owner.render_step()
        self.assertTrue(all(d.powered for d in self.lights))
        self.assertEqual(self.lights[1].last_color, (20, 50, 100))
        expected = [scale_brightness(self.owner.scene_brightness[d.short_name], 40) for d in self.lights]
        self.assertEqual([d.last_brightness for d in self.lights], expected)
        for d, start, target in zip(self.lights, wake_from, expected):
            seq = d.events[start:]
            self.assertEqual(seq[:3], [("brightness", 0), ("on",), ("brightness", 0)])
            self.assertTrue(any(e[0] in ("color", "mask") for e in seq[3:-1]))
            self.assertEqual(seq[-1], ("brightness", target))

    async def test_power_toggle_precedence_and_shutdown_under_master_zero(self):
        await self.choose("off")
        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=60, request_id="m60"), Future())
        )
        await self.owner.render_step()
        self.assertFalse(self.owner.power_gate.enabled)
        self.assertTrue(all(not d.powered for d in self.lights))

        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=0, request_id="m0"), Future())
        )
        await self.owner.render_step()
        counts = [len(d.events) for d in self.lights]
        await self.choose("on")
        self.assertTrue(self.owner.power_gate.enabled)
        self.assertEqual(self.owner.power_gate.phase, "completed")
        self.assertEqual(collect(self.owner, "s", 1)["control"]["power"]["policy"], "on")
        self.assertTrue(all(not d.powered for d in self.lights))
        self.assertEqual([self.owner.output_brightness[k] for k in ("h6076", "h617a", "zengge")], [0, 0, 0])
        self.assertFalse(any(e[0] == "on" for d, c in zip(self.lights, counts) for e in d.events[c:]))

        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=50, request_id="m50"), Future())
        )
        await self.owner.render_step()
        self.assertTrue(all(d.powered for d in self.lights))
        self.assertEqual([d.last_brightness for d in self.lights], [40, 30, 20])

        # Shutdown while master == 0 must stay dark without FALLBACK wakeup.
        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=0, request_id="m0_shut"), Future())
        )
        await self.owner.render_step()
        shut_counts = [len(d.events) for d in self.lights]

        async def wait():
            while not self.owner.closed:
                await asyncio.sleep(0.01)

        self.owner.monitor = wait
        self.owner.artwork_worker = wait
        await self.owner.run(duration=0.06, reporter=Mock())
        self.assertEqual(shut_counts, [len(d.events) for d in self.lights])
        self.assertTrue(all(not d.powered and d.last_brightness == 0 for d in self.lights))

    async def test_shutdown_while_awaiting_scene_under_master_zero_completes_cleanly(self):
        self.owner.master_brightness = 0
        self.owner.lease.devices[0].master_state = "awaiting_scene"

        async def wait():
            while not self.owner.closed:
                await asyncio.sleep(0.01)

        self.owner.monitor = wait
        self.owner.artwork_worker = wait
        await self.owner.run(duration=0.06, reporter=Mock())
        self.assertTrue(self.owner.closed)
        self.assertFalse(self.lights[0].powered)
        self.assertEqual(self.lights[0].last_brightness, 0)
        self.assertEqual(self.lights[0].events[-2:], [("brightness", 0), ("off",)])

    async def test_concert_blackouts_at_positive_master_never_toggle_native_power(self):
        self.timeline.cues.append(
            ChoreographyCue(
                time_s=0.5,
                cue_type="effect",
                effect_config=EffectConfig(
                    type="impact", duration=1.0, params={"blackout_duration": 0.3}, target_devices=["all"]
                ),
            )
        )
        self.timeline.cues.sort(key=lambda c: c.time_s)
        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=80, request_id="m80"), Future())
        )
        await self.owner.render_step()
        base = [len(d.events) for d in self.lights]
        self.position = 0.55
        await self.owner.render_step()
        self.assertEqual([self.owner.output_brightness[k] for k in ("h6076", "h617a", "zengge")], [0, 0, 0])
        self.assertEqual(
            [self.lights[0].last_brightness, self.lights[1].last_brightness, self.lights[2].current_brightness],
            [0, 0, 0],
        )
        self.assertTrue(all(d.last_color == (0, 0, 0) and d.powered for d in self.lights))
        self.position = 0.9
        await self.owner.render_step()
        self.assertTrue(all(v > 0 for v in self.owner.output_brightness.values()))
        self.assertTrue(all(d.powered for d in self.lights))
        self.assertFalse(any(e[0] in ("on", "off") for d, b in zip(self.lights, base) for e in d.events[b:]))


class PowerAPI(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.Commands.asyncSetUp
    asyncTearDown = fixtures.Commands.asyncTearDown
    post = fixtures.Commands.post

    async def test_security_validation_acceptance_snapshot_dedup_and_restart(self):
        headers = dict(self.headers, Authorization="Bearer " + self.api.token)
        headers["X-RoomSync-Intent"] = "set-power"
        request = dict(session_id=self.api.session, request_id="off", intent="set-power", power="off")
        self.assertEqual((await self.post("/api/v1/power", request, self.headers))[0], 403)
        for value in (True, False, 0, 1, None, [], {}, "OFF", "brightness"):
            self.assertEqual((await self.post("/api/v1/power", dict(request, power=value), headers))[0], 400)
        for change in ({"fixture": "h6076"}, {"master_brightness": 0}, {"intent": "set-master"}):
            self.assertEqual((await self.post("/api/v1/power", dict(request, **change), headers))[0], 400)
        for change in ({"Origin": "https://evil.example"}, {"Host": "evil.example"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual((await self.post("/api/v1/power", request, dict(headers, **change)))[0], 403)
        code, ack = await self.post("/api/v1/power", request, headers)
        self.assertEqual(code, 200)
        self.assertFalse(ack["physically_confirmed"])
        await self.api.publish(self.owner)
        power = json.loads(self.api.body)["control"]["power"]
        self.assertEqual(power["policy"], "off")
        self.assertIsNone(power["physically_verified"])
        revision = self.owner.power_gate.revision
        self.assertEqual((await self.post("/api/v1/power", request, headers))[0], 200)
        self.assertEqual(self.owner.power_gate.revision, revision)
        self.assertEqual(
            (await self.post("/api/v1/power", dict(request, power="on"), headers))[1]["reason"], "request_id_conflict"
        )
        self.assertEqual(
            (await self.post("/api/v1/power", dict(request, request_id="old", session_id="old"), headers))[1]["reason"],
            "engine_restarted",
        )

    async def test_timeout_or_closed_engine_rejects_without_changing_policy(self):
        self.running = False
        await self.render
        headers = dict(self.headers, Authorization="Bearer " + self.api.token)
        headers["X-RoomSync-Intent"] = "set-power"
        request = dict(session_id=self.api.session, request_id="timeout", intent="set-power", power="off")
        self.assertEqual((await self.post("/api/v1/power", request, headers))[1]["reason"], "engine_timeout")
        await self.owner.render_step()
        self.assertTrue(self.owner.power_gate.enabled)
        self.owner.closed = True
        self.assertEqual(
            (await self.post("/api/v1/power", dict(request, request_id="closed"), headers))[1]["reason"],
            "engine_stopped",
        )


class NativeAdapters(unittest.IsolatedAsyncioTestCase):
    async def test_supported_adapters_delegate_native_off_and_zero_staged_on(self):
        for adapter_type, key in ((H6076BleLight, "h6076"), (GoveeBleLight, "h617a"), (ZenggeBleLight, "zengge")):
            adapter = adapter_type.__new__(adapter_type)
            adapter.name = adapter.short_name = key
            adapter.device_id = "mock"
            adapter.transport = "mock"
            adapter.auto_reconnect = False
            adapter._current_brightness = 100
            adapter._device = Mock(
                is_connected=True,
                _client=Mock(is_connected=True),
                turn_off=AsyncMock(return_value=0),
                turn_on=AsyncMock(return_value=0),
                set_brightness=AsyncMock(return_value=0),
                set_color=AsyncMock(return_value=0),
            )
            owner = Autopilot(UnifiedLightingController([adapter]), Mock(get=lambda _: None), client=Mock())
            owner.observe(track(track_id="unknown"))
            await owner.render_step()
            owner.pending_mode_commands.append((dict(intent="set-power", power="off", request_id="off"), Future()))
            await owner.render_step()
            adapter._device.turn_off.assert_awaited_once()
            owner.pending_mode_commands.append(
                (dict(intent="set-master", master_brightness=50, request_id="master"), Future())
            )
            owner.pending_mode_commands.append((dict(intent="set-power", power="on", request_id="on"), Future()))
            await owner.render_step()
            await owner.render_step()
            adapter._device.turn_on.assert_awaited_once()
            self.assertEqual(owner.power_gate.phase, "completed")
            calls = adapter._device.set_brightness.await_args_list
            self.assertTrue(any(c.args == (0,) for c in calls))
            self.assertEqual(calls[-1].args, (scale_brightness(owner.scene_brightness[key], 50),))
            if key == "zengge":
                # The color restore itself is staged at zero, not 100% embedded brightness.
                self.assertEqual(adapter._device.set_color.await_args.kwargs["brightness"], 0)

    async def test_master_zero_real_adapters_double_send_fallback_and_startup_prefs(self):
        from roomsync.desktop.preferences import apply_preferences_to_autopilot

        for adapter_type, key in ((H6076BleLight, "h6076"), (GoveeBleLight, "h617a"), (ZenggeBleLight, "zengge")):
            order = []

            async def rec_on():
                order.append(("on",))
                return 0

            async def rec_off():
                order.append(("off",))
                return 0

            async def rec_b(v):
                order.append(("brightness", v))
                return 0

            async def rec_c(*args, **kwargs):
                order.append(("color", args, kwargs))
                return 0

            adapter = adapter_type.__new__(adapter_type)
            adapter.name = adapter.short_name = key
            adapter.device_id = "mock"
            adapter.transport = "mock"
            adapter.auto_reconnect = False
            adapter._current_brightness = 100
            adapter._device = Mock(
                is_connected=True,
                _client=Mock(is_connected=True),
                turn_off=AsyncMock(side_effect=rec_off),
                turn_on=AsyncMock(side_effect=rec_on),
                set_brightness=AsyncMock(side_effect=rec_b),
                set_color=AsyncMock(side_effect=rec_c),
            )
            owner = Autopilot(UnifiedLightingController([adapter]), Mock(get=lambda _: None), client=Mock())
            owner.observe(track(track_id="unknown"))
            await owner.render_step()
            order.clear()
            owner.pending_mode_commands.append(
                (dict(intent="set-master", master_brightness=0, request_id="m0"), Future())
            )
            await owner.render_step()
            self.assertEqual(order, [("brightness", 0), ("off",)])
            self.assertEqual(collect(owner, "s", 1)["control"]["power"]["policy"], "on")

            order.clear()
            owner.pending_mode_commands.append(
                (dict(intent="set-master", master_brightness=50, request_id="m50"), Future())
            )
            await owner.render_step()
            self.assertEqual(order[:3], [("brightness", 0), ("on",), ("brightness", 0)])
            self.assertEqual(order[-1][0], "brightness")
            self.assertGreater(order[-1][1], 0)
            if key == "zengge":
                self.assertTrue(any(e[0] == "color" and e[2].get("brightness") == 0 for e in order[3:-1]))
            else:
                self.assertTrue(any(e[0] == "color" for e in order[3:-1]))

        # double_send / non-power-safe fixture falls back to 0% brightness without failing control.power.
        ds = Light("h6076")
        ds.double_send = True
        ds_ctrl = UnifiedLightingController([ds])
        await ds_ctrl.connect_all()
        ds_owner = Autopilot(ds_ctrl, Mock(get=lambda _: None), client=Mock())
        ds_owner.observe(track(track_id="unknown"))
        await ds_owner.render_step()
        ds_owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=0, request_id="ds0"), Future())
        )
        await ds_owner.render_step()
        self.assertEqual(ds.last_brightness, 0)
        self.assertTrue(ds.powered)
        self.assertFalse(any(e[0] == "off" for e in ds.events))
        self.assertEqual(collect(ds_owner, "s", 1)["control"]["power"]["policy"], "on")

        # Startup preference master_brightness=0 starts dark without positive brightness flashes.
        lights = [Light(k) for k in ("h6076", "h617a", "zengge")]
        ctrl = UnifiedLightingController(lights)
        await ctrl.connect_all()
        startup_owner = Autopilot(ctrl, Mock(get=lambda _: None), client=Mock())
        apply_preferences_to_autopilot(startup_owner, {"master_brightness": 0})
        startup_owner.observe(track(track_id="unknown"))
        await startup_owner.render_step()
        self.assertEqual(startup_owner.master_brightness, 0)
        self.assertTrue(startup_owner.power_gate.enabled)
        self.assertTrue(all(not d.powered and d.last_brightness == 0 for d in lights))
        self.assertFalse(any(e[0] == "brightness" and e[1] > 0 for d in lights for e in d.events))


class ProvisionalPower(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(provisional.Lifecycle.setUpClass.__func__)
    asyncSetUp = provisional.Lifecycle.asyncSetUp
    asyncTearDown = provisional.Lifecycle.asyncTearDown
    observe = provisional.Lifecycle.observe

    async def test_power_cycle_keeps_existing_content_session_and_clock(self):
        import time

        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4)
        owner = self.runner
        session = owner.content_session
        player = owner.player
        session.lock(player.clock.current_time() + 0.03, time.perf_counter())
        await owner.render_step()
        clock = player.clock
        serial = owner.content_serial
        for value in ("off", "on"):
            owner.pending_mode_commands.append((dict(intent="set-power", power=value, request_id=value), Future()))
            await owner.render_step()
        await owner.render_step()
        self.assertIs(owner.content_session, session)
        self.assertIs(owner.player, player)
        self.assertIs(player.clock, clock)
        self.assertEqual(owner.content_serial, serial)
        self.assertTrue(session.valid)
        self.assertEqual(owner.show_starts, 1)
        self.assertEqual(owner.power_gate.phase, "completed")
        self.assertIsNone(owner.automatic_generation)


# --- test_chill ---

"""mocked output and authenticated loopback API regressions."""


class Output(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = power.Power.asyncSetUp
    asyncTearDown = power.Power.asyncTearDown

    async def command(self, **values):
        f = Future()
        self.owner.pending_mode_commands.append((dict(request_id=str(len(self.owner.mode_commands)), **values), f))
        await self.owner.render_step(self.wall)
        self.assertEqual(f.result()["status"], "acknowledged")
        return f.result()

    async def frame(self, position, wall):
        self.position = position
        self.wall = wall
        await self.owner.render_step(wall)

    async def chill(self, value):
        return await self.command(intent="set-chill", chill=value)

    async def test_default_off_rapid_toggles_preserve_player_cursor_connections(self):
        self.wall = 100
        self.assertFalse(self.owner.chill)
        player, clock, lease = self.owner.player, self.owner.clock, self.owner.lease
        before = deepcopy(self.timeline.to_dict())
        cursor, starts = player._last_cue_idx, self.owner.show_starts
        for value in (True, False, True, True, False, True, False):
            ack = await self.chill(value)
            self.assertEqual(ack["chill"], value)
            self.assertFalse(ack["physically_confirmed"])
            self.assertIs(self.owner.player, player)
            self.assertIs(self.owner.clock, clock)
            self.assertIs(self.owner.lease, lease)
            self.assertEqual(player._last_cue_idx, cursor)
            self.assertEqual(self.owner.show_starts, starts)
            self.assertTrue(all(d.is_connected for d in self.lights))
        self.assertEqual(before, self.timeline.to_dict())
        self.assertFalse(any(e[0] in ("on", "off") for d in self.lights for e in d.events))

    async def test_toggle_burst_applies_only_final_policy_to_output(self):
        player = self.owner.player
        counts = [len(d.events) for d in self.lights]
        requests = []
        for i, value in enumerate((True, False, True, False, True)):
            f = Future()
            requests.append((value, f))
            self.owner.pending_mode_commands.append((dict(intent="set-chill", chill=value, request_id=f"burst-{i}"), f))
        await self.owner.render_step(100)
        for value, f in requests:
            self.assertEqual(f.result()["chill"], value)
            self.assertEqual(f.result()["status"], "acknowledged")
        self.assertTrue(self.owner.chill)
        self.assertIs(self.owner.player, player)
        for light, count in zip(self.lights, counts):
            self.assertEqual(sum(e[0] == "brightness" for e in light.events[count:]), 1)

    async def test_flashes_impacts_and_twinkle_use_authored_base(self):
        self.wall = 100
        await self.chill(True)
        for i, kind in enumerate(("accent_flash", "impact", "concert_drop", "climax_impact", "twinkle")):
            self.timeline.cues.append(
                ChoreographyCue(
                    time_s=0.5 + i * 2,
                    cue_type="effect",
                    effect_config=EffectConfig(
                        type="impact" if kind in ("accent_flash", "concert_drop", "climax_impact") else kind,
                        preset=kind if kind in ("accent_flash", "concert_drop", "climax_impact") else "",
                        duration=1,
                        target_devices=["all"],
                    ),
                )
            )
        self.timeline.cues.append(ChoreographyCue(time_s=1.7, cue_type="accent"))
        self.timeline.cues.sort(key=lambda c: c.time_s)
        for i in range(80):
            await self.frame(i / 8, 101 + i / 8)
            base, _ = self.owner.player._get_current_base_state(self.position)
            for key, rgb in base.items():
                self.assertEqual(self.owner.scene_colors[key], rgb)
                self.assertGreater(self.owner.scene_brightness[key], 0)
        self.assertGreater(self.owner.player.telemetry.cues_executed, 4)

    async def test_brightness_steps_ease_and_off_restores_current_scene(self):
        self.wall = 100
        self.timeline.cues.append(
            ChoreographyCue.from_dict(dict(time_s=0.5, devices={"all": dict(color=[80, 120, 160], brightness=10)}))
        )
        self.timeline.cues.sort(key=lambda c: c.time_s)
        await self.chill(True)
        previous = self.owner.scene_brightness["h6076"]
        await self.frame(0.5, 100.125)
        shown = self.owner.scene_brightness["h6076"]
        self.assertGreater(shown, 10)
        self.assertLessEqual(abs(shown - previous), 3)
        player = self.owner.player
        await self.chill(False)
        self.assertEqual(self.owner.scene_brightness["h6076"], 10)
        self.assertEqual(self.owner.scene_colors["h617a"], (80, 120, 160))
        self.assertIs(self.owner.player, player)
        self.assertEqual(self.position, 0.5)

    async def test_master_between_chill_frames_cannot_flush_raw_brightness(self):
        self.wall = 100
        self.timeline.cues.append(
            ChoreographyCue.from_dict(dict(time_s=0.5, devices={"all": dict(color=[255, 255, 255], brightness=0)}))
        )
        self.timeline.cues.sort(key=lambda c: c.time_s)
        await self.chill(True)
        shown = self.owner.scene_brightness["h6076"]
        self.wall = 100.01
        self.position = 0.5
        await self.command(intent="set-master", master_brightness=50)
        self.assertEqual(self.owner.scene_brightness["h6076"], shown)
        self.assertEqual(self.lights[0].last_brightness, self.owner.output_level("h6076", shown))
        self.assertEqual(self.owner.chill_policy.raw["h6076"]["level"], 0)

    async def test_slow_bloom_keeps_choreography_and_off_refreshes_overlay(self):
        self.wall = 100
        self.timeline.cues.append(
            ChoreographyCue(
                time_s=0.5,
                cue_type="bloom",
                effect_config=EffectConfig(type="bloom", duration=4, target_devices=["h6076"]),
            )
        )
        self.timeline.cues.sort(key=lambda c: c.time_s)
        await self.chill(True)
        for i in range(1, 9):
            await self.frame(i / 8, 100 + i / 8)
        effect = self.owner.player._active_effects[0]
        player = self.owner.player
        cursor = player._last_cue_idx
        normal = player._effect_frame_at(effect, self.position)
        await self.chill(False)
        self.assertIs(self.owner.player, player)
        self.assertIs(player._active_effects[0], effect)
        self.assertEqual(player._last_cue_idx, cursor)
        self.assertEqual(self.owner.scene_brightness["h6076"], normal.whole_device_brightness["h6076"])
        self.assertEqual(self.owner.scene_colors["h6076"], normal.whole_device_colors["h6076"])

    async def test_repeated_scene_flashes_hold_previous_authored_scene(self):
        self.wall = 100
        before = dict(self.owner.scene_colors)
        for t, color, level in ((0.5, [255, 255, 255], 100), (0.6, [0, 0, 0], 0), (0.7, [255, 0, 255], 100)):
            self.timeline.cues.append(
                ChoreographyCue.from_dict(dict(time_s=t, devices={"h6076": dict(color=color, brightness=level)}))
            )
        self.timeline.cues.sort(key=lambda c: c.time_s)
        await self.chill(True)
        for i, t in enumerate((0.49, 0.5, 0.6, 0.7, 0.8, 1.0)):
            await self.frame(t, 101 + i / 8)
            self.assertEqual(self.owner.scene_colors["h6076"], before["h6076"])
            self.assertGreater(self.owner.scene_brightness["h6076"], 0)
        await self.chill(False)
        self.assertEqual(self.owner.scene_colors["h6076"], (255, 0, 255))

    async def test_slow_sweep_keeps_segment_motion(self):
        self.wall = 100
        self.timeline.cues.append(
            ChoreographyCue(
                time_s=0.5,
                cue_type="sweep",
                effect_config=EffectConfig(type="sweep", duration=3, target_devices=["h6076"]),
            )
        )
        self.timeline.cues.sort(key=lambda c: c.time_s)
        await self.chill(True)
        player = self.owner.player
        for i in range(1, 13):
            await self.frame(i / 8, 100 + i / 8)
            # Only bypass the existing transport throttle, not musical timing.
            for effect in player._active_effects:
                effect._runtime_dispatch.clear()
        self.assertIs(self.owner.player, player)
        self.assertGreater(len(set(self.owner.lease.devices[0].segments.values())), 1)

    async def test_artwork_off_resumes_music_and_normal_fallback(self):
        self.wall = 100
        await self.command(mode="album-art")
        await self.chill(True)
        steady = dict(self.owner.scene_brightness)
        await self.frame(5, 101)
        self.assertTrue(all(90 <= v <= 100 for v in self.owner.scene_brightness.values()))
        await self.chill(False)
        for i in range(1, 17):
            await self.frame(5, 101 + i / 8)
        self.assertNotEqual(self.owner.scene_brightness, steady)
        self.owner.show = None
        self.owner.ambient.frame = Mock(
            return_value=(
                {"h6076": (12, 34, 56), "h617a": (12, 34, 56), "zengge": (12, 34, 56)},
                dict.fromkeys(("h6076", "h617a", "zengge"), 20),
                (12, 34, 56),
            )
        )
        await self.frame(5, 104)
        self.assertEqual(self.owner.scene_brightness["h6076"], 20)

    async def test_album_art_bright_breathing_across_music_pause_seek_and_track_art_update(self):
        self.wall = 100
        await self.command(mode="album-art")
        self.owner.palette = AmbientPalette((35, 70, 120), (120, 45, 60), "test")
        await self.chill(True)
        colors, levels = dict(self.owner.scene_colors), dict(self.owner.scene_brightness)
        self.assertTrue(all(90 <= v <= 100 for v in levels.values()))
        for state, position in (("playing", 1), ("playing", 4), ("paused", 4), ("playing", 8), ("playing", 0)):
            self.owner.observe(track(current_time_s=position, state=state))
            await self.frame(position, self.wall + 1)
            self.assertEqual(self.owner.scene_colors["h617a"], self.owner.ambient.colors["h617a"])
            self.assertTrue(all(90 <= v <= 100 for v in self.owner.scene_brightness.values()))
        self.owner.observe(track(track_id="next", current_time_s=1))
        self.owner.palette = AmbientPalette((100, 30, 20), (30, 100, 20), "next-art")
        await self.frame(1, self.wall + 1)
        self.assertNotEqual(self.owner.scene_colors, colors)
        self.assertTrue(self.owner.chill)
        await self.chill(False)
        self.assertIsNone(self.owner.player)

    async def test_bright_breathing_in_concert_without_choreography(self):
        self.owner.observe(track(track_id="no-show", current_time_s=1))
        self.wall = 0
        for chill in (False, True):
            await self.chill(chill)
            levels = []
            for i in range(121):
                await self.frame(1, self.wall + 0.5)
                if i > 20:
                    levels.append(self.owner.scene_brightness["h6076"])
            self.assertGreater(max(levels) - min(levels), 3)
            self.assertTrue(all(90 <= v <= 100 for v in levels))
            self.assertIsNone(self.owner.player)

    async def test_album_art_without_choreo_and_chill_off_uses_bright_breathing(self):
        self.owner.observe(track(track_id="no-show", current_time_s=1))
        self.wall = 0
        await self.command(mode="album-art")
        self.assertFalse(self.owner.chill)
        levels = []
        for i in range(121):
            await self.frame(1, self.wall + 0.5)
            levels.append(self.owner.scene_brightness["h6076"])
        self.assertTrue(all(90 <= v <= 100 for v in levels))
        self.assertGreater(max(levels) - min(levels), 3)
        self.assertIsNone(self.owner.player)

    async def test_mode_transitions_and_controls_remain_independent(self):
        self.wall = 100
        old = OutputLease(self.owner)
        await self.chill(True)
        await self.command(intent="set-master", master_brightness=50)
        await self.command(intent="set-fixture-trim", fixture="h6076", trim=7)
        await self.command(intent="set-fixture-color", fixture="h6076", color_lock=[255, 0, 0])
        for mode in ("album-art", "concert", "album-art", "concert"):
            await self.command(mode=mode)
            self.assertTrue(self.owner.chill)
            self.assertLessEqual(self.lights[0].last_brightness, 7)
            self.assertEqual(self.lights[0].last_color[1:], (0, 0))
        self.assertFalse((await old.set_colors({"h6076": (255, 255, 255)}))[0].success)
        await self.command(intent="set-power", power="off")
        counts = [len(d.events) for d in self.lights]
        await self.frame(5, 102)
        await self.chill(False)
        await self.chill(True)
        self.assertEqual(counts, [len(d.events) for d in self.lights])
        await self.command(intent="set-power", power="on")
        await self.frame(5, 103)
        self.assertEqual(self.owner.power_gate.phase, "completed")
        self.assertLessEqual(self.lights[0].last_brightness, 7)

    async def test_toggle_queued_during_output_waits_for_render_boundary(self):
        self.wall = 100
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.lights[0].set_brightness

        async def blocked(value):
            entered.set()
            await release.wait()
            return await original(value)

        self.lights[0].set_brightness = blocked
        self.owner._master_changed = True
        self.owner.master_brightness = 50
        rendering = asyncio.create_task(self.owner.render_step(100))
        await asyncio.wait_for(entered.wait(), 2)
        f = Future()
        self.owner.pending_mode_commands.append((dict(intent="set-chill", chill=True, request_id="inflight"), f))
        self.assertFalse(f.done())
        self.assertFalse(self.owner.chill)
        release.set()
        await rendering
        self.assertFalse(f.done())
        await self.owner.render_step(101)
        self.assertTrue(f.done())
        self.assertTrue(self.owner.chill)

    async def test_stationary_ambient_h6076_emits_masks_once_and_retries_failures(self):
        self.wall = 100
        self.owner.observe(track(track_id="unknown", current_time_s=0))
        await self.owner.render_step(self.wall)
        first_masks = [e for e in self.lights[0].events if e[0] == "mask"]
        self.assertEqual([e[1][3] for e in first_masks], [7, 120])
        counts = [len(d.events) for d in self.lights]
        held_colors = dict(self.owner.scene_colors)
        held_colors["h6076"] = self.owner.lease.devices[0].segments[0]
        held_frame = (
            held_colors,
            dict(self.owner.scene_brightness),
            self.owner.lease.devices[0].segments[3],
        )
        self.owner.ambient.frame = Mock(return_value=held_frame)
        for dt in (0.5, 1.0, 1.5, 2.0):
            await self.owner.render_step(self.wall + dt)
        self.assertEqual([len(d.events) for d in self.lights], counts)

        # Single-zone color change writes only that zone's mask.
        new_palette = AmbientPalette((180, 40, 20), (40, 180, 20), "single-zone")
        self.owner.palette = new_palette
        self.owner.ambient.palette = new_palette
        self.owner.ambient.upper = (220, 10, 10)
        # Keep lower zone matching current segment cache so only upper (0x78) changes.
        lower = self.owner.lease.devices[0].segments[0]
        self.owner.ambient.frame = Mock(
            return_value=(
                dict(self.owner.scene_colors, h6076=lower),
                dict(self.owner.scene_brightness),
                (220, 10, 10),
            )
        )
        before = len(self.lights[0].events)
        await self.owner.render_step(self.wall + 2.6)
        zone_masks = [e[1][3] for e in self.lights[0].events[before:] if e[0] == "mask"]
        self.assertEqual(zone_masks, [0x78])

        # Failed mask write leaves segment cache un-updated so next tick retries; scene_colors.clear() resends both.
        orig_mask = self.lights[0].set_color_mask

        async def fail_upper(*args):
            if args[3] == 0x78:
                raise RuntimeError("ble write fail")
            return await orig_mask(*args)

        self.lights[0].set_color_mask = fail_upper
        self.owner.ambient.frame = Mock(
            return_value=(
                dict(self.owner.scene_colors, h6076=lower),
                dict(self.owner.scene_brightness),
                (10, 20, 200),
            )
        )
        await self.owner.render_step(self.wall + 3.2)
        self.lights[0].set_color_mask = orig_mask
        retry_before = len(self.lights[0].events)
        await self.owner.render_step(self.wall + 3.8)
        self.assertEqual([e[1][3] for e in self.lights[0].events[retry_before:] if e[0] == "mask"], [0x78])

        self.owner.scene_colors.clear()
        clear_before = len(self.lights[0].events)
        await self.owner.render_step(self.wall + 4.4)
        self.assertEqual([e[1][3] for e in self.lights[0].events[clear_before:] if e[0] == "mask"], [7, 120])

    async def test_stationary_chill_skips_redundant_writes_until_change_or_retry(self):
        self.wall = 100
        await self.chill(True)
        for i in range(40):
            await self.frame(0.5, self.wall + 0.125 * (i + 1))
        counts = [len(d.events) for d in self.lights]
        for i in range(41, 56):
            await self.frame(0.5, self.wall + 0.125 * (i + 1))
        # Once settled on a stationary cue, 8 Hz ticks emit zero redundant brightness, mask, or color writes.
        self.assertEqual([len(d.events) for d in self.lights], counts)

        # Failed Zengge color write does not update scene_colors so the next flush retries.
        self.owner.scene_colors["zengge"] = (1, 2, 3)
        orig_color = self.lights[2].set_color
        failed = False

        async def fail_once(*args, **kwargs):
            nonlocal failed
            if not failed:
                failed = True
                raise RuntimeError("zengge transient")
            return await orig_color(*args, **kwargs)

        self.lights[2].set_color = fail_once
        await self.frame(0.5, self.wall + 8.0)
        self.assertTrue(failed)
        retry_start = len(self.lights[2].events)
        await self.frame(0.5, self.wall + 8.2)
        self.assertIn(("color", (100, 50, 20)), self.lights[2].events[retry_start:])


class API(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = modes.Commands.asyncSetUp
    asyncTearDown = modes.Commands.asyncTearDown
    post = modes.Commands.post

    def request(self, value=True, request_id="chill"):
        return dict(session_id=self.api.session, request_id=request_id, intent="set-chill", chill=value)

    def auth(self):
        return dict(self.headers, **{"X-RoomSync-Intent": "set-chill"}, Authorization="Bearer " + self.api.token)

    async def test_authoritative_ack_idempotency_conflict_restart_and_rapid_commands(self):
        self.assertFalse(collect(self.owner, "s", 1)["control"]["chill"])
        req = self.request()
        code, ack = await self.post("/api/v1/chill", req, self.auth())
        self.assertEqual(code, 200)
        self.assertTrue(ack["chill"])
        epoch = self.owner.epoch
        self.assertEqual((await self.post("/api/v1/chill", req, self.auth()))[0], 200)
        self.assertEqual(self.owner.epoch, epoch)
        self.assertEqual(
            (await self.post("/api/v1/chill", self.request(False), self.auth()))[1]["reason"], "request_id_conflict"
        )
        for i, value in enumerate((False, True, False, True)):
            self.assertEqual((await self.post("/api/v1/chill", self.request(value, str(i)), self.auth()))[0], 200)
        await self.api.publish(self.owner)
        self.assertTrue(json.loads(self.api.body)["control"]["chill"])
        req = self.request(False, "restart")
        req["session_id"] = "old"
        self.assertEqual((await self.post("/api/v1/chill", req, self.auth()))[1]["reason"], "engine_restarted")

    async def test_strict_validation_origin_auth_and_wrong_intents(self):
        for value in (1, 0, "on", "off", None, [], {}):
            self.assertEqual((await self.post("/api/v1/chill", self.request(value), self.auth()))[0], 400)
        for bad_patch in (dict(mode="concert"), dict(extra=True), dict(intent="select-mode")):
            self.assertEqual((await self.post("/api/v1/chill", dict(self.request(), **bad_patch), self.auth()))[0], 400)
        for headers in (
            self.headers,
            dict(self.auth(), Origin="https://evil.example"),
            dict(self.auth(), Host="evil.example"),
            dict(self.auth(), **{"Sec-Fetch-Site": "cross-site"}),
        ):
            self.assertEqual((await self.post("/api/v1/chill", self.request(), headers))[0], 403)
        self.assertFalse(self.owner.chill)

    async def test_timeout_cancellation_and_stopped_engine(self):
        self.running = False
        await self.render
        self.assertEqual((await self.post("/api/v1/chill", self.request(), self.auth()))[1]["reason"], "engine_timeout")
        await self.owner.render_step()
        self.assertFalse(self.owner.chill)
        self.owner.closed = True
        self.assertEqual(
            (await self.post("/api/v1/chill", self.request(True, "closed"), self.auth()))[1]["reason"], "engine_stopped"
        )

    async def test_manual_client_against_mock_engine(self):
        status, result = await self.post("/api/v1/chill", self.request(True, "client-on"), self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(result["status"], "acknowledged")
        self.assertTrue(self.owner.chill)
        status, result = await self.post("/api/v1/chill", self.request(False, "client-off"), self.auth())
        self.assertEqual(status, 200)
        self.assertFalse(result["chill"])


class Provisional(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(modes.ProvisionalModes.setUpClass.__func__)
    asyncSetUp = modes.ProvisionalModes.asyncSetUp
    asyncTearDown = modes.ProvisionalModes.asyncTearDown
    observe = modes.ProvisionalModes.observe

    async def test_chill_does_not_replace_content_session_or_player(self):
        await self.observe(track_id="provisional", duration_ms=20000, current_time_s=4)
        player, session = self.runner.player, self.runner.content_session
        serial, starts = self.runner.content_serial, self.runner.show_starts
        for value in (True, False, True):
            f = Future()
            self.runner.pending_mode_commands.append((dict(intent="set-chill", chill=value, request_id=str(value)), f))
            await self.runner.render_step()
            self.assertEqual(f.result()["status"], "acknowledged")
            self.assertIs(self.runner.player, player)
            self.assertIs(self.runner.content_session, session)
            self.assertEqual(self.runner.content_serial, serial)
            self.assertEqual(self.runner.show_starts, starts)


# --- test_fixture_trim ---

"""Session trim policy; mocked adapters only, never native hardware."""


def enqueue(owner, fixture, value):
    future = Future()
    owner.pending_mode_commands.append(
        (
            dict(
                intent="set-fixture-trim",
                fixture=fixture,
                trim=value,
                request_id=f"{fixture}-{value}-{len(owner.mode_commands)}",
            ),
            future,
        )
    )
    return future


class TrimOutput(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = master_fixtures.MasterOutput.asyncSetUp
    asyncTearDown = master_fixtures.MasterOutput.asyncTearDown

    async def trim(self, value, key="h6076"):
        future = enqueue(self.owner, key, value)
        await self.owner.render_step()
        self.assertEqual(future.result()["status"], "acknowledged")
        self.assertFalse(future.result()["physically_confirmed"])

    def assert_capped(self):
        for key, raw in self.owner.authored_brightness.items():
            self.assertEqual(self.owner.output_brightness[key], self.owner.output_level(key, raw))

    async def test_ceiling_after_master_and_auto_restore_without_mutating_authored_scene(self):
        original = deepcopy(self.timeline.to_dict())
        player = self.owner.player
        await self.trim(60)
        self.assertEqual([d.last_brightness for d in self.devices], [60, 60, 40])
        for raw, expected in ((20, 20), (59, 59), (60, 60), (61, 60), (100, 60)):
            await self.owner.lease.set_brightness_dict({"h6076": raw})
            self.assertEqual(self.devices[0].last_brightness, expected)
        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=50, request_id="master"), Future())
        )
        await self.owner.render_step()
        self.assertEqual(self.devices[0].last_brightness, 50)  # min(100 * .5, 60), not 30
        await self.trim(0)
        self.assertEqual(self.devices[0].last_brightness, 0)
        await self.trim(100)
        self.assertEqual(self.devices[0].last_brightness, 50)
        self.assertIs(self.owner.player, player)
        self.assertEqual(self.timeline.to_dict(), original)
        self.assertEqual([d.last_brightness for d in self.devices[1:]], [30, 20])

    async def test_persists_over_time_pause_seek_mode_and_song_with_authoritative_snapshot(self):
        await self.trim(17)
        with patch("roomsync.engine.autopilot.time.perf_counter", return_value=1000000):
            await self.owner.render_step()
        for state, position in (("paused", 2), ("playing", 5), ("playing", 1)):
            self.owner.observe(track(state=state, current_time_s=position))
            await self.owner.render_step()
            self.assert_capped()
        self.owner.pending_mode_commands.append((dict(mode="album-art", request_id="art"), Future()))
        await self.owner.render_step()
        self.owner.observe(track(track_id="next"))
        await self.owner.render_step()
        self.assertEqual(self.owner.fixture_trims, {"h6076": 17})
        self.assert_capped()
        row = collect(self.owner, "s", 1)["lighting"]["fixtures"][0]
        self.assertEqual(row["trim"], 17)
        self.assertEqual(row["trim_semantics"], "session_output_ceiling_after_master")
        restarted = Autopilot(self.controller, _MasterCache(self.timeline), client=Mock())
        self.assertEqual(collect(restarted, "s2", 1)["lighting"]["fixtures"][0]["trim"], 100)

    async def test_active_effect_segmented_output_and_revoked_lease(self):
        self.timeline.cues.append(
            ChoreographyCue(
                time_s=0.5,
                cue_type="effect",
                effect_config=EffectConfig(type="impact", duration=1.0, target_devices=["h6076", "h617a", "zengge"]),
            )
        )
        self.timeline.cues.sort(key=lambda c: c.time_s)
        position = [0.0]
        self.owner.clock.current_time = lambda: position[0]
        await self.trim(23)
        for t in (0.1, 0.49, 0.5, 0.55, 0.65):
            position[0] = t
            await self.owner.render_step()
            self.assert_capped()
        self.assertTrue(self.owner.player._active_effects)
        old = OutputLease(self.owner)
        await self.trim(7)
        self.assertTrue(self.owner.player._active_effects)
        await self.owner.lease.set_device_color_mask("h6076", 20, 30, 40, 3)
        self.assertEqual(self.owner.lease.devices[0].segments[0], (20, 30, 40))
        for t in (0.75, 1.0, 1.5, 2.0):
            position[0] = t
            await self.owner.render_step()
            self.assert_capped()
        result = await old.set_brightness_dict({"h6076": 100})
        self.assertFalse(result[0].success)
        self.assertLessEqual(self.devices[0].last_brightness, 7)

    async def test_color_only_baseline_and_failed_trim_retry(self):
        light = self.owner.lease.devices[0]
        await self.trim(10)
        light.sent_level = None
        light.authored_level = None
        await light.set_color_mask(1, 2, 3, 1)
        self.assertEqual(self.devices[0].last_brightness, 10)
        original = self.devices[0].set_brightness
        self.devices[0].set_brightness = AsyncMock(side_effect=RuntimeError("mock trim failure"))
        await self.trim(0)
        self.assertEqual(collect(self.owner, "s", 1)["lighting"]["fixtures"][0]["trim"], 0)
        self.assertEqual(self.owner.output_brightness["h6076"], 10)
        self.devices[0].set_brightness = original
        light.last_brightness_attempt -= 1
        await self.owner.render_step()
        self.assertEqual(self.devices[0].last_brightness, 0)

    async def test_inflight_frame_finishes_before_trim_and_other_fixtures_receive_no_trim_writes(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.devices[0].set_brightness

        async def blocked(value):
            entered.set()
            await release.wait()
            return await original(value)

        self.devices[0].set_brightness = blocked
        self.owner.clock.current_time = lambda: 0.0
        self.owner.lease.devices[0].sent_level = None
        self.owner.lease.devices[0].last_brightness_attempt -= 1
        rendering = asyncio.create_task(self.owner.render_step())
        await asyncio.wait_for(entered.wait(), 1)
        future = enqueue(self.owner, "h6076", 12)
        self.assertFalse(future.done())
        self.assertEqual(self.owner.fixture_trims, {})
        release.set()
        await rendering
        self.assertFalse(future.done())
        for device in self.devices[1:]:
            device.set_brightness = AsyncMock(wraps=device.set_brightness)
        await self.owner.render_step()
        self.assertTrue(future.done())
        self.assertEqual(self.devices[0].last_brightness, 12)
        for device in self.devices[1:]:
            device.set_brightness.assert_not_awaited()

    async def test_shutdown_hold_is_capped(self):
        await self.trim(3)

        async def wait():
            while not self.owner.closed:
                await asyncio.sleep(0.01)

        self.owner.monitor = wait
        self.owner.artwork_worker = wait
        await self.owner.run(duration=0.06, reporter=Mock())
        self.assertEqual(self.devices[0].last_brightness, 3)

    async def test_embedded_projector_effect_cache_uses_ceiling_after_master(self):
        adapter = ZenggeBleLight.__new__(ZenggeBleLight)
        adapter.name = adapter.short_name = "zengge"
        adapter.device_id = "mock-zengge"
        adapter.transport = "mock"
        adapter._current_brightness = 100
        adapter._device = Mock(
            is_connected=True, set_color=AsyncMock(return_value=0), set_brightness=AsyncMock(return_value=0)
        )
        owner = Autopilot(UnifiedLightingController([adapter]), _MasterCache(None), client=Mock())
        owner.master_brightness = 50
        owner.fixture_trims["zengge"] = 30
        light = owner.lease.devices[0]
        for raw, expected in ((100, 30), (40, 20), (0, 0)):
            light.current_brightness = raw
            await owner.lease.set_colors({"zengge": (12, 34, 56)})
            adapter._device.set_color.assert_awaited_with(12, 34, 56, brightness=expected)
            self.assertEqual(owner.authored_brightness["zengge"], raw)


class TrimPower(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = power_fixtures.Power.asyncSetUp
    asyncTearDown = power_fixtures.Power.asyncTearDown
    enqueue = power_fixtures.Power.enqueue
    choose = power_fixtures.Power.choose
    on = power_fixtures.Power.on

    async def test_off_suppresses_trim_output_and_restores_segments_below_ceiling(self):
        await self.owner.lease.set_device_color_mask("h6076", 20, 30, 40, 3)
        await self.choose("off")
        counts = [len(d.events) for d in self.lights]
        future = enqueue(self.owner, "h6076", 13)
        await self.owner.render_step()
        self.assertTrue(future.done())
        self.assertEqual([len(d.events) for d in self.lights], counts)
        self.owner.pending_mode_commands.append(
            (dict(intent="set-master", master_brightness=50, request_id="dim"), Future())
        )
        await self.owner.render_step()
        await self.on()
        self.assertEqual([d.last_brightness for d in self.lights], [13, 30, 20])
        self.assertTrue(any(e[0] == "mask" for e in self.lights[0].events[counts[0] :]))
        self.assertTrue(all(e[1] <= 13 for e in self.lights[0].events[counts[0] :] if e[0] == "brightness"))


class TrimAPI(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = mode_fixtures.Commands.asyncTearDown
    post = mode_fixtures.Commands.post

    async def asyncSetUp(self):
        await mode_fixtures.Commands.asyncSetUp(self)
        self.owner.controller.devices.append(MockUnifiedLight("Lamp", "SIM", short_name="h6076"))
        self.owner.lease = OutputLease(self.owner)
        self.headers["X-RoomSync-Intent"] = "set-fixture-trim"

    async def test_auth_validation_dedup_conflict_restart_and_snapshot(self):
        request = dict(
            session_id=self.api.session, request_id="trim", intent="set-fixture-trim", fixture="h6076", trim=60
        )
        headers = dict(self.headers, Authorization="Bearer " + self.api.token)
        self.assertEqual((await self.post("/api/v1/fixture-trim", request))[0], 403)
        for value in (-1, 101, True, False, 60.0, "60", None, [], {}):
            self.assertEqual((await self.post("/api/v1/fixture-trim", dict(request, trim=value), headers))[0], 400)
        for extra in ({"fixture": "unknown"}, {"fixture": []}, {"power": "off"}, {"intent": "set-master"}):
            self.assertEqual((await self.post("/api/v1/fixture-trim", dict(request, **extra), headers))[0], 400)
        for change in ({"Origin": "https://evil.example"}, {"Host": "evil.example"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual((await self.post("/api/v1/fixture-trim", request, dict(headers, **change)))[0], 403)
        code, ack = await self.post("/api/v1/fixture-trim", request, headers)
        self.assertEqual(code, 200)
        self.assertEqual(ack["trim"], 60)
        await self.api.publish(self.owner)
        self.assertEqual(json.loads(self.api.body)["lighting"]["fixtures"][0]["trim"], 60)
        epoch = self.owner.epoch
        self.assertEqual((await self.post("/api/v1/fixture-trim", request, headers))[0], 200)
        self.assertEqual(self.owner.epoch, epoch)
        self.assertEqual(
            (await self.post("/api/v1/fixture-trim", dict(request, trim=0), headers))[1]["reason"],
            "request_id_conflict",
        )
        self.assertEqual(
            (await self.post("/api/v1/fixture-trim", dict(request, session_id="old", request_id="old"), headers))[1][
                "reason"
            ],
            "engine_restarted",
        )

    async def test_handler_only_enqueues_and_timeout_never_applies(self):
        self.running = False
        await self.render
        request = dict(
            session_id=self.api.session, request_id="late", intent="set-fixture-trim", fixture="h6076", trim=0
        )
        headers = dict(self.headers, Authorization="Bearer " + self.api.token)
        self.assertEqual((await self.post("/api/v1/fixture-trim", request, headers))[1]["reason"], "engine_timeout")
        self.assertEqual(self.owner.fixture_trims, {})
        await self.owner.render_step()
        self.assertEqual(self.owner.fixture_trims, {})
        future = enqueue(self.owner, "h6076", 20)
        self.assertEqual(self.owner.fixture_trims, {})
        await self.owner.render_step()
        self.assertTrue(future.done())
        self.assertEqual(self.owner.fixture_trims, {"h6076": 20})


# --- test_fixture_connection ---

"""Connection lifecycle uses mocked fixtures, without contacting hardware."""


class Connections(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = Power.asyncSetUp
    asyncTearDown = Power.asyncTearDown
    enqueue = Power.enqueue
    choose = Power.choose
    on = Power.on

    def request(self, connected):
        future = Future()
        self.owner.pending_mode_commands.append(
            (
                dict(
                    intent="set-fixture-connection",
                    fixture="h6076",
                    connected=connected,
                    request_id=f"connection-{len(self.owner.mode_commands)}",
                ),
                future,
            )
        )
        return future

    async def test_disconnect_gates_auto_reconnect_power_and_reconnect_restores_scene(self):
        future = self.request(False)
        await self.settle(future)
        self.assertEqual(future.result()["status"], "acknowledged")
        self.assertFalse(self.lights[0].is_connected)
        self.lights[0].auto_reconnect = True
        self.lights[0].set_color = AsyncMock(wraps=self.lights[0].set_color)
        await self.owner.lease.devices[0].set_color(1, 2, 3)
        await self.choose("off")
        await self.on()
        self.lights[0].set_color.assert_not_awaited()
        player = self.owner.player
        future = self.request(True)
        await self.settle(future)
        await self.owner.render_step()
        self.assertEqual(future.result()["status"], "acknowledged")
        self.assertTrue(self.lights[0].is_connected)
        self.assertNotIn("h6076", self.owner.disconnected_fixtures)
        self.assertEqual(self.owner.power_gate.devices["h6076"]["status"], "completed")
        self.assertIs(player, self.owner.player)

    async def test_strip_only_startup_skips_missing_lamps_until_manual_connect(self):
        await self.controller.disconnect_all()
        floor, strip, projector = self.lights
        connect = floor.connect
        for lamp in (floor, projector):
            lamp.auto_reconnect = True
            lamp.connect = AsyncMock(side_effect=RuntimeError("out of range"))
        await self.owner.connect_fixtures()
        self.assertEqual(self.owner.disconnected_fixtures, {"h6076", "zengge"})
        projector.auto_reconnect = False
        self.owner.api_output.clear()
        results = await self.owner.lease.set_colors({"zengge": (20, 40, 60)})
        self.assertTrue(results and all(result.success for result in results))
        self.assertEqual(self.owner.scene_colors["zengge"], (20, 40, 60))
        self.assertNotIn("zengge", self.owner.api_output)
        self.assertFalse(projector.is_connected)
        for light in self.lights:
            light.events.clear()
        self.owner.lease = OutputLease(self.owner)
        await self.owner.lease.set_brightness_dict(dict(h6076=50, h617a=60, zengge=70))
        await self.choose("off")
        await self.on()
        self.assertIn(("brightness", 60), strip.events)
        for lamp in (floor, projector):
            self.assertEqual(lamp.events, [])
        floor.connect = connect
        future = self.request(True)
        await self.settle(future)
        self.assertEqual(future.result()["status"], "acknowledged")
        self.assertEqual(self.owner.disconnected_fixtures, {"zengge"})

    async def test_failed_connect_stays_gated_and_can_retry(self):
        self.lights[0].connect = AsyncMock(side_effect=RuntimeError("radio unavailable"))
        future = self.request(True)
        await self.settle(future)
        self.assertEqual(future.result()["status"], "rejected")
        self.assertIn("radio unavailable", future.result()["reason"])
        self.assertIn("h6076", self.owner.disconnected_fixtures)
        self.lights[0].connect = AsyncMock(return_value=0)
        future = self.request(True)
        await self.settle(future)
        self.assertEqual(future.result()["status"], "acknowledged")

    async def test_manual_disconnect_supersedes_late_startup_without_cancelling_peers(self):
        await self.controller.disconnect_all()
        floor, strip, projector = self.lights
        started, release = asyncio.Event(), asyncio.Event()
        original = floor.connect

        async def slow_start():
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # A native operation can finish despite a cancellation request.
                await release.wait()
            return await original()

        floor.connect = slow_start
        startup = asyncio.create_task(self.owner.connect_fixtures())
        await asyncio.wait_for(started.wait(), 1)
        future = self.request(False)
        try:
            await asyncio.wait_for(self.owner.render_step(), 1)
            self.assertIn("h6076", self.owner.disconnected_fixtures)
            self.assertFalse(future.done())
        finally:
            release.set()
            await asyncio.wait_for(startup, 1)
        await self.settle(future)
        self.assertEqual(future.result()["status"], "acknowledged")
        self.assertFalse(floor.is_connected)
        self.assertIn("h6076", self.owner.disconnected_fixtures)
        self.assertTrue(strip.is_connected and projector.is_connected)

    async def settle(self, future):
        async def render_until_done():
            while not future.done():
                await self.owner.render_step()
                await asyncio.sleep(0.001)

        await asyncio.wait_for(render_until_done(), 1)

    async def test_slow_connect_does_not_block_power_and_queued_disconnect(self):
        floor, strip, _ = self.lights
        await floor.disconnect()
        release = asyncio.Event()
        connect = floor.connect

        async def blocked():
            await release.wait()
            return await connect()

        floor.connect = blocked
        first = self.request(True)
        try:
            await asyncio.wait_for(self.owner.render_step(), 1)
            self.assertFalse(first.done())
            second = self.request(False)
            await asyncio.wait_for(self.choose("off"), 1)
            self.assertFalse(strip.powered)
            self.assertFalse(second.done())
        finally:
            release.set()
        await self.settle(second)
        self.assertEqual(first.result()["status"], "acknowledged")
        self.assertEqual(second.result()["status"], "acknowledged")
        self.assertFalse(floor.is_connected)

    async def test_no_output_between_queued_connect_and_disconnect(self):
        floor = self.lights[0]
        await floor.disconnect()
        floor.events.clear()
        first, second = self.request(True), self.request(False)
        await self.settle(second)
        self.assertEqual(first.result()["status"], "acknowledged")
        self.assertEqual(second.result()["status"], "acknowledged")
        self.assertFalse(floor.is_connected)
        self.assertEqual(floor.events, [])

    async def test_shutdown_drains_connection_tasks_and_rejects_pending_requests(self):
        floor = self.lights[0]
        await floor.disconnect()
        floor.connect = asyncio.Event().wait
        first, second = self.request(True), self.request(False)
        await asyncio.wait_for(self.owner.render_step(), 1)
        self.owner.closed = True
        await asyncio.wait_for(self.owner.apply_connection_commands(), 1)
        for future in (first, second):
            self.assertEqual(future.result()["reason"], "engine_stopped")
        self.assertFalse(self.owner._connection_tasks)

    async def test_disconnect_waits_for_inflight_output(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.lights[0].set_color_mask

        async def blocked(*args):
            entered.set()
            await release.wait()
            return await original(*args)

        self.lights[0].set_color_mask = blocked
        self.owner.scene_colors.clear()
        self.owner._last_ambient = -float("inf")
        self.owner.selected_mode = "album-art"
        self.owner.mode = "album-art-ambient"
        task = asyncio.create_task(self.owner.render_step())
        await asyncio.wait_for(entered.wait(), 1)
        future = self.request(False)
        self.assertTrue(self.lights[0].is_connected)
        release.set()
        await task
        self.assertFalse(future.done())
        await self.settle(future)
        self.assertFalse(self.lights[0].is_connected)


class ConnectionAPI(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = Commands.asyncSetUp
    asyncTearDown = Commands.asyncTearDown
    post = Commands.post

    async def test_authenticated_connection_and_validation(self):
        light = Light("h6076")
        await light.connect()
        self.owner.controller.devices.append(light)
        self.owner.lease = OutputLease(self.owner)
        self.headers["X-RoomSync-Intent"] = "set-fixture-connection"
        _, capability = await self.post("/api/v1/control-session", {})
        headers = dict(self.headers, Authorization="Bearer " + capability["token"])
        request = dict(
            session_id=capability["session_id"],
            request_id="disconnect",
            intent="set-fixture-connection",
            fixture="h6076",
            connected=False,
        )
        self.assertEqual((await self.post("/api/v1/fixture-connection", request))[0], 403)
        self.assertEqual((await self.post("/api/v1/fixture-connection", dict(request, connected=0), headers))[0], 400)
        self.assertEqual(
            (await self.post("/api/v1/fixture-connection", dict(request, fixture="unknown"), headers))[0], 400
        )
        code, result = await self.post("/api/v1/fixture-connection", request, headers)
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "acknowledged")
        self.assertFalse(light.is_connected)
        self.assertEqual((await self.post("/api/v1/fixture-connection", request, headers))[0], 200)


if __name__ == "__main__":
    unittest.main()
