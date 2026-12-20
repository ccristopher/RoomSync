"""Regression tests for confirmed correctness and privacy fixes ."""

from __future__ import annotations

import asyncio
import io
import json
import queue
import socket
import tempfile
import threading
import time
import unittest
from array import array
from collections import deque
from concurrent.futures import Future
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

from roomsync.audio.auto_generation import AutomaticGeneration
from roomsync.audio.continuity import ProcessAudioPacket, ProcessSource
from roomsync.audio.feature_recorder import SongFeatureProfile
from roomsync.audio.profile_integrity import validate_profile
from roomsync.audio.provisional_playback import ProvisionalCache
from roomsync.audio.rhythm_analyzer import local_checkpoint
from roomsync.desktop.state_api import StateAPI, collect
from roomsync.engine import autopilot as autopilot_module
from roomsync.engine.cache import (
    ShowCache,
    TrackIdentity,
    compatible_timeline,
)
from roomsync.engine.choreography import ChoreographyPlayer, SimulatedClock
from roomsync.engine.effects import EffectConfig
from roomsync.engine.power_control import PowerGate
from roomsync.engine.show_model import ChoreographyCue as Cue
from roomsync.engine.show_model import (
    ChoreographyTimeline,
    load_timeline_json,
)
from roomsync.engine.show_model import DeviceLightingTarget as DeviceColorTarget
from roomsync.hardware.unified import MockUnifiedLight, UnifiedLightingController
from roomsync.maestro.__main__ import main as maestro_cli_main
from roomsync.maestro.analyzer import MusicalScoreAnalyzer
from roomsync.maestro.critic import DressRehearsalCritic


def _synthetic_complete_profile(
    duration_s: float = 12.0,
    dt: float = 0.02,
    *,
    integrity: dict | None = None,
) -> SongFeatureProfile:
    n = int(duration_s / dt)
    times = [round(i * dt, 4) for i in range(n)]
    rms = [0.22 if t < 6.0 else 0.74 for t in times]
    bass = [v * 0.7 for v in rms]
    mid = [v * 0.6 for v in rms]
    high = [v * 0.5 for v in rms]
    return SongFeatureProfile(
        title="Audit Song",
        artist="Audit Artist",
        album="Audit Album",
        track_id="audit-track-1",
        duration_s=duration_s,
        time_step_s=dt,
        times=times,
        rms=rms,
        peak=rms,
        bass=bass,
        mid=mid,
        high=high,
        valid=[True] * n,
        integrity=integrity if integrity is not None else {},
    )


def _valid_verified_show_payload(
    identity: TrackIdentity | None = None,
    *,
    cue_label: str = "intro",
) -> dict:
    ident = identity or TrackIdentity("audit-track-1", "Audit Song", "Audit Artist", "Audit Album", 10000)
    return {
        "title": ident.title,
        "artist": ident.artist,
        "duration_s": ident.duration_ms / 1000.0,
        "version": "8.0",
        "metadata": {
            "track_id": ident.track_id,
            "album": ident.album,
            "diagnostic_partial": False,
            "input_integrity": {
                "full_song_suitable": True,
                "coverage_pct": 100.0,
                "alignment": {"method": "packet QPC + fixed Cider position anchor"},
            },
        },
        "cues": [
            {
                "time_s": 0.0,
                "label": cue_label,
                "devices": {"h6076": {"color": [100, 50, 20], "brightness": 35}},
                "transition_s": 0.0,
            }
        ],
    }


