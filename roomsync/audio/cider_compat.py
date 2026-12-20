"""Narrow, fail-closed workaround for a known Cider transition event label bug.

The inspected SPA maps gapless and crossfade starts/completions to crossfade.
Its gapless path includes a 40 ms microfade, so compatibility is estimated
boundary evidence, never proof of unmixed PCM. Preserve every raw event.
Consumers must still check their own recording boundary. No PCM is inspected or
repaired here and no Cider setting or transport command is written.
"""

from collections import deque
import ctypes
import hashlib
import json
import os
from pathlib import Path
import threading
import time
import urllib.request

from roomsync.audio.cider import CiderClient, _configured_tokens
from roomsync.audio.content_sync import LivePlaybackEvents
from roomsync.audio.loopback import find_cider_root


KNOWN_SPA_SHA256 = "1b634b092c7bf24a9f523f192221c0a04b9f30de9413398f64c29ed9da5d713f"
COMPLETION = "roomsync.ciderNonoverlapCompletion"
GAPLESS_START = "roomsync.ciderGaplessStart"


# Cider 4.1.0.11126 splits the player from the API event bridge. The player
# emits the true mode, but the bridge labels all three modes as crossfade.
# Both must match before interpreting an ambiguous transition.
BRIDGE_41 = "d0d5ae59f0d860af631520123e8d5d2530b08ab3bc4d95db62ffd84cce73a190"
PLAYER_41 = "2360d6000d0dd9b0874fc275f6f3e66cbd162dcfd595f2bb71b52e1ab4bb7209"


def audio_client():
    token = (
        os.environ.get("CIDER_AUDIO_TOKEN")
        or os.environ.get("CIDER_API_TOKEN")
        or os.environ.get("CIDER_TOKEN")
        or _configured_tokens().get("audio")
    )
    return CiderClient(token=token, timeout=1)


def _asset_digest(asset):
    if asset.is_file() and asset.stat().st_size <= 32 * 1024 * 1024:
        return hashlib.sha256(asset.read_bytes()).hexdigest()
    return None


def _recognized(host):
    return host.get("spa_sha256") == KNOWN_SPA_SHA256 or (
        host.get("spa_sha256") == BRIDGE_41 and host.get("player_sha256") == PLAYER_41
    )


def _verified_assets(directory):
    bridges = list(directory.glob("podrouter-store-*.js"))
    players = list(directory.glob("mklite-*.js"))
    if len(bridges) == len(players) == 1:
        host = dict(spa_sha256=_asset_digest(bridges[0]), player_sha256=_asset_digest(players[0]))
    elif not bridges and not players:
        host = dict(spa_sha256=_asset_digest(directory / "index-qEDqm_MS.js"))
    else:
        raise ValueError("unrecognized_cider_transition_host")
    if not _recognized(host):
        raise ValueError("unrecognized_cider_transition_host")
    return host


def installed_host():
    """Bind the inspected asset to the one running Cider executable, not a glob."""
    from ctypes import wintypes as W

    root = find_cider_root()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
    kernel.OpenProcess.restype = W.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD)]
    kernel.CloseHandle.argtypes = [W.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, root.pid)
    if not handle:
        raise OSError("cider_host_path_unavailable")
    try:
        size = W.DWORD(32768)
        name = ctypes.create_unicode_buffer(size.value)
        if not kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)):
            raise OSError("cider_host_path_unavailable")
        assets = _verified_assets(Path(name.value).parent / "Resources" / "spa" / "assets")
        return dict(assets, pid=root.pid, process_created=root.created)
    finally:
        kernel.CloseHandle(handle)


