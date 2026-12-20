"""Cached observations and a narrowly scoped, engine-owned control intent API."""

import asyncio
import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import webbrowser
from concurrent.futures import Future, TimeoutError
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from roomsync.engine.score_preview import ScorePreviewCache


def _resolve_default_static_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "_ui"


DEFAULT_STATIC_DIR = _resolve_default_static_dir()
_STATIC_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".json": "application/json",
    ".txt": "text/plain; charset=utf-8",
}


def collect(owner, session, revision, preview_cache=None, *, dev_virtual_lights=False):
    """Called synchronously on the engine loop; no awaits or I/O."""
    now = time.perf_counter()
    track = owner.track
    identity = owner.identity
    player = owner.player
    current = player is not None and owner.player_signature == owner.signature
    timeline = player.timeline if current else owner.show
    if timeline is None and owner.provisional:
        # Selection may precede creation of the player. Do not construct a player.
        timeline_data = owner.provisional.get("timeline", {})
    else:
        timeline_data = (
            dict(
                version=timeline.version,
                sections=[s.to_dict() for s in timeline.sections[:513]],
                cues=[c.to_dict() for c in timeline.cues[:2049]],
            )
            if timeline
            else {}
        )
    clock = player.clock if current else owner.clock
    valid = track is not None and owner.clock.current_track is not None
    fixtures = []
    for device in owner.controller.devices:
        key = next(
            (k for k in ("h6076", "h617a", "zengge") if owner.controller.match_device(device, k)), device.short_name
        )
        err_map = getattr(owner, "fixture_errors", None)
        err_info = err_map.get(key) if isinstance(err_map, dict) else None
        color = owner.output_colors.get(key)
        if getattr(device, "preview_segments", False):
            segments = [rgb for rgb in owner.output_segments.get(key, ()) if rgb is not None]
            if segments:
                color = tuple(round(sum(channel) / len(segments)) for channel in zip(*segments))
        v_col, v_bri, v_segs = (
            owner.virtual_fixture_state(device) if hasattr(owner, "virtual_fixture_state") else (None, None, None)
        )
        is_connected = getattr(device, "is_connected", None)
        brightness = owner.output_brightness.get(key)
        seg_colors = (
            list(owner.output_segments.get(key, [None] * (15 if key == "h617a" else 7)))
            if key == "h6076" or (key == "h617a" and getattr(device, "segment_control_enabled", False))
            else None
        )
        fixtures.append(
            dict(
                id=key,
                name=device.name,
                connected=is_connected,
                virtual_preview=bool(dev_virtual_lights and not is_connected),
                connection_supported=not getattr(device, "double_send", False),
                startup_result=owner.hardware.get(device.name),
                last_command=owner.api_output.get(key),
                error_count=err_info["count"] if err_info else 0,
                last_error=err_info["last_error"] if err_info else None,
                color=color,
                brightness=brightness,
                segment_colors=seg_colors,
                virtual_color=v_col,
                virtual_brightness=v_bri,
                virtual_segment_colors=v_segs,
                color_lock=owner.fixture_color_locks.get(key),
                color_lock_supported=not getattr(device, "double_send", False),
                trim=owner.fixture_trims.get(key, 100),
                trim_semantics="session_output_ceiling_after_master",
                color_scope="partial_or_representative"
                if (key == "h6076" or (key == "h617a" and getattr(device, "segment_control_enabled", False)))
                else "whole_fixture",
                semantics="last_successfully_returned_command",
                physically_measured=False,
            )
        )
    sections = timeline_data.get("sections", [])
    cues = timeline_data.get("cues", [])
    duration = track.duration_ms / 1000 if track and track.duration_ms is not None else None
    cache = preview_cache or ScorePreviewCache()
    preview = cache.get(
        timeline, duration, (owner.provisional or {}).get("fingerprint") if owner.show is None else None
    )
    bpm = cache.get_bpm(timeline if timeline is not None else owner.provisional)
    generation = owner.automatic_generation.status() if owner.automatic_generation else None
    if generation:
        generation = dict(generation)
        for key in ("last_outcome", "last_track_outcome"):
            if generation.get(key):
                outcome = generation[key]
                generation[key] = dict(
                    identity=outcome.get("identity"),
                    reason=outcome.get("reason"),
                    published=bool(outcome.get("published_path")),
                )
    library = getattr(getattr(owner, "client", None), "library_status", None)
    return dict(
        schema_version=1,
        cider_library=library if isinstance(library, str) else None,
        session=dict(
            id=session,
            pid=os.getpid(),
            revision=revision,
            observed_monotonic_s=now,
            observed_unix_s=time.time(),
            epoch=owner.epoch,
            shutdown=owner.closed,
        ),
        control=dict(
            selected_mode=owner.selected_mode,
            master_brightness=owner.master_brightness,
            chill=owner.chill,
            power=owner.power_gate.snapshot(),
            master_semantics="accepted_output_multiplier_not_physical_confirmation",
            commands=list(owner.mode_commands),
        ),
        playback=dict(
            identity=asdict(identity) if identity else None,
            title=track.title if track else None,
            artist=track.artist if track else None,
            artwork_url=track.formatted_artwork_url() if track else None,
            animated_artwork_url=(
                getattr(owner, "animated_artwork_url", None)
                if track and track.title and track.state not in ("idle", "stopped")
                else None
            ),
            state=track.state if track else "unavailable",
            duration_s=duration,
            position_s=clock.current_time() if valid else None,
            position_anchor_monotonic_s=now if valid else None,
            metadata_observed_monotonic_s=owner.api_metadata_observed,
            clock_source=("content" if current and clock is not owner.clock else "cider") if valid else None,
        ),
        show=dict(
            selected="verified" if owner.show else "provisional" if owner.provisional else None,
            identity=asdict(identity) if identity and timeline_data else None,
            revision=timeline_data.get("version"),
            active=current and owner.mode in ("cached-concert", "provisional-startup", "provisional-concert"),
            bpm=bpm,
            score_preview=preview,
            sections=sections[:512],
            events=[
                {k: c.get(k) for k in ("time_s", "label", "section", "cue_type", "target_hit_time_s")}
                for c in cues[:2048]
            ],
            truncated=len(sections) > 512 or len(cues) > 2048,
        ),
        lighting=dict(
            mode=owner.mode,
            fixtures=fixtures,
            failures=owner.hardware_failures,
            last_output_error=owner.api_last_output_error,
            last_output_error_detail=owner.api_last_output_error_detail,
        ),
        generation=dict(
            enabled_at_startup=owner.generation_enabled_at_startup,
            enabled=bool(owner.automatic_generation and owner.automatic_generation.enabled),
            controllable=owner.automatic_generation is not None,
            status=generation,
        ),
        synchronization=dict(
            content_active=bool(owner.content_session and owner.content_session.active),
            reason=owner.content_session.reason if owner.content_session else None,
            lock=owner.content_session.report.get("lock") if owner.content_session else None,
            physical_alignment="unverified",
        ),
        dev=dict(virtual_lights=bool(dev_virtual_lights)),
        error=owner.last_error,
    )