class _StubOwner:
    """Minimal synchronous owner for StateAPI.collect() and command-slot tests."""

    def __init__(self, lights: list[MockUnifiedLight]) -> None:
        self.controller = UnifiedLightingController(lights)
        self.lease = type(
            "Lease",
            (),
            {"devices": [type("Light", (), {"output_key": d.short_name.lower(), "device": d})() for d in lights]},
        )()
        self.track = None
        self.identity = None
        self.player = None
        self.player_signature = None
        self.signature = None
        self.show = None
        self.provisional = None
        self.clock = type("Clock", (), {"current_track": None, "current_time": lambda self: 0.0})()
        self.output_colors = {}
        self.output_brightness = {}
        self.output_segments = {}
        self.hardware = {}
        self.api_output = {}
        self.fixture_errors = {}
        self.fixture_color_locks = {}
        self.fixture_trims = {}
        self.epoch = 1
        self.closed = False
        self.selected_mode = "concert"
        self.master_brightness = 100
        self.chill = False
        self.power_gate = PowerGate(self)
        self.mode_commands = deque(maxlen=32)
        self.pending_mode_commands = deque()
        self.api_metadata_observed = None
        self.mode = "idle"
        self.hardware_failures = 0
        self.api_last_output_error = None
        self.api_last_output_error_detail = None
        self.generation_enabled_at_startup = False
        self.automatic_generation = None
        self.content_session = None
        self.last_error = None

    def virtual_fixture_state(self, device):
        return (240, 120, 40), 77, [(240, 120, 40)] * 7