class MixingEvidence:
    """One bounded read-only worker, separate from capture and lighting dispatch."""

    def __init__(self, client=None, host_reader=installed_host):
        self.client = client or audio_client()
        self.host_reader = host_reader
        self.host = None
        self.samples = deque(maxlen=2)
        self.lock = threading.Lock()
        self.revision = 0
        self.failure = "mixing_settings_not_read"
        self.stopped = threading.Event()
        self._active_conn = None
        self.thread = threading.Thread(target=self._run, name="cider-mixing-evidence", daemon=True)

    def invalidate(self):
        with self.lock:
            self.revision += 1
            self.samples.clear()

    def read(self, path):
        with urllib.request.urlopen(self.client._build_request(path), timeout=1) as response:
            raw = response.read(16385)
        if len(raw) > 16384:
            raise ValueError("mixing_settings_response_bound")
        data = json.loads(raw)["data"]
        if not isinstance(data, dict):
            raise ValueError("invalid_mixing_settings")
        return data

    def poll(self):
        with self.lock:
            revision = self.revision
        requested = time.perf_counter()
        try:
            crossfade = self.read("/api/v2/audio/crossfade")
            automix = self.read("/api/v2/audio/automix")
            if not (
                crossfade.get("enabled") is False
                and crossfade.get("effectiveEnabled") is False
                and crossfade.get("skipEnabled") is False
                and automix.get("enabled") is False
                and automix.get("effectiveEnabled") is False
            ):
                raise ValueError("mixing_enabled_or_unknown")
            received = time.perf_counter()
            if received - requested > 0.5:
                raise ValueError("mixing_settings_slow")
            row = dict(
                requested_perf_s=requested,
                received_perf_s=received,
                crossfade=dict(enabled=False, effectiveEnabled=False, skipEnabled=False),
                automix=dict(enabled=False, effectiveEnabled=False),
            )
            with self.lock:
                if revision == self.revision:
                    self.samples.append(row)
                    self.failure = None
        except Exception as exc:
            with self.lock:
                self.samples.clear()
                if getattr(exc, "code", None) == 403:
                    self.failure = "requires_audio_scope"
                elif isinstance(exc, ValueError) and str(exc) == "mixing_enabled_or_unknown":
                    self.failure = "mixing_enabled_or_unknown"
                else:
                    self.failure = "mixing_settings:" + str(getattr(exc, "code", type(exc).__name__))

    def proof(self, received):
        with self.lock:
            samples = list(self.samples)
        if (
            not self.host
            or not _recognized(self.host)
            or len(samples) != 2
            or not 0 <= received - samples[-1]["received_perf_s"] <= 1.5
            or samples[-1]["requested_perf_s"] - samples[0]["received_perf_s"] < 0.25
        ):
            return None
        return dict(host=self.host, settings_reads=samples, absolute_boundary_certified=False)

    def _set_active_conn(self, conn):
        self._active_conn = conn

    def _run(self):
        rpc_ready = False
        while not self.stopped.is_set():
            if self.host is None:
                try:
                    self.host = self.host_reader()
                except Exception as exc:
                    self.failure = str(exc)
                    # Wait briefly for Cider host binary/SPA to finish starting, or exit on non-recoverable host errors.
                    if "found 0" in self.failure or "unavailable" in self.failure:
                        self.stopped.wait(0.25)
                        continue
                    return
            probe_readiness = getattr(self.client, "probe_readiness", True)
            if probe_readiness and not rpc_ready and hasattr(self.client, "probe_rpc_ready"):
                if hasattr(self.client, "probe_port_open") and not self.client.probe_port_open(timeout=0.15):
                    self.stopped.wait(0.2)
                    continue
                ready, probe_status = self.client.probe_rpc_ready(timeout=0.35, on_conn=self._set_active_conn)
                if not ready:
                    if probe_status == 403:
                        with self.lock:
                            self.samples.clear()
                            self.failure = "requires_playback_scope"
                        self.stopped.wait(0.5)
                    else:
                        self.stopped.wait(0.2)
                    continue
                rpc_ready = True
            self.poll()
            with self.lock:
                sample_count = len(self.samples)
                failure = self.failure
            if failure and any(
                tok in failure for tok in ("TimeoutError", "URLError", "Connection", "RemoteDisconnected", ":504")
            ):
                rpc_ready = False
            # Once sample #1 succeeds (Cider JS is awake), grab sample #2 after 0.26s
            # to complete proof rapidly; while Cider is still booting (0 samples), stay at 0.5s.
            self.stopped.wait(0.26 if sample_count == 1 else 0.5)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stopped.set()
        conn = self._active_conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if self.thread.ident is not None:
            self.thread.join(3)
        return not self.thread.is_alive()


