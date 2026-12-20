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
import difflib
import errno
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
from tkinter import messagebox

from . import glass

DEFAULTS: dict[str, Any] = {
    "listenbrainz_user": "",
    "listenbrainz_token": "",
    "bridge_url": "http://127.0.0.1:9100",
    "poll_interval": 5.0,
    "min_track_seconds": 10.0,
    "lead_in_seconds": 2.0,
    "volume_percent": 0,
}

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


def validate_config(raw: dict[str, Any], *, require_user: bool) -> dict[str, Any]:
    """Merge raw values over DEFAULTS and normalise them.

    The single source of truth for config rules, shared by the config file
    loader and the GUI's Save settings button. Raises ConfigError.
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
        if not math.isfinite(volume):
            raise ValueError(volume)
        cfg["volume_percent"] = max(0, min(100, int(round(volume))))
    except (TypeError, ValueError) as exc:
        raise ConfigError("Volume (volume_percent) must be a number from 0 to 100") from exc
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


def norm_text(text: str) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() else " " for ch in text)
    return " ".join(cleaned.split())


def match_score(name: str, artist: str, cand_name: str, cand_artist: str) -> float:
    """0..1 similarity of a candidate track to the one ListenBrainz reports."""
    target_name, target_artist = norm_text(name), norm_text(artist)
    item_name, item_artist = norm_text(cand_name), norm_text(cand_artist)
    name_score = difflib.SequenceMatcher(None, target_name, item_name).ratio()
    artist_score = difflib.SequenceMatcher(None, target_artist, item_artist).ratio()
    if target_artist and item_artist and (
        target_artist in item_artist or item_artist in target_artist
    ):
        artist_score = max(artist_score, 0.95)
    return name_score * 0.6 + artist_score * 0.4


MATCH_THRESHOLD = 0.55


class ListenBrainzError(RuntimeError):
    pass


class BridgeError(RuntimeError):
    pass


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
                f"{self.base}{path}", params=params, headers=headers, timeout=10
            )
        except requests.RequestException as exc:
            raise ListenBrainzError(f"listenbrainz unreachable: {exc}") from exc
        if resp.status_code == 404:
            raise ListenBrainzError(f"listenbrainz user not found: {self.user}")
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
        return payload if isinstance(payload, dict) else {}

    def now_playing(self) -> dict[str, str] | None:
        listens = self._get("/playing-now").get("listens") or []
        if not listens:
            return None
        metadata = (listens[0] or {}).get("track_metadata") or {}
        name = str(metadata.get("track_name") or "").strip()
        artist = str(metadata.get("artist_name") or "").strip()
        if not name or not artist:
            return None
        return {"name": name, "artist": artist}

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
                }
            )
            if len(out) >= count:
                break
        return out

    @staticmethod
    def track_key(info: dict[str, str]) -> str:
        return f"{info['artist'].casefold()}|{info['name'].casefold()}"


class BridgeClient:
    """Local HTTP server that the ghost-bridge Spicetify extension polls.

    Spotify's renderer has no Node.js `require`, so the extension cannot listen
    on a port itself. The tray app listens on 127.0.0.1:9100 and the extension
    long-polls /poll: the request is held open until a command is queued (or
    POLL_HOLD seconds pass), the extension runs it with Spicetify.Player and
    posts the result to /reply. Idle traffic is one request per POLL_HOLD
    seconds instead of several per second, and commands are delivered at once.
    """

    POLL_HOLD = 20.0
    CONNECTED_GRACE = 3.0

    def __init__(self, base_url: str, log: logging.Logger) -> None:
        self.base_url = base_url.rstrip("/")
        parsed = urllib.parse.urlparse(self.base_url)
        self.host = parsed.hostname or "127.0.0.1"
        try:
            self.port = parsed.port or 9100
        except ValueError:
            self.port = 9100
        self.log = log
        self.on_show: Callable[[], None] | None = None
        self._cond = threading.Condition()
        self._queue: deque[dict[str, Any]] = deque()
        self._inflight: dict[int, dict[str, Any]] = {}
        self._results: dict[int, dict[str, Any]] = {}
        self._next_id = 1
        self._last_poll = 0.0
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

                def _cors(self) -> None:
                    self.send_header("Access-Control-Allow-Origin", "*")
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

            try:
                self._server = Server((self.host, self.port), Handler)
            except OSError as exc:
                if getattr(exc, "errno", None) == errno.EADDRINUSE:
                    raise BridgeError(
                        f"port {self.port} is already in use — another ghost-tray window/service is probably already running"
                    ) from exc
                raise BridgeError(
                    f"cannot listen on {self.host}:{self.port}: {exc}"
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
        return self._waiting > 0 or time.time() - self._last_poll <= self.CONNECTED_GRACE

    def extension_connected(self) -> bool:
        with self._cond:
            return self._connected_locked()

    def _pop_command(
        self, hold: float, alive: Callable[[], bool]
    ) -> dict[str, Any] | None:
        """Wait up to `hold` seconds for a command. Returns {"id": 0} when
        there is nothing to do, or None if the poller hung up."""
        deadline = time.time() + hold
        with self._cond:
            self._waiting += 1
            self._last_poll = time.time()
            self._cond.notify_all()  # wake commands waiting for a connection
            try:
                while not self._queue and not self._closing:
                    remaining = deadline - time.time()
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
                self._last_poll = time.time()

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
        deadline = time.time() + timeout
        # Don't burn the whole timeout waiting for an extension that is not there.
        connect_deadline = min(deadline, time.time() + self.CONNECTED_GRACE + 1.0)
        cancelled = False
        result: dict[str, Any] | None = None
        with self._cond:
            generation = self._generation
            while not self._connected_locked():
                remaining = connect_deadline - time.time()
                if remaining <= 0 or self._generation != generation:
                    break
                self._cond.wait(min(remaining, 0.5))
            if self._generation != generation:
                raise BridgeError(f"ghost-bridge command {name} cancelled")
            if not self._connected_locked():
                raise BridgeError(
                    f"ghost-bridge extension is not connected at {self.base_url}; "
                    "install/enable ghost-bridge.js in Spicetify, restart Spotify, "
                    "then restart ghost-tray.service"
                )
            cid = self._next_id
            self._next_id += 1
            self._queue.append({"id": cid, "cmd": name, "params": params or {}})
            self._cond.notify_all()
            while cid not in self._results:
                if self._generation != generation:
                    cancelled = True
                    break
                remaining = deadline - time.time()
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
                f"ghost-bridge {name} failed: {result.get('error') or 'unknown error'}"
            )
        data = result.get("data")
        return data if isinstance(data, dict) else {}

    def state(self) -> dict[str, Any]:
        return self._command("state", timeout=6.0)

    def search_track(self, name: str, artist: str) -> dict[str, Any] | None:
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
        return self._command("play", {"uri": uri, "position_ms": position_ms}, timeout=8.0)

    def pause(self) -> None:
        self._command("pause", timeout=5.0)


class Engine:
    NEED_USER = "set your ListenBrainz username in Settings to start mirroring"
    BRIDGE_NOTE = "Can't control Spotify. Is it running with ghost-bridge?"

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
        self.stop_event = threading.Event()
        self._wake = threading.Event()
        self._state = "idle"
        self._paused = False
        self._track: tuple[str, str] = ("", "")  # (name, artist)
        self._note = ""
        self._cover: bytes | None = None
        self._cover_seq = 0
        self._cover_cache: dict[str, bytes] = {}
        self._deezer_cache: dict[str, str] = {}
        self._last_poll = 0.0
        self._current_key: str | None = None
        self._skipped_key: str | None = None
        self._client_active = False
        self._applied_volume: int | None = None
        self._on_change: list[Callable[[], None]] = []
        self._recent: list[tuple[str, str, int]] = []
        self._recent_fetched = 0.0
        self._listenbrainz_error: str | None = None
        self._recent_error: str | None = None
        self._search_error: str | None = None
        self._play_error: str | None = None
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": "ghost-tray/1.0"})
        self.listenbrainz = ListenBrainzClient(
            str(config["listenbrainz_user"]),
            str(config.get("listenbrainz_token") or ""),
            self.http,
        )
        self.bridge = BridgeClient(
            str(config.get("bridge_url") or DEFAULTS["bridge_url"]), log
        )
        self.poll_interval = float(config["poll_interval"])
        self.min_track_ms = int(float(config["min_track_seconds"]) * 1000)
        self.lead_in_ms = int(float(config["lead_in_seconds"]) * 1000)
        self.volume = int(config["volume_percent"])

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
        changed = False
        with self.lock:
            # While paused by the user the displayed state stays "paused", even
            # if an in-flight tick finishes with another result.
            if self._paused and state != "paused":
                state = "paused"
            if state != self._state:
                self._state = state
                changed = True
            if track is not None and track != self._track:
                self._track = track
                changed = True
            if note != self._note:
                self._note = note
                changed = True
        if changed:
            self._notify()

    @property
    def paused(self) -> bool:
        with self.lock:
            return self._paused

    def snapshot(self) -> Snapshot:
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
            )

    def _show_cover(self, png: bytes | None) -> None:
        with self.lock:
            if png is self._cover:
                return
            self._cover = png
            self._cover_seq += 1

    def _deezer_cover_url(self, name: str, artist: str) -> str:
        """Find the album cover URL for a track on Deezer ("" if none)."""
        key = f"{norm_text(artist)}|{norm_text(name)}"
        if key in self._deezer_cache:
            return self._deezer_cache[key]
        url = ""
        queries = (f'artist:"{artist}" track:"{name}"', f"{artist} {name}")
        try:
            for q in queries:
                resp = self.http.get(
                    DEEZER_SEARCH, params={"q": q, "limit": 10}, timeout=(3, 6)
                )
                if resp.status_code != 200:
                    break
                payload = resp.json()
                items = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(items, list):
                    break  # quota/error response: don't retry the second query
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

    def _find_cover(self, track: tuple[str, str], fallback_urls: list[str]) -> bytes | None:
        """Deezer first, then the Spotify cover URLs we already have."""
        for url in [self._deezer_cover_url(*track), *fallback_urls]:
            png = self._load_cover(url)
            if png is not None:
                return png
        return None

    def _load_cover(self, url: str) -> bytes | None:
        """Download and render the album cover (cached; Spotify's CDN only)."""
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
            with self.http.get(url, timeout=(3, 6), stream=True) as resp:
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

    def _pause_client(self) -> None:
        try:
            self.bridge.pause()
        except Exception as exc:
            self.log.info("pause request failed: %s", exc)
        finally:
            with self.lock:
                self._client_active = False

    def _go_idle(self, reason: str | None = None) -> None:
        with self.lock:
            self._current_key = None
            self._skipped_key = None
            active = self._client_active
        if active:
            self._pause_client()
            if reason:
                self.log.info("paused: %s", reason)
        self._show_cover(None)
        self._set_state("idle", track=("", ""))

    def set_paused(self, paused: bool) -> None:
        """Called from the GUI/tray threads. Never talks to the bridge itself
        (that could block the UI for seconds); the engine thread does it."""
        with self.lock:
            if self._paused == paused:
                return
            self._paused = paused
            if not paused:
                self._current_key = None
                self._skipped_key = None
        if paused:
            self._set_state("paused")
            self.log.info("mirror paused by user")
        else:
            self._set_state("idle", track=("", ""))
            self.log.info("mirror resumed by user")
        self._wake.set()

    def apply_settings(self, updates: dict[str, Any]) -> None:
        """Validate, write and live-apply settings edited from the GUI."""
        with self.lock:
            merged = dict(self.cfg)
        merged.update(updates)
        cfg = validate_config(merged, require_user=True)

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
            account_changed = (
                cfg["listenbrainz_user"] != old.get("listenbrainz_user")
                or cfg["listenbrainz_token"] != old.get("listenbrainz_token")
            )
            if account_changed:
                self.listenbrainz = ListenBrainzClient(
                    cfg["listenbrainz_user"], cfg["listenbrainz_token"], self.http
                )
                self._current_key = None
                self._recent_fetched = 0.0
                self._listenbrainz_error = None
                self._recent_error = None
            self.poll_interval = float(cfg["poll_interval"])
            self.min_track_ms = int(float(cfg["min_track_seconds"]) * 1000)
            self.lead_in_ms = int(float(cfg["lead_in_seconds"]) * 1000)
            self.volume = int(cfg["volume_percent"])
            # Keep the current track playing; only re-check skipped tracks
            # (the skip threshold may have changed). Volume is re-applied by
            # the engine thread on its next tick.
            self._skipped_key = None
            self._search_error = None
            self._play_error = None
        self._wake.set()
        self.log.info("settings saved and applied from GUI")

    def _refresh_recent(self) -> None:
        now = time.time()
        if now - self._recent_fetched < 30.0:
            return
        try:
            recent = self.listenbrainz.recent(5)
        except ListenBrainzError as exc:
            # Throttle retries too: otherwise a timed-out recent history request
            # would block every poll tick while ListenBrainz is unreachable.
            self._recent_fetched = now
            msg = f"recent history: {exc}"
            if msg != self._recent_error:
                self.log.warning("%s", msg)
                self._recent_error = msg
            return
        self._recent_error = None
        self._recent_fetched = now
        items = [(item["name"], item["artist"], item["listened_at"]) for item in recent]
        with self.lock:
            changed = items != self._recent
            if changed:
                self._recent = items
        if changed:
            self._notify()

    def _fail(self, track: tuple[str, str]) -> None:
        """Error path after a bridge failure: silence Spotify if we may have
        started it (unless we are quitting; shutdown pauses it anyway)."""
        with self.lock:
            active = self._client_active
            self._current_key = None
        if active and not self.stop_event.is_set():
            self._pause_client()
        self._show_cover(None)
        self._set_state("error", track=track, note=self.BRIDGE_NOTE)

    def _tick(self) -> None:
        with self.lock:
            paused = self._paused
            active = self._client_active
        if paused:
            if active:
                self._pause_client()
            return
        client = self.listenbrainz
        if not client.user:
            if self._listenbrainz_error != self.NEED_USER:
                self.log.warning("%s", self.NEED_USER)
                self._listenbrainz_error = self.NEED_USER
            self._set_state("error", track=("", ""), note="Add your ListenBrainz username in Settings")
            return
        try:
            info = client.now_playing()
        except ListenBrainzError as exc:
            msg = str(exc)
            if msg != self._listenbrainz_error:
                self.log.warning("%s", msg)
                self._listenbrainz_error = msg
            return
        self._listenbrainz_error = None
        if self._state == "error" and self._note.startswith("Add your"):
            self._set_state("idle", track=("", ""))
        self._refresh_recent()
        with self.lock:
            self._last_poll = time.time()
        if info is None:
            self._go_idle("listenbrainz reports nothing playing")
            return
        key = ListenBrainzClient.track_key(info)
        with self.lock:
            same_track = key == self._current_key and self._state == "mirroring"
            skipped = key == self._skipped_key
            volume_stale = self._applied_volume != self.volume
            volume = self.volume
        if same_track:
            if volume_stale:
                try:
                    self.bridge.set_volume(volume)
                    with self.lock:
                        self._applied_volume = volume
                except BridgeError as exc:
                    self.log.info("volume update failed: %s", exc)
            return
        if skipped:
            return
        label = f"{info['artist']} — {info['name']}"
        track = (info["name"], info["artist"])
        try:
            resolved = self.bridge.search_track(info["name"], info["artist"])
        except BridgeError as exc:
            msg = f"bridge search failed for {label}: {exc}"
            if msg != self._search_error:
                self.log.warning("%s", msg)
                self._search_error = msg
            self._fail(track)
            return
        except Exception as exc:
            msg = f"search failed for {label}: {exc}"
            if msg != self._search_error:
                self.log.warning("%s", msg)
                self._search_error = msg
            self._go_idle()
            return
        self._search_error = None
        if resolved is None:
            self._go_idle()
            with self.lock:
                self._skipped_key = key
            self.log.info("skip: no spotify match for %s", label)
            return
        duration_ms = int(resolved.get("duration_ms") or 0)
        if 0 < duration_ms < self.min_track_ms:
            self._go_idle()
            with self.lock:
                self._skipped_key = key
            self.log.info(
                "skip: %s is %ds, under the %ds floor",
                label,
                duration_ms // 1000,
                self.min_track_ms // 1000,
            )
            return
        with self.lock:
            if self._paused or self.stop_event.is_set():
                return  # user paused/quit while we were searching
            # Mark active before sending play: if the command is delivered but
            # its reply is lost or late, we still pause Spotify later.
            self._client_active = True
            volume = self.volume
            lead_in_ms = self.lead_in_ms
        try:
            self.bridge.set_volume(volume)
            with self.lock:
                self._applied_volume = volume
            played = self.bridge.play(resolved["uri"], lead_in_ms)
        except Exception as exc:
            msg = f"play failed for {label}: {exc}"
            if msg != self._play_error:
                self.log.warning("%s", msg)
                self._play_error = msg
            self._fail(track)
            return
        self._play_error = None
        with self.lock:
            self._current_key = key
            self._skipped_key = None
            paused = self._paused
        self.log.info("playing %s (match %.2f)", label, float(resolved.get("score") or 0.0))
        self._set_state("mirroring", track=track)
        if paused:
            self._wake.set()  # paused mid-play: next loop pauses Spotify at once
            return
        self._show_cover(
            self._find_cover(
                track, [str(resolved.get("image") or ""), str(played.get("image") or "")]
            )
        )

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
            self.log.warning(
                "%s — install/enable ghost-bridge.js in Spicetify, restart Spotify, "
                "then restart ghost-tray.service",
                exc,
            )
            self._set_state("error", note=self.BRIDGE_NOTE)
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
        with self.lock:
            active = self._client_active
        if active:
            self._pause_client()
            self.log.info("paused client on shutdown")
        self.bridge.close()
        self.http.close()
        self.log.info("engine stopped")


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


class GlassButton(tk.Label):
    """Image-only button using pre-rendered glass tiles (normal + hover)."""

    def __init__(
        self,
        parent: tk.Misc,
        images: tuple[tk.PhotoImage, tk.PhotoImage],
        command: Callable[[], None],
        bg: str,
        **kw: Any,
    ) -> None:
        super().__init__(parent, image=images[0], bg=bg, bd=0, cursor="hand2", **kw)
        self.images = images
        self.command = command
        self._hover = False
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<ButtonRelease-1>", self._click)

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


class StatusWindow:
    BG = glass.BG
    CARD = glass.CARD
    BORDER = "#242424"
    TEXT = "#f2f2f2"
    MUTED = "#8a8a8a"
    FAINT = "#555555"
    ENTRY_BG = "#000000"
    WIDTH = 400
    STATE_TEXT = {
        "mirroring": "MIRRORING",
        "idle": "IDLE",
        "paused": "PAUSED",
        "error": "ERROR",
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

    def _set(self, key: str, widget: tk.Widget, **options: Any) -> None:
        value = tuple(sorted(options.items()))
        if self._shown.get(key) != value:
            self._shown[key] = value
            widget.configure(**options)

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
                                       justify="left", wraplength=250)
        self.title_label.pack(anchor="w", fill="x")
        self.artist_label = self._label(text, 11, self.MUTED, anchor="w",
                                        justify="left", wraplength=250)
        self.artist_label.pack(anchor="w", fill="x")
        self.meta_label = self._label(text, 9, self.FAINT, anchor="w",
                                      justify="left", wraplength=250)
        self.meta_label.pack(anchor="w", fill="x", pady=(6, 0))

        # recent listens
        self.recent_card = self._card()
        self._label(self.recent_card, 8, self.MUTED, "bold",
                    text="RECENT ON LISTENBRAINZ").pack(anchor="w", pady=(0, 6))
        self.recent_rows: list[tuple[tk.Label, tk.Label, tk.Label]] = []
        for _ in range(5):
            row = tk.Frame(self.recent_card, bg=self.CARD)
            row.pack(fill="x", pady=2)
            when = self._label(row, 9, self.FAINT)
            when.pack(side="right")
            name = self._label(row, 10, weight="bold")
            name.pack(side="left")
            artist = self._label(row, 10, self.MUTED)
            artist.pack(side="left", padx=(8, 0))
            self.recent_rows.append((name, artist, when))
        self.recent_empty = self._label(self.recent_card, 10, self.FAINT,
                                        text="Nothing yet")

        # settings (shown in place of the recent list)
        self.settings_card = self._card()
        self._build_settings(self.settings_card)

        # controls
        bar = tk.Frame(frame, bg=self.BG)
        bar.pack(fill="x", side="bottom", pady=(16, 0))
        self.toggle_button = GlassButton(bar, self.img_pause, self._toggle, self.BG)
        self.toggle_button.pack(side="left")
        GlassButton(bar, self.img_gear, self._toggle_settings, self.BG).pack(
            side="left", padx=(10, 0))
        GlassButton(bar, self.img_power, self._quit, self.BG).pack(side="right")

        self._show_panel(settings=not self.engine.cfg.get("listenbrainz_user"))
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_settings(self, card: tk.Frame) -> None:
        cfg = self.engine.cfg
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
            value = cfg.get(key, "")
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            var = self.vars[key] = tk.StringVar(value=str(value))
            self._label(card, 10, weight="bold", text=title, anchor="w").grid(
                row=i * 2, column=0, sticky="w", pady=(10 if i else 0, 0))
            self._label(card, 8, self.FAINT, text=hint, anchor="w").grid(
                row=i * 2 + 1, column=0, sticky="w")
            tk.Entry(
                card, textvariable=var, show=show or "", width=16,
                bg=self.ENTRY_BG, fg=self.TEXT, insertbackground=self.TEXT,
                relief="flat", highlightthickness=1, highlightbackground=self.BORDER,
                highlightcolor="#9a9a9a", font=self._f(10),
            ).grid(row=i * 2, column=1, rowspan=2, sticky="e", ipady=5,
                   pady=(10 if i else 0, 0))
        bottom = tk.Frame(card, bg=self.CARD)
        bottom.grid(row=len(fields) * 2, column=0, columnspan=2, sticky="ew", pady=(16, 0))
        save = tk.Label(bottom, image=self.img_save[0], text="Save", compound="center",
                        fg=self.TEXT, bg=self.CARD, font=self._f(10, "bold"), cursor="hand2")
        save.bind("<Enter>", lambda e: save.configure(image=self.img_save[1]))
        save.bind("<Leave>", lambda e: save.configure(image=self.img_save[0]))
        save.bind("<ButtonRelease-1>", lambda e: self._save_settings())
        save.pack(side="right")
        self.settings_message = self._label(bottom, 9, self.MUTED, text="")
        self.settings_message.pack(side="left")

    def _show_panel(self, settings: bool) -> None:
        self._settings_open = settings
        if settings:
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
        # With a tray icon, closing the window only hides it; without one, it ends the app.
        if self.holder.get("can_hide"):
            self.hide()
        else:
            self._quit()

    def _save_settings(self) -> None:
        try:
            self.engine.apply_settings({k: v.get() for k, v in self.vars.items()})
        except ConfigError as exc:
            messagebox.showerror("ghost-tray settings", f"{exc}.", parent=self.root)
            return
        except Exception as exc:
            messagebox.showerror(
                "ghost-tray settings", f"Could not save settings:\n{exc}", parent=self.root
            )
            return
        self.settings_message.configure(text="Saved and applied")
        self.root.after(1200, lambda: self._show_panel(False))
        self.root.after(4000, lambda: self.settings_message.configure(text=""))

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
        self._set("title", self.title_label, text=title)
        self._set("artist", self.artist_label, text=artist)
        if snap.note and snap.note != artist:
            meta = snap.note
        elif snap.last_poll:
            meta = "Last checked " + time.strftime("%H:%M:%S", time.localtime(snap.last_poll))
        else:
            meta = ""
        self._set("meta", self.meta_label, text=meta)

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

        if not self._settings_open:
            now = time.time()
            for i, (name_l, artist_l, when_l) in enumerate(self.recent_rows):
                if i < len(snap.recent):
                    name, artist, ts = snap.recent[i]
                    vals = (name, artist, ago(ts, now))
                else:
                    vals = ("", "", "")
                self._set(f"r{i}n", name_l, text=vals[0])
                self._set(f"r{i}a", artist_l, text=vals[1])
                self._set(f"r{i}w", when_l, text=vals[2])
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
    state_lock = threading.Lock()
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
        except Exception as exc:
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
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")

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