class TestStateApiCorrectnessAndPrivacy(unittest.TestCase):
    def test_command_retention_evicts_completed_and_preserves_inflight(self) -> None:
        api = StateAPI(0)
        api.REQUEST_LIMIT = 3
        api.thread.start()
        try:
            for idx in range(3):
                done_fut: Future = Future()
                done_fut.set_result({"status": "acknowledged", "request_id": f"done-{idx}"})
                api.requests[f"done-{idx}"] = ({"request_id": f"done-{idx}"}, done_fut)

            # Evicts oldest completed entry when full
            self.assertTrue(api._reserve_request_slot())
            self.assertNotIn("done-0", api.requests)
            self.assertIn("done-1", api.requests)
            self.assertIn("done-2", api.requests)

            # Never evicts pending (in-flight) commands
            api.requests.clear()
            for idx in range(3):
                api.requests[f"pending-{idx}"] = ({"request_id": f"pending-{idx}"}, Future())
            self.assertFalse(api._reserve_request_slot())
            self.assertEqual(len(api.requests), 3)
        finally:
            api.close()

    def test_state_api_accepts_commands_past_request_limit_via_http(self) -> None:
        light = MockUnifiedLight("H6076", "LAN")
        owner = _StubOwner([light])
        api = StateAPI(0)
        api.REQUEST_LIMIT = 2

        loop = asyncio.new_event_loop()
        loop_ready = threading.Event()
        stop_loop = threading.Event()

        def run_loop() -> None:
            asyncio.set_event_loop(loop)

            async def drain() -> None:
                await api.publish(owner)
                loop_ready.set()
                while not stop_loop.is_set():
                    while owner.pending_mode_commands:
                        req, fut = owner.pending_mode_commands.popleft()
                        if not fut.done():
                            fut.set_result({"status": "acknowledged", "request_id": req["request_id"], "reason": None})
                    await asyncio.sleep(0.005)

            loop.run_until_complete(drain())
            loop.close()

        worker = threading.Thread(target=run_loop, daemon=True)
        worker.start()
        api.thread.start()
        try:
            self.assertTrue(loop_ready.wait(2.0))
            port = api.server.server_port
            origin = f"http://127.0.0.1:{port}"
            boot_req = Request(
                f"{origin}/api/v1/control-session",
                data=b"{}",
                method="POST",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": origin,
                    "Content-Type": "application/json",
                    "X-RoomSync-Intent": "select-mode",
                },
            )
            with urlopen(boot_req, timeout=3) as resp:
                cap = json.loads(resp.read().decode("utf-8"))

            for idx in range(5):
                req_id = f"req-{idx}"
                cmd_req = Request(
                    f"{origin}/api/v1/mode",
                    data=json.dumps(
                        {
                            "session_id": cap["session_id"],
                            "request_id": req_id,
                            "intent": "select-mode",
                            "mode": "concert",
                        }
                    ).encode("utf-8"),
                    method="POST",
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Origin": origin,
                        "Content-Type": "application/json",
                        "X-RoomSync-Intent": "select-mode",
                        "Authorization": f"Bearer {cap['token']}",
                    },
                )
                with urlopen(cmd_req, timeout=3) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["status"], "acknowledged")
                self.assertEqual(body["request_id"], req_id)
            self.assertLessEqual(len(api.requests), api.REQUEST_LIMIT)
        finally:
            stop_loop.set()
            worker.join(2.0)
            api.close()

    def test_virtual_lights_never_spoof_physical_connection_and_redact_generation_paths(self) -> None:
        light = MockUnifiedLight("H6076", "LAN")
        light._connected = False
        owner = _StubOwner([light])
        owner.automatic_generation = type(
            "Gen",
            (),
            {
                "enabled": True,
                "status": lambda self: {
                    "state": "prearmed",
                    "last_outcome": {
                        "identity": {"track_id": "t1"},
                        "reason": "ok",
                        "published_path": r"C:\Users\private\RoomSync\show.json",
                        "evidence_path": r"C:\Users\private\RoomSync\outcome.json",
                    },
                    "last_track_outcome": {
                        "identity": {"track_id": "t1"},
                        "reason": "ok",
                        "published_path": r"C:\Users\private\RoomSync\show.json",
                        "evidence_path": r"C:\Users\private\RoomSync\outcome.json",
                    },
                },
            },
        )()

        snap = collect(owner, "sess-1", 1, dev_virtual_lights=True)
        fx = snap["lighting"]["fixtures"][0]
        self.assertIs(fx["connected"], False)
        self.assertIs(fx["virtual_preview"], True)
        self.assertIsNone(fx["color"])
        self.assertIsNone(fx["brightness"])
        self.assertEqual(fx["virtual_color"], (240, 120, 40))
        self.assertEqual(fx["virtual_brightness"], 77)

        for key in ("last_outcome", "last_track_outcome"):
            outcome = snap["generation"]["status"][key]
            self.assertNotIn("evidence_path", outcome)
            self.assertNotIn("published_path", outcome)
            self.assertIs(outcome["published"], True)
            self.assertEqual(outcome["reason"], "ok")

    def test_simulator_launch_selects_free_port_uses_strict_port_and_verifies_app_url(self) -> None:
        api = StateAPI(0)
        api.thread.start()
        busy_sock = socket.socket()
        busy_sock.bind(("127.0.0.1", 0))
        busy_sock.listen(1)
        busy_port = busy_sock.getsockname()[1]
        api._dev_sim_port = busy_port

        sim_servers: list[HTTPServer] = []
        captured_cmd: list[str] = []

        class FakeProc:
            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

        def fake_popen(cmd, **kwargs):
            captured_cmd.extend(cmd)
            chosen_port = int(cmd[cmd.index("--port") + 1])
            app_url = cmd[cmd.index("--app-url") + 1]

            class SimHandler(BaseHTTPRequestHandler):
                def do_GET(self):
                    body = json.dumps({"live_room": {}, "app_url": app_url}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args):
                    pass

            srv = HTTPServer(("127.0.0.1", chosen_port), SimHandler)
            sim_servers.append(srv)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            return FakeProc()

        try:
            with patch("roomsync.desktop.state_api.subprocess.Popen", side_effect=fake_popen):
                url = api.ensure_dev_simulator_open(open_browser=False)
            self.assertIn("--strict-port", captured_cmd)
            chosen_port = int(captured_cmd[captured_cmd.index("--port") + 1])
            self.assertNotEqual(chosen_port, busy_port)
            self.assertEqual(url, f"http://127.0.0.1:{chosen_port}/")

            # A server reporting a different app_url is not treated as our simulator
            with patch.object(api.server, "server_port", api.server.server_port + 1):
                self.assertFalse(api._simulator_reachable(chosen_port))
        finally:
            for srv in sim_servers:
                srv.shutdown()
                srv.server_close()
            busy_sock.close()
            api.close()


