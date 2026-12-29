"""Copy listens that Spotify doesn't have to a second ("alt") Last.fm account.

Spotify scrobbles what it plays to your main account by itself. Songs that
ghost-tray could not find on Spotify never reach it, so this sends them to
another account instead. It works from ListenBrainz's finished listens rather
than from what is playing now: your music app's scrobbler has already decided
those count, and each has a fixed timestamp, so nothing is sent twice even
across restarts.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

import requests

API = "https://ws.audioscrobbler.com/2.0/"
AUTH_URL = "https://www.last.fm/api/auth/"
BATCH = 50  # Last.fm takes at most 50 scrobbles per request
MAX_AGE = 13 * 86400  # Last.fm refuses scrobbles older than 14 days
MAX_PENDING = 1000
CHECK_EVERY = 30.0  # seconds between looks at ListenBrainz

# Last.fm error codes that waiting will not fix.
PERMANENT = {4, 9, 10, 13, 14, 26}


class LastfmError(RuntimeError):
    def __init__(self, message: str, code: int = 0, permanent: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.permanent = permanent


class LastfmClient:
    def __init__(
        self, api_key: str, secret: str, session_key: str = "",
        http: requests.Session | None = None,
    ) -> None:
        self.api_key = api_key
        self.secret = secret
        self.session_key = session_key
        self.http = http or requests.Session()

    def sign(self, params: dict[str, str]) -> str:
        text = "".join(k + params[k] for k in sorted(params) if k not in ("format", "callback"))
        return hashlib.md5((text + self.secret).encode("utf-8")).hexdigest()

    def call(self, method: str, params: dict[str, Any] | None = None, *, post: bool = True,
             session: bool = True) -> dict[str, Any]:
        data = {k: str(v) for k, v in (params or {}).items() if v not in (None, "")}
        data["method"] = method
        data["api_key"] = self.api_key
        if session:
            data["sk"] = self.session_key
        data["api_sig"] = self.sign(data)
        data["format"] = "json"
        try:
            if post:
                resp = self.http.post(API, data=data, timeout=(4, 12))
            else:
                resp = self.http.get(API, params=data, timeout=(4, 12))
        except requests.RequestException as exc:
            raise LastfmError(f"last.fm unreachable: {exc}") from exc
        try:
            body = resp.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and "error" in body:
            try:
                code = int(body["error"])
            except (TypeError, ValueError):
                code = 0
            raise LastfmError(
                f"last.fm error {code}: {body.get('message') or 'unknown'}",
                code, permanent=code in PERMANENT,
            )
        if resp.status_code != 200 or not isinstance(body, dict):
            raise LastfmError(f"last.fm HTTP {resp.status_code}")
        return body

    # ------------------------------------------------------------- login
    def get_token(self) -> str:
        body = self.call("auth.getToken", post=False, session=False)
        token = str(body.get("token") or "")
        if not token:
            raise LastfmError("last.fm gave no token")
        return token

    def auth_url(self, token: str) -> str:
        return f"{AUTH_URL}?api_key={requests.utils.quote(self.api_key)}&token={requests.utils.quote(token)}"

    def get_session(self, token: str) -> tuple[str, str]:
        """(session key, user name) once the user has allowed access."""
        body = self.call("auth.getSession", {"token": token}, post=False, session=False)
        sess = body.get("session") if isinstance(body.get("session"), dict) else {}
        key = str(sess.get("key") or "")
        if not key:
            raise LastfmError("last.fm gave no session key")
        return key, str(sess.get("name") or "")

    # ------------------------------------------------------------- scrobbling
    def now_playing(self, name: str, artist: str, album: str = "", duration_ms: int = 0) -> None:
        params: dict[str, Any] = {"track": name, "artist": artist, "album": album}
        if duration_ms > 0:
            params["duration"] = duration_ms // 1000
        self.call("track.updateNowPlaying", params)

    def scrobble(self, listens: list[dict[str, Any]]) -> int:
        """Send up to 50 listens. Returns how many Last.fm accepted."""
        params: dict[str, Any] = {}
        for i, item in enumerate(listens[:BATCH]):
            params[f"track[{i}]"] = item["name"]
            params[f"artist[{i}]"] = item["artist"]
            params[f"timestamp[{i}]"] = int(item["listened_at"])
            if item.get("album"):
                params[f"album[{i}]"] = item["album"]
            if int(item.get("duration_ms") or 0) > 0:
                params[f"duration[{i}]"] = int(item["duration_ms"]) // 1000
        body = self.call("track.scrobble", params)
        attr = (body.get("scrobbles") or {}).get("@attr") or {}
        try:
            return int(attr.get("accepted") or 0)
        except (TypeError, ValueError):
            return 0


def listen_key(item: dict[str, Any]) -> str:
    return f"{int(item['listened_at'])}|{item['artist'].casefold()}|{item['name'].casefold()}"


class AltScrobbler:
    """Runs on its own thread so Last.fm can never slow the music down.

    `fetch(min_ts)` returns ListenBrainz listens after min_ts; `on_spotify(listen)`
    says whether Spotify has the song (True/False), or None when it can't tell
    yet (Spotify closed) — those wait and are asked about again later.
    """

    def __init__(
        self,
        client: LastfmClient,
        state_file: Path,
        log: logging.Logger,
        fetch: Callable[[int], list[dict[str, Any]]],
        on_spotify: Callable[[dict[str, Any]], bool | None],
        previous: "AltScrobbler | None" = None,
    ) -> None:
        self.client = client
        self.previous = previous  # stopped one that may still be finishing
        self.state_file = state_file
        self.log = log
        self.fetch = fetch
        self.on_spotify = on_spotify
        self.stop_event = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._now: dict[str, Any] | None = None
        self._now_sent: str = ""
        self._thread: threading.Thread | None = None
        self.problem = ""  # last error worth showing; "" when fine
        self.sent_total = 0
        self.last_ts, self.pending, self.done = self._load()

    # ------------------------------------------------------------- state file
    def _load(self) -> tuple[int, list[dict[str, Any]], list[str]]:
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        if not isinstance(raw, dict):
            # First run: start from now rather than copying old history.
            return int(time.time()), [], []
        try:
            last_ts = int(raw.get("last_ts") or 0)
        except (TypeError, ValueError):
            last_ts = int(time.time())
        pending = [
            p for p in raw.get("pending") or []
            if isinstance(p, dict) and p.get("name") and p.get("artist")
            and isinstance(p.get("listened_at"), int)
        ]
        done = [str(d) for d in raw.get("done") or []][-500:]
        return last_ts, pending[-MAX_PENDING:], done

    def _save(self) -> None:
        data = {"last_ts": self.last_ts, "pending": self.pending, "done": self.done[-500:]}
        tmp = self.state_file.with_name(self.state_file.name + ".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            tmp.replace(self.state_file)
        except OSError as exc:
            self.log.warning("alt scrobbles: could not save %s: %s", self.state_file, exc)

    # ------------------------------------------------------------- thread
    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="lastfm-alt", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def playing_elsewhere(self, track: dict[str, Any] | None) -> None:
        """Show this song (not on Spotify) as now playing on the alt account,
        or clear that with None."""
        with self._lock:
            self._now = dict(track) if track else None
        self._wake.set()

    def _run(self) -> None:
        previous, self.previous = self.previous, None
        if previous is not None and previous._thread is not None:
            # Let it finish and save first, then pick up where it left off.
            previous._thread.join(timeout=60)
            self.last_ts, self.pending, self.done = self._load()
        backoff = CHECK_EVERY
        while not self.stop_event.is_set():
            try:
                self.step()
                backoff = CHECK_EVERY
            except LastfmError as exc:
                self.problem = str(exc)
                if exc.permanent:
                    self.log.error(
                        "alt scrobbles stopped: %s — press Connect in Settings → Last.fm alt account", exc)
                    return
                self.log.info("alt scrobbles: %s; trying again later", exc)
                backoff = min(600.0, backoff * 2)
            except Exception as exc:  # never take the app down
                if self.problem != str(exc):  # once per distinct problem
                    self.log.warning("alt scrobbles: %s; trying again later", exc)
                self.problem = str(exc)
                backoff = min(600.0, backoff * 2)
            self._wake.wait(backoff)
            self._wake.clear()

    def step(self) -> None:
        """One round: send now-playing, collect new listens, decide, scrobble."""
        with self._lock:
            now = self._now
        now_id = f"{now['artist']}|{now['name']}" if now else ""
        if now and now_id != self._now_sent:
            self.client.now_playing(now["name"], now["artist"], str(now.get("album") or ""),
                                    int(now.get("duration_ms") or 0))
            self._now_sent = now_id
        elif not now:
            self._now_sent = ""
        self._collect()
        self._submit()

    def _collect(self) -> None:
        known = set(self.done) | {listen_key(p) for p in self.pending}
        newest = self.last_ts
        for _ in range(20):  # pages of up to 100 listens
            batch = self.fetch(newest)
            fresh = [b for b in batch if int(b.get("listened_at") or 0) > newest]
            if not fresh:
                break
            for item in fresh:
                key = listen_key(item)
                if key in known or item.get("on_spotify"):
                    continue  # already handled, or played on Spotify itself
                known.add(key)
                self.pending.append({
                    "name": item["name"], "artist": item["artist"],
                    "album": str(item.get("album") or ""),
                    "duration_ms": int(item.get("duration_ms") or 0),
                    "listened_at": int(item["listened_at"]),
                    "status": None,
                })
            newest = max(newest, max(int(b["listened_at"]) for b in fresh))
            if len(batch) < 100:
                break
        if newest != self.last_ts:
            self.last_ts = newest
        cutoff = time.time() - MAX_AGE
        self.pending = sorted(
            (p for p in self.pending if p["listened_at"] > cutoff),
            key=lambda p: p["listened_at"],
        )[-MAX_PENDING:]
        for item in self.pending:
            if item.get("status") is None:
                found = self.on_spotify(item)
                if found is not None:
                    item["status"] = "spotify" if found else "elsewhere"
        self._save()

    def _submit(self) -> None:
        ready = [p for p in self.pending if p.get("status") == "elsewhere"]
        while ready:
            batch = ready[:BATCH]
            accepted = self.client.scrobble(batch)
            sent = {listen_key(p) for p in batch}
            self.done.extend(sent)
            self.pending = [p for p in self.pending if listen_key(p) not in sent]
            self.sent_total += accepted
            for p in batch:
                self.log.info("alt scrobble: %s — %s", p["artist"], p["name"])
            if accepted < len(batch):
                self.log.info("last.fm ignored %d of %d alt scrobbles", len(batch) - accepted, len(batch))
            ready = ready[BATCH:]
            self._save()
        # Songs Spotify has need nothing; drop them.
        before = len(self.pending)
        self.pending = [p for p in self.pending if p.get("status") != "spotify"]
        if len(self.pending) != before:
            self._save()
        self.problem = ""


def login(config_file: Path, ask: Callable[[str], str] = input,
          ask_secret: Callable[[str], str] | None = None,
          show: Callable[[str], None] = print,
          http: requests.Session | None = None,
          open_url: Callable[[str], Any] | None = None) -> int:
    """`python -m ghost_tray lastfm-login`: connect the alt account."""
    import getpass
    import webbrowser

    ask_secret = ask_secret or getpass.getpass
    try:
        cfg = json.loads(config_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        show(f"cannot read {config_file}: {exc}")
        return 2
    if not isinstance(cfg, dict):
        show(f"{config_file}: top-level JSON must be an object")
        return 2
    show("Connect a Last.fm account to receive songs that aren't on Spotify.")
    show("Get an API key and shared secret at https://www.last.fm/api/account/create")
    api_key = str(cfg.get("lastfm_alt_api_key") or "").strip()
    secret = str(cfg.get("lastfm_alt_api_secret") or "").strip()
    if not api_key:
        api_key = ask("Last.fm API key: ").strip()
    if not secret:
        secret = ask_secret("Last.fm shared secret (not shown): ").strip()
    if not api_key or not secret:
        show("An API key and shared secret are both needed.")
        return 1
    client = LastfmClient(api_key, secret, http=http)
    try:
        token = client.get_token()
        url = client.auth_url(token)
        show("")
        show("Log in to Last.fm as your ALT account in the browser, then allow access:")
        show(f"  {url}")
        try:
            (open_url or webbrowser.open)(url)
        except Exception:
            pass
        ask("Press Enter once you have clicked “Yes, allow access”… ")
        session_key, user = client.get_session(token)
    except LastfmError as exc:
        show(f"Last.fm said no: {exc}")
        return 1
    cfg.update({
        "lastfm_alt_enabled": True,
        "lastfm_alt_api_key": api_key,
        "lastfm_alt_api_secret": secret,
        "lastfm_alt_session_key": session_key,
        "lastfm_alt_user": user,
    })
    tmp = config_file.with_name(config_file.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(cfg, indent=2) + "\n")
    tmp.replace(config_file)
    show(f"Connected Last.fm account “{user}”. Songs Spotify doesn't have will be scrobbled there.")
    show("Restart ghost-tray to start: systemctl --user restart ghost-tray.service")
    return 0
