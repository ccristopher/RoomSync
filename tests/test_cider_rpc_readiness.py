"""Regression tests for Cider 4's CiderNode I5e/kur 30-second cache-poisoning bug.

Cider 4's Node host (``CiderNode/index.js``) opens port 10767 immediately on
startup—before WebView2 joins Socket.IO's ``private`` room and attaches
``window.CiderApp.RPC``. Any ``/api/v2/*`` request sent during that window is
deduplicated in ``kur`` behind a 30-second timeout promise whose EvaluateJS
event was dropped to zero listeners, locking that route for 30 full seconds.

``GET /api/v1/playback/is-playing`` bypasses ``I5e``/``kur`` completely, so
gating ``MetadataMonitor``, ``MixingEvidence``, and ``CiderClient.get_playback``
on ``probe_rpc_ready()`` prevents poisoning ``kur`` on cold boot and across
Cider close/reopen cycles.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
import unittest

from roomsync.cider import CiderClient, CiderConnectionError
from roomsync.cider_transition_compat import KNOWN_SPA_SHA256, MixingEvidence
from roomsync.supervised_acquisition import MetadataMonitor


class _FakeCiderNodeServer:
    """Adversarial CiderNode emulator that reproduces the 30s I5e/kur poison trap."""

    def __init__(self, port: int = 0) -> None:
        self.lock = threading.Lock()
        self.rpc_ready = False
        self.partial_rpc_error = False
        self.poisoned_v2_paths: list[str] = []
        self.v1_probes = 0
        self.v2_calls: list[str] = []
        self.track_title = "juanita"
        self.track_state = "stopped"
        self.stop_event = threading.Event()
        self._client_sockets: set = set()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                with parent.lock:
                    parent._client_sockets.add(self.connection)

            def finish(self):
                with parent.lock:
                    parent._client_sockets.discard(self.connection)
                super().finish()

            def log_message(self, format, *args):
                return

            def _send_json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if parent.stop_event.is_set():
                    self.close_connection = True
                    return
                path = self.path.split("?", 1)[0]
                if path == "/api/v1/playback/is-playing":
                    with parent.lock:
                        parent.v1_probes += 1
                        ready = parent.rpc_ready
                        partial = parent.partial_rpc_error
                    if ready:
                        self._send_json(200, {"status": "ok", "is_playing": parent.track_state == "playing"})
                        return
                    if partial:
                        self._send_json(200, {"status": "ok", "is_playing": {"error": "CiderApp.RPC not ready"}})
                        return
                    # Unready WebView2: hang without poisoning any /api/v2/ cache key.
                    parent.stop_event.wait(2.0)
                    return

                if path.startswith("/api/v2/"):
                    with parent.lock:
                        parent.v2_calls.append(path)
                        ready = parent.rpc_ready
                        if not ready:
                            parent.poisoned_v2_paths.append(path)
                        poisoned = path in parent.poisoned_v2_paths
                    if poisoned:
                        # Reproduce CiderNode's 30-second I5e/kur lock!
                        parent.stop_event.wait(30.0)
                        return
                    if path == "/api/v2/playback":
                        self._send_json(200, {
                            "data": {
                                "state": parent.track_state,
                                "nowPlaying": {
                                    "id": "6839090908",
                                    "name": parent.track_title,
                                    "artistName": "natalie jinju",
                                    "albumName": "blush - EP",
                                    "durationInMillis": 198470,
                                },
                                "time": {"currentTime": 0.0},
                            }
                        })
                        return
                    if path == "/api/v2/audio/crossfade":
                        self._send_json(200, {
                            "data": {"enabled": False, "effectiveEnabled": False, "skipEnabled": False}
                        })
                        return
                    if path == "/api/v2/audio/automix":
                        self._send_json(200, {
                            "data": {"enabled": False, "effectiveEnabled": False}
                        })
                        return
                self.send_error(404)

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        with self.lock:
            socks = list(self._client_sockets)
        for sock in socks:
            try:
                sock.shutdown(2)  # SHUT_RDWR
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        self.thread.join(timeout=2.0)


class TestCiderRpcReadinessGate(unittest.TestCase):
    def test_metadata_monitor_never_poisons_v2_on_cold_boot(self):
        srv = _FakeCiderNodeServer()
        srv.start()
        client = CiderClient(base_url=f"http://127.0.0.1:{srv.port}", token="test-tok", timeout=1.0)
        monitor = MetadataMonitor(client=client, interval=0.05)
        try:
            monitor.start()
            # Let MetadataMonitor probe while WebView2 is still booting (0.55s)
            time.sleep(0.55)
            with srv.lock:
                self.assertGreater(srv.v1_probes, 0)
                self.assertEqual(srv.poisoned_v2_paths, [], "Must never call /api/v2/playback before RPC ready")
                self.assertEqual(srv.v2_calls, [])

            # Partial boot where CiderApp.RPC throws an error object instead of bool
            with srv.lock:
                srv.partial_rpc_error = True
            time.sleep(0.25)
            with srv.lock:
                self.assertEqual(srv.poisoned_v2_paths, [])

            # WebView2 finishes booting -> track must arrive rapidly (<1.2s, NOT 30s!)
            t_ready = time.perf_counter()
            with srv.lock:
                srv.partial_rpc_error = False
                srv.rpc_ready = True

            found_track = None
            deadline = time.perf_counter() + 2.0
            while time.perf_counter() < deadline:
                try:
                    obs = monitor.items.get(timeout=0.05)
                    if obs.track and obs.track.title == "juanita":
                        found_track = obs.track
                        break
                except Exception:
                    pass

            self.assertIsNotNone(found_track, "Expected queued track immediately once WebView2 RPC came up")
            self.assertLess(time.perf_counter() - t_ready, 1.2)
            self.assertEqual(srv.poisoned_v2_paths, [])
        finally:
            self.assertTrue(monitor.stop())
            srv.close()

    def test_metadata_monitor_re_gates_across_cider_close_and_reopen(self):
        srv1 = _FakeCiderNodeServer()
        srv1.rpc_ready = True
        srv1.start()
        port = srv1.port
        client = CiderClient(base_url=f"http://127.0.0.1:{port}", token="test-tok", timeout=1.0)
        monitor = MetadataMonitor(client=client, interval=0.05)
        srv2 = None
        try:
            monitor.start()
            # 1) Connect to first Cider instance
            deadline = time.perf_counter() + 2.0
            got_first = False
            while time.perf_counter() < deadline:
                try:
                    obs = monitor.items.get(timeout=0.05)
                    if obs.track and obs.track.title == "juanita":
                        got_first = True
                        break
                except Exception:
                    pass
            self.assertTrue(got_first)

            # 2) Close Cider completely
            srv1.close()
            deadline = time.perf_counter() + 2.0
            saw_disconnect = False
            while time.perf_counter() < deadline:
                try:
                    obs = monitor.items.get(timeout=0.05)
                    if obs.track is None and obs.error:
                        saw_disconnect = True
                        break
                except Exception:
                    pass
            self.assertTrue(saw_disconnect, "Monitor must detect Cider closing")

            # 3) Reopen Cider on the same port in cold-boot state (rpc_ready=False first!)
            srv2 = _FakeCiderNodeServer(port=port)
            srv2.track_title = "miss newbury street"
            srv2.start()

            time.sleep(0.55)
            with srv2.lock:
                self.assertEqual(
                    srv2.poisoned_v2_paths,
                    [],
                    "Reopened Cider must NOT have /api/v2/playback poisoned during WebView2 boot!",
                )

            # 4) WebView2 finishes booting on reopened Cider -> song arrives immediately!
            t_ready = time.perf_counter()
            with srv2.lock:
                srv2.rpc_ready = True

            got_second = False
            deadline = time.perf_counter() + 2.0
            while time.perf_counter() < deadline:
                try:
                    obs = monitor.items.get(timeout=0.05)
                    if obs.track and obs.track.title == "miss newbury street":
                        got_second = True
                        break
                except Exception:
                    pass
            self.assertTrue(got_second, "Expected reopened Cider track immediately once RPC ready")
            self.assertLess(time.perf_counter() - t_ready, 1.2)
            self.assertEqual(srv2.poisoned_v2_paths, [])
        finally:
            self.assertTrue(monitor.stop())
            if srv2 is not None:
                srv2.close()

    def test_mixing_evidence_never_poisons_v2_audio_routes_during_boot(self):
        srv = _FakeCiderNodeServer()
        srv.start()
        client = CiderClient(base_url=f"http://127.0.0.1:{srv.port}", token="test-tok", timeout=1.0)
        mixing = MixingEvidence(
            client=client,
            host_reader=lambda: {"spa_sha256": KNOWN_SPA_SHA256, "pid": 1, "process_created": 1},
        )
        try:
            mixing.start()
            time.sleep(0.55)
            with srv.lock:
                self.assertGreater(srv.v1_probes, 0)
                self.assertEqual(srv.poisoned_v2_paths, [], "MixingEvidence must not poison /api/v2/audio/* during boot")

            with srv.lock:
                srv.rpc_ready = True

            deadline = time.perf_counter() + 2.5
            ready_proof = None
            while time.perf_counter() < deadline:
                ready_proof = mixing.proof(time.perf_counter())
                if ready_proof is not None:
                    break
                time.sleep(0.05)

            self.assertIsNotNone(ready_proof, f"Expected mixing proof after RPC ready (failure={mixing.failure})")
            self.assertIsNone(mixing.failure)
            self.assertEqual(srv.poisoned_v2_paths, [])
        finally:
            self.assertTrue(mixing.stop())
            srv.close()

    def test_cider_client_get_playback_gates_on_rpc_readiness(self):
        srv = _FakeCiderNodeServer()
        srv.start()
        client = CiderClient(base_url=f"http://127.0.0.1:{srv.port}", token="test-tok", timeout=1.0)
        try:
            with self.assertRaises(CiderConnectionError):
                client.get_playback()
            self.assertEqual(srv.poisoned_v2_paths, [])

            with srv.lock:
                srv.rpc_ready = True
            track = client.get_playback()
            self.assertIsNotNone(track)
            self.assertEqual(track.title, "juanita")
            self.assertEqual(srv.poisoned_v2_paths, [])
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