class CompatiblePlaybackEvents(LivePlaybackEvents):
    def __init__(self, client=None, mixing=None):
        super().__init__(client)
        self.mixing = mixing or MixingEvidence()
        self.transition_started = False
        self.pending_gapless = None

    def deliver(self, received, message):
        kind, data = message.get("type"), message.get("data")
        if isinstance(kind, str) and kind.startswith("roomsync."):
            raise ValueError("reserved_internal_event_type")
        if kind in ("audioStatus.crossfadeChanged", "audioStatus.automixChanged"):
            self.mixing.invalidate()
            self.pending_gapless = None
        if kind == "playbackStatus.transitionStarted":
            proof = self.mixing.proof(received)
            # This exact host discards the engine's actual mode at the API
            # bridge. Only effective-off settings distinguish its gapless path.
            if (
                not self.transition_started
                and isinstance(data, dict)
                and data.get("mode") == "crossfade"
                and isinstance(data.get("from"), str)
                and data["from"]
                and isinstance(data.get("to"), str)
                and data["to"]
                and data["from"] != data["to"]
                and proof
            ):
                self.pending_gapless = dict(
                    received_perf_s=received,
                    raw_type=kind,
                    raw_data=dict(data),
                    evidence=proof,
                    settings_revision=self.mixing.revision,
                    known_gapless_microfade_s=0.04,
                    independently_unmixed_pcm=False,
                )
                message = dict(type=GAPLESS_START, data=dict(self.pending_gapless))
            else:
                self.pending_gapless = None
            self.transition_started = True
        if kind == "playbackStatus.transitionCompleted":
            proof = self.mixing.proof(received)
            pending = self.pending_gapless
            if (
                pending
                and isinstance(data, dict)
                and data.get("mode") == "crossfade"
                and proof
                and pending["settings_revision"] == self.mixing.revision
                and 0 <= received - pending["received_perf_s"] <= 1.5
                and data.get("from") == pending["raw_data"]["from"]
                and data.get("to") == pending["raw_data"]["to"]
            ):
                message = dict(
                    type=COMPLETION,
                    data=dict(
                        raw_type=kind,
                        raw_data=dict(data),
                        evidence=proof,
                        gapless_start=pending,
                        known_gapless_microfade_s=0.04,
                        independently_unmixed_pcm=False,
                    ),
                )
            elif (
                not self.transition_started
                and isinstance(data, dict)
                and data.get("mode") == "crossfade"
                and data.get("from") is None
                and isinstance(data.get("to"), str)
                and data["to"]
                and proof
            ):
                message = dict(type=COMPLETION, data=dict(raw_type=kind, raw_data=data, evidence=proof))
            self.transition_started = False
            self.pending_gapless = None
        super().deliver(received, message)

    def start(self):
        self.mixing.start()
        try:
            super().start()
        except Exception:
            self.mixing.stop()
            raise

    def stop(self):
        joined = super().stop()
        return self.mixing.stop() and joined


def incoming_completion(received, message, identity, start, observation):
    """Attested completion belongs to this session's observed opening only."""
    data = message.get("data", {})
    raw = data.get("raw_data", {})
    return (
        message.get("type") == COMPLETION
        and raw.get("to") == identity
        and -0.5 <= received - start <= 1.5
        and observation is not None
        and observation.track is not None
        and observation.track.track_id == identity
        and observation.track.is_playing()
        and observation.rate == 1
        and not observation.error
        and isinstance(observation.track.current_time_s, (int, float))
        and 0 <= observation.track.current_time_s <= 1.5
        and abs(received - observation.received) <= 0.5
    )


def incoming_gapless_start(received, message, identity, start, observation):
    data = message.get("data", {})
    if message.get("type") != GAPLESS_START:
        return False
    # A start can precede REST's incoming-zero observation. It is never an
    # origin itself; the already-observed opening remains authoritative.
    return incoming_completion(received, dict(type=COMPLETION, data=data), identity, start, observation)


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Request Cider access for RoomSync.")
    parser.add_argument("--authorize", action="store_true", required=True)
    parser.add_argument("--library", action="store_true", help="Also request animated cover lookup.")
    args = parser.parse_args()
    scopes = "Playback, Audio and Library" if args.library else "Playback and Audio"
    print(f"Approve {scopes} for RoomSync in Cider. RoomSync only reads these settings.", flush=True)
    try:
        CiderClient().request_token(audio=True, library=args.library)
    except Exception as exc:
        print(f"Authorization did not complete ({type(exc).__name__}). Retry when Cider is ready.")
        raise SystemExit(1)
    print("Permission approved. Restart RoomSync.")


if __name__ == "__main__":
    main()