class StateAPI:
    REQUEST_LIMIT = 4096

    def __init__(self, port, static_dir=None):
        self.session = uuid.uuid4().hex
        self.revision = 0
        self.body = b'{"status":"starting"}'
        self.error = None
        self.token = secrets.token_urlsafe(32)
        self.loop = None
        self.owner = None
        self.requests = {}
        self.score_preview = ScorePreviewCache()
        self._dev_sim_lock = threading.Lock()
        self._dev_sim_proc = None
        self._dev_sim_port = 8766
        self.dev_virtual_lights = False
        if static_dir is None:
            self.static_dir = DEFAULT_STATIC_DIR.resolve() if DEFAULT_STATIC_DIR.is_dir() else None
        elif static_dir:
            candidate_dir = Path(static_dir)
            self.static_dir = candidate_dir.resolve() if candidate_dir.is_dir() else None
        else:
            self.static_dir = None
        api = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                self.request.settimeout(1)
                super().setup()

            def do_GET(self):
                if not self.local_host():
                    self.send_error(403)
                    return
                path = urlsplit(self.path).path
                if path == "/api/v1/state" and self.path == "/api/v1/state":
                    body = api.body
                    self.send_response(503 if api.error else 200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if api.static_dir is not None and not path.startswith("/api/"):
                    rel = "index.html" if path in ("", "/", "/index.html") else unquote(path.lstrip("/"))
                    try:
                        candidate = (api.static_dir / rel).resolve()
                    except (OSError, ValueError):
                        self.send_error(404)
                        return
                    if not candidate.is_relative_to(api.static_dir) or not candidate.is_file():
                        self.send_error(404)
                        return
                    data = candidate.read_bytes()
                    suffix = candidate.suffix.lower()
                    mime = _STATIC_MIME_TYPES.get(suffix, "application/octet-stream")
                    cache_control = "no-store" if suffix == ".html" else "public, max-age=3600"
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", cache_control)
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_error(404)

            def local_host(self):
                return self.headers.get("Host") in api.hosts

            def respond(self, code, value):
                body = json.dumps(value).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                if self.path not in (
                    "/api/v1/control-session",
                    "/api/v1/mode",
                    "/api/v1/master",
                    "/api/v1/power",
                    "/api/v1/fixture-trim",
                    "/api/v1/fixture-color",
                    "/api/v1/chill",
                    "/api/v1/autopilot",
                    "/api/v1/fixture-connection",
                    "/api/v1/dev/simulator",
                    "/api/v1/dev/virtual-lights",
                ):
                    self.send_error(404)
                    return
                # No CORS. Exact origins, Host checks and a non-simple header
                # prevent cross-site requests and DNS rebinding, including bootstrap.
                if (
                    not self.local_host()
                    or self.headers.get("Origin") not in api.origins
                    or self.headers.get("X-RoomSync-Intent")
                    not in (
                        "select-mode",
                        "set-master",
                        "set-power",
                        "set-fixture-trim",
                        "set-fixture-color",
                        "set-chill",
                        "set-autopilot",
                        "set-fixture-connection",
                        "open-simulator",
                        "set-dev-virtual-lights",
                    )
                    or self.headers.get("Content-Type") != "application/json"
                    or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin")
                ):
                    self.respond(403, dict(status="rejected", reason="untrusted_request"))
                    return
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 1024 or self.headers.get("Transfer-Encoding"):
                        raise ValueError()
                    request = json.loads(self.rfile.read(size))
                    if not isinstance(request, dict):
                        raise ValueError()
                except (ValueError, OSError):
                    self.respond(400, dict(status="rejected", reason="invalid_request"))
                    return
                if self.path == "/api/v1/control-session":
                    self.respond(200, dict(session_id=api.session, token=api.token))
                    return
                if not hmac.compare_digest(
                    self.headers.get("Authorization", "").encode("utf-8"), ("Bearer " + api.token).encode("utf-8")
                ):
                    self.respond(403, dict(status="rejected", reason="unauthorized"))
                    return
                request_id = request.get("request_id")
                if self.path == "/api/v1/dev/simulator":
                    if (
                        set(request) != {"session_id", "request_id", "intent"}
                        or not isinstance(request_id, str)
                        or not 1 <= len(request_id) <= 80
                        or request.get("intent") != "open-simulator"
                        or self.headers.get("X-RoomSync-Intent") != "open-simulator"
                    ):
                        self.respond(400, dict(status="rejected", request_id=request_id, reason="invalid_intent"))
                        return
                    if request.get("session_id") != api.session:
                        self.respond(409, dict(status="rejected", request_id=request_id, reason="engine_restarted"))
                        return
                    try:
                        url = api.ensure_dev_simulator_open()
                        self.respond(200, dict(status="acknowledged", request_id=request_id, url=url))
                    except Exception as exc:
                        self.respond(
                            500,
                            dict(
                                status="rejected",
                                request_id=request_id,
                                reason=f"simulator_launch_failed:{type(exc).__name__}",
                            ),
                        )
                    return
                if self.path == "/api/v1/dev/virtual-lights":
                    if (
                        set(request) != {"session_id", "request_id", "intent", "enabled"}
                        or not isinstance(request_id, str)
                        or not 1 <= len(request_id) <= 80
                        or request.get("intent") != "set-dev-virtual-lights"
                        or self.headers.get("X-RoomSync-Intent") != "set-dev-virtual-lights"
                        or type(request.get("enabled")) is not bool
                    ):
                        self.respond(400, dict(status="rejected", request_id=request_id, reason="invalid_intent"))
                        return
                    if request.get("session_id") != api.session:
                        self.respond(409, dict(status="rejected", request_id=request_id, reason="engine_restarted"))
                        return
                    api.dev_virtual_lights = request["enabled"]
                    self.respond(
                        200, dict(status="acknowledged", request_id=request_id, enabled=api.dev_virtual_lights)
                    )
                    return
                connection = self.path == "/api/v1/fixture-connection"
                chill = self.path == "/api/v1/chill"
                autopilot = self.path == "/api/v1/autopilot"
                master = self.path == "/api/v1/master"
                power = self.path == "/api/v1/power"
                color = self.path == "/api/v1/fixture-color"
                trim = self.path == "/api/v1/fixture-trim"
                intent = (
                    "set-fixture-connection"
                    if connection
                    else "set-autopilot"
                    if autopilot
                    else "set-chill"
                    if chill
                    else "set-fixture-color"
                    if color
                    else "set-fixture-trim"
                    if trim
                    else "set-power"
                    if power
                    else "set-master"
                    if master
                    else "select-mode"
                )
                field = (
                    "connected"
                    if connection
                    else "autopilot"
                    if autopilot
                    else "chill"
                    if chill
                    else "color_lock"
                    if color
                    else "trim"
                    if trim
                    else "power"
                    if power
                    else "master_brightness"
                    if master
                    else "mode"
                )
                valid_value = (
                    type(request.get(field)) is bool
                    if chill or autopilot or connection
                    else request.get(field) in ("on", "off")
                    if power
                    else (type(request.get(field)) is int and 0 <= request[field] <= 100)
                    if master or trim
                    else request.get(field) in ("album-art", "concert")
                )
                if color:
                    rgb = request.get("color_lock")
                    valid_value = rgb is None or (
                        isinstance(rgb, list) and len(rgb) == 3 and all(type(v) is int and 0 <= v <= 255 for v in rgb)
                    )
                    valid_value &= type(request.get("reset_trim", False)) is bool
                    valid_value &= not request.get("reset_trim", False) or rgb is None
                fields = {"session_id", "request_id", "intent", field} | (
                    {"fixture"} if trim or color or connection else set()
                )
                if color and "reset_trim" in request:
                    fields.add("reset_trim")
                valid_fixture = not (trim or color or connection) or (
                    api.owner is not None
                    and isinstance(request.get("fixture"), str)
                    and any(d.output_key == request["fixture"] for d in api.owner.lease.devices)
                )
                if (
                    set(request) != fields
                    or not valid_fixture
                    or not isinstance(request_id, str)
                    or not 1 <= len(request_id) <= 80
                    or request.get("intent") != intent
                    or self.headers.get("X-RoomSync-Intent") != intent
                    or not valid_value
                ):
                    self.respond(400, dict(status="rejected", request_id=request_id, reason="invalid_intent"))
                    return
                if request.get("session_id") != api.session:
                    self.respond(409, dict(status="rejected", request_id=request_id, reason="engine_restarted"))
                    return
                future = Future()

                def enqueue():
                    if future.cancelled():
                        return
                    if not api.owner or api.owner.closed:
                        future.set_result(dict(status="rejected", request_id=request_id, reason="engine_stopped"))
                    elif request_id in api.requests:
                        prior, result = api.requests[request_id]
                        if prior != request:
                            future.set_result(
                                dict(status="rejected", request_id=request_id, reason="request_id_conflict")
                            )
                        elif result.cancelled():
                            future.set_result(dict(status="rejected", request_id=request_id, reason="request_expired"))
                        else:
                            result.add_done_callback(
                                lambda f: (
                                    future.set_result(f.result())
                                    if not future.cancelled() and not f.cancelled()
                                    else None
                                )
                            )
                    elif not api._reserve_request_slot():
                        future.set_result(
                            dict(status="rejected", request_id=request_id, reason="too_many_pending_commands")
                        )
                    elif not future.cancelled():
                        api.requests[request_id] = (request, future)
                        api.owner.pending_mode_commands.append((request, future))

                if not api.loop or api.loop.is_closed():
                    self.respond(503, dict(status="rejected", request_id=request_id, reason="engine_unavailable"))
                    return
                api.loop.call_soon_threadsafe(enqueue)
                try:
                    result = future.result(timeout=0.75)
                except TimeoutError:
                    cancelled = future.cancel()
                    self.respond(
                        503 if cancelled else 202,
                        dict(
                            status="rejected" if cancelled else "pending",
                            request_id=request_id,
                            reason="engine_timeout",
                        ),
                    )
                    return
                self.respond(200 if result["status"] == "acknowledged" else 409, result)

            def log_message(self, *args):
                pass

        class LocalServer(ThreadingHTTPServer):
            allow_reuse_address = False
            daemon_threads = True

            def server_bind(self):
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                super().server_bind()

        self.server = LocalServer(("127.0.0.1", port), Handler)
        self.origins = {
            f"http://{host}:{p}"
            for host in ("127.0.0.1", "localhost")
            for p in (5173, 4173, 5180, self.server.server_port)
        }
        self.hosts = {origin.removeprefix("http://") for origin in self.origins}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def _reserve_request_slot(self):
        """Keep recent idempotency receipts and never evict in-flight commands."""
        if len(self.requests) < self.REQUEST_LIMIT:
            return True
        oldest = next((key for key, (_, result) in self.requests.items() if result.done()), None)
        if oldest is None:
            return False
        del self.requests[oldest]
        return True

    async def publish(self, owner):
        self.loop = asyncio.get_running_loop()
        self.owner = owner
        self.revision += 1
        snapshot = collect(
            owner, self.session, self.revision, self.score_preview, dev_virtual_lights=self.dev_virtual_lights
        )
        body = await asyncio.to_thread(json.dumps, snapshot, allow_nan=False, separators=(",", ":"))
        if len(body) > 2 * 1024 * 1024:
            raise ValueError("Snapshot exceeds byte limit")
        self.body = body.encode("utf-8")
        self.error = None

    async def observe(self, owner):
        while not owner.closed:
            try:
                await self.publish(owner)
            except Exception as exc:
                self.error = type(exc).__name__
            # Keep observations responsive (~30 Hz for smooth virtual room mirroring)
            # without coupling publication to rendering or device writes.
            await asyncio.sleep(0.033)

    def _simulator_reachable(self, port: int) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=0.4) as resp:
                state = json.load(resp)
                return (
                    resp.status == 200
                    and "live_room" in state
                    and state.get("app_url") == f"http://127.0.0.1:{self.server.server_port}"
                )
        except Exception:
            return False

    def ensure_dev_simulator_open(self, *, open_browser: bool = True) -> str:
        """Start (if not already running) and open the hidden developer Bedroom Simulator."""
        with self._dev_sim_lock:
            port = self._dev_sim_port
            if not self._simulator_reachable(port):
                if self._dev_sim_proc is None or self._dev_sim_proc.poll() is not None:
                    # Choose once for both processes, including when the preferred port is busy.
                    with socket.socket() as probe:
                        try:
                            probe.bind(("127.0.0.1", port))
                        except OSError:
                            probe.bind(("127.0.0.1", 0))
                        port = self._dev_sim_port = probe.getsockname()[1]
                    repo_root = Path(__file__).resolve().parents[2]
                    cmd = [
                        sys.executable,
                        "-u",
                        "-m",
                        "roomsync.simulator.server",
                        "--mode",
                        "live",
                        "--no-browser",
                        "--strict-port",
                        "--port",
                        str(port),
                        "--app-url",
                        f"http://127.0.0.1:{self.server.server_port}",
                    ]
                    flags = 0x08000000 if os.name == "nt" else 0
                    self._dev_sim_proc = subprocess.Popen(
                        cmd,
                        cwd=str(repo_root),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=flags,
                    )
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if self._simulator_reachable(port):
                        break
                    if self._dev_sim_proc is not None and self._dev_sim_proc.poll() is not None:
                        raise RuntimeError("simulator_exited")
                    time.sleep(0.1)
                else:
                    raise TimeoutError("simulator_not_ready")
            url = f"http://127.0.0.1:{port}/"
        if open_browser:
            try:
                webbrowser.open(url, new=2)
            except Exception:
                pass
        return url

    def close(self):
        with self._dev_sim_lock:
            proc = self._dev_sim_proc
            self._dev_sim_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
