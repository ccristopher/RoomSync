"""Readable Autopilot lifecycle messages; detailed JSON remains optional."""

import json
import time


REASONS = {
    "ambiguous_or_overlapping_transition": "Cider reported an overlapping or unverified track transition",
    "candidate_participated_in_overlapping_transition": "Cider reported mixing involving this recording",
    "early_track_change_or_skip": "the track changed before its natural ending",
    "pause_or_stop_before_end": "playback paused or stopped before the song finished",
    "seek_or_replay": "the playback position jumped or restarted",
    "stalled_counter": "Cider stopped updating the playback position",
    "autopilot_shutdown": "RoomSync stopped before the recording finished",
    "qpc_gap_or_overlap": "the audio capture timestamps were discontinuous",
    "incoming_zero_not_observed": "a trustworthy song beginning was not observed",
    "analysis_busy_backpressure": "the previous analysis was still running when this complete recording finished; RAM was released",
    "postroll_capacity_backpressure": "another ending arrived before the outgoing audio tail finished; RAM was released",
    "requires_coherent_observed_zero_and_acquired_preroll": "the complete song beginning was not captured",
    "compatibility_completion_not_at_observed_boundary": "the Cider handoff did not match an observed song boundary",
    "compatibility_gapless_start_not_at_observed_boundary": "Cider reported a gapless handoff away from the observed song boundary",
    "compatibility_gapless_transition_unresolved": "Cider did not confirm the gapless handoff at a coherent song boundary",
}


def describe(reason):
    return REASONS.get(reason, str(reason).replace("_", " "))


def name(identity):
    return f"{identity['artist']} - {identity['title']}" if identity else "unknown recording"


