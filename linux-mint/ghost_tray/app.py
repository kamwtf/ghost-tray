#!/usr/bin/env python3
"""ghost_tray.py — mirror ListenBrainz now-playing onto the local Spotify desktop client.

Polls ListenBrainz every few seconds. When a track is playing there, resolves it
through the ghost-bridge Spicetify extension running inside the Spotify desktop
client, and starts it with Spicetify.Player. Pauses when ListenBrainz goes quiet.
No Spotify Web API calls and no Spotify Premium required: the client controls
itself through the extension's local HTTP door on 127.0.0.1:9100.
"""
from __future__ import annotations

import base64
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

from . import __version__, glass
from .matching import MATCH_THRESHOLD, artist_score, match_score, norm_text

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
}

LB_GRACE = 20.0  # seconds of ListenBrainz errors to ride out before pausing
START_GRACE = 12.0  # seconds Spotify gets to actually start a track
END_SLACK_MS = 3000  # a track this close to its end counts as finished

# Album covers: Deezer's public search API first (no account or key needed),
# then the cover from Spotify's own search result. Images are only downloaded
# over HTTPS from these image CDNs.
DEEZER_SEARCH = "https://api.deezer.com/search"
COVER_HOSTS = ("dzcdn.net", "scdn.co", "spotifycdn.com")
COVER_SIZE = 84


class ConfigError(RuntimeError):
    pass


def config_path() -> Path:
    env = os.environ.get("GHOST_TRAY_CONFIG")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".config" / "ghost-tray" / "config.json"


# key -> (friendly label, minimum allowed value)
NUMBER_RULES: dict[str, tuple[str, float]] = {
    "poll_interval": ("Poll interval", 1.0),
    "min_track_seconds": ("Skip-under value", 0.0),
    "lead_in_seconds": ("Start position", 0.0),
}


