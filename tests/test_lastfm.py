import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path

from helpers import LOG, app, make_engine, song, track
from ghost_tray import lastfm


class FakeResponse:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


class FakeLastfm:
    """Stands in for requests.Session against ws.audioscrobbler.com."""

    def __init__(self):
        self.calls = []
        self.fail = None  # an error body to answer with

    def _answer(self, data):
        if self.fail:
            return FakeResponse(self.fail)
        self.calls.append(dict(data))
        method = data["method"]
        if method == "auth.getToken":
            return FakeResponse({"token": "tok"})
        if method == "auth.getSession":
            return FakeResponse({"session": {"key": "sess", "name": "alt-me"}})
        if method == "track.scrobble":
            n = sum(1 for k in data if k.startswith("track["))
            return FakeResponse({"scrobbles": {"@attr": {"accepted": n, "ignored": 0}}})
        return FakeResponse({"nowplaying": {}})

    def post(self, url, data=None, timeout=None):
        return self._answer(data)

    def get(self, url, params=None, timeout=None):
        return self._answer(params)

    def scrobbled(self):
        out = []
        for c in self.calls:
            if c["method"] == "track.scrobble":
                i = 0
                while f"track[{i}]" in c:
                    out.append((c[f"artist[{i}]"], c[f"track[{i}]"], c[f"timestamp[{i}]"]))
                    i += 1
        return out


def listen(name, artist="Someone", at=None, on_spotify=False):
    return {"name": name, "artist": artist, "album": "", "duration_ms": 200_000,
            "listened_at": at if at is not None else int(time.time()), "on_spotify": on_spotify}


class SignatureTest(unittest.TestCase):
    def test_signature_follows_last_fm_rules(self):
        client = lastfm.LastfmClient("key", "secret")
        params = {"method": "auth.getSession", "api_key": "key", "token": "t", "format": "json"}
        expected = hashlib.md5(b"api_keykeymethodauth.getSessiontokentsecret").hexdigest()
        self.assertEqual(client.sign(params), expected)

    def test_bad_session_is_permanent(self):
        http = FakeLastfm()
        http.fail = {"error": 9, "message": "Invalid session key"}
        client = lastfm.LastfmClient("k", "s", "x", http)
        with self.assertRaises(lastfm.LastfmError) as caught:
            client.now_playing("a", "b")
        self.assertTrue(caught.exception.permanent)


class AltScrobblerTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="ghost-tray-lastfm-"))
        self.http = FakeLastfm()
        self.history = []
        self.spotify = {}  # name -> True/False/None

    def make(self):
        return lastfm.AltScrobbler(
            lastfm.LastfmClient("k", "s", "sess", self.http),
            self.folder / "alt-scrobbles.json", LOG,
            lambda min_ts: [h for h in self.history if h["listened_at"] > min_ts],
            lambda item: self.spotify.get(item["name"], False),
        )

    def test_only_new_listens_missing_from_spotify_are_sent(self):
        self.history = [listen("Old", at=int(time.time()) - 3600)]
        alt = self.make()
        alt.step()
        self.assertEqual(self.http.scrobbled(), [])  # history before the first run
        now = int(time.time())
        self.history += [
            listen("Bandcamp Only", at=now + 1),
            listen("On Spotify", at=now + 2),
            listen("Played On Spotify", at=now + 3, on_spotify=True),
        ]
        self.spotify = {"On Spotify": True}
        alt.step()
        self.assertEqual(self.http.scrobbled(), [("Someone", "Bandcamp Only", str(now + 1))])
        alt.step()
        self.assertEqual(len(self.http.scrobbled()), 1)  # never twice

    def test_unknown_songs_wait_for_spotify(self):
        alt = self.make()
        self.history = [listen("Unsure", at=int(time.time()) + 1)]
        self.spotify = {"Unsure": None}
        alt.step()
        self.assertEqual(self.http.scrobbled(), [])
        self.spotify = {"Unsure": False}
        alt.step()
        self.assertEqual([s[1] for s in self.http.scrobbled()], ["Unsure"])

    def test_a_failed_send_is_retried_after_a_restart(self):
        alt = self.make()
        self.history = [listen("Rare", at=int(time.time()) + 1)]
        self.http.fail = {"error": 16, "message": "temporarily unavailable"}
        with self.assertRaises(lastfm.LastfmError):
            alt.step()
        self.http.fail = None
        again = self.make()  # e.g. the app restarted meanwhile
        again.step()
        self.assertEqual([s[1] for s in self.http.scrobbled()], ["Rare"])
        self.make().step()
        self.assertEqual(len(self.http.scrobbled()), 1)

    def test_now_playing_is_sent_once_per_song(self):
        alt = self.make()
        alt.playing_elsewhere(listen("Rare"))
        alt.step()
        alt.step()
        methods = [c["method"] for c in self.http.calls]
        self.assertEqual(methods.count("track.updateNowPlaying"), 1)

    def test_login_saves_the_session(self):
        cfg = self.folder / "config.json"
        cfg.write_text(json.dumps({"listenbrainz_user": "me"}))
        answers = iter(["the-key", ""])
        code = lastfm.login(cfg, ask=lambda _: next(answers), ask_secret=lambda _: "the-secret",
                            show=lambda _: None, http=self.http, open_url=lambda _: None)
        self.assertEqual(code, 0)
        saved = json.loads(cfg.read_text())
        self.assertEqual(saved["lastfm_alt_session_key"], "sess")
        self.assertEqual(saved["lastfm_alt_user"], "alt-me")
        self.assertTrue(saved["lastfm_alt_enabled"])
        self.assertEqual(saved["listenbrainz_user"], "me")
        self.assertEqual(cfg.stat().st_mode & 0o777, 0o600)


class EngineSpotifyCheckTest(unittest.TestCase):
    def test_the_engine_answers_from_what_it_saw(self):
        engine, spotify, lb = make_engine([track()])
        self.addCleanup(engine.bridge.close)
        self.addCleanup(setattr, spotify, "closed", True)
        self.assertTrue(engine.spotify_has(song()))  # found by searching
        self.assertFalse(engine.spotify_has(song("Not There", "Nobody")))
        spotify.online = False
        self.assertFalse(engine.spotify_has(song("Not There", "Nobody")))  # remembered

    def test_config_keys_survive_validation(self):
        cfg = app.validate_config(
            {"listenbrainz_user": "x", "lastfm_alt_enabled": "yes", "lastfm_alt_api_key": " k "},
            require_user=True)
        self.assertIs(cfg["lastfm_alt_enabled"], True)
        self.assertEqual(cfg["lastfm_alt_api_key"], "k")


if __name__ == "__main__":
    unittest.main()