class TestChoreographySeekFadeContinuity(unittest.TestCase):
    def test_seek_past_intervening_accent_preserves_ongoing_base_fade(self) -> None:
        timeline = ChoreographyTimeline(
            title="Seek Fade Test",
            artist="Audit",
            duration_s=15.0,
            cues=[
                Cue(
                    time_s=0.0,
                    label="fade_start",
                    devices={"h6076": DeviceColorTarget(color=(0, 0, 0), brightness=100)},
                    transition_s=0.0,
                    easing="instant",
                ),
                Cue(
                    time_s=0.0,
                    label="ten_second_fade",
                    devices={"h6076": DeviceColorTarget(color=(100, 0, 0), brightness=100)},
                    transition_s=10.0,
                    easing="linear",
                ),
                Cue(
                    time_s=2.0,
                    label="mid_accent",
                    cue_type="effect",
                    devices={"h6076": DeviceColorTarget(color=(255, 255, 255), brightness=100)},
                    effect_config=EffectConfig(
                        type="impact",
                        duration=0.4,
                        color=(255, 255, 255),
                        target_devices=["h6076"],
                    ),
                ),
            ],
        )

        async def _run() -> tuple[tuple[int, int, int], bool]:
            light = MockUnifiedLight("H6076", "LAN", sim_latency_ms=0.0)
            ctrl = UnifiedLightingController([light])
            await ctrl.connect_all()
            clock = SimulatedClock(0.0)
            player = ChoreographyPlayer(timeline, ctrl, clock=clock)
            player._running = True

            # Seek directly to 5.0s (past the 2.0s overlay accent while the 0..10s fade is active)
            clock.set_time(5.0)
            await player.step()
            self.assertTrue(player.telemetry.is_transitioning)
            self.assertFalse(player.telemetry.is_effect_active)

            # Advance to completion of the 10.0s fade
            for t in (6.0, 8.0, 10.0, 10.5):
                clock.set_time(t)
                await player.step()
            return light.last_color, player.telemetry.is_effect_active

        final_color, effect_active = asyncio.run(_run())
        self.assertEqual(final_color[0], 100)
        self.assertFalse(effect_active)


