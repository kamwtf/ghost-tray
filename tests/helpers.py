"""A fake ListenBrainz and a fake Spotify that talks to the real HTTP bridge."""
import logging
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "linux-mint"))
from ghost_tray import app  # noqa: E402

LOG = logging.getLogger("ghost-tray-test")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False
TOKEN = "test-token"


class FakeSpotify:
    """Plays the extension's part: long-polls the bridge and runs commands."""

    def __init__(self, port, library):
        self.base = f"http://127.0.0.1:{port}"
        self.library = library
        self.uri, self.name, self.artist = "", "", ""
        self.playing, self.volume, self.position, self.duration = False, 70, 0, 300_000
        self.pause_works = self.search_works = self.online = True
        self.commands = []
        self.closed = False
        self.http = requests.Session()
        threading.Thread(target=self._run, daemon=True).start()

    def load(self, uri, name="", artist="", playing=True):
        self.uri, self.name, self.artist, self.playing = uri, name, artist, playing

    def _run(self):
        while not self.closed:
            if not self.online:
                time.sleep(0.02)
                continue
            try:
                url = f"{self.base}/poll?wait=0.2&token={TOKEN}"
                cmd = self.http.get(url, timeout=5).json()
                if cmd.get("id"):
                    reply = {"ok": True, "data": {}, **self._handle(cmd["cmd"], cmd["params"])}
                    reply["id"] = cmd["id"]
                    self.http.post(f"{self.base}/reply?token={TOKEN}", json=reply, timeout=5)
            except (requests.RequestException, ValueError):
                time.sleep(0.02)

    def _handle(self, name, params):
        self.commands.append(name)
        if name == "state":
            return {"data": {
                "playing": self.playing, "uri": self.uri, "name": self.name,
                "artist": self.artist, "progress": self.position,
                "duration": self.duration, "volume": self.volume,
            }}
        if name == "search":
            if not self.search_works:
                return {"ok": False, "error": "PersistedQueryNotFound"}
            return {"data": {"items": self.library}}
        if name == "play":
            item = next(i for i in self.library if i["uri"] == params["uri"])
            self.load(item["uri"], item["name"], item["artist"])
            self.position = params["position_ms"]
        if name == "pause":
            if not self.pause_works:
                return {"ok": False, "error": "Spotify kept playing"}
            self.playing = False
        if name == "volume":
            self.volume = params["percent"]
        return {}


class FakeListenBrainz:
    user = "someone"

    def __init__(self):
        self.playing, self.error, self.history = None, None, []

    def now_playing(self):
        if self.error:
            raise self.error
        return self.playing

    def recent(self, count=5):
        return self.history


def song(name="Nights", artist="Frank Ocean", **extra):
    return {"name": name, "artist": artist, "duration_ms": 0, "on_spotify": False, **extra}


def track(uri="spotify:track:1", name="Nights", artist="Frank Ocean", duration_ms=300_000):
    return {"uri": uri, "name": name, "artist": artist, "duration_ms": duration_ms}


def make_engine(library, **config):
    folder = Path(tempfile.mkdtemp(prefix="ghost-tray-test-"))
    cfg = app.validate_config(
        {"listenbrainz_user": "someone", "bridge_token": TOKEN, **config}, require_user=True
    )
    engine = app.Engine(cfg, folder / "config.json", LOG)
    engine.bridge.port = 0  # any free port
    engine.bridge.start()
    engine.listenbrainz = FakeListenBrainz()
    engine.covers.find = lambda *a: None
    spotify = FakeSpotify(engine.bridge._server.server_address[1], library)
    wait_for(engine.bridge.extension_connected)
    return engine, spotify, engine.listenbrainz


def wait_for(check, timeout=5.0):
    end = time.monotonic() + timeout
    while not check():
        if time.monotonic() > end:
            raise AssertionError("timed out waiting")
        time.sleep(0.01)
