"""Explicit opt-in diagnostic generation, standalone or through Autopilot.

One ordinary-listen candidate per invocation. Music travels only through RAM
and a local anonymous pipe. Only derived shows/sign fingerprints are cached.
"""

from __future__ import annotations

from dataclasses import asdict
import hashlib
from importlib.util import find_spec
import json
import logging
import os
from pathlib import Path
from roomsync.audio.acquisition import MAX_SONG_DURATION_S
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
INSTALLED = not (ROOT / "pyproject.toml").is_file()
CHECKPOINT = Path(".cache/torch/hub/checkpoints/beat_this-final0.ckpt")
logger = logging.getLogger(__name__)
CACHE = (Path.home() / ".roomsync" if INSTALLED else ROOT / "experimental_cache") / "approximate-v1"
SCHEMA = "roomsync-approximate-show-v1"
SIMULATOR_PAIR_SCHEMA = "roomsync-simulator-pair-v1"
ENGINE = "roomsync-maestro"
ENGINE_V6 = ENGINE
SUPPORTED_ENGINES = (ENGINE,)


def analyze_provisional(
    samples,
    identity,
    provenance,
    *,
    rhythm_analyzer=None,
    artwork_snapshot=None,
    dynamic_palette=None,
    director_version=6,
    pair_out=None,
):
    """Isolated adapter to Maestro provisional show generation.

    Strict require_profile is called and MUST reject. No certificates, synthetic
    device counters, SharedWaveform or altered validators are involved.
    """
    from collections import deque
    from copy import deepcopy
    import numpy as np
    from roomsync.audio.capture import AudioFeatureExtractor
    from roomsync.maestro import MaestroConfig, MaestroConcertGenerator
    from roomsync.audio.feature_recorder import SongFeatureProfile, IncompleteProfileError
    from roomsync.audio.rich_feature_recorder import RichFeatureProfile, RichAudioFeatureExtractor
    from roomsync.audio.profile_integrity import require_profile
    from roomsync.audio.rhythm_analyzer import analyze_waveform_in_memory
    from roomsync.engine.show_model import sanitize_filename

    if (
        provenance.get("schema") != "approximate-boundary-v1"
        or provenance.get("independently_certified_complete_song") is not False
        or provenance.get("experimental") is not True
    ):
        raise ValueError("explicit_provisional_provenance_required")
    signal = np.asarray(samples, dtype=np.float32)
    duration = identity["duration_ms"] / 1000
    if (
        not 0 < duration <= MAX_SONG_DURATION_S
        or signal.ndim != 1
        or len(signal) != round(duration * 48000)
        or provenance.get("selected_frames") != len(signal)
        or not np.all(np.isfinite(signal))
        or float(np.max(np.abs(signal))) < 0.001
    ):
        raise ValueError("provisional_pcm_shape_or_duration")
    info = dict(
        source="wasapi",
        backend="process-qpc-chain-v1-experimental",
        track_id=identity["track_id"],
        catalog_duration_s=duration,
        diagnostic_partial=True,
        errors=["Estimated song boundaries; independent complete-song certification unavailable."],
        alignment=deepcopy(provenance),
        validated_full_song=False,
    )
    kwargs = dict(
        title=identity["title"],
        artist=identity["artist"],
        album=identity["album"],
        track_id=identity["track_id"],
        duration_s=duration,
        sample_rate_hz=48000,
    )
    dsp = SongFeatureProfile(**kwargs, integrity=deepcopy(info))
    rich = RichFeatureProfile(**kwargs, integrity=deepcopy(info))
    extractor = AudioFeatureExtractor(sample_rate=48000)
    for i, t in enumerate(dsp.times):
        start, end = round(i * dsp.time_step_s * 48000), min(len(signal), round((i + 1) * dsp.time_step_s * 48000))
        dsp.set_frame(t, extractor.process(signal[start:end].tolist()))
    rich_extractor = RichAudioFeatureExtractor(48000, rich.n_fft, rich.n_mels)
    ring = deque(maxlen=rich.n_fft)
    for i, t in enumerate(rich.times):
        start, end = round(i * rich.time_step_s * 48000), min(len(signal), round((i + 1) * rich.time_step_s * 48000))
        ring.extend(signal[start:end])
        rich.set_frame(t, rich_extractor.process(list(ring)))
    for profile in (dsp, rich):
        profile.compute_completeness()
        try:
            require_profile(profile)
        except IncompleteProfileError:
            pass
        else:
            raise RuntimeError("strict_contract_unexpectedly_accepted_provisional_input")
        if profile.is_complete:
            raise RuntimeError("provisional_profile_must_remain_incomplete")
    if rhythm_analyzer is None:
        checkpoint = Path.home() / CHECKPOINT
        if not checkpoint.is_file():
            raise RuntimeError("existing_beat_this_checkpoint_required_no_download: run RoomSync Beat This! setup")
        rhythm = analyze_waveform_in_memory(
            signal,
            48000,
            artist=identity["artist"],
            title=identity["title"],
            album=identity["album"],
            duration_s=duration,
            checkpoint_path=str(checkpoint),
            device="cpu",
        )
    else:
        rhythm = rhythm_analyzer(
            signal,
            48000,
            artist=identity["artist"],
            title=identity["title"],
            album=identity["album"],
            duration_s=duration,
        )
    # The legacy in-memory analyzer's is_complete indicates input length, not
    # certification. Clear it before giving this diagnostic rhythm to a consumer.
    rhythm.is_complete = False
    rhythm.integrity = deepcopy(info)
    if rhythm.validate_completeness():
        raise RuntimeError("provisional_rhythm_must_not_certify")
    val_report = dsp.validate_completeness()
    gen = MaestroConcertGenerator(
        MaestroConfig(
            palette_key="auto",
            density="concert",
            enable_breathing=True,
            include_scorecard_in_metadata=True,
        )
    )
    res = gen.generate(
        profile=dsp,
        rich_profile=rich,
        rhythm_profile=rhythm,
        song_id=dsp.track_id or sanitize_filename(f"{dsp.artist}_{dsp.title}"),
        song_name=dsp.title,
        artist=dsp.artist,
        palette_key="auto",
        dynamic_palette=dynamic_palette,
        artwork_rgb=artwork_snapshot,
    )
    timeline = res.timeline
    timeline.metadata.update(
        track_id=identity["track_id"],
        cider_identifier=dsp.cider_identifier or f"{dsp.artist} - {dsp.title} [{dsp.album}]",
        album=identity["album"],
        bpm=round(res.musical_map.grid.bpm, 2),
        key=f"{res.musical_map.dna.tonic_name} {res.musical_map.dna.mode}",
        palette=res.color_story.source,
        palette_selection={
            "policy": "maestro-oklch-v6",
            "palette": res.color_story.name,
            "source": res.color_story.source,
            "requested_palette": None,
            "reason": res.color_story.rationale,
        },
        density="concert",
        authored_via="RoomSync Maestro Concert Generator (V6)",
        palette_coherent_effects=True,
        diagnostic_partial=True,
        executed_director_path="v6",
        input_integrity={
            "coverage_pct": val_report.coverage_pct,
            "full_song_suitable": val_report.full_song_suitable,
            "alignment": val_report.alignment,
        },
        score_rms=[float(np.sqrt(np.mean(chunk * chunk))) for chunk in np.array_split(signal, 120)],
        experimental=True,
        timing_quality="estimated-unverified",
        approximate_acquisition=deepcopy(provenance),
    )
    if (
        timeline.metadata["input_integrity"]["full_song_suitable"] is not False
        or timeline.metadata["diagnostic_partial"] is not True
        or timeline.metadata["executed_director_path"] != "v6"
    ):
        raise RuntimeError("diagnostic_v6_output_contract")
    tl_dict = timeline.to_dict()

    # Optional derived-only Maestro simulator entry (never stores PCM!)
    if isinstance(pair_out, dict):
        try:
            musical_map = res.musical_map
            sc_v6 = res.scorecard.to_dict()
            n_bins = 240
            edb = musical_map.energy_db_norm
            bass = musical_map.bass_drive_norm
            bri = musical_map.brightness_norm
            if len(edb) >= 4:
                idx = np.linspace(0, len(edb) - 1, n_bins)
                wf_energy = [round(float(v), 3) for v in np.interp(idx, np.arange(len(edb)), edb)]
                wf_bass = [round(float(v), 3) for v in np.interp(idx, np.arange(len(bass)), bass)]
                wf_bright = [round(float(v), 3) for v in np.interp(idx, np.arange(len(bri)), bri)]
            else:
                wf_energy = [0.5] * n_bins
                wf_bass = [0.5] * n_bins
                wf_bright = [0.5] * n_bins
            pair_out.clear()
            pair_out.update(
                schema=SIMULATOR_PAIR_SCHEMA,
                identity=deepcopy(identity),
                created_unix_s=round(time.time(), 1),
                duration_s=round(float(musical_map.duration_s), 3),
                bpm=round(float(musical_map.grid.bpm), 2),
                tempo_source=str(musical_map.grid.source),
                key_name=f"{musical_map.dna.tonic_name} {musical_map.dna.mode}",
                dynamic_range_db=round(float(musical_map.dna.dynamic_range_db), 1),
                beats=[round(float(b), 3) for b in musical_map.grid.beats],
                downbeats=[round(float(db), 3) for db in musical_map.grid.downbeats],
                waveform=dict(energy=wf_energy, bass=wf_bass, brightness=wf_bright),
                v6_palette_name=str(res.color_story.name),
                timeline_v6=tl_dict,
                scorecard_v6=sc_v6,
            )
        except Exception as exc:
            logger.warning("Failed to assemble simulator entry: %s", exc)
            pair_out.clear()

    return tl_dict, dict(
        palette=res.color_story.name,
        cues=len(timeline.cues),
        sections=len(timeline.sections),
        beats=len(rhythm.beats),
        downbeats=len(rhythm.downbeats),
        strict_dsp_rejected=True,
        strict_rich_rejected=True,
        strict_rhythm_rejected=True,
        executed_director_path="v6",
        complete_song_certified=False,
    )