class ConsoleReporter:
    def __init__(self, json_status=False, write=None):
        self.json_status = json_status
        self.write = write or (lambda line: print(line, flush=True))
        self.previous = {}
        self.last_progress = -float("inf")

    def event(self, kind, identity=None, reason=None, **details):
        if self.json_status:
            self.write(json.dumps(dict(event=kind, identity=identity, reason=reason, **details), default=str))
            return
        label = name(identity)
        messages = {
            "ready": "Capture ready. Waiting for a complete uncached song beginning.",
            "selected": f"Recording {label} in RAM. Lighting stays ambient during acquisition.",
            "rejected": f"Discarded {label}: {describe(reason)}. Waiting for the next eligible song.",
            "analysis": f"Generating choreography for {label}. Listening and lighting continue.",
            "published": f"Show saved for {label}. Ready to play immediately.",
        }
        self.write(f"[{time.strftime('%H:%M:%S')}] {messages.get(kind, kind)}")

    def status(self, status, now=None):
        if self.json_status:
            self.write(json.dumps(status, default=str))
            return
        now = time.monotonic() if now is None else now
        previous = self.previous
        song, mode = status.get("song"), status.get("lighting_mode")
        generation = status.get("generation") if isinstance(status.get("generation"), dict) else {}
        old_generation = previous.get("generation") if isinstance(previous.get("generation"), dict) else {}
        provisional = status.get("provisional_playback") or {}
        old_provisional = previous.get("provisional_playback") or {}
        if provisional.get("counter_recovery_attempts", 0) > old_provisional.get("counter_recovery_attempts", 0):
            self.write(
                "Playback position is advancing again. Rechecking audio synchronization before resuming choreography."
            )
        if provisional.get("capture_recovery_attempts", 0) > old_provisional.get("capture_recovery_attempts", 0):
            self.write("Audio capture stream recovered. Rechecking synchronization before resuming choreography.")
        if song != previous.get("song"):
            self.write(f"\n[{time.strftime('%H:%M:%S')}] Now playing: {song or 'waiting for Cider'}")
        if mode != previous.get("lighting_mode"):
            self.write(
                f"[{time.strftime('%H:%M:%S')}] Lighting: "
                + {
                    "album-art-ambient": "album-art ambience",
                    "disconnected": "waiting for Cider connection",
                    "paused": "paused",
                    "concert": "choreography playing",
                    "cached-concert": "verified choreography playing",
                    "provisional-startup": "provisional choreography playing; matching audio in the background",
                    "provisional-concert": "provisional choreography playing with content synchronization",
                }.get(mode, str(mode).replace("-", " "))
            )
        compatibility = generation.get("transition_compatibility") or {}
        old_compat = old_generation.get("transition_compatibility") or {}
        if compatibility.get("failure") != old_compat.get("failure") and compatibility.get("failure"):
            problem = compatibility["failure"]
            self.write(
                "Generation safeguard: "
                + (
                    "Cider has not granted Sound settings access. Run: .venv/Scripts/python.exe -m roomsync.audio.cider_compat --authorize"
                    if problem == "mixing_settings:403"
                    else describe(problem)
                )
            )
        outcome = generation.get("last_outcome")
        if outcome and outcome != old_generation.get("last_outcome") and outcome.get("reason"):
            diagnostic = outcome.get("timestamp_diagnostic") or {}
            residual = diagnostic.get("signed_residual_100ns")
            detail = f" ({residual / 10000:+.3f} ms)" if isinstance(residual, (int, float)) else ""
            self.write(f"Last recording: {name(outcome.get('identity'))} — {describe(outcome['reason'])}{detail}.")
        if outcome and outcome != old_generation.get("last_outcome"):
            if outcome.get("evidence_path"):
                self.write("Recording receipt: " + outcome["evidence_path"])
            if outcome.get("evidence_write_error"):
                self.write("Recording receipt could not be saved: " + outcome["evidence_write_error"])
        if generation.get("failure") and generation.get("failure") != old_generation.get("failure"):
            self.write(
                "Capture recovering: "
                + describe(generation["failure"])
                + ". The current song needs a fresh complete listen after capture is ready."
            )
        if provisional.get("lock") and not (previous.get("provisional_playback") or {}).get("lock"):
            self.write("Content synchronization locked. Waiting for a safe timing handoff.")
        sync = status.get("synchronization") or {}
        check = provisional.get("handoff_check") or {}
        if (
            sync.get("clock") != (previous.get("synchronization") or {}).get("clock")
            and "content" in sync.get("clock", "").lower()
        ):
            self.write("Timing handoff complete: choreography now follows the content clock.")
            if check.get("continuous"):
                self.write(f"Kept live effects during clock change ({check['content_minus_cider_s'] * 1000:+.0f} ms).")
        reason = provisional.get("reason")
        if reason and reason != (previous.get("provisional_playback") or {}).get("reason"):
            self.write("Provisional playback stopped: " + describe(reason) + ".")
            if reason == "unsafe_timing_handoff" and check:
                self.write(
                    f"Clock change blocked by {check['reason']} ({check['content_minus_cider_s'] * 1000:+.0f} ms)."
                )
        failures = status.get("hardware_failures", 0)
        if failures != previous.get("hardware_failures", 0):
            self.write(f"Fixture command failures: {failures} total. See detailed evidence for device errors.")
        if status.get("last_error") and status.get("last_error") != previous.get("last_error"):
            self.write("RoomSync: " + str(status["last_error"]))
        if generation.get("enabled") and now - self.last_progress >= 30:
            state = generation.get("state")
            if state == "capturing":
                text = f"Recording {name(generation.get('active_identity'))}; waiting for the natural ending."
                if generation.get("generation_busy"):
                    text += " The previous show is generating in the background."
            elif generation.get("generation_busy"):
                text = "Generating a completed recording in the background."
            elif state == "waiting-for-cider":
                text = "Waiting for Cider to start."
            elif generation.get("capture_ready"):
                text = "Capture armed; waiting for an eligible complete song. A song already in progress is skipped."
            else:
                text = "Preparing or recovering Cider audio capture."
            self.write("Generation: " + text)
            self.last_progress = now
        self.previous = status