class TestMaestroCliAndCriticHonesty(unittest.TestCase):
    def test_maestro_cli_exports_timeline_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            feat_path = Path(tmp) / "synthetic_features.json"
            out_path = Path(tmp) / "out" / "maestro_show.json"
            _synthetic_complete_profile(duration_s=18.0).save_json(str(feat_path))

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = maestro_cli_main(["--profile", str(feat_path), "--output", str(out_path)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_path.is_file())
            loaded = load_timeline_json(out_path)
            self.assertGreater(len(loaded.cues), 0)

            output = buf.getvalue()
            self.assertIn("Maestro", output)

    def test_critic_reports_none_when_beat_alignment_is_unmeasured(self) -> None:
        timeline = ChoreographyTimeline(
            title="No Beat Grid",
            artist="Audit",
            duration_s=10.0,
            cues=[
                Cue(
                    time_s=0.0,
                    label="intro",
                    cue_type="scene_transition",
                    devices={"h6076": DeviceColorTarget(color=(200, 100, 50), brightness=40)},
                    transition_s=0.5,
                ),
                Cue(
                    time_s=5.0,
                    label="drop",
                    cue_type="scene_drop",
                    devices={"h6076": DeviceColorTarget(color=(40, 140, 240), brightness=90)},
                    transition_s=0.2,
                ),
            ],
        )
        critic = DressRehearsalCritic()

        # Case 1: No musical score / beat grid provided
        sc_no_grid = critic.evaluate(timeline, score=None, plan=None)
        self.assertIsNone(sc_no_grid.musical_alignment_score)
        self.assertIsNone(sc_no_grid.metrics["beat_alignment_pct"])
        self.assertEqual(sc_no_grid.metrics["beat_alignment_cues_checked"], 0)
        self.assertIsNone(sc_no_grid.to_dict()["axes"]["musical_alignment"])
        self.assertGreater(sc_no_grid.overall_score, 0.0)
        self.assertLessEqual(sc_no_grid.overall_score, 100.0)

        # Case 2: Beat grid present, but zero eligible major cues to measure
        minor_timeline = ChoreographyTimeline(
            title="No Major Cues",
            artist="Audit",
            duration_s=10.0,
            cues=[
                Cue(
                    time_s=0.0,
                    label="hold",
                    cue_type="hold",
                    devices={"h6076": DeviceColorTarget(color=(120, 80, 40), brightness=40)},
                )
            ],
        )
        dummy_score = MusicalScoreAnalyzer().analyze(_synthetic_complete_profile(duration_s=10.0))
        sc_zero_checked = critic.evaluate(minor_timeline, score=dummy_score, plan=None)
        self.assertIsNone(sc_zero_checked.musical_alignment_score)
        self.assertIsNone(sc_zero_checked.metrics["beat_alignment_pct"])
        self.assertEqual(sc_zero_checked.metrics["beat_alignment_cues_checked"], 0)


class TestVerifiedCacheProvenanceAndAliases(unittest.TestCase):
    def test_synthetic_profile_without_provenance_is_rejected_from_verified_cache(self) -> None:
        profile = _synthetic_complete_profile(duration_s=12.0, integrity={})
        report = validate_profile(profile)
        self.assertTrue(report.is_valid)
        self.assertFalse(report.full_song_suitable)

        # Even if full_song_suitable is manually flipped True, missing alignment.method fails
        spoofed = _valid_verified_show_payload()
        spoofed["metadata"]["input_integrity"]["alignment"] = {}
        self.assertFalse(compatible_timeline(spoofed))

    def test_exact_recording_identity_takes_precedence_over_duration_alias(self) -> None:
        exact_id = TrackIdentity("track-42", "Signal", "RoomSync", "Demo EP", 180000)
        alias_id = TrackIdentity("track-42", "Signal", "RoomSync", "Demo EP", 180048)
        with tempfile.TemporaryDirectory() as tmp:
            cache = ShowCache(tmp)
            self.assertTrue(
                cache._store_existing(_valid_verified_show_payload(exact_id, cue_label="exact_entry"), "exact.json")
            )
            hit = cache.get(exact_id)
            self.assertIsNotNone(hit)
            self.assertEqual(hit.cues[0].label, "exact_entry")

            # Remove exact file -> falls back to alias entry
            (Path(tmp) / f"{exact_id.key}.json").unlink()
            self.assertTrue(
                cache._store_existing(_valid_verified_show_payload(alias_id, cue_label="alias_entry"), "alias.json")
            )
            fallback = cache.get(exact_id)
            self.assertIsNotNone(fallback)
            self.assertEqual(fallback.cues[0].label, "alias_entry")


class TestAudioCapturePrivacyAndOfflineSafety(unittest.TestCase):
    def test_disabling_generation_stops_audio_capture_and_opt_in_evidence_writes_nothing(self) -> None:
        capture_starts = 0
        capture_stops = 0
        events_stops = 0

        class FakeCapture:
            def __init__(self, root: int) -> None:
                self.items: queue.Queue = queue.Queue()
                self.failure = None
                self._stop = threading.Event()
                self._thread = threading.Thread(target=self._produce, daemon=True)

            def _produce(self) -> None:
                src = ProcessSource("audit-test", 10, 1234)
                qpc = 100_000_000
                while not self._stop.is_set():
                    pkt = ProcessAudioPacket(
                        array("f", [0.0] * 480),
                        src,
                        qpc,
                        0,
                        0,
                        time.perf_counter(),
                    )
                    self.items.put(pkt)
                    qpc += 100_000
                    time.sleep(0.01)

            def start(self) -> None:
                nonlocal capture_starts
                capture_starts += 1
                self._thread.start()

            def stop(self) -> bool:
                nonlocal capture_stops
                capture_stops += 1
                self._stop.set()
                self._thread.join(2.0)
                return not self._thread.is_alive()

            def evidence(self) -> dict:
                return {}

        class FakeEvents:
            def __init__(self) -> None:
                self.items: queue.Queue = queue.Queue()
                self.failure = None

            def start(self) -> None:
                pass

            def stop(self) -> bool:
                nonlocal events_stops
                events_stops += 1
                return True

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "approximate-v1"
            gen = AutomaticGeneration(
                ProvisionalCache(cache_dir),
                evidence_dir=None,
                capture_factory=FakeCapture,
                events_factory=FakeEvents,
                root_selector=lambda: 1234,
                domain_check=lambda: None,
            )
            gen.start()
            try:
                deadline = time.perf_counter() + 2.0
                while not gen.ready and time.perf_counter() < deadline:
                    time.sleep(0.01)
                self.assertTrue(gen.ready)
                self.assertEqual(capture_starts, 1)

                # Disabling generation with no active playback sync must stop capture cleanly
                gen.set_enabled(False)
                deadline = time.perf_counter() + 2.0
                while gen.state != "idle" and time.perf_counter() < deadline:
                    time.sleep(0.01)
                self.assertEqual(gen.state, "idle")
                self.assertFalse(gen.ready)
                self.assertEqual(capture_stops, 1)
                self.assertEqual(events_stops, 1)

                # Playback sync alone resumes capture for subscribers without enabling generation
                gen.set_playback_needed(True)
                deadline = time.perf_counter() + 2.0
                while not gen.ready and time.perf_counter() < deadline:
                    time.sleep(0.01)
                self.assertTrue(gen.ready)
                self.assertEqual(capture_starts, 2)

                sub = gen.capture_subscription()
                sub.start()
                try:
                    pkt = sub.items.get(timeout=1.5)
                    self.assertIsInstance(pkt, ProcessAudioPacket)
                finally:
                    sub.stop()

                gen.set_playback_needed(False)
                deadline = time.perf_counter() + 2.0
                while gen.state != "idle" and time.perf_counter() < deadline:
                    time.sleep(0.01)
                self.assertEqual(gen.state, "idle")
                self.assertEqual(capture_stops, 2)
            finally:
                self.assertTrue(gen.stop())

            # Evidence dir is opt-in: nothing written to provisional dir or report folders
            self.assertFalse(cache_dir.exists())

    def test_autopilot_cli_defaults_evidence_dir_to_none(self) -> None:
        captured: dict[str, object] = {}

        def fake_run(coro):
            captured["args"] = coro.cr_frame.f_locals["args"]
            coro.close()

        with (
            patch("sys.argv", ["autopilot", "--dry-run"]),
            patch("roomsync.engine.autopilot.asyncio.run", side_effect=fake_run),
        ):
            autopilot_module.main()
        args = captured["args"]
        self.assertIsNone(args.generation_evidence_dir)
        self.assertIsNone(args.evidence_output)

    def test_local_checkpoint_refuses_implicit_network_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing_checkpoint.ckpt"
            with self.assertRaisesRegex(RuntimeError, "existing_beat_this_checkpoint_required_no_download"):
                local_checkpoint(str(missing))

    def test_load_timeline_json_missing_path_raises_file_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does_not_exist.json"
            with self.assertRaises(FileNotFoundError):
                load_timeline_json(missing)


if __name__ == "__main__":
    unittest.main()
