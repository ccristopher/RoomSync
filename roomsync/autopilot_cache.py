"""Exact catalog matching and atomic, derived-only Autopilot show cache."""
from dataclasses import asdict, dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

from roomsync.choreography import ChoreographyTimeline

SCHEMA = 1
ENGINE = 'milestone17-production'
SUPPORTED_TIMELINES = {'1.0', '2.0', '3.0', '4.0', '5.0', '6.0', '7.0', '8.0'}


@dataclass(frozen=True)
class TrackIdentity:
    track_id: str
    title: str
    artist: str
    album: str
    duration_ms: int

    @classmethod
    def from_track(cls, track):
        if not track or not all(isinstance(s, str) and s.strip() for s in (
                track.track_id, track.title, track.artist, track.album)):
            return None
        duration = track.duration_ms
        if type(duration) is not int or duration <= 0:
            return None
        return cls(track.track_id, track.title, track.artist, track.album, duration)

    @property
    def key(self):
        return digest(asdict(self))


# Resolve only observed complete identities to their existing validated entries.
VERIFIED_IDENTITY_ALIASES = {
    TrackIdentity('1772790102', 'Pimple', 'ILLIT', "I'LL LIKE YOU - EP", 160000):
        TrackIdentity('1772790102', 'Pimple', 'ILLIT', "I'LL LIKE YOU - EP", 160048),
    TrackIdentity('1459719086', 'Apple Cider', 'beabadoobee', 'Loveworm', 178918):
        TrackIdentity('1459719086', 'Apple Cider', 'beabadoobee', 'Loveworm', 178966),
}


def digest(data):
    return hashlib.sha256(json.dumps(data,sort_keys=True,separators=(',',':'),
                                     allow_nan=False).encode()).hexdigest()


def timeline_identity(data):
    metadata = data.get('metadata', {})
    duration = data.get('duration_s', 0)
    if not isinstance(duration, (int,float)) or not math.isfinite(duration) or duration <= 0:
        return None
    from roomsync.cider import CiderTrack
    return TrackIdentity.from_track(CiderTrack(
        title=data.get('title'), artist=data.get('artist'), album=metadata.get('album'),
        track_id=metadata.get('track_id'), duration_ms=round(duration * 1000), state='idle'))


def compatible_timeline(data):
    metadata = data.get('metadata', {})
    integrity = metadata.get('input_integrity', {})
    return (data.get('version') in SUPPORTED_TIMELINES and timeline_identity(data) is not None
            and bool(data.get('cues')) and metadata.get('diagnostic_partial') is False
            and integrity.get('full_song_suitable') is True
            and integrity.get('coverage_pct') == 100.0
            and isinstance(integrity.get('alignment'), dict)
            and bool(integrity['alignment'].get('method'))
            and not metadata.get('experimental')
            and not any(isinstance(value,dict) and value.get('experimental')
                        for value in metadata.values()))


class ShowCache:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.imported = 0
        self.rejected = 0

    def get(self, identity):
        if identity is None:
            return None
        exact = self._get_exact(identity)
        alias = VERIFIED_IDENTITY_ALIASES.get(identity)
        return self._get_exact(alias) if exact is None and alias is not None else exact

    def _get_exact(self, identity):
        path = self.directory / (identity.key + '.json')
        try:
            if path.stat().st_size > 8 * 1024 * 1024:
                return None
            entry = json.loads(path.read_text(encoding='utf-8'))
            data = entry['timeline']
            if (entry['schema'] != SCHEMA or entry['engine'] != ENGINE
                    or entry['identity'] != asdict(identity)
                    or entry['timeline_sha256'] != digest(data)
                    or timeline_identity(data) != identity or not compatible_timeline(data)):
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
        except (ValueError,TypeError,KeyError,AttributeError,IndexError,OverflowError):
            return False
        entry = dict(schema=SCHEMA, engine=ENGINE, identity=asdict(identity),
                     timeline=data, timeline_sha256=digest(data),
                     provenance=dict(source=str(source), kind='existing-manually-generated-show',
                                     capture_isolation='not established by cache import'))
        self.directory.mkdir(parents=True,exist_ok=True)
        filename = None
        try:
            with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=self.directory,
                                             prefix='.pending-',suffix='.tmp',delete=False) as stream:
                filename = stream.name
                json.dump(entry,stream,allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(filename,self.directory / (identity.key + '.json'))
        finally:
            if filename and Path(filename).exists():
                Path(filename).unlink()
        return True

    def import_existing(self, directories):
        """Conservative one-time discovery; old title-only/partial experiments stay manual."""
        candidates = []
        for directory in directories:
            for path in Path(directory).glob('*.json'):
                try:
                    if path.stat().st_size > 8 * 1024 * 1024:
                        continue
                    data = json.loads(path.read_text(encoding='utf-8'))
                    if not compatible_timeline(data) or '_17d3_structure' in path.stem:
                        self.rejected += 1
                        continue
                    # Retain the physically preferred preserve-drama variant when
                    # several compatible shows describe exactly the same recording.
                    candidates.append((float(data['version']), '_17d3_drama' in path.stem,
                                       str(path), data))
                except (OSError,ValueError,TypeError,KeyError,AttributeError,IndexError,OverflowError):
                    self.rejected += 1
        seen = set()
        for _, _, path, data in sorted(candidates,reverse=True):
            identity = timeline_identity(data)
            if identity in seen:
                continue
            seen.add(identity)
            if self.get(identity) is None and self._store_existing(data,path):
                self.imported += 1