def validate_config(
    raw: dict[str, Any], *, require_user: bool, strict: bool = False
) -> dict[str, Any]:
    """Merge raw values over DEFAULTS and normalise them.

    The single source of truth for config rules, shared by the config file
    loader and the GUI's Save settings button. Raises ConfigError. `strict`
    rejects an out-of-range volume instead of clamping it.
    """
    cfg = dict(DEFAULTS)
    cfg.update(raw)
    cfg["listenbrainz_user"] = str(cfg.get("listenbrainz_user") or "").strip()
    cfg["listenbrainz_token"] = str(cfg.get("listenbrainz_token") or "").strip()
    if require_user and not cfg["listenbrainz_user"]:
        raise ConfigError("ListenBrainz username is required")
    for key, (label, minimum) in NUMBER_RULES.items():
        try:
            value = float(str(cfg[key]).strip())
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{label} ({key}) must be a number") from exc
        if not math.isfinite(value) or value < minimum:
            raise ConfigError(f"{label} ({key}) must be at least {minimum:g}")
        cfg[key] = value
    try:
        volume = float(str(cfg["volume_percent"]).strip())
        if not math.isfinite(volume) or (strict and not 0 <= volume <= 100):
            raise ValueError(volume)
        cfg["volume_percent"] = max(0, min(100, int(round(volume))))
    except (TypeError, ValueError) as exc:
        raise ConfigError("Volume (volume_percent) must be a number from 0 to 100") from exc
    cfg["bridge_token"] = str(cfg.get("bridge_token") or "").strip()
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
        if not listens:
            return None
        metadata = (listens[0] or {}).get("track_metadata") or {}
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
            "duration_ms": max(0, duration_ms),
            "on_spotify": self._on_spotify(metadata),
        }

    def recent(self, count: int = 5) -> list[dict[str, Any]]:
        count = max(1, min(int(count), 100))
        listens = self._get("/listens", params={"count": count}).get("listens") or []
        out: list[dict[str, Any]] = []
        for item in listens:
            metadata = (item or {}).get("track_metadata") or {}
            name = str(metadata.get("track_name") or "").strip()
            artist = str(metadata.get("artist_name") or "").strip()
            if not name or not artist:
                continue
            out.append(
                {
                    "name": name,
                    "artist": artist,
                    "listened_at": int(item.get("listened_at") or 0),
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

    def search_track(
        self, name: str, artist: str, duration_ms: int = 0
    ) -> dict[str, Any] | None:
        query = f"{name} {artist}".strip()
        data = self._command("search", {"q": query}, timeout=10.0)
        items = data.get("items") or []
        best: tuple[float, dict[str, Any]] | None = None
        for item in items:
            if not isinstance(item, dict):
                continue
            score = match_score(
                name, artist, str(item.get("name") or ""), str(item.get("artist") or "")
            )
            length = int(item.get("duration_ms") or 0)
            if score and duration_ms and length and abs(length - duration_ms) > 15_000:
                score -= 0.1  # right name, but probably another version
            if best is None or score > best[0]:
                best = (score, item)
        if best is None or best[0] < MATCH_THRESHOLD or not best[1].get("uri"):
            return None
        item = best[1]
        return {
            "uri": str(item["uri"]),
            "name": str(item.get("name") or name),
            "artist": str(item.get("artist") or artist),
            "duration_ms": int(item.get("duration_ms") or 0),
            "image": str(item.get("image") or ""),
            "score": best[0],
        }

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
                    cover = str(album.get("cover_medium") or album.get("cover_big") or "")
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
            png = glass.png_bytes(glass.cover(data, COVER_SIZE, glass.CARD))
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
    seen: bool = False  # Spotify confirmed it is playing this track
    progress_ms: float = 0.0
    progress_at: float = 0.0

    def expected_ms(self, now: float) -> float:
        """Where playback should be now if it simply kept running."""
        if self.seen:
            return self.progress_ms + (now - self.progress_at) * 1000
        return (now - self.sent) * 1000

    def ended(self, now: float) -> bool:
        return self.duration_ms > 0 and self.expected_ms(now) >= self.duration_ms - END_SLACK_MS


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
        self._pause_failed = False
        self._hold: Hold | None = None
        self._clock: Playback | None = None  # remembers timing across pauses
        self._applied_volume: int | None = None
        self._restore_file = config_file.with_name("restore-volume")
        self._saved_volume: int | None = self._read_saved_volume()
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
        with self.lock:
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
            )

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
    def _whose(self, state: dict[str, Any], play: Playback | None) -> str:
        """What is loaded in Spotify: "ours", "ad", "auto" (Spotify carried on
        by itself after our track) or "user" (someone picked other music)."""
        uri = str(state.get("uri") or "")
        if uri.startswith("spotify:ad:"):
            return "ad"
        if play is None:
            return "user"
        if uri == play.uri or (
            state.get("name")
            and norm_text(str(state["name"])) == norm_text(play.name)
            and artist_score(play.artist, str(state.get("artist") or "")) >= 0.9
        ):
            return "ours"  # same song; Spotify may swap in a regional copy
        if play.ended(time.monotonic()):
            return "auto"
        if play.duration_ms <= 0 and volume_of(state) == self._applied_volume:
            return "auto"  # unknown length, still at our volume
        return "user"

    def _release(self) -> bool:
        """Stop what we started and give Spotify back: pause it unless the user
        has put on something else, then restore their volume. False if Spotify
        did not confirm; the caller's next tick tries again."""
        with self._client_lock:
            if not self._client_active and self._saved_volume is None:
                return True
            if not self.bridge.extension_connected():
                # Spotify is closed. Keep the flags so that a reconnecting
                # client is still paused and gets its volume back.
                self._pause_failed = False
                return False
            try:
                state = self.bridge.state()
                if self._client_active and state.get("playing"):
                    if self._whose(state, self._play or self._clock) != "user":
                        self.bridge.pause()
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
        self, key: str, reason: str, track: tuple[str, str], state: str, note: str
    ) -> None:
        """Stop mirroring this track until something else plays."""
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
            self._read_numbers(cfg)
            # Keep the current track playing; only re-check skipped tracks
            # (the skip threshold may have changed). Volume is re-applied by
            # the engine thread on its next tick.
            if self._hold is not None and self._hold.reason == "skipped":
                self._hold = None
            self._logged.clear()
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
            try:
                progress = float(state.get("progress") or 0.0)
            except (TypeError, ValueError):
                progress = 0.0
            # Spotify set to repeat: our track finished and began again.
            if play.seen and play.ended(now) and progress + 5000 < play.progress_ms:
                self._finish(play)
                return
            play.seen, play.progress_ms, play.progress_at = True, progress, now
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
            self._log_once("bridge", f"Spotify did not start {play.artist} — {play.name}; retrying")
            self._release()
            self._play = None
            self._set_state("error", track=track, note="Spotify didn't start this track. Trying again.")
            return
        if whose == "ours":
            self.log.info("our track was paused inside Spotify")
            self._hold_track(
                play.key, "user", track, "idle", "Paused in Spotify. Waiting for the next track."
            )
        else:
            self.log.info("Spotify is being used for something else; stepping aside")
            self._hold_track(
                play.key, "user", track, "idle", "You're using Spotify. Waiting for the next track."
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
        if clock is None or clock.key != key or clock.duration_ms <= 0:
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
        if play is not None and play.key == key and self._client_active:
            self._supervise(play)
            return
        track = (info["name"], info["artist"])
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
            self._hold_track(key, "busy", track, "idle", "Already playing on Spotify")
            return
        self._start(key, track, info, repeat_began)

    def _start(
        self, key: str, track: tuple[str, str], info: dict[str, Any], repeat_began: float | None
    ) -> None:
        label = f"{track[1]} — {track[0]}"
        previous = self._play
        try:
            state = self.bridge.state()
            if (
                state.get("playing")
                and self._whose(state, previous) == "user"
                and (volume_of(state) or 0) > 0
            ):
                self._client_active = False
                self._play = None
                self._restore_volume(state)
                note = "Spotify is already playing something else"
                self._hold = Hold(key, "busy", track, "idle", note)
                self._set_state("idle", track=track, note=note)
                self._show_cover(None)
                return
            resolved = self.bridge.search_track(
                track[0], track[1], int(info.get("duration_ms") or 0)
            )
        except Exception as exc:
            self._show_cover(None)
            self._bridge_failed(exc, track)
            return
        if resolved is None:
            self._show_cover(None)
            self._hold_track(key, "skipped", track, "skipped", "No match on Spotify")
            self.log.info("skip: no spotify match for %s", label)
            return
        duration_ms = int(resolved.get("duration_ms") or 0)
        if 0 < duration_ms < self.min_track_ms:
            self._show_cover(None)
            self._hold_track(
                key, "skipped", track, "skipped",
                f"Shorter than {self.min_track_ms / 1000:g} s, so it is skipped",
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
        now = time.monotonic()
        play = Playback(
            key=key, name=track[0], artist=track[1], uri=resolved["uri"],
            duration_ms=duration_ms, began=now - position_ms / 1000,
            began_wall=time.time() - position_ms / 1000, sent=now,
        )
        self._play = play
        if self._clock is None or self._clock.key != key or repeat_began is not None:
            self._clock = play
        self._hold = None
        try:
            self._mirror_volume(state)
            played = self.bridge.play(resolved["uri"], position_ms)
        except Exception as exc:
            self._bridge_failed(exc, track)
            return
        self.log.info("playing %s (match %.2f)", label, float(resolved.get("score") or 0.0))
        self._set_state("mirroring", track=track)
        self._request_cover(
            track, [str(resolved.get("image") or ""), str(played.get("image") or "")]
        )

    def _position(self, key: str, duration_ms: int, repeat_began: float | None) -> int | None:
        """Start position; None if the song would already be over. Coming back
        to a song after a pause joins it where the music app is now."""
        if repeat_began is not None:
            position = int((time.time() - repeat_began) * 1000)
        elif self._clock is not None and self._clock.key == key:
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
        while not self.stop_event.is_set():
            try:
                self._tick()
            except Exception as exc:
                self.log.exception("unexpected tick failure: %s", exc)
            if self.stop_event.is_set():
                break
            self._wake.wait(self.poll_interval)
            self._wake.clear()
        self._shutdown()

    def request_stop(self) -> None:
        self.stop_event.set()
        self.bridge.cancel_pending()
        self._wake.set()

    def _shutdown(self) -> None:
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


def pick_font(root: tk.Misc) -> str:
    from tkinter import font as tkfont

    families = set(tkfont.families(root))
    for name in ("Inter", "Ubuntu", "Noto Sans", "Cantarell", "DejaVu Sans"):
        if name in families:
            return name
    return "Helvetica"


def ago(ts: int, now: float) -> str:
    if ts <= 0:
        return ""
    secs = max(0, int(now - ts))
    if secs < 60:
        return "now"
    if secs < 3600:
        return f"{secs // 60} min"
    if secs < 86400:
        return f"{secs // 3600} h"
    return f"{secs // 86400} d"


def ellipsize(text: str, measure: Callable[[str], int], width: int) -> str:
    """Shorten text to fit `width` pixels, ending in an ellipsis if cut."""
    if measure(text) <= width:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if measure(text[:mid].rstrip() + "…") <= width:
            low = mid
        else:
            high = mid - 1
    return text[:low].rstrip() + "…"


def wrap_ellipsize(text: str, measure: Callable[[str], int], width: int, lines: int) -> str:
    """Wrap text at words into at most `lines` lines; the last one is cut."""
    words = text.split()
    out: list[str] = []
    while words and len(out) < lines - 1:
        line = words.pop(0)
        while words and measure(f"{line} {words[0]}") <= width:
            line += " " + words.pop(0)
        out.append(ellipsize(line, measure, width))
    if words:
        out.append(ellipsize(" ".join(words), measure, width))
    return "\n".join(out)


class Tooltip:
    """Small label shown after hovering over (or focusing) a widget."""

    DELAY_MS = 500

    def __init__(self, widget: tk.Widget, text: str = "", font: Any = None) -> None:
        self.widget = widget
        self.text = text
        self.font = font
        self._job: str | None = None
        self._tip: tk.Toplevel | None = None
        for event in ("<Enter>", "<FocusIn>"):
            widget.bind(event, self._schedule, add="+")
        for event in ("<Leave>", "<FocusOut>", "<ButtonPress>", "<Unmap>", "<Destroy>"):
            widget.bind(event, self._hide, add="+")

    def _schedule(self, _event: Any = None) -> None:
        self._hide()
        if self.text:
            self._job = self.widget.after(self.DELAY_MS, self._show)

    def _show(self) -> None:
        self._job = None
        tip = self._tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        tk.Label(
            tip, text=self.text, bg="#242424", fg="#f2f2f2", font=self.font,
            padx=8, pady=4, justify="left", wraplength=360,
        ).pack()
        tip.update_idletasks()
        x = min(self.widget.winfo_rootx(), tip.winfo_screenwidth() - tip.winfo_reqwidth() - 4)
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        if y + tip.winfo_reqheight() > tip.winfo_screenheight():
            y = self.widget.winfo_rooty() - tip.winfo_reqheight() - 6
        tip.wm_geometry(f"+{max(0, x)}+{max(0, y)}")

    def _hide(self, _event: Any = None) -> None:
        if self._job is not None:
            self.widget.after_cancel(self._job)
            self._job = None
        if self._tip is not None:
            self._tip.destroy()
            self._tip = None


class GlassButton(tk.Label):
    """Button using pre-rendered glass tiles (normal + hover). Reachable with
    Tab and pressed with Space or Enter, like any other button."""

    def __init__(
        self,
        parent: tk.Misc,
        images: tuple[tk.PhotoImage, tk.PhotoImage],
        command: Callable[[], None],
        bg: str,
        tip: str = "",
        tip_font: Any = None,
        **kw: Any,
    ) -> None:
        super().__init__(
            parent, image=images[0], bg=bg, bd=0, cursor="hand2", takefocus=1,
            highlightthickness=2, highlightbackground=bg, highlightcolor="#f2f2f2", **kw,
        )
        self.images = images
        self.command = command
        self._hover = False
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<ButtonRelease-1>", self._click)
        for key in ("<Return>", "<KP_Enter>", "<space>"):
            self.bind(key, self._press)
        self.tooltip = Tooltip(self, tip, tip_font)

    def set_images(self, images: tuple[tk.PhotoImage, tk.PhotoImage]) -> None:
        if images is not self.images:
            self.images = images
            self.configure(image=images[1 if self._hover else 0])

    def _set_hover(self, on: bool) -> None:
        self._hover = on
        self.configure(image=self.images[1 if on else 0])

    def _click(self, event: Any) -> None:
        if 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height():
            self.command()

    def _press(self, _event: Any) -> str:
        self.command()
        return "break"


class StatusWindow:
    BG = glass.BG
    CARD = glass.CARD
    BORDER = "#242424"
    TEXT = "#f2f2f2"
    MUTED = "#8a8a8a"
    FAINT = "#7e7e7e"  # still 4.5:1 on CARD
    ENTRY_BG = "#000000"
    WIDTH = 400
    TEXT_W = 250  # beside the cover
    ROW_W = 366  # inside a card
    STATE_TEXT = {
        "mirroring": "MIRRORING",
        "idle": "IDLE",
        "paused": "PAUSED",
        "error": "ERROR",
        "skipped": "SKIPPED",
    }

    def __init__(
        self,
        root: tk.Tk,
        engine: Engine,
        log: logging.Logger,
        holder: dict[str, Any],
    ) -> None:
        self.root = root
        self.engine = engine
        self.log = log
        self.holder = holder
        self.on_quit: Callable[[], None] | None = None
        self.font = pick_font(root)
        self._shown: dict[str, Any] = {}
        self._fonts: dict[tuple[str, int, str], Any] = {}
        self._panel_job: str | None = None
        self._checking = False
        self._check_result: tuple[Any, ...] | None = None
        self._cover_seq = -1
        self._settings_open = False
        self._make_images()
        self._build()

    # ---------------------------------------------------------------- assets
    def _photo(self, img: Any) -> tk.PhotoImage:
        return tk.PhotoImage(master=self.root, data=glass.png_b64(img), format="png")

    def _pair(self, glyph: Any, bg: str, size: int = 40) -> tuple[tk.PhotoImage, tk.PhotoImage]:
        return (
            self._photo(glass.glass(size, size, size * 3 // 10, glyph, bg=bg)),
            self._photo(glass.glass(size, size, size * 3 // 10, glyph, bg=bg, hover=True)),
        )

    def _make_images(self) -> None:
        self.img_logo = self._photo(glass.glass(34, 34, 10, glass.ghost))
        self.img_pause = self._pair(glass.pause, self.BG)
        self.img_play = self._pair(glass.play, self.BG)
        self.img_gear = self._pair(glass.gear, self.BG)
        self.img_power = self._pair(glass.power, self.BG)
        self.img_save = (
            self._photo(glass.glass(150, 36, 18, bg=self.CARD)),
            self._photo(glass.glass(150, 36, 18, bg=self.CARD, hover=True)),
        )
        self.img_no_cover = self._photo(glass.cover(None, COVER_SIZE, self.CARD))
        self.img_cover: tk.PhotoImage | None = None

    # ---------------------------------------------------------------- helpers
    def _f(self, size: int, weight: str = "normal") -> tuple[str, int, str]:
        return (self.font, size, weight)

    def _label(self, parent: tk.Misc, size: int = 10, color: str | None = None,
               weight: str = "normal", bg: str | None = None, **kw: Any) -> tk.Label:
        return tk.Label(parent, bg=bg or self.CARD, fg=color or self.TEXT,
                        font=self._f(size, weight), **kw)

    def _card(self) -> tk.Frame:
        return tk.Frame(self.root_frame, bg=self.CARD, highlightthickness=1,
                        highlightbackground=self.BORDER, padx=16, pady=14)

    def _measure(self, size: int, weight: str = "normal") -> Callable[[str], int]:
        from tkinter import font as tkfont

        spec = self._f(size, weight)
        if spec not in self._fonts:
            self._fonts[spec] = tkfont.Font(root=self.root, font=spec)
        return self._fonts[spec].measure

    # ---------------------------------------------------------------- layout
    def _build(self) -> None:
        root = self.root
        root.title("ghost-tray")
        root.configure(bg=self.BG)
        root.resizable(False, False)
        try:
            self._icon_photo = self._photo(glass.tray_icon("mirroring"))
            root.iconphoto(True, self._icon_photo)
        except tk.TclError:
            pass
        frame = self.root_frame = tk.Frame(root, bg=self.BG, padx=18, pady=16)
        frame.pack(fill="both", expand=True)
        # Fixed width so the window doesn't jump around as text changes.
        tk.Frame(frame, bg=self.BG, width=self.WIDTH, height=0).pack()

        # header: logo, name, state chip
        header = tk.Frame(frame, bg=self.BG)
        header.pack(fill="x")
        tk.Label(header, image=self.img_logo, bg=self.BG).pack(side="left")
        self._label(header, 15, weight="bold", bg=self.BG, text="ghost-tray").pack(
            side="left", padx=(10, 0))
        self.chip = tk.Canvas(header, width=130, height=26, bg=self.BG, highlightthickness=0)
        self.chip.pack(side="right")

        # now playing
        now = self._card()
        now.pack(fill="x", pady=(16, 0))
        self.cover_label = tk.Label(now, image=self.img_no_cover, bg=self.CARD, bd=0)
        self.cover_label.pack(side="left")
        text = tk.Frame(now, bg=self.CARD, padx=14)
        text.pack(side="left", fill="x", expand=True)
        self.title_label = self._label(text, 15, weight="bold", anchor="w",
                                       justify="left")
        self.title_label.pack(anchor="w", fill="x")
        self.artist_label = self._label(text, 11, self.MUTED, anchor="w",
                                        justify="left")
        self.artist_label.pack(anchor="w", fill="x")
        self.meta_label = self._label(text, 9, self.FAINT, anchor="w",
                                      justify="left")
        self.meta_label.pack(anchor="w", fill="x", pady=(6, 0))
        self.now_tip = Tooltip(self.title_label, font=self._f(9))

        # recent listens
        self.recent_card = self._card()
        self._label(self.recent_card, 8, self.MUTED, "bold",
                    text="RECENT ON LISTENBRAINZ").pack(anchor="w", pady=(0, 6))
        self.recent_rows: list[tuple[tk.Label, tk.Label, tk.Label, Tooltip]] = []
        for _ in range(5):
            row = tk.Frame(self.recent_card, bg=self.CARD)
            row.pack(fill="x", pady=2)
            when = self._label(row, 9, self.FAINT)
            when.pack(side="right")
            name = self._label(row, 10, weight="bold")
            name.pack(side="left")
            artist = self._label(row, 10, self.MUTED)
            artist.pack(side="left", padx=(8, 0))
            self.recent_rows.append((name, artist, when, Tooltip(name, font=self._f(9))))
        self.recent_empty = self._label(self.recent_card, 10, self.FAINT,
                                        text="Nothing yet")

        # settings (shown in place of the recent list)
        self.settings_card = self._card()
        self._build_settings(self.settings_card)

        # controls
        bar = tk.Frame(frame, bg=self.BG)
        bar.pack(fill="x", side="bottom", pady=(16, 0))
        tip = self._f(9)
        self.toggle_button = GlassButton(
            bar, self.img_pause, self._toggle, self.BG, "Pause mirroring", tip)
        self.toggle_button.pack(side="left")
        GlassButton(bar, self.img_gear, self._toggle_settings, self.BG, "Settings", tip).pack(
            side="left", padx=(8, 0))
        GlassButton(bar, self.img_power, self._quit, self.BG,
                    "Quit (pauses Spotify first)", tip).pack(side="right")
        links = tk.Frame(bar, bg=self.BG)
        links.pack(side="right", padx=(0, 12))
        self.links: dict[str, tuple[tk.Label, Tooltip]] = {}
        for name in ("ListenBrainz", "Spotify"):
            label = self._label(links, 9, self.MUTED, bg=self.BG)
            label.pack(side="left", padx=(10, 0))
            self.links[name] = (label, Tooltip(label, font=tip))

        self._show_panel(settings=not self.engine.cfg.get("listenbrainz_user"))
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.bind("<Escape>", lambda e: self._settings_open and self._show_panel(False))

    def _build_settings(self, card: tk.Frame) -> None:
        self.vars: dict[str, tk.StringVar] = {}
        fields = (
            ("listenbrainz_user", "ListenBrainz username", "Required", None),
            ("listenbrainz_token", "ListenBrainz token", "Optional", "•"),
            ("poll_interval", "Poll every", "Seconds, minimum 1", None),
            ("volume_percent", "Volume while mirroring", "Percent, 0 is silent", None),
            ("min_track_seconds", "Skip tracks shorter than", "Seconds, 0 never skips", None),
            ("lead_in_seconds", "Start position", "Seconds into the track", None),
        )
        card.grid_columnconfigure(0, weight=1)
        for i, (key, title, hint, show) in enumerate(fields):
            var = self.vars[key] = tk.StringVar()
            self._label(card, 10, weight="bold", text=title, anchor="w").grid(
                row=i * 2, column=0, sticky="w", pady=(10 if i else 0, 0))
            self._label(card, 8, self.FAINT, text=hint, anchor="w").grid(
                row=i * 2 + 1, column=0, sticky="w")
            entry = tk.Entry(
                card, textvariable=var, show=show or "", width=16,
                bg=self.ENTRY_BG, fg=self.TEXT, insertbackground=self.TEXT,
                relief="flat", highlightthickness=1, highlightbackground=self.BORDER,
                highlightcolor="#f2f2f2", font=self._f(10),
            )
            for enter in ("<Return>", "<KP_Enter>"):
                entry.bind(enter, lambda e: self._save_settings())
            entry.grid(row=i * 2, column=1, rowspan=2, sticky="e", ipady=5,
                   pady=(10 if i else 0, 0))
        bottom = tk.Frame(card, bg=self.CARD)
        bottom.grid(row=len(fields) * 2, column=0, columnspan=2, sticky="ew", pady=(16, 0))
        self.save_button = GlassButton(
            bottom, self.img_save, self._save_settings, self.CARD,
            text="Save", compound="center", fg=self.TEXT, font=self._f(10, "bold"))
        self.save_button.pack(side="right")
        self.settings_message = self._label(
            bottom, 9, self.MUTED, text="", anchor="w", justify="left", wraplength=200)
        self.settings_message.pack(side="left")
        self._load_settings()

    def _load_settings(self) -> None:
        """Fill the fields from the saved settings (drops unsaved edits)."""
        for key, var in self.vars.items():
            value = self.engine.cfg.get(key, "")
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            var.set(str(value))

    def _message(self, text: str, error: bool = False) -> None:
        self.settings_message.configure(text=text, fg=self.TEXT if error else self.MUTED)

    def _show_panel(self, settings: bool) -> None:
        if self._panel_job is not None:
            self.root.after_cancel(self._panel_job)
            self._panel_job = None
        self._settings_open = settings
        if settings:
            self._load_settings()
            self._message("")
            self.recent_card.pack_forget()
            self.settings_card.pack(fill="x", pady=(12, 0))
        else:
            self.settings_card.pack_forget()
            self.recent_card.pack(fill="x", pady=(12, 0))

    # ---------------------------------------------------------------- actions
    def _toggle(self) -> None:
        self.engine.set_paused(not self.engine.paused)
        self.refresh_now()

    def _toggle_settings(self) -> None:
        self._show_panel(not self._settings_open)

    def _quit(self) -> None:
        if self.on_quit:
            self.on_quit()

    def _on_close(self) -> None:
        # With a visible tray icon, closing the window only hides it; without
        # one there would be no way back, so it ends the app.
        if self.holder.get("can_hide") and tray_host_available():
            self.hide()
        else:
            self._quit()

    def _save_settings(self) -> None:
        """Check the values, then the account online (off the UI thread), then
        save. Problems are shown next to the Save button."""
        if self._checking:
            return
        values = {k: v.get().strip() for k, v in self.vars.items()}
        try:
            cfg = validate_config({**self.engine.cfg, **values}, require_user=True, strict=True)
        except ConfigError as exc:
            self._message(f"{exc}.", error=True)
            return
        user, token = cfg["listenbrainz_user"], cfg["listenbrainz_token"]
        old = self.engine.cfg
        if (user, token) == (old.get("listenbrainz_user"), old.get("listenbrainz_token")):
            self._apply_settings(values, "Saved")
            return
        self._checking = True
        self._message("Checking your account…")

        def check() -> None:
            problem, message = None, "Saved"
            try:
                problem = self.engine.check_account(user, token)
            except Exception as exc:  # offline: don't block saving
                self.log.info("could not check the account: %s", exc)
                message = "Saved, but ListenBrainz can't be reached to check the name"
            self._check_result = (values, problem, message)  # picked up by _poll

        threading.Thread(target=check, name="check-account", daemon=True).start()

    def _finish_check(self) -> None:
        result, self._check_result = self._check_result, None
        if result is None:
            return
        self._checking = False
        values, problem, message = result
        if not self._settings_open:
            return  # closed while checking: treat it as cancelled
        if problem:
            self._message(problem, error=True)
        else:
            self._apply_settings(values, message)

    def _apply_settings(self, values: dict[str, str], message: str) -> None:
        try:
            self.engine.apply_settings(values)
        except Exception as exc:
            self._message(f"Could not save: {exc}", error=True)
            return
        self._load_settings()  # show the values as they were stored
        self._message(message)
        if self._panel_job is not None:
            self.root.after_cancel(self._panel_job)
        self._panel_job = self.root.after(
            1200 if message == "Saved" else 3500, lambda: self._show_panel(False))

    def show(self) -> None:
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.attributes("-topmost", True)
            self.root.after(200, lambda: self.root.attributes("-topmost", False))
        except tk.TclError:
            pass
        self.refresh_now()

    def hide(self) -> None:
        self.root.withdraw()

    def start_poll(self) -> None:
        self._poll()

    def _poll(self) -> None:
        try:
            if self.holder.get("quit"):
                self.root.destroy()
                return
            self._finish_check()
            if self.holder.get("show"):
                self.holder["show"] = False
                self.show()
            elif self.root.state() != "withdrawn":
                self.refresh_now()
        except tk.TclError:
            return
        finally:
            try:
                self.root.after(250, self._poll)
            except tk.TclError:
                pass

    # ---------------------------------------------------------------- refresh
    def _draw_chip(self, state: str) -> None:
        from tkinter import font as tkfont

        c = self.chip
        c.delete("all")
        text = self.STATE_TEXT.get(state, state.upper())
        font = self._f(8, "bold")
        width = int(c["width"])
        pill = tkfont.Font(root=self.root, font=font).measure(text) + 40
        x0, x1, r = width - pill, width - 1, 12
        fill, rim = "#151515", "#2e2e2e"
        c.create_oval(x0, 1, x0 + 2 * r, 25, fill=fill, outline=rim)
        c.create_oval(x1 - 2 * r, 1, x1, 25, fill=fill, outline=rim)
        c.create_rectangle(x0 + r, 1, x1 - r, 25, fill=fill, outline="")
        c.create_line(x0 + r, 1, x1 - r, 1, fill=rim)
        c.create_line(x0 + r, 25, x1 - r, 25, fill=rim)
        mx, my = x0 + 15, 13
        if state == "paused":
            c.create_rectangle(mx - 4, my - 4, mx - 1, my + 4, fill=self.TEXT, outline="")
            c.create_rectangle(mx + 1, my - 4, mx + 4, my + 4, fill=self.TEXT, outline="")
        elif state == "error":
            c.create_text(mx, my, text="!", fill=self.TEXT, font=self._f(10, "bold"))
        elif state == "mirroring":
            c.create_oval(mx - 4, my - 4, mx + 4, my + 4, fill=self.TEXT, outline="")
        else:
            c.create_oval(mx - 4, my - 4, mx + 4, my + 4, outline=self.MUTED, width=1.5)
        c.create_text(mx + 10, my, text=text, anchor="w", font=font,
                      fill=self.MUTED if state == "idle" else self.TEXT)

    def _draw_links(self, snap: Snapshot) -> None:
        states = {
            "ListenBrainz": (snap.listenbrainz_ok, {
                True: "ListenBrainz is answering",
                False: "ListenBrainz is not answering, or doesn't know this account",
                None: "ListenBrainz has not been checked yet",
            }),
            "Spotify": (snap.spotify_ok, {
                True: "Spotify is connected",
                False: "Spotify is not connected. Open it, or re-run setup.sh if it is open.",
            }),
        }
        for name, (ok, tips) in states.items():
            if self._shown.get(name) == (ok,):
                continue
            self._shown[name] = (ok,)
            label, tip = self.links[name]
            # Shape as well as brightness, so it doesn't rely on shade alone.
            mark = {True: "●", False: "✕", None: "○"}[ok]
            label.configure(text=f"{mark} {name}", fg=self.TEXT if ok else self.MUTED)
            tip.text = tips[ok]

    def refresh_now(self) -> None:
        snap = self.engine.snapshot()
        state = "paused" if snap.paused else snap.state
        if self._shown.get("chip") != state:
            self._shown["chip"] = state
            self._draw_chip(state)

        if snap.name:
            title, artist = snap.name, snap.artist
        elif state == "paused":
            title, artist = "Paused", "Resume to mirror again"
        elif state == "error":
            title, artist = "Not mirroring", snap.note
        else:
            title, artist = "Nothing playing", "Waiting for ListenBrainz"
        key = (title, artist)
        if self._shown.get("now") != key:
            self._shown["now"] = key
            self.title_label.configure(
                text=wrap_ellipsize(title, self._measure(15, "bold"), self.TEXT_W, 2))
            self.artist_label.configure(
                text=wrap_ellipsize(artist, self._measure(11), self.TEXT_W, 1 if snap.name else 3))
            self.now_tip.text = f"{title}\n{artist}" if snap.name else ""
        if snap.note and snap.note != artist:
            meta = snap.note
        elif snap.last_poll:
            meta = "Last checked " + time.strftime("%H:%M:%S", time.localtime(snap.last_poll))
        else:
            meta = ""
        if self._shown.get("meta") != meta:
            self._shown["meta"] = meta
            self.meta_label.configure(
                text=wrap_ellipsize(meta, self._measure(9), self.TEXT_W, 2))
        self._draw_links(snap)

        if snap.cover_seq != self._cover_seq:
            self._cover_seq = snap.cover_seq
            self.img_cover = None
            if snap.cover:
                try:
                    self.img_cover = tk.PhotoImage(
                        master=self.root, data=base64.b64encode(snap.cover).decode("ascii"),
                        format="png",
                    )
                except tk.TclError:
                    self.img_cover = None
            self.cover_label.configure(image=self.img_cover or self.img_no_cover)

        self.toggle_button.set_images(self.img_play if snap.paused else self.img_pause)
        self.toggle_button.tooltip.text = "Resume mirroring" if snap.paused else "Pause mirroring"

        if not self._settings_open:
            now = time.time()
            bold, normal, small = (
                self._measure(10, "bold"), self._measure(10), self._measure(9))
            for i, (name_l, artist_l, when_l, tip) in enumerate(self.recent_rows):
                name, artist, ts = snap.recent[i] if i < len(snap.recent) else ("", "", 0)
                when = ago(ts, now)
                vals = (name, artist, when)
                if self._shown.get(f"r{i}") == vals:
                    continue
                self._shown[f"r{i}"] = vals
                # The title gets up to 60% of the row, the artist the rest.
                room = self.ROW_W - small(when) - 28
                short = ellipsize(
                    name, bold, max(room * 3 // 5, room - normal(artist)))
                name_l.configure(text=short)
                artist_l.configure(text=ellipsize(artist, normal, room - bold(short)))
                when_l.configure(text=when)
                tip.text = f"{name}\n{artist}" if name else ""
            empty = not snap.recent
            if self._shown.get("empty") != empty:
                self._shown["empty"] = empty
                if empty:
                    self.recent_empty.pack(anchor="w")
                else:
                    self.recent_empty.pack_forget()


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
