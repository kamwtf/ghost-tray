#!/usr/bin/env python3
"""ghost_tray.py — mirror ListenBrainz now-playing onto the local Spotify desktop client.

Polls ListenBrainz every few seconds. When a track is playing there, resolves it
through the ghost-bridge Spicetify extension running inside the Spotify desktop
client, and starts it with Spicetify.Player. Pauses when ListenBrainz goes quiet.
No Spotify Web API calls and no Spotify Premium required: the client controls
itself through the extension's local HTTP door on 127.0.0.1:9100.
"""
from __future__ import annotations

import errno
import hmac
import json
import logging
import logging.handlers
import math
import os
import select
import signal
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests
import tkinter as tk

from . import __version__, glass, lastfm
from .matching import (
    GOOD_ENOUGH,
    MATCH_THRESHOLD,
    artist_score,
    match_score,
    norm_text,
    rank,
    search_queries,
)

USER_AGENT = f"ghost-tray/{__version__}"

DEFAULTS: dict[str, Any] = {
    "listenbrainz_user": "",
    "listenbrainz_token": "",
    "bridge_url": "http://127.0.0.1:9100",
    "poll_interval": 5.0,
    "min_track_seconds": 10.0,
    "lead_in_seconds": 2.0,
    "volume_percent": 0,
    "bridge_token": "",  # shared with ghost-bridge.js; written by setup.sh
    # Optional: scrobble songs that aren't on Spotify to another Last.fm
    # account. `python -m ghost_tray lastfm-login` fills these in.
    "lastfm_alt_enabled": False,
    "lastfm_alt_api_key": "",
    "lastfm_alt_api_secret": "",
    "lastfm_alt_session_key": "",
    "lastfm_alt_user": "",
}
LASTFM_KEYS = ("lastfm_alt_api_key", "lastfm_alt_api_secret", "lastfm_alt_session_key")

LB_GRACE = 20.0  # seconds of ListenBrainz errors to ride out before pausing
START_GRACE = 12.0  # seconds Spotify gets to actually start a track
MAX_STARTS = 3  # give up on a song Spotify won't start after this many tries
END_SLACK_MS = 3000  # a track this close to its end counts as finished
# Spotify's crossfade loads the next track up to 12 s before the end.
CROSSFADE_SLACK_MS = 13_000

# Album covers: Deezer's public search API first (no account or key needed),
# then the cover from Spotify's own search result. Images are only downloaded
# over HTTPS from these image CDNs.
DEEZER_SEARCH = "https://api.deezer.com/search"
COVER_HOSTS = ("dzcdn.net", "scdn.co", "spotifycdn.com")
COVER_SIZE = 352

SEARCH_LIMIT = 20  # results asked for per Spotify search
FOUND_TTL = 6 * 3600.0  # seconds a search result is reused for the same song


class ConfigError(RuntimeError):
    pass


def config_path() -> Path:
    env = os.environ.get("GHOST_TRAY_CONFIG")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".config" / "ghost-tray" / "config.json"


# key -> (friendly label, minimum, maximum allowed value)
NUMBER_RULES: dict[str, tuple[str, float, float]] = {
    "poll_interval": ("Poll interval", 1.0, 3600.0),
    "min_track_seconds": ("Skip-under value", 0.0, 86400.0),
    "lead_in_seconds": ("Start position", 0.0, 86400.0),
}


def validate_config(
    raw: dict[str, Any], *, require_user: bool, strict: bool = False
) -> dict[str, Any]:
    """Merge raw values over DEFAULTS and normalise them.

    The single source of truth for config rules, shared by the config file
    loader and the GUI's Save settings button. Raises ConfigError. `strict`
    rejects a volume or number that is too large instead of clamping it.
    """
    cfg = dict(DEFAULTS)
    cfg.update(raw)
    cfg["listenbrainz_user"] = str(cfg.get("listenbrainz_user") or "").strip()
    cfg["listenbrainz_token"] = str(cfg.get("listenbrainz_token") or "").strip()
    if require_user and not cfg["listenbrainz_user"]:
        raise ConfigError("ListenBrainz username is required")
    for key, (label, minimum, maximum) in NUMBER_RULES.items():
        try:
            value = float(str(cfg[key]).strip())
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{label} ({key}) must be a number") from exc
        if not math.isfinite(value) or value < minimum:
            raise ConfigError(f"{label} ({key}) must be at least {minimum:g}")
        if strict and value > maximum:
            raise ConfigError(f"{label} ({key}) must be at most {maximum:g}")
        cfg[key] = min(value, maximum)
    try:
        volume = float(str(cfg["volume_percent"]).strip())
        if not math.isfinite(volume) or (strict and not 0 <= volume <= 100):
            raise ValueError(volume)
        cfg["volume_percent"] = max(0, min(100, int(round(volume))))
    except (TypeError, ValueError) as exc:
        raise ConfigError("Volume (volume_percent) must be a number from 0 to 100") from exc
    cfg["bridge_token"] = str(cfg.get("bridge_token") or "").strip()
    for key in (*LASTFM_KEYS, "lastfm_alt_user"):
        cfg[key] = str(cfg.get(key) or "").strip()
    enabled = cfg.get("lastfm_alt_enabled")
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    cfg["lastfm_alt_enabled"] = bool(enabled)
    cfg["bridge_url"] = (
        str(cfg.get("bridge_url") or "").strip().rstrip("/") or DEFAULTS["bridge_url"]
    )
    return cfg


def load_config(path: Path) -> dict[str, Any]:
    """Load the config file. An empty username is allowed so the GUI can be
    used to fill it in (the engine stays idle until it is set)."""
    try:
        with path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"{path} not found; run setup.sh") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top-level JSON must be an object")
    try:
        return validate_config(raw, require_user=False)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def missing_user_hint(raw_path: Path) -> str:
    try:
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if isinstance(raw, dict) and ("lastfm_user" in raw or "lastfm_api_key" in raw):
        return " (old last.fm keys found; re-run setup.sh to migrate)"
    return ""


@dataclass
class HistoryEntry:
    name: str
    artist: str
    outcome: str  # "Mirrored", or why it was not
    ok: bool
    at: float  # Unix time


@dataclass
class Snapshot:
    state: str = "idle"
    paused: bool = False
    name: str = ""
    artist: str = ""
    note: str = ""
    last_poll: float = 0.0
    recent: list[tuple[str, str, int]] = field(default_factory=list)
    cover: bytes | None = None  # PNG, already rounded/framed for the window
    cover_seq: int = 0
    listenbrainz_ok: bool | None = None  # None: not known yet
    spotify_ok: bool = False
    position_ms: int = 0  # only while mirroring; 0/0 otherwise
    duration_ms: int = 0
    history: list["HistoryEntry"] = field(default_factory=list)  # newest first


class ListenBrainzError(RuntimeError):
    def __init__(
        self,
        message: str,
        friendly: str = "Can't reach ListenBrainz. Trying again.",
        permanent: bool = False,
        retry_after: float = 0.0,
    ) -> None:
        super().__init__(message)
        self.friendly = friendly  # shown in the window
        self.permanent = permanent  # waiting won't help; the user must act
        self.retry_after = retry_after  # seconds, when rate limited


class BridgeError(RuntimeError):
    def __init__(self, message: str, kind: str = "") -> None:
        super().__init__(message)
        self.kind = kind  # offline, rejected, search, port or ""


