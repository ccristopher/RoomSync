"""
roomsync.audio.cider
~~~~~~~~~~~~~~
Minimal read-only integration for the Cider Apple Music desktop player (v2 API).

Provides:
  - Track metadata parsing (title, artist, album, state, duration, artwork URL)
  - Secure API authentication management (CIDER_API_TOKEN env var, masked logs)
  - Interactive token request helper (POST /api/v2/auth/request)
  - Connection health checks and graceful error handling
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import http.client
import json
import logging
import os
from pathlib import Path
import re
import socket
import threading
from typing import Any, Callable, Optional
import urllib.error
import urllib.parse
import urllib.request

import yaml

logger = logging.getLogger(__name__)

_PLAYBACK_AUTH_ERROR = (
    "Cider API returned 403 Unauthorized. Grant RoomSync Playback in Cider Settings > "
    "Connectivity or set CIDER_API_TOKEN to a token with Playback access."
)
_LIBRARY_AUTH_ERROR = "Animated artwork requires Cider Library access. Static artwork remains available."

DEFAULT_CIDER_URL = "http://127.0.0.1:10767"


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class CiderError(Exception):
    """Base exception for Cider integration errors."""

    pass


class CiderConnectionError(CiderError):
    """Raised when Cider desktop player is closed, unreachable, or port is inactive."""

    pass


class CiderAuthError(CiderError):
    """Raised when Cider API rejects the request due to missing or invalid token."""

    pass


class CiderRequestError(CiderError):
    """Raised when an HTTP error or malformed payload is returned by Cider."""

    pass


# ---------------------------------------------------------------------------
# Data Structures
# ---------------------------------------------------------------------------


@dataclass
class CiderTrack:
    """Represents current playback information reported by Cider."""

    title: str
    artist: str
    album: str
    state: str  # "playing", "paused", "stopped", "idle"
    artwork_url: Optional[str] = None
    duration_ms: Optional[int] = None
    current_time_s: Optional[float] = None
    track_id: Optional[str] = None
    catalog_id: Optional[str] = None
    album_url: Optional[str] = None

    @property
    def identifier(self) -> str:
        """
        Deterministic identifier used for song-change detection.
        Combines artist, title, and album (or track_id if provided).
        """
        if self.track_id:
            return self.track_id
        return f"{self.artist} - {self.title} [{self.album}]".strip()

    def formatted_artwork_url(self, width: int = 512, height: int = 512, fmt: str = "jpg") -> Optional[str]:
        """
        Resolve Apple Music artwork URL template variables ({w}, {h}, {f}).
        """
        if not self.artwork_url:
            return None
        url = self.artwork_url
        url = url.replace("{w}", str(width))
        url = url.replace("{h}", str(height))
        url = url.replace("{f}", fmt)
        return url

    def is_playing(self) -> bool:
        """Return True if media is actively playing."""
        return self.state.lower() == "playing"

    def is_paused(self) -> bool:
        """Return True if media is paused."""
        return self.state.lower() == "paused"


# ---------------------------------------------------------------------------
# Token Auto-Discovery (Sanctioned Local Cache Fallback)
# ---------------------------------------------------------------------------


def _configured_tokens() -> dict[str, str]:
    """Read only RoomSync grants. Cider 4.1 writes indentless YAML sequences."""
    candidates = []

    # 1. Windows Store package path (typical on Windows 10/11)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        pkg_pattern = Path(local_app_data) / "Packages"
        if pkg_pattern.exists():
            for p in pkg_pattern.glob("CiderCollective.Cider_*"):
                cfg = p / "LocalCache" / "Roaming" / "sh.cider.dotnet" / "spa-config.yml"
                if cfg.is_file():
                    candidates.append(cfg)

    # 2. Standard AppData Roaming
    app_data = os.environ.get("APPDATA")
    if app_data:
        cider_roaming = Path(app_data) / "Cider" / "spa-config.yml"
        if cider_roaming.is_file():
            candidates.append(cider_roaming)
        dotnet_roaming = Path(app_data) / "sh.cider.dotnet" / "spa-config.yml"
        if dotnet_roaming.is_file():
            candidates.append(dotnet_roaming)

    tokens = {}
    for cfg_path in candidates:
        try:
            config = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError, RecursionError):
            # YAML diagnostics may include a line containing a credential.
            continue
        section = config.get("connectivity") if isinstance(config, dict) else None
        grants = section.get("apiTokens") if isinstance(section, dict) else None
        if not isinstance(grants, list):
            continue
        for grant in grants:
            if not isinstance(grant, dict):
                continue
            name, token = grant.get("name"), grant.get("token")
            if not isinstance(name, str) or not re.match(r"^roomsync\b", name, re.I):
                continue
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
                continue
            scopes = grant.get("scopes", ["playback"])  # legacy unscoped grant
            if not isinstance(scopes, list):
                continue
            for scope in ("playback", "audio", "library"):
                if scope == "audio" and "playback" not in scopes:
                    continue  # MixingEvidence also probes playback readiness.
                if scope in scopes and (scope not in tokens or len(scopes) < tokens[scope][0]):
                    tokens[scope] = (len(scopes), token)
    return {scope: value for scope, (_, value) in tokens.items()}


# ---------------------------------------------------------------------------
# Cider Client
# ---------------------------------------------------------------------------


class CiderClient:
    """
    Minimal read-only HTTP client for Cider's local playback API.

    Authentication:
      - Uses the `apptoken` HTTP header.
      - Resolves token in priority order:
          1. Explicit constructor argument `token`
          2. Environment variable `CIDER_API_TOKEN`
          3. Environment variable `CIDER_TOKEN`
          4. Auto-discovered token from local `spa-config.yml` if configured
      - Does not print, log, or expose secret tokens in __repr__ or __str__.
    """

    def __init__(
        self,
        base_url: str = DEFAULT_CIDER_URL,
        token: Optional[str] = None,
        timeout: float = 3.0,
        *,
        urlopen: Optional[Callable[..., Any]] = None,
        probe_readiness: Optional[bool] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._urlopen = urlopen
        self.probe_readiness: bool = (urlopen is None) if probe_readiness is None else bool(probe_readiness)

        resolved_token = token or os.environ.get("CIDER_API_TOKEN") or os.environ.get("CIDER_TOKEN")
        self._discover = not resolved_token and self.base_url == DEFAULT_CIDER_URL
        grants = _configured_tokens() if self._discover else {}
        self._token = resolved_token.strip() if resolved_token else grants.get("playback")
        self._library_token = grants.get("library") if self._discover else self._token
        self.library_status = "unverified" if self._library_token else "requires_library_scope"
        self._rpc_ready: bool = False

    @property
    def has_token(self) -> bool:
        """True if an authentication token is configured."""
        return self._token is not None and len(self._token) > 0

    def refresh_grants(self) -> bool:
        """Refresh discovered grants after a denial, preserving explicit credentials."""
        if not self._discover:
            return False
        grants = _configured_tokens()
        previous = self._token
        self._token = grants.get("playback")
        self._library_token = grants.get("library")
        self.library_status = "unverified" if self._library_token else "requires_library_scope"
        return bool(self._token and previous != self._token)

    def set_token(self, token: Optional[str]) -> None:
        """Update active API token."""
        self._discover = False
        self._token = token.strip() if token else None
        self._library_token = self._token
        self.library_status = "unverified" if self._token else "requires_library_scope"

    def __repr__(self) -> str:
        token_status = f"[SET, len={len(self._token)}]" if self._token else "[NOT SET]"
        return f"<CiderClient base_url='{self.base_url}' token={token_status}>"

    def _build_request(
        self, path: str, data: Optional[dict] = None, method: Optional[str] = None
    ) -> urllib.request.Request:
        """Build an HTTP Request with appropriate headers and auth token."""
        url = f"{self.base_url}{path}"
        headers = {
            "User-Agent": "RoomSync/1.0",
            "Accept": "application/json",
        }
        if self._token:
            headers["apptoken"] = self._token

        encoded_data = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            encoded_data = json.dumps(data).encode("utf-8")

        req = urllib.request.Request(url, data=encoded_data, headers=headers)
        if method:
            req.method = method
        return req

    def _open(self, req: urllib.request.Request, timeout: float):
        opener = self._urlopen if self._urlopen is not None else urllib.request.urlopen
        return opener(req, timeout=timeout)

    def is_running(self) -> bool:
        """
        Check if Cider's local server port is active.
        Returns True if reachable (even if 403 unauthorized), False if refused or timed out.
        """
        try:
            req = self._build_request("/api/v2/client/info")
            with self._open(req, timeout=1.0) as resp:
                return resp.status < 500
        except urllib.error.HTTPError as exc:
            # 403 means Cider server is up and enforcing token auth
            return exc.code in (401, 403, 404)
        except (urllib.error.URLError, TimeoutError, OSError):
            return False

    def probe_port_open(self, timeout: float = 0.15) -> bool:
        """Fast TCP check so a closed Cider never stalls HTTP probes."""
        parsed = urllib.parse.urlsplit(self.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    def probe_rpc_ready(
        self,
        timeout: float = 0.35,
        on_conn: Optional[Callable[[Optional[http.client.HTTPConnection]], None]] = None,
    ) -> tuple[bool, Optional[int]]:
        """
        Verify Cider's WebView2 frontend has joined CiderNode's private RPC room
        and initialized ``CiderApp.RPC`` WITHOUT touching any ``/api/v2/*`` route.

        Cider 4's Node host deduplicates in-flight ``/api/v2/*`` EvaluateJS calls
        in a 30-second cache (``I5e`` / ``kur``). Calling ``/api/v2/playback`` or
        ``/api/v2/audio/*`` even 1 ms before WebView2 connects silently drops the
        request and locks that v2 route for a full 30 seconds.

        ``GET /api/v1/playback/is-playing`` bypasses that cache completely while
        exercising the exact same ``EvaluateJS`` -> ``CiderApp.RPC`` bridge, so it
        is safe to poll rapidly during Cider cold-boot without ever poisoning v2.

        Returns
        -------
        (ready, http_status):
          - ``(True, 200)`` when ``is_playing`` returned a boolean (RPC live)
          - ``(True, 404|405|501)`` if v1 is absent on a future Cider build
          - ``(False, 403)`` when token auth failed even after config refresh
          - ``(False, None|status)`` while CiderNode is up but WebView2 is booting
        """
        parsed = urllib.parse.urlsplit(self.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        for attempt in range(2):
            headers = {
                "User-Agent": "RoomSync/1.0",
                "Accept": "application/json",
                "Connection": "close",
            }
            if self._token:
                headers["apptoken"] = self._token
            conn = conn_cls(host, port, timeout=timeout)
            if on_conn is not None:
                on_conn(conn)
            try:
                conn.request("GET", "/api/v1/playback/is-playing", headers=headers)
                resp = conn.getresponse()
                body = resp.read(65536)
                status = int(resp.status)
            except (OSError, TimeoutError, http.client.HTTPException):
                return (False, None)
            finally:
                if on_conn is not None:
                    on_conn(None)
                try:
                    conn.close()
                except Exception:
                    pass

            if status == 403:
                if attempt == 0 and self.refresh_grants():
                    continue
                return (False, 403)
            if status in (404, 405, 501):
                return (True, status)
            if status == 200:
                try:
                    payload = json.loads(body.decode("utf-8"))
                except Exception:
                    return (False, 200)
                if isinstance(payload, dict) and isinstance(payload.get("is_playing"), bool):
                    return (True, 200)
                return (False, 200)
            return (False, status)
        return (False, None)

    def request_token(
        self, app_name: str = "RoomSync", timeout: float = 120.0, *, audio: bool = False, library: bool = False
    ) -> str:
        """
        Programmatically request an API token from Cider using POST /api/v2/auth/request.
        Cider will display a consent dialog to the user.
        If approved by the user, returns the granted token string and updates self._token.
        """
        req_data = {
            "app_name": app_name,
            "scopes": ["playback"],
        }
        if audio:
            req_data["scopes"].append("audio")
        if library:
            req_data["scopes"].append("library")
        req = self._build_request("/api/v2/auth/request", data=req_data, method="POST")

        try:
            with self._open(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                token = body.get("data", {}).get("token")
                if not token:
                    raise CiderRequestError("Cider approved auth request but returned no token.")
                self.set_token(str(token))
                return self._token
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                raise CiderAuthError("Cider authorization request was denied by the user.") from exc
            if exc.code == 408:
                raise CiderAuthError("Cider authorization request timed out waiting for user approval.") from exc
            if exc.code == 409:
                raise CiderRequestError("Another authorization request is currently pending in Cider.") from exc
            raise CiderRequestError(f"Cider auth/request failed with HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CiderConnectionError(f"Could not reach Cider on {self.base_url}: {exc}") from exc

    def get_playback(self) -> Optional[CiderTrack]:
        """
        Query current playback state from GET /api/v2/playback.

        Returns
        -------
        CiderTrack if playback or track information is present, or None if Cider is idle.

        Raises
        ------
        CiderConnectionError: If Cider is closed or unreachable.
        CiderAuthError: If 403 Unauthorized is returned.
        CiderRequestError: If Cider responds with an unexpected error.
        """
        if self.probe_readiness and not self._rpc_ready:
            if not self.probe_port_open(timeout=min(0.15, self.timeout)):
                raise CiderConnectionError(f"Could not connect to Cider on {self.base_url}: port closed")
            ready, status = self.probe_rpc_ready(timeout=min(0.4, self.timeout))
            if status == 403:
                raise CiderAuthError(_PLAYBACK_AUTH_ERROR)
            if not ready:
                raise CiderConnectionError(f"Cider frontend RPC not ready yet on {self.base_url}")
            self._rpc_ready = True

        for attempt in range(2):
            req = self._build_request("/api/v2/playback")
            try:
                with self._open(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    self._rpc_ready = True
                    return self._parse_playback_payload(data)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="ignore")
                if exc.code == 403:
                    if attempt == 0 and self.refresh_grants():
                        continue
                    self._rpc_ready = False
                    raise CiderAuthError(_PLAYBACK_AUTH_ERROR) from exc
                if exc.code == 404:
                    # No current track loaded or empty queue
                    return None
                if exc.code >= 500:
                    self._rpc_ready = False
                raise CiderRequestError(f"Cider API error (HTTP {exc.code}): {body}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                self._rpc_ready = False
                raise CiderConnectionError(f"Could not connect to Cider on {self.base_url}: {exc}") from exc
        return None

    @staticmethod
    def _parse_playback_payload(payload: dict) -> Optional[CiderTrack]:
        """Parse raw Cider GET /api/v2/playback JSON payload into CiderTrack."""
        data = payload.get("data")
        if not data or not isinstance(data, dict):
            return None

        state = str(data.get("state", "unknown")).lower()
        now_playing = data.get("nowPlaying")

        if not now_playing or not isinstance(now_playing, dict):
            # No song currently loaded
            return CiderTrack(
                title="",
                artist="",
                album="",
                state=state,
                artwork_url=None,
            )

        title = str(now_playing.get("name") or now_playing.get("title") or "Unknown Title")
        artist = str(now_playing.get("artistName") or now_playing.get("artist") or "Unknown Artist")
        album = str(now_playing.get("albumName") or now_playing.get("album") or "Unknown Album")
        duration_ms = now_playing.get("durationInMillis")
        play_params = now_playing.get("playParams")
        play_params = play_params if isinstance(play_params, dict) else {}
        raw_id = now_playing.get("id") or play_params.get("catalogId") or play_params.get("id")
        track_id = str(raw_id) if raw_id else None

        raw_catalog_id = play_params.get("catalogId") or now_playing.get("catalogId")
        if raw_catalog_id:
            catalog_id = str(raw_catalog_id)
        elif raw_id and not str(raw_id).startswith(("i.", "l.")):
            catalog_id = str(raw_id)
        else:
            catalog_id = None

        raw_album_url = now_playing.get("url")
        album_url = raw_album_url.strip() if isinstance(raw_album_url, str) and raw_album_url.strip() else None

        artwork_url = None
        artwork_obj = now_playing.get("artwork")
        if isinstance(artwork_obj, dict):
            artwork_url = artwork_obj.get("url")
        elif isinstance(artwork_obj, str):
            artwork_url = artwork_obj

        # Playback time (fall back to nowPlaying.currentPlaybackTime if time block omits it)
        current_time_s = None
        time_info = data.get("time")
        if isinstance(time_info, dict):
            current_time_s = time_info.get("currentTime")
        if current_time_s is None:
            alt_time = now_playing.get("currentPlaybackTime")
            if isinstance(alt_time, (int, float)):
                current_time_s = alt_time
        # Clamp tiny Apple Music negative pre-roll jitter (e.g. -0.001s to -0.3s) at track start
        if isinstance(current_time_s, (int, float)) and -0.5 <= current_time_s < 0.0:
            current_time_s = 0.0

        return CiderTrack(
            title=title,
            artist=artist,
            album=album,
            state=state,
            artwork_url=artwork_url,
            duration_ms=duration_ms,
            current_time_s=current_time_s,
            track_id=track_id,
            catalog_id=catalog_id,
            album_url=album_url,
        )

    def run_amapi(self, path: str, timeout: Optional[float] = None) -> dict:
        """Use Cider's read-only Apple Music proxy, falling back on older hosts."""
        if not path.startswith("/v1/") or ".." in path.split("/"):
            raise ValueError("Expected an Apple Music /v1/ path")
        if not self._library_token or self.library_status == "requires_library_scope":
            raise CiderAuthError(_LIBRARY_AUTH_ERROR)
        req_timeout = self.timeout if timeout is None else timeout
        for legacy in (False, True):
            req = (
                self._build_request("/api/v1/amapi/run-v3", data={"path": path}, method="POST")
                if legacy
                else self._build_request("/api/v2/amapi/raw" + path)
            )
            req.add_header("apptoken", self._library_token)
            try:
                with self._open(req, timeout=req_timeout) as resp:
                    result = json.loads(resp.read().decode("utf-8"))
                    self.library_status = "available"
                    return result
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    self.library_status = "requires_library_scope"
                    raise CiderAuthError(_LIBRARY_AUTH_ERROR) from exc
                if not legacy and exc.code in (404, 405):
                    continue
                raise CiderRequestError(f"Cider AMAPI error (HTTP {exc.code})") from exc
            except (OSError, json.JSONDecodeError) as exc:
                raise CiderConnectionError("Could not query Cider AMAPI") from exc


# ---------------------------------------------------------------------------
# Animated Cover Artwork Resolution (HLS -> Single-File H.264 MP4)
# ---------------------------------------------------------------------------

_ALBUM_URL_RE = re.compile(r"^https?://(?:music|itunes)\.apple\.com/([a-zA-Z]{2})/album/[^/?#]+/(\d+)")
_HLS_ATTR_RE = re.compile(r'([A-Z0-9_-]+)=("[^"]*"|[^,\s]*)')
_MAX_M3U8_BYTES = 262_144


def is_allowed_apple_media_url(url: Optional[str]) -> bool:
    """Allow only credential-free HTTPS URLs hosted on Apple media domains."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        return False
    return host == "apple.com" or host.endswith(".apple.com") or host.endswith(".mzstatic.com")


def parse_apple_music_album_url(album_url: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Extract (storefront, album_id) from a Cider/Apple Music album URL if present."""
    if not album_url or not isinstance(album_url, str):
        return None, None
    match = _ALBUM_URL_RE.match(album_url.strip())
    if not match:
        return None, None
    return match.group(1).lower(), match.group(2)


def _parse_hls_attributes(attr_line: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for key, val in _HLS_ATTR_RE.findall(attr_line):
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = val[1:-1]
        attrs[key] = val
    return attrs


def select_avc1_variant_urls(master_m3u8: str, base_url: str, target_px: int = 360) -> list[str]:
    """Return candidate H.264 child playlist URLs ranked for thumbnail display."""
    lines = [line.strip() for line in master_m3u8.splitlines() if line.strip()]
    candidates: list[tuple[tuple[int, int, int, int], str]] = []
    for idx, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:") or idx + 1 >= len(lines):
            continue
        uri_line = lines[idx + 1]
        if uri_line.startswith("#"):
            continue
        attrs = _parse_hls_attributes(line.split(":", 1)[1])
        codecs = attrs.get("CODECS", "").lower()
        # Require H.264 (avc1) explicitly; Windows WebView2 lacks guaranteed HEVC (hvc1) decode.
        if "avc1" not in codecs or "hvc1" in codecs:
            continue
        video_range = attrs.get("VIDEO-RANGE", "SDR").upper()
        if video_range and video_range != "SDR":
            continue
        resolved = urllib.parse.urljoin(base_url, uri_line)
        if not is_allowed_apple_media_url(resolved):
            continue
        res = attrs.get("RESOLUTION", "")
        width, height = 0, 0
        if "x" in res.lower():
            parts = res.lower().split("x", 1)
            if parts[0].isdigit() and parts[1].isdigit():
                width, height = int(parts[0]), int(parts[1])
        dim = max(width, height)
        bw_raw = attrs.get("AVERAGE-BANDWIDTH") or attrs.get("BANDWIDTH") or "0"
        bandwidth = int(bw_raw) if bw_raw.isdigit() else 0
        # Prefer >=300px SDR H.264 closest to target_px (360x360), then smallest bandwidth.
        below_floor = 0 if (dim == 0 or dim >= 300) else 1
        dist = abs(dim - target_px) if dim > 0 else 10_000
        rank = (below_floor, dist, dim or 10_000, bandwidth)
        candidates.append((rank, resolved))
    candidates.sort(key=lambda item: item[0])
    seen: set[str] = set()
    ordered: list[str] = []
    for _, url in candidates:
        if url not in seen:
            seen.add(url)
            ordered.append(url)
    return ordered


def extract_single_file_mp4_from_media_m3u8(media_m3u8: str, base_url: str) -> Optional[str]:
    """Return a single unencrypted .mp4 URL if the media playlist references one file only."""
    referenced: set[str] = set()
    segment_count = 0
    for raw in media_m3u8.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-KEY:"):
            attrs = _parse_hls_attributes(line.split(":", 1)[1])
            if attrs.get("METHOD", "").upper() != "NONE":
                return None
            continue
        if line.startswith("#EXT-X-MAP:"):
            attrs = _parse_hls_attributes(line.split(":", 1)[1])
            map_uri = attrs.get("URI")
            if not map_uri:
                return None
            resolved = urllib.parse.urljoin(base_url, map_uri)
            if not is_allowed_apple_media_url(resolved):
                return None
            referenced.add(resolved)
            continue
        if line.startswith("#"):
            continue
        resolved = urllib.parse.urljoin(base_url, line)
        if not is_allowed_apple_media_url(resolved):
            return None
        referenced.add(resolved)
        segment_count += 1
    if segment_count < 1 or len(referenced) != 1:
        return None
    only_url = next(iter(referenced))
    if not urllib.parse.urlsplit(only_url).path.lower().endswith(".mp4"):
        return None
    return only_url


def _unwrap_amapi_resources(payload: dict) -> list[dict]:
    if not isinstance(payload, dict):
        return []
    inner = payload.get("data")
    if isinstance(inner, dict) and isinstance(inner.get("data"), list):
        return [item for item in inner["data"] if isinstance(item, dict)]
    if isinstance(inner, list):
        return [item for item in inner if isinstance(item, dict)]
    return []


def _extract_editorial_square_m3u8(album_resource: dict) -> Optional[str]:
    attrs = album_resource.get("attributes")
    if not isinstance(attrs, dict):
        return None
    editorial = attrs.get("editorialVideo")
    if not isinstance(editorial, dict):
        return None
    for key in ("motionDetailSquare", "motionSquareVideo1x1"):
        block = editorial.get(key)
        if isinstance(block, dict):
            video_url = block.get("video")
            if is_allowed_apple_media_url(video_url):
                return str(video_url).strip()
    return None


class AnimatedArtworkResolver:
    """Bounded RAM-only resolver/cache for Apple Music single-file H.264 motion covers."""

    def __init__(
        self,
        client: CiderClient,
        *,
        max_entries: int = 64,
        timeout: float = 3.0,
        text_fetcher: Optional[Callable[[str, float], tuple[str, str]]] = None,
    ) -> None:
        self.client = client
        self.max_entries = max(1, int(max_entries))
        self.timeout = float(timeout)
        self._text_fetcher = text_fetcher
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple, Optional[str]] = OrderedDict()
        self._storefront: Optional[str] = None

    @staticmethod
    def cache_key(track: Optional[CiderTrack]) -> Optional[tuple]:
        """Group tracks sharing the same catalog album under one RAM cache key."""
        if track is None or not getattr(track, "title", None) or getattr(track, "state", None) in ("idle", "stopped"):
            return None
        storefront, album_id = parse_apple_music_album_url(getattr(track, "album_url", None))
        if storefront and album_id:
            return ("album", storefront, album_id)
        catalog_id = getattr(track, "catalog_id", None)
        if catalog_id:
            return ("catalog-song", str(catalog_id))
        track_id = getattr(track, "track_id", None)
        if isinstance(track_id, str) and track_id.startswith("i."):
            return ("library-song", track_id)
        return None

    def peek_cached(self, track: Optional[CiderTrack]) -> tuple[bool, Optional[str]]:
        key = self.cache_key(track)
        if key is None:
            return True, None
        with self._lock:
            if key not in self._cache:
                return False, None
            self._cache.move_to_end(key)
            return True, self._cache[key]

    def _store_cache(self, key: tuple, url: Optional[str]) -> None:
        with self._lock:
            self._cache[key] = url
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_entries:
                self._cache.popitem(last=False)

    def _fetch_m3u8(self, url: str) -> tuple[str, str]:
        if not is_allowed_apple_media_url(url):
            raise ValueError("Disallowed animated artwork URL.")
        if self._text_fetcher is not None:
            final_url, text = self._text_fetcher(url, self.timeout)
            if not is_allowed_apple_media_url(final_url):
                raise ValueError("Disallowed animated artwork redirect URL.")
            return final_url, text
        req = urllib.request.Request(url, headers={"User-Agent": "RoomSync/1.0"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            final_url = getattr(resp, "url", None) or url
            if not is_allowed_apple_media_url(final_url):
                raise ValueError("Disallowed animated artwork redirect URL.")
            raw = resp.read(_MAX_M3U8_BYTES + 1)
            if len(raw) > _MAX_M3U8_BYTES:
                raise ValueError("Playlist exceeds byte bound.")
            return final_url, raw.decode("utf-8", errors="replace")

    def _resolve_storefront(self) -> str:
        with self._lock:
            if self._storefront:
                return self._storefront
        sf = "us"
        try:
            payload = self.client.run_amapi("/v1/me/storefront", timeout=self.timeout)
            items = _unwrap_amapi_resources(payload)
            if items and isinstance(items[0].get("id"), str) and items[0]["id"].strip():
                sf = items[0]["id"].strip().lower()
        except CiderError:
            return sf
        with self._lock:
            self._storefront = sf
        return sf

    def _fetch_album_m3u8_url(
        self,
        track: CiderTrack,
        abort_event: Optional[threading.Event],
    ) -> tuple[Optional[str], Optional[tuple]]:
        """Query Cider AMAPI for the square HLS master URL; return (master_url, secondary_album_key)."""
        storefront, album_id = parse_apple_music_album_url(getattr(track, "album_url", None))
        if storefront and album_id:
            res = self.client.run_amapi(
                f"/v1/catalog/{storefront}/albums/{album_id}?extend=editorialVideo",
                timeout=self.timeout,
            )
            albums = _unwrap_amapi_resources(res)
            if not albums:
                return None, None
            return _extract_editorial_square_m3u8(albums[0]), None

        if abort_event is not None and abort_event.is_set():
            return None, None

        catalog_id = getattr(track, "catalog_id", None)
        if not catalog_id and isinstance(getattr(track, "track_id", None), str) and track.track_id.startswith("i."):
            lib_res = self.client.run_amapi(
                f"/v1/me/library/songs/{urllib.parse.quote(track.track_id)}?include=catalog",
                timeout=self.timeout,
            )
            lib_items = _unwrap_amapi_resources(lib_res)
            if lib_items:
                rel = ((lib_items[0].get("relationships") or {}).get("catalog") or {}).get("data") or []
                if rel and isinstance(rel[0], dict) and rel[0].get("id"):
                    catalog_id = str(rel[0]["id"])
        if not catalog_id:
            return None, None

        if abort_event is not None and abort_event.is_set():
            return None, None

        sf = storefront or self._resolve_storefront()
        song_res = self.client.run_amapi(
            f"/v1/catalog/{sf}/songs/{urllib.parse.quote(catalog_id)}?include=albums&extend[albums]=editorialVideo",
            timeout=self.timeout,
        )
        songs = _unwrap_amapi_resources(song_res)
        albums: list[dict] = []
        if songs:
            rel_albums = ((songs[0].get("relationships") or {}).get("albums") or {}).get("data")
            if isinstance(rel_albums, list):
                albums = [a for a in rel_albums if isinstance(a, dict)]
        if not albums:
            if abort_event is not None and abort_event.is_set():
                return None, None
            alt_res = self.client.run_amapi(
                f"/v1/catalog/{sf}/songs/{urllib.parse.quote(catalog_id)}/albums?extend=editorialVideo",
                timeout=self.timeout,
            )
            albums = _unwrap_amapi_resources(alt_res)
        if not albums:
            return None, None
        resolved_album_id = albums[0].get("id")
        secondary_key = ("album", sf, str(resolved_album_id)) if resolved_album_id else None
        return _extract_editorial_square_m3u8(albums[0]), secondary_key

    def resolve(
        self,
        track: Optional[CiderTrack],
        abort_event: Optional[threading.Event] = None,
    ) -> Optional[str]:
        """Resolve an animated cover to a single-file H.264 .mp4 URL, or None if unavailable/cancelled."""
        key = self.cache_key(track)
        if key is None or not hasattr(self.client, "run_amapi"):
            return None
        found, cached = self.peek_cached(track)
        if found:
            return cached
        if abort_event is not None and abort_event.is_set():
            return None

        try:
            master_url, secondary_key = self._fetch_album_m3u8_url(track, abort_event)
        except (CiderError, urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            logger.debug("Animated artwork AMAPI lookup failed: %s", exc)
            return None

        if abort_event is not None and abort_event.is_set():
            return None

        if secondary_key is not None:
            with self._lock:
                if secondary_key in self._cache:
                    self._cache.move_to_end(secondary_key)
                    hit = self._cache[secondary_key]
                    self._cache[key] = hit
                    self._cache.move_to_end(key)
                    return hit

        if not master_url:
            self._store_cache(key, None)
            if secondary_key is not None:
                self._store_cache(secondary_key, None)
            return None

        try:
            final_master_url, master_text = self._fetch_m3u8(master_url)
            if abort_event is not None and abort_event.is_set():
                return None
            variants = select_avc1_variant_urls(master_text, final_master_url)
            selected_mp4: Optional[str] = None
            for variant_url in variants[:3]:
                if abort_event is not None and abort_event.is_set():
                    return None
                final_child_url, child_text = self._fetch_m3u8(variant_url)
                if abort_event is not None and abort_event.is_set():
                    return None
                selected_mp4 = extract_single_file_mp4_from_media_m3u8(child_text, final_child_url)
                if selected_mp4:
                    break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            logger.debug("Animated artwork playlist resolution failed: %s", exc)
            return None

        if abort_event is not None and abort_event.is_set():
            return None

        self._store_cache(key, selected_mp4)
        if secondary_key is not None:
            self._store_cache(secondary_key, selected_mp4)
        return selected_mp4
