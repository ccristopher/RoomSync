"""Bounded, derived-only artwork handoff. No image, network, or PCM handling."""

from collections import OrderedDict
from dataclasses import dataclass
import colorsys
import hashlib
import math
import threading

IDENTITY_FIELDS = ("track_id", "title", "artist", "album", "duration_ms")
EXTRACTION = "ambient-supported-pair-v1"


def identity_tuple(identity):
    if not isinstance(identity, dict):
        raise ValueError("invalid_artwork_track_identity")
    values = tuple(identity.get(k) for k in IDENTITY_FIELDS)
    if (
        not all(isinstance(x, str) and 0 < len(x) <= 2048 for x in values[:4])
        or type(values[4]) is not int
        or values[4] <= 0
    ):
        raise ValueError("invalid_artwork_track_identity")
    return values


@dataclass(frozen=True)
class ArtworkSnapshot:
    identity: tuple
    token: str
    primary: tuple
    secondary: tuple
    source: str
    quality: tuple
    version: str = EXTRACTION

    def to_dict(self):
        return dict(
            identity=dict(zip(IDENTITY_FIELDS, self.identity)),
            token=self.token,
            primary=list(self.primary),
            secondary=list(self.secondary),
            source=self.source,
            quality=list(self.quality),
            version=self.version,
        )

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError("invalid_artwork_snapshot")
        snapshot = cls(
            identity_tuple(data["identity"]),
            data["token"],
            tuple(data["primary"]),
            tuple(data["secondary"]),
            data["source"],
            tuple(data["quality"]),
            data["version"],
        )
        if (
            snapshot.version != EXTRACTION
            or not isinstance(snapshot.token, str)
            or len(snapshot.token) != 64
            or any(c not in "0123456789abcdef" for c in snapshot.token)
            or not isinstance(snapshot.source, str)
            or not 0 < len(snapshot.source) <= 80
            or any(
                len(c) != 3 or any(type(x) is not int or not 0 <= x <= 255 for x in c)
                for c in (snapshot.primary, snapshot.secondary)
            )
            or len(snapshot.quality) != 4
            or any(type(x) not in (int, float) or not math.isfinite(x) or not 0 <= x <= 1 for x in snapshot.quality)
            or snapshot.quality[3] > 0.5
        ):
            raise ValueError("invalid_artwork_snapshot")
        return snapshot

    def rejection_reason(self):
        if self.source != "artwork-dominant-and-accent":
            return self.source
        chromatic, primary_support, accent_support, separation = self.quality
        if chromatic < 0.05 or primary_support < 0.02 or accent_support < 0.01:
            return "insufficient_supported_artwork_colors"
        if separation < 20 / 360:
            return "insufficient_artwork_hue_separation"
        if any(
            colorsys.rgb_to_hsv(*(x / 255 for x in c))[1] < 0.22 or max(c) < 45 for c in (self.primary, self.secondary)
        ):
            return "nonchromatic_artwork_anchors"
        return None


class ArtworkSnapshots:
    """Immutable values keyed by full recording identity; never current-track lookup."""

    def __init__(self):
        self._entries = OrderedDict()
        self._lock = threading.Lock()

    def accept(self, identity, artwork_url, palette):
        if not artwork_url:
            return
        data = dict(
            identity=identity,
            token=hashlib.sha256(artwork_url.encode()).hexdigest(),
            primary=list(palette.dominant),
            secondary=list(palette.accent),
            source=palette.source,
            quality=list(getattr(palette, "quality", ()) or (0.0, 0.0, 0.0, 0.0)),
            version=EXTRACTION,
        )
        try:
            snapshot = ArtworkSnapshot.from_dict(data)
        except (ValueError, TypeError, KeyError):
            return
        with self._lock:
            if self._entries.get(snapshot.identity, (None, None))[0] != snapshot.token:
                return
            self._entries[snapshot.identity] = (snapshot.token, snapshot)
            self._entries.move_to_end(snapshot.identity)
            while len(self._entries) > 32:
                self._entries.popitem(last=False)

    def freeze(self, identity):
        with self._lock:
            return self._entries.get(identity_tuple(identity), (None, None))[1]

    def expect(self, identity, artwork_url):
        key = identity_tuple(identity)
        token = hashlib.sha256(artwork_url.encode()).hexdigest() if artwork_url else None
        with self._lock:
            if self._entries.get(key, (False, None))[0] == token:
                return
            self._entries[key] = (token, None)
            self._entries.move_to_end(key)
            while len(self._entries) > 32:
                self._entries.popitem(last=False)
