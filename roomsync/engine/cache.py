"""Exact catalog matching and atomic, derived-only Autopilot show cache."""

import hashlib
import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from roomsync.engine.choreography import ChoreographyTimeline

SCHEMA = 1
ENGINE = "roomsync-maestro"
DURATION_TOLERANCE_MS = 100
SUPPORTED_TIMELINES = {"1.0", "2.0", "3.0", "4.0", "5.0", "6.0", "7.0", "8.0"}


@dataclass(frozen=True)
class TrackIdentity:
    track_id: str
    title: str
    artist: str
    album: str
    duration_ms: int

    @classmethod
    def from_track(cls, track):
        if not track or not all(
            isinstance(s, str) and s.strip() for s in (track.track_id, track.title, track.artist, track.album)
        ):
            return None
        duration = track.duration_ms
        if type(duration) is not int or duration <= 0:
            return None
        return cls(track.track_id, track.title, track.artist, track.album, duration)

    @property
    def key(self):
        return digest(asdict(self))


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def timeline_identity(data):
    metadata = data.get("metadata", {})
    duration = data.get("duration_s", 0)
    if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
        return None
    from roomsync.audio.cider import CiderTrack

    return TrackIdentity.from_track(
        CiderTrack(
            title=data.get("title"),
            artist=data.get("artist"),
            album=metadata.get("album"),
            track_id=metadata.get("track_id"),
            duration_ms=round(duration * 1000),
            state="idle",
        )
    )


def compatible_timeline(data):
    metadata = data.get("metadata", {})
    integrity = metadata.get("input_integrity", {})
    return (
        data.get("version") in SUPPORTED_TIMELINES
        and timeline_identity(data) is not None
        and bool(data.get("cues"))
        and metadata.get("diagnostic_partial") is False
        and integrity.get("full_song_suitable") is True
        and integrity.get("coverage_pct") == 100.0
        and isinstance(integrity.get("alignment"), dict)
        and bool(integrity["alignment"].get("method"))
        and not metadata.get("experimental")
        and not any(isinstance(value, dict) and value.get("experimental") for value in metadata.values())
    )


class ShowCache:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.imported = 0
        self.rejected = 0
        self._index_sig: tuple[tuple[str, int, int], ...] | None = None
        self._index: dict[tuple[str, str, str, str], list[TrackIdentity]] = {}

    def _dir_signature(self) -> tuple[tuple[str, int, int], ...]:
        if not self.directory.is_dir():
            return ()
        entries: list[tuple[str, int, int]] = []
        try:
            with os.scandir(self.directory) as it:
                for item in it:
                    if not item.name.endswith(".json") or not item.is_file():
                        continue
                    try:
                        st = item.stat()
                    except OSError:
                        continue
                    if st.st_size <= 8 * 1024 * 1024:
                        entries.append((item.name, st.st_mtime_ns, st.st_size))
        except OSError:
            return ()
        entries.sort()
        return tuple(entries)

    def _ensure_index(self) -> None:
        sig = self._dir_signature()
        if sig == self._index_sig:
            return
        index: dict[tuple[str, str, str, str], list[TrackIdentity]] = {}
        for name, _, _ in sig:
            path = self.directory / name
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
                stored = entry.get("identity")
                if not isinstance(stored, dict):
                    continue
                stored_dur = stored.get("duration_ms")
                if type(stored_dur) is not int or stored_dur <= 0:
                    continue
                candidate = TrackIdentity(
                    stored["track_id"],
                    stored["title"],
                    stored["artist"],
                    stored["album"],
                    stored_dur,
                )
                key = (candidate.track_id, candidate.title, candidate.artist, candidate.album)
                index.setdefault(key, []).append(candidate)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
                continue
        self._index = index
        self._index_sig = sig

    def get(self, identity):
        if identity is None:
            return None
        exact = self._get_exact(identity)
        if exact is not None:
            return exact
        return self._get_within_duration_tolerance(identity)

    def _get_within_duration_tolerance(self, identity):
        self._ensure_index()
        candidates = self._index.get((identity.track_id, identity.title, identity.artist, identity.album), ())
        for candidate in candidates:
            if abs(candidate.duration_ms - identity.duration_ms) <= DURATION_TOLERANCE_MS:
                timeline = self._get_exact(candidate)
                if timeline is not None:
                    return timeline
        return None

    def _get_exact(self, identity):
        path = self.directory / (identity.key + ".json")
        try:
            if path.stat().st_size > 8 * 1024 * 1024:
                return None
            entry = json.loads(path.read_text(encoding="utf-8"))
            data = entry["timeline"]
            if (
                entry["schema"] != SCHEMA
                or entry["engine"] != ENGINE
                or entry["identity"] != asdict(identity)
                or entry["timeline_sha256"] != digest(data)
                or timeline_identity(data) != identity
                or not compatible_timeline(data)
            ):
                return None
            return ChoreographyTimeline.from_dict(data)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
            return None

    def _store_existing(self, data, source):
        """Imports already generated shows; never certifies their capture isolation."""
        identity = timeline_identity(data)
        if not compatible_timeline(data):
            return False
        try:
            ChoreographyTimeline.from_dict(data)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
            return False
        entry = dict(
            schema=SCHEMA,
            engine=ENGINE,
            identity=asdict(identity),
            timeline=data,
            timeline_sha256=digest(data),
            provenance=dict(
                source=str(source),
                kind="existing-manually-generated-show",
                capture_isolation="not established by cache import",
            ),
        )
        self.directory.mkdir(parents=True, exist_ok=True)
        filename = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.directory, prefix=".pending-", suffix=".tmp", delete=False
            ) as stream:
                filename = stream.name
                json.dump(entry, stream, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(filename, self.directory / (identity.key + ".json"))
            self._index_sig = None
        finally:
            if filename and Path(filename).exists():
                Path(filename).unlink()
        return True

    def import_existing(self, directories):
        """Conservative one-time discovery; old title-only/partial experiments stay manual."""
        candidates = []
        for directory in directories:
            for path in Path(directory).glob("*.json"):
                try:
                    if path.stat().st_size > 8 * 1024 * 1024:
                        continue
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if not compatible_timeline(data):
                        self.rejected += 1
                        continue
                    candidates.append((float(data["version"]), str(path), data))
                except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
                    self.rejected += 1
        seen = set()
        for _, path, data in sorted(candidates, reverse=True):
            identity = timeline_identity(data)
            if identity in seen:
                continue
            seen.add(identity)
            if self.get(identity) is None and self._store_existing(data, path):
                self.imported += 1
