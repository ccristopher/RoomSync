"""Build the standalone demo from original synthesized audio and Maestro."""
import asyncio
import json
from pathlib import Path
import time
import wave

import numpy as np

from roomsync.concert_generator import MaestroConcertGenerator, MaestroConfig
from roomsync.concert_simulator import MasterSimClock, _EngineRig
from roomsync.feature_recorder import SongFeatureProfile
from roomsync.score_preview import ScorePreviewCache

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "dist" / "showcase"
RATE = 24000
SECONDS = 24
FPS = 20
TRACKS = (
    ("afterglow", "Afterglow", 90, (45, 48, 52, 55), "auto"),
    ("night-drive", "Night Drive", 120, (38, 41, 45, 48), "auto"),
)


async def make_track(key, title, bpm, notes, palette):
    t = np.arange(SECONDS * RATE) / RATE
    pulse = t * bpm / 60
    beat = pulse % 1
    note = np.asarray(notes)[(pulse // 4).astype(int) % len(notes)]
    frequency = 440 * 2 ** ((note - 69) / 12)
    phase = 2 * np.pi * np.cumsum(frequency) / RATE
    buildup = np.clip((t - 3) / 11, 0.12, 1)
    pad = sum(np.sin(phase * ratio) for ratio in (1, 1.5, 2, 3)) * 0.045
    kick = np.sin(2 * np.pi * (34 * beat + 2 * (1 - np.exp(-beat * 20)))) * np.exp(-beat * 23)
    hat = np.random.default_rng(bpm).uniform(-1, 1, t.size) * np.exp(-(pulse * 2 % 1) * 39)
    pluck = np.sin(phase * 4) * np.exp(-(pulse * 2 % 1) * 5)
    mix = pad + buildup * (kick * 0.32 + hat * 0.12 + pluck * (0.06 if bpm < 100 else 0.14))
    pcm = (mix * np.clip(t * 10, 0, 1) * np.clip((SECONDS - t) * 3, 0, 1) * 32767).astype("<i2")
    with wave.open(str(OUTPUT / f"{key}.wav"), "wb") as audio:
        audio.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        audio.writeframes(pcm.tobytes())

    profile = SongFeatureProfile(title=title, artist="RoomSync", duration_s=SECONDS)
    signal = pcm.astype(float) / 32768
    for index, start in enumerate(profile.times):
        chunk = signal[round(start * RATE):round((start + profile.time_step_s) * RATE)]
        if not len(chunk):
            chunk = signal[-1:]
        spectrum = np.abs(np.fft.rfft(chunk * np.hanning(len(chunk)))) / len(chunk)
        frequencies = np.fft.rfftfreq(len(chunk), 1 / RATE)
        profile.rms[index] = float(np.sqrt(np.mean(chunk ** 2)))
        profile.peak[index] = float(np.max(np.abs(chunk)))
        for band, lower, upper in (("bass", 0, 250), ("mid", 250, 2000), ("high", 2000, RATE / 2 + 1)):
            selected = spectrum[(frequencies >= lower) & (frequencies < upper)]
            getattr(profile, band)[index] = float(np.linalg.norm(selected))
        profile.valid[index] = True
    profile.compute_completeness()

    result = MaestroConcertGenerator(MaestroConfig(palette_key=palette)).generate(
        profile=profile, song_id=key, song_name=title, artist="RoomSync", palette_key=palette,
    )
    timeline = result.timeline
    timeline.metadata["score_rms"] = [float(np.sqrt(np.mean(chunk ** 2))) for chunk in np.array_split(signal, 120)]
    preview = ScorePreviewCache().get(timeline, SECONDS)
    if preview is None:
        raise RuntimeError(f"{title}: score preview unavailable")
    score = {
        "sections": [{"name": section.name, "at": section.start_s} for section in timeline.sections],
        "events": [
            {"name": cue.label, "at": cue.target_hit_time_s if cue.target_hit_time_s is not None else cue.time_s,
             "previewAt": cue.time_s, "kind": cue.cue_type}
            for cue in timeline.cues
        ],
        "envelope": preview["samples"],
    }
    rig = _EngineRig("Showcase")
    await rig.connect()
    clock = MasterSimClock(SECONDS)
    clock.set_scrub_step(True)
    rig.attach_timeline(timeline, clock)
    frames = []
    started = time.monotonic()
    for index in range(SECONDS * FPS):
        await asyncio.sleep(max(0, started + index / FPS - time.monotonic()))
        await rig.step_at(index / FPS)
        snapshot = rig.frame_snapshot()
        frames.append({
            fixture: {field: snapshot[fixture][field] for field in ("color", "brightness", "segments")}
            for fixture in ("h6076", "h617a", "zengge")
        })
    if len({json.dumps(frame) for frame in frames}) < 20:
        raise RuntimeError(f'{title}: insufficient lighting variation')
    show = {"duration": SECONDS, "fps": FPS, "frames": frames, "score": score}
    (OUTPUT / f"{key}.json").write_text(json.dumps(show, separators=(",", ":")), encoding="utf-8")


async def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for track in TRACKS:
        await make_track(*track)


if __name__ == "__main__":
    asyncio.run(main())