def save_simulator_pair(pair_data, directory):
    """Atomically store a derived Maestro timeline and simulator metrics."""
    from roomsync.engine.cache import digest

    if not isinstance(pair_data, dict) or pair_data.get("schema") != SIMULATOR_PAIR_SCHEMA:
        raise ValueError("invalid_simulator_pair_schema")
    identity = pair_data.get("identity")
    if not isinstance(identity, dict) or not identity.get("title"):
        raise ValueError("invalid_simulator_pair_identity")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    key = digest(identity)[:20]
    destination = directory / f"{key}.json"
    fd, name = tempfile.mkstemp(prefix=".pair-", suffix=".json", dir=directory)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(pair_data, stream, allow_nan=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def store_bundle(identity, timeline, sign_fingerprint, provenance, directory=CACHE):
    from roomsync.engine.cache import compatible_timeline, digest, timeline_identity

    if (
        compatible_timeline(timeline)
        or timeline.get("metadata", {}).get("experimental") is not True
        or timeline["metadata"].get("diagnostic_partial") is not True
        or timeline_identity(timeline) is None
        or asdict(timeline_identity(timeline)) != identity
        or timeline["metadata"].get("approximate_acquisition") != provenance
    ):
        raise ValueError("only_uncertified_experimental_timeline_may_be_cached")
    bundle_engine = ENGINE
    entry = dict(
        schema=SCHEMA,
        engine=bundle_engine,
        experimental=True,
        identity=identity,
        timeline=timeline,
        timeline_sha256=digest(timeline),
        fingerprint=sign_fingerprint,
        provenance=provenance,
        independently_certified_complete_song=False,
    )
    entry["bundle_sha256"] = digest(entry)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / (digest(identity)[:20] + "-" + uuid.uuid4().hex + ".json")
    fd, name = tempfile.mkstemp(prefix=".pending-", suffix=".json", dir=directory)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(entry, stream, allow_nan=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        # Atomic visibility + exclusive destination on local NTFS; never replace.
        os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def load_bundle(path):
    from roomsync.engine.cache import compatible_timeline, digest, timeline_identity

    path = Path(path).resolve()
    if path.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("experimental_bundle_size")
    data = json.loads(path.read_text(encoding="utf-8"))
    expected = data.pop("bundle_sha256", None)
    if expected != digest(data):
        raise ValueError("experimental_bundle_checksum")
    data["bundle_sha256"] = expected
    meta = data["timeline"]["metadata"]
    if (
        data.get("schema") != SCHEMA
        or data.get("engine") not in SUPPORTED_ENGINES
        or data.get("experimental") is not True
        or data.get("independently_certified_complete_song") is not False
        or data["timeline_sha256"] != digest(data["timeline"])
        or meta.get("diagnostic_partial") is not True
        or meta.get("experimental") is not True
        or meta.get("input_integrity", {}).get("full_song_suitable") is not False
        or compatible_timeline(data["timeline"])
        or timeline_identity(data["timeline"]) is None
        or asdict(timeline_identity(data["timeline"])) != data["identity"]
        or meta.get("approximate_acquisition") != data["provenance"]
    ):
        raise ValueError("invalid_experimental_cache_provenance")
    return data


def analysis_job(process, limit_bytes):
    """Two PIDs: Windows venv redirector + interpreter; one analysis task.

    Set limits before transmitting PCM. Closing the job kills both PIDs.
    A one-PID quota prevents the venv redirector from starting its interpreter.
    """
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class Io(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_ulonglong)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class Extended(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", Basic),
            ("IoInfo", Io),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateJobObjectW(None, None)
    info = Extended()
    info.BasicLimitInformation.LimitFlags = 0x2000 | 0x100 | 0x200 | 0x8
    info.BasicLimitInformation.ActiveProcessLimit = 2
    info.ProcessMemoryLimit = info.JobMemoryLimit = limit_bytes
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.SetInformationJobObject(
        handle, 9, ctypes.byref(info), ctypes.sizeof(info)
    ) or not kernel.AssignProcessToJobObject(handle, wintypes.HANDLE(int(process._handle))):
        error = ctypes.get_last_error()
        kernel.CloseHandle(handle)
        raise ctypes.WinError(error)
    return kernel, handle


def analysis_header(identity, provenance, frames, artwork_snapshot=None, dynamic_palette=None, director_version=6):
    """Small derived-only visual sidecar; recording provenance remains separate."""
    from roomsync.engine.artwork_identity import ArtworkSnapshot, identity_tuple

    data = dict(identity=identity, provenance=provenance, frames=frames, director_version=int(director_version))
    if artwork_snapshot is not None:
        snapshot = ArtworkSnapshot.from_dict(artwork_snapshot.to_dict())
        if snapshot.identity != identity_tuple(identity):
            raise ValueError("artwork_worker_identity_mismatch")
        data["artwork_snapshot"] = snapshot.to_dict()
    if dynamic_palette is not None:
        data["dynamic_palette"] = dynamic_palette
    header = json.dumps(data, allow_nan=False).encode() + b"\n"
    if len(header) > 65536:
        raise ValueError("worker_header_bound")
    return header


def _resolve_ml_python(root: Path = ROOT) -> Path:
    if INSTALLED and root == ROOT:
        return Path(sys.executable)
    local = root / ".venv_ml" / "Scripts" / "python.exe"
    if local.is_file():
        return local
    git_marker = root / ".git"
    if git_marker.is_file():
        try:
            text = git_marker.read_text(encoding="utf-8").strip()
            if text.lower().startswith("gitdir:"):
                gd = Path(text.split(":", 1)[1].strip())
                if not gd.is_absolute():
                    gd = (root / gd).resolve()
                if gd.parent.name == "worktrees" and gd.parent.parent.name == ".git":
                    fallback = gd.parent.parent.parent / ".venv_ml" / "Scripts" / "python.exe"
                    if fallback.is_file():
                        return fallback
        except OSError:
            pass
    return local


def supervised_analysis(
    samples, identity, provenance, *, cancel_event=None, artwork_snapshot=None, dynamic_palette=None, director_version=6
):
    """One analysis + Windows launcher; RAM pipe; 4GiB commit / 300s limits."""
    python = _resolve_ml_python(ROOT)
    if not python.is_file():
        raise RuntimeError("existing_ml_environment_required")
    if INSTALLED:
        if not all(find_spec(module) for module in ("beat_this", "torch", "torchaudio")):
            raise RuntimeError("beat_this_dependencies_missing")
        if not (Path.home() / CHECKPOINT).is_file():
            raise RuntimeError("beat_this_model_missing")
    header = analysis_header(
        identity,
        provenance,
        len(samples),
        artwork_snapshot,
        dynamic_palette=dynamic_palette,
        director_version=director_version,
    )
    env = dict(os.environ, OMP_NUM_THREADS="2", MKL_NUM_THREADS="2", OPENBLAS_NUM_THREADS="2")
    creationflags = (0x00004000 | 0x08000000) if os.name == "nt" else 0
    process = subprocess.Popen(
        [str(python), "-m", "roomsync.audio.approx_generation", "--accept-approximate-timing", "--worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=ROOT,
        env=env,
        creationflags=creationflags,
    )
    kernel = job = None
    started = time.perf_counter()
    try:
        kernel, job = analysis_job(process, 4 * 1024**3)
        payload = header + samples.tobytes()
        if cancel_event is None:
            stdout, stderr = process.communicate(payload, timeout=300)
        else:
            first = True
            while True:
                if cancel_event.is_set():
                    raise RuntimeError("analysis_cancelled")
                remaining = 300 - (time.perf_counter() - started)
                if remaining <= 0:
                    raise RuntimeError("analysis_deadline")
                try:
                    stdout, stderr = process.communicate(payload if first else None, timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    first = False
        del payload
        if process.returncode:
            raise RuntimeError(
                "analysis_worker_failed_exit_"
                + str(process.returncode)
                + ": "
                + stderr.decode("utf-8", errors="replace")[-4000:]
            )
        if len(stdout) > 8 * 1024 * 1024 or len(stderr) > 2 * 1024 * 1024:
            raise RuntimeError("analysis_diagnostic_output_bound")
        result = json.loads(stdout)
        result["worker"] = dict(
            wall_s=time.perf_counter() - started,
            commit_limit_bytes=4 * 1024**3,
            timeout_s=300,
            exit_code=process.returncode,
            max_processes=2,
            audio_transport="anonymous RAM pipe only",
            interpreter_memory=result.pop("interpreter_memory", None),
        )
        return result
    finally:
        pending = process.poll() is None
        # Kill-on-close retires BOTH launcher and interpreter before waiting
        # for pipe reader threads. Killing only the launcher can strand pipes.
        if job:
            kernel.CloseHandle(job)
        if pending:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)


def worker():
    from array import array
    import contextlib

    header = sys.stdin.buffer.readline(65537)
    if len(header) > 65536:
        raise ValueError("worker_header_bound")
    metadata = json.loads(header)
    from roomsync.engine.artwork_identity import ArtworkSnapshot, identity_tuple

    visual = metadata.get("artwork_snapshot")
    snapshot = ArtworkSnapshot.from_dict(visual) if visual is not None else None
    dynamic_palette = metadata.get("dynamic_palette")
    if snapshot is not None and snapshot.identity != identity_tuple(metadata["identity"]):
        raise ValueError("artwork_worker_identity_mismatch")
    count = metadata["frames"]
    if type(count) is not int or not 0 < count <= 48000 * MAX_SONG_DURATION_S:
        raise ValueError("worker_frame_bound")
    raw = sys.stdin.buffer.read(count * 4 + 1)
    if len(raw) != count * 4:
        raise ValueError("worker_pcm_length")
    samples = array("f")
    samples.frombytes(raw)
    del raw
    with contextlib.redirect_stdout(sys.stderr):
        import torch

        torch.set_num_threads(2)
        director_version = int(metadata.get("director_version", 6))
        pair_out = {}
        timeline, metrics = analyze_provisional(
            samples,
            metadata["identity"],
            metadata["provenance"],
            artwork_snapshot=snapshot,
            dynamic_palette=dynamic_palette,
            director_version=director_version,
            pair_out=pair_out,
        )
    del samples
    from roomsync.audio.loopback import memory

    payload = dict(timeline=timeline, metrics=metrics, interpreter_memory=memory())
    if pair_out:
        payload["simulator_pair"] = pair_out
    print(json.dumps(payload, allow_nan=False), flush=True)


def alignment_evidence(experiment, provenance, bundle, signs):
    from roomsync.audio.approx_alignment import compare

    if asdict(experiment.identity) != bundle["identity"]:
        raise ValueError("repeat_recording_version_mismatch")
    result = compare(bundle["fingerprint"], signs)
    impacts = []
    for cue in bundle["timeline"].get("cues", []):
        if cue.get("cue_type") in ("impact", "concert_drop", "climax_impact") or any(
            word in cue.get("label", "").lower() for word in ("impact", "drop")
        ):
            hit = cue.get("target_hit_time_s", cue["time_s"])
            if hit >= 5 and len(impacts) < 30:
                measured = compare(bundle["fingerprint"], signs, anchors=[round(hit - 3, 2)])
                impacts.append(
                    dict(
                        label=cue.get("label"),
                        generated_target_time_s=hit,
                        content_relative_windows=measured["windows"],
                        musical_target_independently_verified=False,
                    )
                )
    result["major_impact_regions"] = impacts
    origins = []
    errors = []
    for match in result["windows"]:
        if not match["accepted"]:
            continue
        t = match["query_window_start_s"] + match["window_s"] / 2
        native_time = provenance["first_selected_sample_qpc_s"] + t
        rows = [
            r
            for r in experiment.observations
            if r["identity"] == bundle["identity"]
            and r["state"] == "playing"
            and r.get("clock_position_s") is not None
            and r["received_perf_s"] <= native_time
        ]
        if not rows or native_time - rows[-1]["received_perf_s"] > 0.3:
            continue
        row = rows[-1]
        clock_position = row["clock_position_s"] + native_time - row["received_perf_s"]
        reference_time = t + match["reference_minus_query_s"]
        error = clock_position - reference_time
        errors.append(error)
        origins.append(
            dict(
                query_time_s=t,
                matched_reference_time_s=reference_time,
                existing_cider_clock_position_s=clock_position,
                show_clock_minus_content_s=error,
            )
        )
    result["clock_vs_matched_content"] = origins
    result["observed_show_clock_error_range_s"] = [min(errors), max(errors)] if errors else None
    result["evaluation"] = "offline evaluation of the unchanged existing clock; no fixture playback or scheduler claim"
    return result


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accept-approximate-timing", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--compare-cache", type=Path)
    parser.add_argument("--max-wait", type=float, default=600)
    parser.add_argument("--deadline", type=float, default=1000)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.accept_approximate_timing:
        parser.error("--accept-approximate-timing is required; boundaries are not certified")
    if args.worker:
        worker()
        return
    if not args.output or args.output.exists():
        parser.error("a fresh --output path is required")
    bundle = load_bundle(args.compare_cache) if args.compare_cache else None
    from roomsync.audio.approx_acquisition import acquire, estimated_crop
    from roomsync.audio.approx_alignment import fingerprint

    replay = None
    if bundle:
        from roomsync.audio.approx_replay import MockReplay

        replay = MockReplay(bundle)
    from roomsync.engine.cache import TrackIdentity

    experiment = acquire(
        opt_in=True,
        max_wait_s=args.max_wait,
        deadline_s=args.deadline,
        replay=replay,
        expected_identity=TrackIdentity(**bundle["identity"]) if bundle else None,
    )
    result = experiment.report()
    result["acquisition_decision"] = result.pop("decision")
    result.update(
        experiment="milestone18.4-approximate",
        experimental=True,
        source_events=experiment.source_events,
        production_integration=False,
    )
    result["native_drain"] = getattr(experiment, "drain_evidence", None)
    result["retired_waiting_epochs"] = getattr(experiment, "retired_waiting_epochs", [])
    if replay:
        result["mock_replay"] = replay.evidence()
    cropped = None
    try:
        cropped, provenance = estimated_crop(experiment)
        result["estimated_boundary"] = provenance
        result["estimated_interval_sha256_float32"] = hashlib.sha256(cropped.tobytes()).hexdigest()
        fingerprint_start = time.perf_counter()
        signs = fingerprint(cropped)
        result["fingerprint_wall_s"] = time.perf_counter() - fingerprint_start
        if bundle:
            result["alignment"] = alignment_evidence(experiment, provenance, bundle, signs)
        else:
            analyzed = supervised_analysis(cropped, asdict(experiment.identity), provenance)
            result["generation"] = analyzed["metrics"]
            result["analysis_worker"] = analyzed["worker"]
            cache = store_bundle(asdict(experiment.identity), analyzed["timeline"], signs, provenance, directory=CACHE)
            result["experimental_cache"] = str(cache)
            print("PROVISIONAL SHOW: " + str(cache), flush=True)
            print(
                "For comparison, normally play this exact recording again: " + json.dumps(asdict(experiment.identity)),
                flush=True,
            )
    except Exception as exc:
        result["experimental_failure"] = str(exc)
    finally:
        experiment.window.clear()
        experiment.pcm_bytes = 0
        del cropped
        result["pcm_released"] = True
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
    print(
        json.dumps(
            {k: result.get(k) for k in ("failure", "experimental_failure", "identity", "generation", "alignment")}
        ),
        flush=True,
    )
    return 1 if result.get("failure") or result.get("experimental_failure") else 0


if __name__ == "__main__":
    raise SystemExit(main())