class ListenBrainzClient:
    API = "https://api.listenbrainz.org/1"

    def __init__(self, user: str, token: str, session: requests.Session) -> None:
        self.user = user
        self.token = token
        self.session = session
        self.base = f"{self.API}/user/{requests.utils.quote(user, safe='')}"

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Token {self.token}"
        try:
            resp = self.session.get(
                path if path.startswith("https://") else f"{self.base}{path}",
                params=params, headers=headers, timeout=(4, 8),
            )
        except requests.RequestException as exc:
            raise ListenBrainzError(f"listenbrainz unreachable: {exc}") from exc
        if resp.status_code == 404:
            raise ListenBrainzError(
                f"listenbrainz user not found: {self.user}",
                f"ListenBrainz has no user named “{self.user}”. Check Settings.",
                permanent=True,
            )
        if resp.status_code == 401:
            raise ListenBrainzError(
                "listenbrainz rejected the user token",
                "ListenBrainz rejected your token. Check Settings.",
                permanent=True,
            )
        if resp.status_code == 429:
            raise ListenBrainzError(
                "listenbrainz rate limit reached",
                "ListenBrainz asked us to slow down. Trying again soon.",
                retry_after=self._retry_after(resp.headers),
            )
        if resp.status_code != 200:
            raise ListenBrainzError(
                f"listenbrainz HTTP {resp.status_code}: {resp.text.strip()[:160]}"
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise ListenBrainzError("listenbrainz returned non-JSON") from exc
        if not isinstance(data, dict):
            raise ListenBrainzError("listenbrainz returned unexpected JSON")
        payload = data.get("payload")
        return payload if isinstance(payload, dict) else data

    @staticmethod
    def _retry_after(headers: Any) -> float:
        for name in ("Retry-After", "X-RateLimit-Reset-In"):
            try:
                value = float(headers.get(name) or "")
            except ValueError:
                continue
            if math.isfinite(value) and value > 0:
                return value
        return 30.0

    @staticmethod
    def _on_spotify(metadata: dict[str, Any]) -> bool:
        """True if this listen happened on Spotify itself."""
        extra = metadata.get("additional_info")
        extra = extra if isinstance(extra, dict) else {}
        return "spotify" in f"{extra.get('music_service')} {extra.get('music_service_name')}".lower()

    def check(self) -> str | None:
        """A problem with this account to show the user, or None."""
        try:
            self._get("/listen-count")
        except ListenBrainzError as exc:
            if exc.permanent:
                return exc.friendly
            raise
        if self.token and self._get(f"{self.API}/validate-token").get("valid") is False:
            return "ListenBrainz rejected that token."
        return None

    def now_playing(self) -> dict[str, Any] | None:
        listens = self._get("/playing-now").get("listens") or []
        if not isinstance(listens, list) or not listens or not isinstance(listens[0], dict):
            return None
        metadata = listens[0].get("track_metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        name = str(metadata.get("track_name") or "").strip()
        artist = str(metadata.get("artist_name") or "").strip()
        if not name or not artist:
            return None
        extra = metadata.get("additional_info")
        extra = extra if isinstance(extra, dict) else {}
        try:
            duration_ms = int(extra.get("duration_ms") or 0) or int(extra.get("duration") or 0) * 1000
        except (TypeError, ValueError):
            duration_ms = 0
        return {
            "name": name,
            "artist": artist,
            "album": str(metadata.get("release_name") or "").strip(),
            "duration_ms": max(0, duration_ms),
            "on_spotify": self._on_spotify(metadata),
        }

    def recent(self, count: int = 5, min_ts: int = 0) -> list[dict[str, Any]]:
        """Finished listens, newest first. `min_ts`: only those after it."""
        count = max(1, min(int(count), 100))
        params: dict[str, Any] = {"count": count}
        if min_ts > 0:
            params["min_ts"] = int(min_ts)
        listens = self._get("/listens", params=params).get("listens") or []
        out: list[dict[str, Any]] = []
        for item in listens if isinstance(listens, list) else []:
            if not isinstance(item, dict):
                continue
            metadata = item.get("track_metadata")
            metadata = metadata if isinstance(metadata, dict) else {}
            name = str(metadata.get("track_name") or "").strip()
            artist = str(metadata.get("artist_name") or "").strip()
            try:
                listened_at = int(item.get("listened_at") or 0)
            except (TypeError, ValueError):
                listened_at = 0
            if not name or not artist:
                continue
            extra = metadata.get("additional_info")
            extra = extra if isinstance(extra, dict) else {}
            try:
                duration_ms = int(extra.get("duration_ms") or 0) or int(extra.get("duration") or 0) * 1000
            except (TypeError, ValueError):
                duration_ms = 0
            out.append(
                {
                    "name": name,
                    "artist": artist,
                    "album": str(metadata.get("release_name") or "").strip(),
                    "duration_ms": max(0, duration_ms),
                    "listened_at": listened_at,
                    "on_spotify": self._on_spotify(metadata),
                }
            )
            if len(out) >= count:
                break
        return out

    @staticmethod
    def track_key(info: dict[str, Any]) -> str:
        return f"{info['artist'].casefold()}|{info['name'].casefold()}"


def is_spotify_origin(origin: str) -> bool:
    parsed = urllib.parse.urlparse(origin)
    return parsed.scheme == "https" and (parsed.hostname or "").endswith(".spotify.com")


class BridgeClient:
    """Local HTTP server that the ghost-bridge Spicetify extension polls.

    Spotify's renderer has no Node.js `require`, so the extension cannot listen
    on a port itself. The tray app listens on 127.0.0.1:9100 and the extension
    long-polls /poll: the request is held open until a command is queued (or
    POLL_HOLD seconds pass), the extension runs it with Spicetify.Player and
    posts the result to /reply. Idle traffic is one request per POLL_HOLD
    seconds instead of several per second, and commands are delivered at once.

    Any web page can send requests to localhost, so browser requests are only
    accepted from Spotify's own origin, and /poll and /reply also need the
    secret that setup.sh writes into both the config and the extension.
    """

    POLL_HOLD = 20.0
    CONNECTED_GRACE = 3.0

    def __init__(self, base_url: str, log: logging.Logger, token: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        parsed = urllib.parse.urlparse(self.base_url)
        self.host = parsed.hostname or "127.0.0.1"
        try:
            self.port = parsed.port or 9100
        except ValueError:
            self.port = 9100
        self.log = log
        self.token = token
        self._rejected = float("-inf")  # last poll with a wrong token
        self.on_show: Callable[[], None] | None = None
        self._cond = threading.Condition()
        self._queue: deque[dict[str, Any]] = deque()
        self._inflight: dict[int, dict[str, Any]] = {}
        self._results: dict[int, dict[str, Any]] = {}
        self._next_id = 1
        self._last_poll = float("-inf")
        self._waiting = 0  # long-poll requests currently held open
        self._generation = 0  # bumped by cancel_pending()
        self._closing = False
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._found: dict[str, tuple[float, dict[str, Any]]] = {}  # search cache

    def start(self) -> None:
        with self._lock:
            if self._server is not None:
                return
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

            bridge = self

            class Handler(BaseHTTPRequestHandler):
                # Keep-alive: the extension reuses one connection instead of
                # opening a new socket (and server thread) for every request.
                protocol_version = "HTTP/1.1"

                def setup(self) -> None:
                    super().setup()
                    # Headers and body are separate small writes; without this,
                    # Nagle + delayed ACK adds ~40 ms to every kept-alive reply.
                    try:
                        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass

                def _origin_ok(self) -> bool:
                    # Host check: stops DNS rebinding (evil.example -> 127.0.0.1).
                    host = urllib.parse.urlsplit("//" + (self.headers.get("Host") or ""))
                    if (host.hostname or "") not in {"127.0.0.1", "localhost", "::1", bridge.host}:
                        return False
                    origin = self.headers.get("Origin")
                    if origin is None:
                        # curl and our own launcher; browsers mark cross-site
                        # requests without an Origin (images, links) like this.
                        return self.headers.get("Sec-Fetch-Site") in (None, "none", "same-origin")
                    return is_spotify_origin(origin)

                def _allowed(self, need_token: bool) -> bool:
                    if not self._origin_ok():
                        self.close_connection = True
                        self._json(403, {"error": "forbidden"})
                        return False
                    if need_token and bridge.token:
                        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                        given = (query.get("token") or [""])[0]
                        if not hmac.compare_digest(given.encode(), bridge.token.encode()):
                            bridge._note_rejected()
                            self.close_connection = True
                            self._json(403, {"error": "wrong token; re-run setup.sh"})
                            return False
                    return True

                def _cors(self) -> None:
                    origin = self.headers.get("Origin")
                    if not origin or not is_spotify_origin(origin):
                        return
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type")
                    self.send_header("Access-Control-Allow-Private-Network", "true")

                def _json(self, code: int, obj: dict[str, Any]) -> bool:
                    body = json.dumps(obj).encode("utf-8")
                    try:
                        self.send_response(code)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Cache-Control", "no-store")
                        self._cors()
                        self.end_headers()
                        self.wfile.write(body)
                        self.wfile.flush()
                        return True
                    except OSError:
                        self.close_connection = True
                        return False

                def _peer_alive(self) -> bool:
                    """False once the extension has hung up (e.g. Spotify quit),
                    so a held poll never swallows a command for a dead socket."""
                    try:
                        readable, _, _ = select.select([self.connection], [], [], 0)
                        if not readable:
                            return True
                        return bool(self.connection.recv(1, socket.MSG_PEEK))
                    except (OSError, ValueError):
                        return False

                def do_OPTIONS(self) -> None:  # noqa: N802
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self._cors()
                    self.end_headers()

                def do_GET(self) -> None:  # noqa: N802
                    parsed = urllib.parse.urlparse(self.path)
                    path = parsed.path
                    if not self._allowed(need_token=path == "/poll"):
                        return
                    if path == "/poll":
                        # ?wait=0 (or an old extension build) still works: it
                        # simply gets an answer after at most POLL_HOLD seconds.
                        hold = bridge.POLL_HOLD
                        query = urllib.parse.parse_qs(parsed.query)
                        if query.get("wait"):
                            try:
                                hold = max(0.0, min(bridge.POLL_HOLD, float(query["wait"][0])))
                            except ValueError:
                                pass
                        cmd = bridge._pop_command(hold, self._peer_alive)
                        if cmd is None:
                            self.close_connection = True
                            return
                        if not self._json(200, cmd) and cmd.get("id"):
                            bridge._requeue(cmd)
                    elif path == "/show":
                        if bridge.on_show is not None:
                            try:
                                bridge.on_show()
                            except Exception:
                                pass
                        self._json(200, {"ok": True, "app": "ghost-tray"})
                    elif path == "/health":
                        self._json(
                            200,
                            {
                                "ok": True,
                                "extension_connected": bridge.extension_connected(),
                            },
                        )
                    else:
                        self._json(404, {"error": "not found"})

                def do_POST(self) -> None:  # noqa: N802
                    path = urllib.parse.urlparse(self.path).path
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        length = -1
                    if length < 0 or length > 1_000_000:
                        self.close_connection = True
                        self._json(400, {"error": "bad body"})
                        return
                    # Always drain the body so a kept-alive connection stays in sync.
                    raw = self.rfile.read(length) if length else b""
                    if not self._allowed(need_token=True):
                        return
                    if path != "/reply":
                        self._json(404, {"error": "not found"})
                        return
                    try:
                        payload = json.loads(raw.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        self._json(400, {"error": "bad json"})
                        return
                    bridge._store_reply(payload)
                    self._json(200, {"ok": True})

                def log_message(self, fmt: str, *args: Any) -> None:
                    return

            class Server(ThreadingHTTPServer):
                allow_reuse_address = True
                daemon_threads = True

                def handle_error(self, request: Any, client_address: Any) -> None:
                    # Spotify closing mid-request is normal; anything else isn't.
                    if not isinstance(sys.exc_info()[1], OSError):
                        bridge.log.exception("bridge request failed")

            try:
                self._server = Server((self.host, self.port), Handler)
            except OSError as exc:
                if getattr(exc, "errno", None) == errno.EADDRINUSE:
                    raise BridgeError(
                        f"port {self.port} is already in use — another ghost-tray window/service is probably already running",
                        "port",
                    ) from exc
                raise BridgeError(
                    f"cannot listen on {self.host}:{self.port}: {exc}", "port"
                ) from exc
            with self._cond:
                self._closing = False
            self._thread = threading.Thread(
                target=self._server.serve_forever,
                kwargs={"poll_interval": 0.5},
                name="bridge-http",
                daemon=True,
            )
            self._thread.start()

    def _note_rejected(self) -> None:
        with self._cond:
            self._rejected = time.monotonic()
            self._cond.notify_all()

    def close(self) -> None:
        with self._lock:
            server = self._server
            self._server = None
        with self._cond:
            self._closing = True  # releases held long-polls
            self._cond.notify_all()
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass

    def cancel_pending(self) -> None:
        """Abort commands that are currently waiting (used on quit so the
        engine thread is free to send the final pause right away)."""
        with self._cond:
            self._generation += 1
            self._cond.notify_all()

    def _connected_locked(self) -> bool:
        return self._waiting > 0 or bool(self._inflight) or time.monotonic() - self._last_poll <= self.CONNECTED_GRACE

    def extension_connected(self) -> bool:
        with self._cond:
            return self._connected_locked()

    def _pop_command(
        self, hold: float, alive: Callable[[], bool]
    ) -> dict[str, Any] | None:
        """Wait up to `hold` seconds for a command. Returns {"id": 0} when
        there is nothing to do, or None if the poller hung up."""
        deadline = time.monotonic() + hold
        with self._cond:
            self._waiting += 1
            self._last_poll = time.monotonic()
            self._cond.notify_all()  # wake commands waiting for a connection
            try:
                while not self._queue and not self._closing:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(min(remaining, 1.0))
                    if not self._queue and not alive():
                        return None
                if not self._queue or self._closing:
                    return {"id": 0}
                if not alive():
                    return None  # leave the command for a live poller
                cmd = self._queue.popleft()
                self._inflight[cmd["id"]] = cmd
                return cmd
            finally:
                self._waiting -= 1
                self._last_poll = time.monotonic()

    def _requeue(self, cmd: dict[str, Any]) -> None:
        with self._cond:
            if self._inflight.pop(cmd["id"], None) is not None:
                self._queue.appendleft(cmd)
                self._cond.notify_all()

    def _store_reply(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        try:
            cid = int(payload.get("id"))
        except (TypeError, ValueError):
            return
        with self._cond:
            if cid in self._inflight:
                self._inflight.pop(cid, None)
                self._results[cid] = payload
                self._cond.notify_all()

    def _command(
        self, name: str, params: dict[str, Any] | None = None, timeout: float = 6.0
    ) -> dict[str, Any]:
        self.start()
        deadline = time.monotonic() + timeout
        # Don't burn the whole timeout waiting for an extension that is not there.
        connect_deadline = min(deadline, time.monotonic() + self.CONNECTED_GRACE + 1.0)
        cancelled = False
        result: dict[str, Any] | None = None
        with self._cond:
            generation = self._generation
            while not self._connected_locked():
                remaining = connect_deadline - time.monotonic()
                if remaining <= 0 or self._generation != generation:
                    break
                self._cond.wait(min(remaining, 0.5))
            if self._generation != generation:
                raise BridgeError(f"ghost-bridge command {name} cancelled")
            if not self._connected_locked():
                if time.monotonic() - self._rejected < 10.0:
                    raise BridgeError(
                        "the ghost-bridge extension has no valid token; re-run setup.sh "
                        "and restart Spotify",
                        "rejected",
                    )
                raise BridgeError(
                    f"ghost-bridge extension is not connected at {self.base_url}; "
                    "install/enable ghost-bridge.js in Spicetify, restart Spotify, "
                    "then restart ghost-tray.service",
                    "offline",
                )
            cid = self._next_id
            self._next_id += 1
            self._queue.append({"id": cid, "cmd": name, "params": params or {}})
            self._cond.notify_all()
            while cid not in self._results:
                if self._generation != generation:
                    cancelled = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            result = self._results.pop(cid, None)
            if result is None:
                self._queue = deque(c for c in self._queue if c["id"] != cid)
                self._inflight.pop(cid, None)
        if result is None:
            if cancelled:
                raise BridgeError(f"ghost-bridge command {name} cancelled")
            raise BridgeError(f"ghost-bridge command {name} timed out after {timeout:.0f}s")
        if not result.get("ok"):
            raise BridgeError(
                f"ghost-bridge {name} failed: {result.get('error') or 'unknown error'}",
                "search" if name == "search" else "",
            )
        data = result.get("data")
        return data if isinstance(data, dict) else {}

    def state(self) -> dict[str, Any]:
        return self._command("state", timeout=6.0)

    def _search(self, query: str) -> list[dict[str, Any]]:
        """Everything Spotify suggests for one search term, unfiltered."""
        data = self._command(
            "search", {"q": query.strip(), "limit": SEARCH_LIMIT}, timeout=10.0
        )
        items = data.get("items")
        return [
            i for i in (items if isinstance(items, list) else [])
            if isinstance(i, dict) and str(i.get("uri") or "").startswith("spotify:")
        ]

    def search(self, name: str, artist: str) -> list[dict[str, Any]]:
        """Candidates for a track, best match first (for choosing by hand)."""
        pool: list[dict[str, Any]] = []
        for i, query in enumerate(search_queries(name, artist)[:2]):
            try:
                pool.extend(self._search(query))
            except BridgeError:
                if i == 0:
                    raise
        return [item for _, item in rank(name, artist, pool)]

    def search_track(
        self, name: str, artist: str, duration_ms: int = 0, album: str = ""
    ) -> dict[str, Any] | None:
        """The best Spotify match, or None. Tries broader search terms until
        one gives a confident match, so odd spellings still find the song."""
        key = f"{norm_text(artist)}|{norm_text(name)}|{duration_ms // 5000}"
        with self._lock:
            hit = self._found.get(key)
        if hit is not None and time.monotonic() - hit[0] < FOUND_TTL:
            return dict(hit[1])
        pool: list[dict[str, Any]] = []
        best: tuple[float, dict[str, Any]] | None = None
        for i, query in enumerate(search_queries(name, artist)):
            try:
                pool.extend(self._search(query))
            except BridgeError:
                if i == 0:
                    raise  # Spotify can't search at all: not "no match"
                self.log.info("extra search %r failed; using what we have", query)
                break
            ranked = rank(name, artist, pool, duration_ms, album)
            best = ranked[0] if ranked else None
            if best is not None and best[0] >= GOOD_ENOUGH:
                break
        if best is None or best[0] < MATCH_THRESHOLD:
            return None
        score, item = best
        try:
            length = max(0, int(item.get("duration_ms") or 0))
        except (TypeError, ValueError):
            length = 0
        found = {
            "uri": str(item["uri"]),
            "name": str(item.get("name") or name),
            "artist": str(item.get("artist") or artist),
            "duration_ms": length,
            "image": str(item.get("image") or ""),
            "score": score,
        }
        with self._lock:
            if len(self._found) >= 256:
                self._found.pop(next(iter(self._found)))
            self._found[key] = (time.monotonic(), dict(found))
        return found

    def forget_found(self) -> None:
        """Search afresh next time (a remembered match would not play)."""
        with self._lock:
            self._found.clear()

    def set_volume(self, percent: int) -> None:
        self._command("volume", {"percent": percent}, timeout=5.0)

    def play(self, uri: str, position_ms: int) -> dict[str, Any]:
        return self._command("play", {"uri": uri, "position_ms": position_ms}, timeout=12.0)

    def pause(self) -> None:
        self._command("pause", timeout=5.0)


class CoverLoader:
    """Finds album covers on its own thread, so a slow image host can never
    delay pausing or a track change. Only the newest request matters."""

    def __init__(self, log: logging.Logger, deliver: Callable[[Any, bytes | None], None]) -> None:
        self.log = log
        self.deliver = deliver
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": USER_AGENT})
        self._cover_cache: dict[str, bytes] = {}
        self._deezer_cache: dict[str, str] = {}
        self._cond = threading.Condition()
        self._job: tuple[Any, tuple[str, str], list[str]] | None = None
        self._thread: threading.Thread | None = None

    def request(self, token: Any, track: tuple[str, str], fallback_urls: list[str]) -> None:
        with self._cond:
            self._job = (token, track, fallback_urls)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="covers", daemon=True)
                self._thread.start()
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while self._job is None:
                    self._cond.wait()
                token, track, urls = self._job
                self._job = None
            try:
                png = self.find(track, urls)
            except Exception as exc:
                self.log.info("cover lookup failed: %s", exc)
                png = None
            self.deliver(token, png)

    def find(self, track: tuple[str, str], fallback_urls: list[str]) -> bytes | None:
        """Deezer first, then the Spotify cover URLs we already have."""
        for url in [self._deezer_cover_url(*track), *fallback_urls]:
            png = self._load_cover(url)
            if png is not None:
                return png
        return None

    def _deezer_cover_url(self, name: str, artist: str) -> str:
        """Find the album cover URL for a track on Deezer ("" if none)."""
        key = f"{norm_text(artist)}|{norm_text(name)}"
        if key in self._deezer_cache:
            return self._deezer_cache[key]
        url = ""
        q_artist, q_name = artist.replace('"', " "), name.replace('"', " ")
        queries = (f'artist:"{q_artist}" track:"{q_name}"', f"{q_artist} {q_name}")
        try:
            for q in queries:
                resp = self.http.get(
                    DEEZER_SEARCH, params={"q": q, "limit": 10}, timeout=(3, 6)
                )
                if resp.status_code != 200:
                    return ""  # not cached: try again next time
                payload = resp.json()
                items = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(items, list):
                    return ""  # quota/error response, not "no such album"
                best: tuple[float, str] | None = None
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    album = item.get("album") or {}
                    cover = str(album.get("cover_big") or album.get("cover_medium") or "")
                    if not cover:
                        continue
                    score = match_score(
                        name,
                        artist,
                        str(item.get("title") or ""),
                        str((item.get("artist") or {}).get("name") or ""),
                    )
                    if best is None or score > best[0]:
                        best = (score, cover)
                if best is not None and best[0] >= MATCH_THRESHOLD:
                    url = best[1]
                    break
        except (requests.RequestException, ValueError) as exc:
            self.log.info("deezer cover lookup failed: %s", exc)
            return ""  # not cached: try again next time
        if len(self._deezer_cache) >= 64:
            self._deezer_cache.pop(next(iter(self._deezer_cache)))
        self._deezer_cache[key] = url
        return url

    def _load_cover(self, url: str) -> bytes | None:
        """Download and render an album cover (cached; known image hosts only)."""
        if not url:
            return None
        cached = self._cover_cache.get(url)
        if cached is not None:
            return cached
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not any(
            host == h or host.endswith("." + h) for h in COVER_HOSTS
        ):
            return None
        try:
            with self.http.get(
                url, timeout=(3, 6), stream=True, allow_redirects=False
            ) as resp:
                if resp.status_code != 200:
                    return None
                data = resp.raw.read(2_000_001, decode_content=True)
            if len(data) > 2_000_000:
                return None
            png = glass.png_bytes(glass.cover(data, COVER_SIZE, glass.BG))
        except Exception as exc:
            self.log.info("cover art unavailable: %s", exc)
            return None
        if len(self._cover_cache) >= 16:
            self._cover_cache.pop(next(iter(self._cover_cache)))
        self._cover_cache[url] = png
        return png


@dataclass
class Playback:
    """The track ghost-tray started in Spotify, and what we last saw of it."""

    key: str
    name: str
    artist: str
    uri: str
    duration_ms: int
    began: float  # monotonic time at which the track was at position 0
    began_wall: float  # the same moment as Unix time
    sent: float  # monotonic time of the play command
    found_name: str = ""  # what Spotify calls it, when that differs
    found_artist: str = ""
    seen: bool = False  # Spotify confirmed it is playing this track
    progress_ms: float = 0.0
    progress_at: float = 0.0
    playing: bool = True  # was it playing when we last looked?
    over: bool = False  # another song has played since; its timing is stale

    def expected_ms(self, now: float) -> float:
        """Where playback should be now if it simply kept running."""
        if self.seen:
            return self.progress_ms + (now - self.progress_at) * 1000
        return (now - self.sent) * 1000

    def ended(self, now: float, slack_ms: int = END_SLACK_MS) -> bool:
        return self.duration_ms > 0 and self.expected_ms(now) >= self.duration_ms - slack_ms

    def saw(self, state: dict[str, Any], now: float) -> None:
        """Note where Spotify says this track is."""
        try:
            self.progress_ms = float(state.get("progress") or 0.0)
        except (TypeError, ValueError):
            self.progress_ms = 0.0
        self.seen, self.progress_at = True, now
        self.playing = bool(state.get("playing"))


@dataclass
class Hold:
    """A track we are deliberately not playing, and what to show meanwhile.

    Reasons: finished, skipped, user (they took over or paused Spotify),
    busy (Spotify is already in use; checked again on every poll).
    """

    key: str
    reason: str
    track: tuple[str, str]
    state: str
    note: str


class Engine:
    """Follows ListenBrainz and keeps Spotify in step with it.

    Two locks: `lock` guards plain fields and is only held briefly;
    `_client_lock` serialises everything that talks to Spotify, so a pause
    from the GUI and a play from the engine can never interleave.
    """

    NEED_USER = "set your ListenBrainz username in Settings to start mirroring"
    BRIDGE_NOTES = {
        "offline": "Spotify isn't connected. Open Spotify, or re-run setup.sh if it is open.",
        "rejected": "Spotify has an outdated ghost-bridge. Re-run setup.sh, then restart Spotify.",
        "search": "Spotify search failed. If Spotify was just updated, re-run setup.sh.",
        "port": "The bridge port is in use by another program. See the log.",
    }
    BRIDGE_NOTE = "Spotify didn't respond. Trying again."

    def __init__(
        self,
        config: dict[str, Any],
        config_file: Path,
        log: logging.Logger,
    ) -> None:
        self.cfg = config
        self.config_file = config_file
        self.log = log
        self.lock = threading.Lock()
        self._client_lock = threading.RLock()
        self.stop_event = threading.Event()
        self._wake = threading.Event()
        self._state = "idle"
        self._paused = False
        self._track: tuple[str, str] = ("", "")  # (name, artist)
        self._note = ""
        self._cover: bytes | None = None
        self._cover_seq = 0
        self._cover_token: object = object()
        self._last_poll = 0.0
        self._play: Playback | None = None  # what we started, while it matters
        self._client_active = False  # Spotify may be playing because of us
        self._left: Playback | None = None  # what we left paused in Spotify
        self._pause_failed = False
        self._hold: Hold | None = None
        self._failed_starts: tuple[str, int] = ("", 0)  # (key, how often)
        self._clock: Playback | None = None  # remembers timing across pauses
        # Songs the user matched by hand: key -> track, or None for "never".
        self._matches_file = config_file.with_name("matches.json")
        self._matches: dict[str, dict[str, Any] | None] = self._read_matches()
        self._rematch: str | None = None  # key whose choice just changed
        self._history: deque[HistoryEntry] = deque(maxlen=30)
        self._applied_volume: int | None = None
        self._restore_file = config_file.with_name("restore-volume")
        self._saved_volume: int | None = self._read_saved_volume()
        if self._saved_volume is not None:
            self._client_active = True  # the last run ended without cleaning up
        self._on_change: list[Callable[[], None]] = []
        self._recent: list[tuple[str, str, int]] = []
        self._recent_raw: list[dict[str, Any]] = []
        self._recent_fetched = float("-inf")
        self._recent_error: str | None = None
        self._lb_ok: bool | None = None  # None until the first answer
        self._lb_last_ok = float("-inf")
        self._lb_retry_at = float("-inf")
        self._logged: dict[str, str] = {}
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": USER_AGENT})
        self.covers = CoverLoader(log, self._deliver_cover)
        self.listenbrainz = ListenBrainzClient(
            str(config["listenbrainz_user"]),
            str(config.get("listenbrainz_token") or ""),
            self.http,
        )
        self.bridge = BridgeClient(
            str(config.get("bridge_url") or DEFAULTS["bridge_url"]),
            log,
            str(config.get("bridge_token") or ""),
        )
        self._read_numbers(config)
        # Whether Spotify has a song, as far as we found out (key -> bool).
        self._on_spotify: dict[str, bool] = {}
        self.alt: lastfm.AltScrobbler | None = None
        self._running = False
        self._setup_alt(config)

    # ------------------------------------------------------------- alt scrobbles
    def _setup_alt(self, cfg: dict[str, Any]) -> None:
        """(Re)start the alt Last.fm scrobbler to match the settings."""
        old, self.alt = self.alt, None
        if old is not None:
            old.stop()
        if not cfg.get("lastfm_alt_enabled"):
            return
        if not all(cfg.get(k) for k in LASTFM_KEYS):
            self.log.warning(
                "alt Last.fm scrobbles are on but not connected yet; "
                "press Connect in Settings → Last.fm alt account")
            return
        self.alt = lastfm.AltScrobbler(
            lastfm.LastfmClient(
                cfg["lastfm_alt_api_key"], cfg["lastfm_alt_api_secret"],
                cfg["lastfm_alt_session_key"],
            ),
            self.config_file.with_name("alt-scrobbles.json"),
            self.log,
            self._alt_fetch,
            self.spotify_has,
            previous=old,
        )
        if self._running:
            self._start_alt()

    def _start_alt(self) -> None:
        if self.alt is not None:
            self.log.info(
                "alt scrobbles on: songs not on Spotify go to Last.fm user %s",
                self.cfg.get("lastfm_alt_user") or "(unknown)")
            self.alt.start()

    def alt_status(self) -> str:
        """One line about the alt Last.fm account, for the window."""
        cfg = self.cfg
        if not all(cfg.get(k) for k in LASTFM_KEYS):
            return "Not connected yet"
        who = cfg.get("lastfm_alt_user") or "your alt account"
        if not cfg.get("lastfm_alt_enabled"):
            return f"Connected as {who}, but turned off"
        alt = self.alt
        if alt is not None and alt.problem:
            return f"Last.fm problem: {alt.problem}"
        sent = alt.sent_total if alt is not None else 0
        return f"Connected as {who}" + (f" · {sent} sent since start" if sent else "")

    def _alt_fetch(self, min_ts: int) -> list[dict[str, Any]]:
        with self.lock:
            client = self.listenbrainz
        if not client.user:
            return []
        return client.recent(100, min_ts=min_ts)

    def _know(self, key: str, found: bool) -> None:
        with self.lock:
            if len(self._on_spotify) >= 2000:
                self._on_spotify.pop(next(iter(self._on_spotify)))
            self._on_spotify[key] = found

    def spotify_has(self, listen: dict[str, Any]) -> bool | None:
        """Is this song on Spotify? None while Spotify can't be asked."""
        key = ListenBrainzClient.track_key(listen)
        with self.lock:
            if key in self._matches:
                return self._matches[key] is not None  # chosen by hand
            known = self._on_spotify.get(key)
        if known is not None:
            return known
        if not self.bridge.extension_connected():
            return None
        try:
            found = self.bridge.search_track(
                listen["name"], listen["artist"], int(listen.get("duration_ms") or 0),
                str(listen.get("album") or ""),
            )
        except BridgeError:
            return None
        self._know(key, found is not None)
        return found is not None

    def _elsewhere(self, info: dict[str, Any] | None) -> None:
        if self.alt is not None:
            self.alt.playing_elsewhere(info)

    def _read_numbers(self, cfg: dict[str, Any]) -> None:
        self.poll_interval = float(cfg["poll_interval"])
        self.min_track_ms = int(float(cfg["min_track_seconds"]) * 1000)
        self.lead_in_ms = int(float(cfg["lead_in_seconds"]) * 1000)
        self.volume = int(cfg["volume_percent"])

    # ------------------------------------------------------------- state
    def add_listener(self, cb: Callable[[], None]) -> None:
        with self.lock:
            self._on_change.append(cb)

    def _notify(self) -> None:
        with self.lock:
            cbs = list(self._on_change)
        for cb in cbs:
            try:
                cb()
            except Exception:
                pass

    def _set_state(
        self, state: str, track: tuple[str, str] | None = None, note: str = ""
    ) -> None:
        with self.lock:
            # While paused by the user the displayed state stays "paused", even
            # if an in-flight tick finishes with another result.
            if self._paused and state != "paused":
                return
            before = (self._state, self._track, self._note)
            self._state = state
            self._note = note
            if track is not None:
                self._track = track
            changed = before != (self._state, self._track, self._note)
        if changed:
            self._notify()

    def _log_once(self, topic: str, msg: str) -> None:
        """Warn when a problem appears or changes, not on every poll."""
        if self._logged.get(topic) != msg:
            self._logged[topic] = msg
            self.log.warning("%s", msg)

    @property
    def paused(self) -> bool:
        with self.lock:
            return self._paused

    def snapshot(self) -> Snapshot:
        spotify_ok = self.bridge.extension_connected()
        position = duration = 0
        play = self._play
        with self.lock:
            if play is not None and self._state == "mirroring" and play.duration_ms > 0:
                duration = play.duration_ms
                now = time.monotonic()
                guess = play.expected_ms(now) if play.seen else (now - play.began) * 1000
                position = int(max(0, min(duration, guess)))
            return Snapshot(
                state=self._state,
                paused=self._paused,
                name=self._track[0],
                artist=self._track[1],
                note=self._note,
                last_poll=self._last_poll,
                recent=list(self._recent),
                cover=self._cover,
                cover_seq=self._cover_seq,
                listenbrainz_ok=self._lb_ok,
                spotify_ok=spotify_ok,
                position_ms=position,
                duration_ms=duration,
                history=list(self._history),
            )

    def _record(self, track: tuple[str, str], outcome: str, ok: bool, again: bool = False) -> None:
        """Note what happened to a track; one entry per time it was played."""
        with self.lock:
            top = self._history[0] if self._history else None
            if top is not None and (top.name, top.artist) == track and not again:
                top.outcome, top.ok = outcome, ok
            else:
                self._history.appendleft(HistoryEntry(*track, outcome, ok, time.time()))

    # ------------------------------------------------------------- manual matches
    def _read_matches(self) -> dict[str, dict[str, Any] | None]:
        try:
            raw = json.loads(self._matches_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            k: v for k, v in raw.items()
            if v is None or (isinstance(v, dict) and str(v.get("uri") or "").startswith("spotify:"))
        }

    def match_choice(self, name: str, artist: str) -> tuple[bool, dict[str, Any] | None]:
        """(was this song matched by hand?, the chosen track or None)"""
        key = ListenBrainzClient.track_key({"name": name, "artist": artist})
        with self.lock:
            return key in self._matches, self._matches.get(key)

    def choose_match(
        self, name: str, artist: str, choice: dict[str, Any] | None, automatic: bool = False
    ) -> None:
        """Remember which Spotify track a song is (None: never mirror it), or
        go back to automatic matching. Applies at once if it is playing."""
        key = ListenBrainzClient.track_key({"name": name, "artist": artist})
        with self.lock:
            matches = dict(self._matches)
            if automatic:
                matches.pop(key, None)
            elif choice is None:
                matches[key] = None
            else:
                matches[key] = {
                    "uri": str(choice["uri"]),
                    "name": str(choice.get("name") or name),
                    "artist": str(choice.get("artist") or artist),
                    "duration_ms": int(choice.get("duration_ms") or 0),
                    "image": str(choice.get("image") or ""),
                }
            tmp = self._matches_file.with_name(self._matches_file.name + ".tmp")
            tmp.write_text(json.dumps(matches, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            tmp.replace(self._matches_file)
            self._matches = matches
            self._rematch = key
        self._wake.set()

    # ------------------------------------------------------------- covers
    def _show_cover(self, png: bytes | None) -> None:
        with self.lock:
            self._cover_token = object()  # drop any lookup still running
            if png is not self._cover:
                self._cover = png
                self._cover_seq += 1

    def _request_cover(self, track: tuple[str, str], urls: list[str]) -> None:
        with self.lock:
            token = self._cover_token = object()
        self.covers.request(token, track, urls)

    def _deliver_cover(self, token: object, png: bytes | None) -> None:
        with self.lock:
            if token is not self._cover_token:
                return  # the track changed while we were looking
            if png is not self._cover:
                self._cover = png
                self._cover_seq += 1

    # ------------------------------------------------------------- volume
    def _read_saved_volume(self) -> int | None:
        """The user's own volume, if a previous run ended before restoring it."""
        try:
            value = int(self._restore_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None
        return value if 0 <= value <= 100 else None

    def _save_volume(self, value: int | None) -> None:
        if value == self._saved_volume:
            return
        self._saved_volume = value
        try:
            if value is None:
                self._restore_file.unlink(missing_ok=True)
            else:
                self._restore_file.write_text(f"{value}\n", encoding="utf-8")
        except OSError as exc:
            self.log.info("could not remember the Spotify volume: %s", exc)

    def _mirror_volume(self, state: dict[str, Any]) -> None:
        """Remember the user's volume once, then switch to the mirror volume."""
        current = volume_of(state)
        if self._saved_volume is None and current is not None:
            self._save_volume(current)
        self.bridge.set_volume(self.volume)
        self._applied_volume = self.volume

    def _restore_volume(self, state: dict[str, Any]) -> None:
        saved, current = self._saved_volume, volume_of(state)
        if saved is None:
            return
        expected = self.volume if self._applied_volume is None else self._applied_volume
        # If it is not where we left it, the user already changed it: keep that.
        if current is None or abs(current - expected) <= 1:
            self.bridge.set_volume(saved)
        self._applied_volume = None
        self._save_volume(None)

    # ------------------------------------------------------------- Spotify
    @staticmethod
    def _same_song(state: dict[str, Any], play: Playback) -> bool:
        """Spotify may swap in a regional copy, so the name counts too."""
        return str(state.get("uri") or "") == play.uri or any(
            bool(state.get("name"))
            and norm_text(str(state["name"])) == norm_text(name)
            and artist_score(artist, str(state.get("artist") or "")) >= 0.9
            for name, artist in (
                (play.name, play.artist), (play.found_name, play.found_artist))
            if name
        )

    def _leave(self, state: dict[str, Any]) -> None:
        """Remember what stays loaded in Spotify after we paused it."""
        uri = str(state.get("uri") or "")
        self._left = None
        if not uri or uri.startswith("spotify:ad:"):
            return
        try:
            duration_ms = int(float(state.get("duration") or 0))
        except (TypeError, ValueError, OverflowError):
            duration_ms = 0
        play = self._play or self._clock
        if duration_ms <= 0 and play is not None and self._same_song(state, play):
            duration_ms = play.duration_ms
        now = time.monotonic()
        left = Playback(
            key="", name=str(state.get("name") or ""), artist=str(state.get("artist") or ""),
            uri=uri, duration_ms=duration_ms, began=now, began_wall=time.time(), sent=now,
        )
        left.saw(state, now)
        left.playing = False
        self._left = left

    def _guard(self) -> None:
        """Keep an accidental "play" (Spotify's notification, a media key) from
        running on. What we left in Spotify may play to its end, but Autoplay
        must not follow. Picking any other music ends the watch."""
        left = self._left
        if left is None or self._client_active or not self.bridge.extension_connected():
            return
        try:
            state = self.bridge.state()
            now = time.monotonic()
            if str(state.get("uri") or "").startswith("spotify:ad:"):
                return
            if self._same_song(state, left):
                left.saw(state, now)
                hold = self._hold
                if left.playing and hold is not None and hold.reason == "user":
                    self._hold = None  # paused and resumed in Spotify: carry on
            elif not state.get("playing"):
                return
            elif left.playing and left.ended(now, CROSSFADE_SLACK_MS):
                self.bridge.pause()
                self._leave(state)
                self.log.info("stopped Spotify's autoplay")
            else:
                self._left = None  # the user picked something
        except BridgeError as exc:
            self.log.info("could not check on Spotify: %s", exc)

    def _whose(self, state: dict[str, Any], play: Playback | None) -> str:
        """What is loaded in Spotify: "ours", "ad", "auto" (Spotify carried on
        by itself after our track) or "user" (someone picked other music)."""
        uri = str(state.get("uri") or "")
        if uri.startswith("spotify:ad:"):
            return "ad"
        if play is None:
            # Left over from a run that crashed: still at our silent volume?
            leftover = self._client_active and volume_of(state) == self.volume
            return "auto" if leftover else "user"
        if self._same_song(state, play):
            return "ours"
        if play.ended(time.monotonic(), CROSSFADE_SLACK_MS):
            return "auto"
        if not play.seen and volume_of(state) is not None and volume_of(state) == self._applied_volume:
            return "auto"  # Spotify could not play ours and put on another
        if play.duration_ms <= 0 and volume_of(state) == self._applied_volume:
            return "auto"  # unknown length, still at our volume
        return "user"

    def _release(self) -> bool:
        """Stop what we started and give Spotify back: pause it unless the user
        has put on something else, then restore their volume. False if Spotify
        did not confirm; the caller's next tick tries again."""
        with self._client_lock:
            if not self._client_active and self._saved_volume is None:
                self._pause_failed = False
                return True
            if not self.bridge.extension_connected():
                # Spotify is closed. Keep the flags so that a reconnecting
                # client is still paused and gets its volume back.
                self._pause_failed = False
                return False
            try:
                state = self.bridge.state()
                if self._client_active:
                    if self._whose(state, self._play or self._clock) != "user":
                        if state.get("playing"):
                            self.bridge.pause()
                        self._leave(state)
                    else:
                        self._left = None
                self._client_active = False
                self._restore_volume(state)
            except Exception as exc:
                self._log_once("pause", f"could not pause Spotify, will retry: {exc}")
                self._pause_failed = self._client_active
                return not self._client_active
            self._logged.pop("pause", None)
            self._pause_failed = False
            self._play = None
            return True

    def _go_idle(self, reason: str) -> None:
        self._elsewhere(None)
        with self._client_lock:
            was_active = self._client_active
            done = self._release()
            self._hold = None
            self._clock = None if done else self._clock
        if was_active and done:
            self.log.info("paused: %s", reason)
        self._show_cover(None)
        if self._pause_failed:
            self._set_state("error", track=("", ""), note="Couldn't pause Spotify. Trying again.")
        else:
            self._set_state("idle", track=("", ""))

    def _hold_track(
        self, key: str, reason: str, track: tuple[str, str], state: str, note: str,
        outcome: str = "",
    ) -> None:
        """Stop mirroring this track until something else plays."""
        if outcome:
            self._record(track, outcome, False)
        self._hold = Hold(key, reason, track, state, note)
        self._release()
        self._set_state(state, track=track, note=note)

    def set_paused(self, paused: bool) -> None:
        """Called from the GUI/tray threads; returns at once."""
        with self.lock:
            if self._paused == paused:
                return
            self._paused = paused
        if paused:
            self._set_state("paused")
            self.log.info("mirror paused by user")
            # Don't wait for the engine: it may be in a slow network request.
            threading.Thread(target=self._pause_now, name="pause", daemon=True).start()
        else:
            with self.lock:
                if self._hold is not None and self._hold.reason != "finished":
                    self._hold = None  # Resume means "try again"
            self._show_cover(None)
            self._set_state("idle", track=("", ""), note="Resuming…")
            self.log.info("mirror resumed by user")
        self._wake.set()

    def _pause_now(self) -> None:
        with self._client_lock:
            if self.paused and not self.stop_event.is_set():
                self._settle_paused()

    def _settle_paused(self) -> None:
        self._release()
        self._left = None  # mirroring is off: Spotify is all the user's
        self._set_state(
            "paused", note="Couldn't pause Spotify. Trying again." if self._pause_failed else ""
        )

    # ------------------------------------------------------------- settings
    def check_account(self, user: str, token: str) -> str | None:
        """Ask ListenBrainz whether an account exists. Returns a problem to
        show, or None if it is fine. Raises ListenBrainzError if it can't tell."""
        with requests.Session() as http:
            http.headers.update({"User-Agent": USER_AGENT})
            return ListenBrainzClient(user, token, http).check()

    def apply_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Validate, write and live-apply settings edited from the GUI."""
        with self.lock:
            merged = dict(self.cfg)
        merged.update(updates)
        cfg = validate_config(merged, require_user=True, strict=True)

        cfg_file = self.config_file
        tmp = cfg_file.with_name(cfg_file.name + ".tmp")
        try:
            # Create the temp file 0600 up front: it may contain the token.
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(cfg, indent=2) + "\n")
            tmp.replace(cfg_file)
        except OSError as exc:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise ConfigError(f"could not save {cfg_file}: {exc}") from exc

        with self.lock:
            old = self.cfg
            self.cfg = cfg
            if (
                cfg["listenbrainz_user"] != old.get("listenbrainz_user")
                or cfg["listenbrainz_token"] != old.get("listenbrainz_token")
            ):
                self.listenbrainz = ListenBrainzClient(
                    cfg["listenbrainz_user"], cfg["listenbrainz_token"], self.http
                )
                self._recent_fetched = float("-inf")
                self._lb_last_ok = float("-inf")
                self._lb_retry_at = float("-inf")
                self._lb_ok = None
            alt_changed = any(
                cfg.get(k) != old.get(k) for k in (*LASTFM_KEYS, "lastfm_alt_enabled"))
            self._read_numbers(cfg)
            # Keep the current track playing; only re-check skipped tracks
            # (the skip threshold may have changed). Volume is re-applied by
            # the engine thread on its next tick.
            if self._hold is not None and self._hold.reason == "skipped":
                self._hold = None
            self._logged.clear()
        if alt_changed:
            self._setup_alt(cfg)
        self._wake.set()
        self.log.info("settings saved and applied from GUI")
        return cfg

    # ------------------------------------------------------------- ListenBrainz
    def _refresh_recent(self, client: ListenBrainzClient) -> None:
        now = time.monotonic()
        if now - self._recent_fetched < 30.0:
            return
        self._recent_fetched = now  # also throttles retries after an error
        try:
            recent = client.recent(5)
        except ListenBrainzError as exc:
            self._log_once("recent", f"recent history: {exc}")
            self._lb_backoff(exc)
            return
        self._logged.pop("recent", None)
        items = [(item["name"], item["artist"], item["listened_at"]) for item in recent]
        with self.lock:
            if client is not self.listenbrainz:
                return  # the account was changed meanwhile
            self._recent_raw = recent
            changed = items != self._recent
            self._recent = items
        if changed:
            self._notify()

    def _lb_backoff(self, exc: ListenBrainzError) -> None:
        if exc.retry_after:
            self._lb_retry_at = time.monotonic() + min(120.0, max(1.0, exc.retry_after))

    def _listenbrainz_failed(self, exc: ListenBrainzError) -> None:
        """Ride out short outages, but don't leave Spotify playing unattended."""
        self._log_once("listenbrainz", str(exc))
        self._lb_backoff(exc)
        self._lb_ok = False
        if not exc.permanent and time.monotonic() - self._lb_last_ok < LB_GRACE:
            with self._client_lock:
                play = self._play
                if play is not None and not self.paused:
                    self._supervise(play)
            return
        with self._client_lock:
            self._release()
            if self._hold is not None and self._hold.reason != "user":
                self._hold = None
        self._show_cover(None)
        self._set_state("error", track=("", ""), note=exc.friendly)

    # ------------------------------------------------------------- the loop
    def _bridge_failed(self, exc: Exception, track: tuple[str, str]) -> None:
        kind = exc.kind if isinstance(exc, BridgeError) else ""
        self._log_once("bridge", f"{track[1]} — {track[0]}: {exc}")
        self._release()
        self._play = None  # start it again once Spotify answers
        self._set_state("error", track=track, note=self.BRIDGE_NOTES.get(kind, self.BRIDGE_NOTE))

    def _supervise(self, play: Playback) -> None:
        """Check that Spotify is really still playing our track."""
        track = (play.name, play.artist)
        try:
            state = self.bridge.state()
        except Exception as exc:
            self._bridge_failed(exc, track)
            return
        now = time.monotonic()
        whose = self._whose(state, play)
        playing = bool(state.get("playing"))
        if whose == "ad":
            self._set_state("mirroring", track=track, note="Spotify is playing an ad")
            return
        if whose == "ours" and playing:
            self._failed_starts = ("", 0)
            before = play.progress_ms if play.seen and play.ended(now) else 0.0
            play.saw(state, now)
            # Spotify set to repeat: our track finished and began again.
            if play.progress_ms + 5000 < before:
                self._finish(play)
                return
            self._logged.pop("bridge", None)
            self._sync_volume(state)
            self._set_state("mirroring", track=track)
            return
        if play.seen and (whose == "auto" or play.ended(now)):
            self._finish(play)
            return
        if not play.seen:
            if now - play.sent < START_GRACE:
                return  # still loading
            key, tries = self._failed_starts
            tries = tries + 1 if key == play.key else 1
            self._failed_starts = (play.key, tries)
            if tries >= MAX_STARTS:
                self._failed_starts = ("", 0)
                self.log.info("skip: Spotify won't play %s — %s", play.artist, play.name)
                self.bridge.forget_found()
                self._know(play.key, False)
                self._show_cover(None)
                self._hold_track(
                    play.key, "skipped", track, "skipped", "Spotify can't play this song",
                    "Wouldn't play")
                return
            self._log_once("bridge", f"Spotify did not start {play.artist} — {play.name}; retrying")
            self._release()
            self._play = None
            self._set_state("error", track=track, note="Spotify didn't start this track. Trying again.")
            return
        if whose == "ours":
            self.log.info("our track was paused inside Spotify")
            self._hold_track(
                play.key, "user", track, "idle", "Paused in Spotify. Waiting for the next track.",
                "Paused in Spotify",
            )
        else:
            self.log.info("Spotify is being used for something else; stepping aside")
            self._hold_track(
                play.key, "user", track, "idle", "You're using Spotify. Waiting for the next track.",
                "You used Spotify",
            )

    def _sync_volume(self, state: dict[str, Any]) -> None:
        current = volume_of(state)
        try:
            if self._applied_volume != self.volume:  # changed in Settings
                self.bridge.set_volume(self.volume)
                self._applied_volume = self.volume
            elif current is not None and abs(current - self.volume) > 1:
                self._save_volume(current)  # changed in Spotify: respect it
        except BridgeError as exc:
            self.log.info("volume update failed: %s", exc)

    def _finish(self, play: Playback) -> None:
        self.log.info("finished %s — %s", play.artist, play.name)
        self._hold_track(
            play.key, "finished", (play.name, play.artist), "idle",
            "Finished. Waiting for the next track.",
        )

    def _repeat_started(self, key: str) -> float | None:
        """When ListenBrainz logs the finished song a second time, it is on
        repeat. Returns when that play began (Unix time)."""
        clock = self._clock
        if clock is None or clock.over or clock.key != key or clock.duration_ms <= 0:
            return None
        length = clock.duration_ms / 1000
        for item in self._recent_raw:
            began = item["listened_at"]
            if (
                not item["on_spotify"]
                and ListenBrainzClient.track_key(item) == key
                and began > clock.began_wall + 0.8 * length
                and began + length > time.time() + 10
            ):
                return float(began)
        return None

    def _tick(self) -> None:
        if self.paused:
            with self._client_lock:
                if self.paused:
                    self._settle_paused()
            return
        with self._client_lock:
            if not self.paused and not self.stop_event.is_set():
                self._guard()
        with self.lock:
            client = self.listenbrainz
        if not client.user:
            self._log_once("listenbrainz", self.NEED_USER)
            self._set_state("error", track=("", ""), note="Add your ListenBrainz username in Settings")
            return
        if time.monotonic() < self._lb_retry_at:
            with self._client_lock:
                if self._play is not None and not self.paused:
                    self._supervise(self._play)
            return
        try:
            info = client.now_playing()
        except ListenBrainzError as exc:
            if client is self.listenbrainz:
                self._listenbrainz_failed(exc)
            return
        if client is not self.listenbrainz:
            self._wake.set()  # account changed while we asked the old one
            return
        self._logged.pop("listenbrainz", None)
        with self.lock:
            self._lb_ok = True
            self._lb_last_ok = time.monotonic()
            self._last_poll = time.time()
        with self._client_lock:
            if not self.paused and not self.stop_event.is_set():
                self._follow(info)
        # Last, so a slow history request never delays the music.
        self._refresh_recent(client)

    def _follow(self, info: dict[str, Any] | None) -> None:
        if info is None:
            self._go_idle("listenbrainz reports nothing playing")
            return
        key = ListenBrainzClient.track_key(info)
        play = self._play
        with self.lock:
            rematch, self._rematch = self._rematch == key, None
        if rematch:
            self._hold = None
            self._start(key, (info["name"], info["artist"]), info, None)
            return
        if play is not None and play.key == key and self._client_active:
            self._supervise(play)
            return
        track = (info["name"], info["artist"])
        clock = self._clock
        if clock is not None and clock.key != key and not (
            info.get("on_spotify")  # maybe our own playback, spelled differently
            and match_score(clock.name, clock.artist, *track) >= MATCH_THRESHOLD
        ):
            clock.over = True  # if it comes back, it starts from the beginning
        repeat_began: float | None = None
        hold = self._hold
        if hold is not None and hold.key == key:
            if hold.reason == "finished":
                repeat_began = self._repeat_started(key)
            if repeat_began is None:
                self._release()  # finishes a pause that failed earlier
                if hold.reason != "busy":
                    self._set_state(hold.state, track=hold.track, note=hold.note)
                    return
        if info.get("on_spotify"):
            # Your ListenBrainz account is reporting Spotify itself. Mirroring
            # that would restart and mute the music you are listening to. It
            # may also be reporting our own playback under a different spelling.
            if (
                play is not None
                and self._client_active
                and match_score(play.name, play.artist, *track) >= MATCH_THRESHOLD
            ):
                self._supervise(play)
                return
            self._hold_track(key, "busy", track, "idle", "Already playing on Spotify",
                             "Already on Spotify")
            return
        self._start(key, track, info, repeat_began)

    def _start(
        self, key: str, track: tuple[str, str], info: dict[str, Any], repeat_began: float | None
    ) -> None:
        label = f"{track[1]} — {track[0]}"
        previous = self._play or (self._clock if self._client_active else None)
        try:
            state = self.bridge.state()
            if (
                state.get("playing")
                and self._whose(state, previous) == "user"
                and (volume_of(state) or 0) > 0
                and not (self._left is not None and self._same_song(state, self._left))
            ):
                self._client_active = False
                self._play = None
                self._restore_volume(state)
                note = "Spotify is already playing something else"
                self._hold = Hold(key, "busy", track, "idle", note)
                self._record(track, "Spotify was in use", False)
                self._set_state("idle", track=track, note=note)
                self._show_cover(None)
                return
            chosen, resolved = self.match_choice(*track)
            if not chosen:
                resolved = self.bridge.search_track(
                    track[0], track[1], int(info.get("duration_ms") or 0),
                    str(info.get("album") or ""),
                )
        except Exception as exc:
            self._show_cover(None)
            self._bridge_failed(exc, track)
            return
        if resolved is None:
            self._show_cover(None)
            self._know(key, False)
            self._elsewhere(info)
            if chosen:
                self._hold_track(
                    key, "skipped", track, "skipped",
                    "You chose not to mirror this song", "Your choice")
                return
            self._hold_track(
                key, "skipped", track, "skipped", "No match on Spotify", "No match")
            self.log.info("skip: no spotify match for %s", label)
            return
        duration_ms = int(resolved.get("duration_ms") or 0)
        if not chosen and 0 < duration_ms < self.min_track_ms:
            self._show_cover(None)
            self._hold_track(
                key, "skipped", track, "skipped",
                f"Shorter than {self.min_track_ms / 1000:g} s, so it is skipped", "Too short",
            )
            self.log.info("skip: %s is only %ds long", label, duration_ms // 1000)
            return
        position_ms = self._position(key, duration_ms, repeat_began)
        if position_ms is None:
            self._hold_track(
                key, "finished", track, "idle", "Finished. Waiting for the next track."
            )
            return
        if self.paused or self.stop_event.is_set():
            return  # user paused/quit while we were searching
        self._show_cover(None)
        # Mark active before sending play: if the command is delivered but its
        # reply is lost or late, we still pause Spotify later.
        self._client_active = True
        self._left = None
        now = time.monotonic()
        play = Playback(
            key=key, name=track[0], artist=track[1], uri=resolved["uri"],
            duration_ms=duration_ms, began=now - position_ms / 1000,
            began_wall=time.time() - position_ms / 1000, sent=now,
            found_name=str(resolved.get("name") or ""),
            found_artist=str(resolved.get("artist") or ""),
        )
        self._play = play
        if self._clock is None or self._clock.over or self._clock.key != key or repeat_began is not None:
            self._clock = play
        self._hold = None
        try:
            self._mirror_volume(state)
            played = self.bridge.play(resolved["uri"], position_ms)
        except Exception as exc:
            self._bridge_failed(exc, track)
            return
        self.log.info("playing %s (match %.2f)", label, float(resolved.get("score") or 0.0))
        self._know(key, True)
        self._elsewhere(None)
        self._record(track, "Mirrored", True, again=repeat_began is not None)
        self._set_state("mirroring", track=track)
        self._request_cover(
            track, [str(resolved.get("image") or ""), str(played.get("image") or "")]
        )

    def _position(self, key: str, duration_ms: int, repeat_began: float | None) -> int | None:
        """Start position; None if the song would already be over. Coming back
        to a song after a pause joins it where the music app is now."""
        if repeat_began is not None:
            position = int((time.time() - repeat_began) * 1000)
        elif self._clock is not None and self._clock.key == key and not self._clock.over:
            position = int((time.monotonic() - self._clock.began) * 1000)
        else:
            position = self.lead_in_ms
            if duration_ms > 0:
                position = min(position, max(0, duration_ms - 5000))
            return position
        if duration_ms > 0 and position >= duration_ms - 5000:
            return None
        return max(position, self.lead_in_ms)

    def run(self) -> None:
        self.log.info(
            "engine started; poll=%ss bridge=%s volume=%s",
            self.poll_interval,
            self.bridge.base_url,
            self.volume,
        )
        try:
            self.bridge.state()
            self.log.info("ghost-bridge reachable at %s", self.bridge.base_url)
        except BridgeError as exc:
            self.log.warning("%s", exc)  # the message already says how to fix it
        self._running = True
        self._start_alt()
        while not self.stop_event.is_set():
            try:
                self._tick()
                self._logged.pop("tick", None)
            except Exception as exc:
                # Full details once; a repeat of the same failure stays quiet.
                if self._logged.get("tick") != repr(exc):
                    self._logged["tick"] = repr(exc)
                    self.log.exception("unexpected tick failure: %s", exc)
            if self.stop_event.is_set():
                break
            self._wake.wait(self.poll_interval)
            self._wake.clear()
        self._shutdown()

    def wake(self) -> None:
        """Check again now instead of at the next poll."""
        self._wake.set()

    def request_stop(self) -> None:
        self.stop_event.set()
        self.bridge.cancel_pending()
        self._wake.set()

    def _shutdown(self) -> None:
        self._running = False
        if self.alt is not None:
            self.alt.stop()
        with self._client_lock:
            active = self._client_active
            if self._release() and active:
                self.log.info("paused client on shutdown")
        self.bridge.close()
        self.http.close()
        self.log.info("engine stopped")


def volume_of(state: dict[str, Any]) -> int | None:
    """Spotify's volume in percent, or None (older extension)."""
    value = state.get("volume")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(round(value)) if math.isfinite(value) and 0 <= value <= 100 else None


def make_icon_image(state: str) -> Any:
    return glass.tray_icon(state)


class Tray:
    def __init__(
        self,
        engine: Engine,
        log: logging.Logger,
        on_status: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        import pystray

        self.pystray = pystray
        self.engine = engine
        self.log = log
        self.on_status = on_status
        self.on_quit = on_quit
        self.icon: Any = None
        self._last_state: str | None = None
        self._last_title: str | None = None
        self._last_paused: bool | None = None

    def _menu(self) -> Any:
        pystray = self.pystray
        return pystray.Menu(
            pystray.MenuItem("Open window", self._show_status, default=True),
            pystray.MenuItem(
                lambda item: "Resume" if self.engine.paused else "Pause", self._toggle
            ),
            pystray.MenuItem("Quit", self._quit),
        )

    def _show_status(self, icon: Any, item: Any) -> None:
        self.on_status()

    def _toggle(self, icon: Any, item: Any) -> None:
        self.engine.set_paused(not self.engine.paused)
        self._refresh()

    def _quit(self, icon: Any, item: Any) -> None:
        self.on_quit()

    def _refresh(self) -> None:
        icon = self.icon
        if icon is None:
            return
        try:
            snap = self.engine.snapshot()
            state = "paused" if snap.paused else snap.state
            track = f"{snap.artist} — {snap.name}" if snap.name else ""
            title = f"ghost-tray — {state}" + (f" · {track}" if track else "")
            if state != self._last_state:
                icon.icon = make_icon_image(state)
                self._last_state = state
            if title != self._last_title:
                icon.title = title
                self._last_title = title
            if snap.paused != self._last_paused:
                self._last_paused = snap.paused
                icon.update_menu()
        except Exception:
            pass

    def start(self) -> None:
        self.icon = self.pystray.Icon(
            "ghost-tray",
            make_icon_image("idle"),
            "ghost-tray",
            menu=self._menu(),
        )
        self.engine.add_listener(self._refresh)
        self.icon.run()

    def stop(self) -> None:
        icon = self.icon
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass


def tray_host_available() -> bool:
    """Is there a panel that would actually show a tray icon right now?

    pystray does not report this, and hiding the window behind an icon nobody
    can see would lose the app."""
    try:  # StatusNotifier hosts (Cinnamon, KDE, GNOME with the extension, waybar)
        from gi.repository import Gio, GLib

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        for name in ("org.kde.StatusNotifierWatcher", "org.x.StatusNotifierWatcher"):
            reply = bus.call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                "NameHasOwner", GLib.Variant("(s)", (name,)), None,
                Gio.DBusCallFlags.NONE, 500, None,
            )
            if reply.unpack()[0]:
                return True
    except Exception:
        pass
    try:  # classic X11 notification area
        from Xlib import X, display

        d = display.Display()
        try:
            atom = d.intern_atom(f"_NET_SYSTEM_TRAY_S{d.get_default_screen()}")
            return d.get_selection_owner(atom) != X.NONE
        finally:
            d.close()
    except Exception:
        return False


def run_app(
    cfg: dict[str, Any],
    cfg_file: Path,
    log: logging.Logger,
) -> int:
    engine = Engine(cfg, cfg_file, log)
    holder: dict[str, Any] = {
        # No username yet: open the window so it can be entered in Settings.
        "show": not cfg["listenbrainz_user"],
        "quit": False,
        "can_hide": False,
        "tray": None,
    }
    engine.bridge.on_show = lambda: holder.__setitem__("show", True)
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        log.error("no display available for UI: %s", exc)
        return 1
    root.withdraw()
    from .window import StatusWindow  # needs this module fully loaded

    app = StatusWindow(root, engine, log, holder)
    state_lock = threading.RLock()  # a signal can interrupt shutdown() itself
    stopped = threading.Event()

    def shutdown(*_args: Any) -> None:
        with state_lock:
            if stopped.is_set():
                return
            stopped.set()
        engine.request_stop()
        tray = holder.get("tray")
        if tray is not None:
            tray.stop()
        holder["quit"] = True

    app.on_quit = shutdown

    def tray_worker() -> None:
        try:
            tray = Tray(
                engine,
                log,
                on_status=lambda: holder.__setitem__("show", True),
                on_quit=shutdown,
            )
            holder["tray"] = tray
            holder["can_hide"] = True
            tray.start()
            if not stopped.is_set():
                raise RuntimeError("the tray icon stopped")
        except Exception as exc:
            if stopped.is_set():
                return  # noise from tearing the icon down on quit
            log.warning("tray unavailable (%s); running tkinter window only", exc)
            holder["tray"] = None
            holder["can_hide"] = False
            holder["show"] = True

    use_tray = True
    try:
        import pystray  # noqa: F401
    except Exception as exc:
        use_tray = False
        log.warning("pystray missing (%s); running tkinter window only", exc)
        holder["show"] = True
    if use_tray:
        threading.Thread(target=tray_worker, name="tray", daemon=True).start()

        def check_tray() -> None:
            # Panels can come up later than we do at login, so give it time.
            if not stopped.is_set() and not tray_host_available():
                log.warning("no system tray found; showing the window instead")
                holder["show"] = True

        root.after(15_000, check_tray)

    engine_thread = threading.Thread(target=engine.run, name="engine", daemon=True)
    engine_thread.start()
    app.start_poll()

    def on_signal(signum: int, frame: Any) -> None:
        shutdown()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, on_signal)
        except (ValueError, OSError):
            pass

    try:
        root.mainloop()
    finally:
        shutdown()
        tray = holder.get("tray")
        if tray is not None:
            tray.stop()
        # Long enough for an in-flight ListenBrainz request plus the final pause.
        engine_thread.join(timeout=15.0)
    return 0


def signal_running_instance() -> bool:
    """If ghost-tray is already running, ask it to show its window and exit."""
    base = str(DEFAULTS["bridge_url"])
    try:
        raw = json.loads(config_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("bridge_url"):
            base = str(raw["bridge_url"])
    except Exception:
        pass
    url = base.rstrip("/") + "/show"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=0.8) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
            return isinstance(data, dict) and data.get("app") == "ghost-tray"
    except Exception:
        return False


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["lastfm-login"]:
        return lastfm.login(config_path())
    if argv:
        print("usage: python -m ghost_tray [lastfm-login]", file=sys.stderr)
        return 2
    # Launching the app while it is already running should open the existing
    # window instead of starting a second engine (which would fail on port 9100).
    if signal_running_instance():
        return 0
    cfg_file = config_path()
    cfg_dir = cfg_file.parent
    cfg_dir.mkdir(parents=True, exist_ok=True)
    try:
        cfg = load_config(cfg_file)
    except ConfigError as exc:
        print(f"ghost-tray: config error: {exc}", file=sys.stderr)
        return 2

    log = logging.getLogger("ghost-tray")
    log.setLevel(logging.INFO)
    log.propagate = False
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")

    try:
        file_handler = logging.handlers.RotatingFileHandler(
            cfg_dir / "ghost-tray.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
        file_handler.setFormatter(fmt)
        log.addHandler(file_handler)
    except OSError as exc:
        print(f"ghost-tray: cannot open log file: {exc}", file=sys.stderr)

    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(fmt)
    log.addHandler(stream)
    log.info("ghost-tray starting; config=%s", cfg_file)
    if not cfg["listenbrainz_user"]:
        log.warning(
            "listenbrainz_user is empty in %s%s; opening the window so you can set it",
            cfg_file,
            missing_user_hint(cfg_file),
        )
    return run_app(cfg, cfg_file, log)


if __name__ == "__main__":
    raise SystemExit(main())
