import tempfile
import unittest
from pathlib import Path

from helpers import LOG, app
from ghost_tray import window
from ghost_tray.matching import MATCH_THRESHOLD, match_score, rank, search_queries

SAME = [
    ("Nights", "Frank Ocean", "Nights", "Frank Ocean"),
    ("Yesterday", "The Beatles", "Yesterday - Remastered 2009", "The Beatles"),
    ("Yesterday", "Beatles", "Yesterday", "The Beatles"),
    ("Halo", "Beyoncé", "Halo", "Beyonce"),
    ("Crazy in Love (feat. JAY-Z)", "Beyoncé", "Crazy In Love", "Beyoncé, JAY-Z"),
    ("Creep (Live)", "Radiohead", "Creep - Live at Glastonbury", "Radiohead"),
    ("Live Forever", "Oasis", "Live Forever - Remastered", "Oasis"),
    ("Don’t Stop", "Fleetwood Mac", "Don't Stop", "Fleetwood Mac"),
    ("Butter", "방탄소년단", "Butter", "BTS"),
    ("???", "X", "???", "X"),
    ("夜に駆ける", "YOASOBI", "夜に駆ける", "YOASOBI"),
    ("Another Brick in the Wall, Pt. 2", "Pink Floyd", "Another Brick in the Wall, Part II", "Pink Floyd"),
    ("Losing My Religion", "R.E.M.", "Losing My Religion", "REM"),
    ("Rock & Roll", "Led Zeppelin", "Rock and Roll - Remaster", "Led Zeppelin"),
    ("Let It Go", "Idina Menzel", 'Let It Go - From "Frozen"/Soundtrack Version', "Idina Menzel"),
    ("Heroes", "David Bowie", '"Heroes" - 2017 Remaster', "David Bowie"),
    ("Song (Radio Edit) [2019 Remaster]", "X", "Song", "X"),
    ("Señorita", "Shawn Mendes & Camila Cabello", "Señorita", "Shawn Mendes, Camila Cabello"),
]
DIFFERENT = [
    ("Hello", "Adele", "Someone Like You", "Adele"),
    ("Yesterday", "The Beatles", "Let It Be", "The Beatles"),
    ("Nights", "Frank Ocean", "Pink + White", "Frank Ocean"),
    ("Creep", "Radiohead", "Creep - Live", "Radiohead"),
    ("Creep", "Radiohead", "Creep", "Scala & Kolacny Brothers"),
    ("Creep", "Radiohead", "Creep (Karaoke Version)", "Radiohead"),
    ("Another Brick in the Wall, Pt. 1", "Pink Floyd", "Another Brick in the Wall, Pt. 2", "Pink Floyd"),
    ("Love Story", "Taylor Swift", "Love Story (Taylor's Version)", "Taylor Swift"),
    ("???", "X", "!!!", "X"),
    ("Bad Guy", "Billie Eilish", "bad guy (Slowed + Reverb)", "Billie Eilish"),
    ("Song", "X", "Song - Extended Mix", "X"),
    ("Song", "X", "Song (Acapella)", "X"),
    ("Song", "X", "Song - Demo", "X"),
    ("Song", "X", "Song (Instrumental)", "X"),
    ("Song", "X", "Song (Interlude)", "X"),
    ("Part I", "X", "Part II", "X"),
]


class MatchingTest(unittest.TestCase):
    def test_same_recording(self):
        for case in SAME:
            with self.subTest(case=case):
                self.assertGreaterEqual(match_score(*case), MATCH_THRESHOLD)

    def test_different_recording(self):
        for case in DIFFERENT:
            with self.subTest(case=case):
                self.assertLess(match_score(*case), MATCH_THRESHOLD)


class RankingTest(unittest.TestCase):
    def test_length_and_album_pick_the_right_copy(self):
        items = [
            {"uri": "spotify:track:k", "name": "Creep", "artist": "Radiohead",
             "duration_ms": 238_000, "album": "Karaoke Hits of the 90s"},
            {"uri": "spotify:track:a", "name": "Creep", "artist": "Radiohead",
             "duration_ms": 238_000, "album": "Pablo Honey"},
            {"uri": "spotify:track:e", "name": "Creep", "artist": "Radiohead",
             "duration_ms": 340_000, "album": "Pablo Honey (Deluxe)"},
        ]
        ranked = rank("Creep", "Radiohead", items, 238_500, "Pablo Honey")
        self.assertEqual([item["uri"][-1] for _, item in ranked], ["a", "k", "e"])

    def test_greyed_out_tracks_lose(self):
        items = [
            {"uri": "spotify:track:1", "name": "Nights", "artist": "Frank Ocean", "playable": False},
            {"uri": "spotify:track:2", "name": "Nights", "artist": "Frank Ocean"},
        ]
        self.assertEqual(rank("Nights", "Frank Ocean", items)[0][1]["uri"], "spotify:track:2")

    def test_broader_searches_are_tried_until_one_matches(self):
        bridge = app.BridgeClient("http://127.0.0.1:9100", LOG)
        asked = []
        good = {"uri": "spotify:track:1", "name": "Crazy In Love", "artist": "Beyoncé, JAY-Z"}

        def fake(query):
            asked.append(query)
            return [good] if len(asked) == 2 else []

        bridge._search = fake
        found = bridge.search_track("Crazy in Love (feat. JAY-Z) - Remastered", "Beyoncé feat. JAY-Z")
        self.assertEqual(found["uri"], "spotify:track:1")
        self.assertEqual(asked, search_queries(
            "Crazy in Love (feat. JAY-Z) - Remastered", "Beyoncé feat. JAY-Z")[:2])
        # The same song again is answered from memory.
        bridge.search_track("Crazy in Love (feat. JAY-Z) - Remastered", "Beyoncé feat. JAY-Z")
        self.assertEqual(len(asked), 2)


class SmallThingsTest(unittest.TestCase):
    def test_deezer_errors_are_not_remembered_as_no_cover(self):
        class Quota:
            status_code = 200

            def json(self):
                return {"error": {"message": "Quota limit exceeded"}}

        covers = app.CoverLoader(LOG, lambda *a: None)
        covers.http.get = lambda *a, **k: Quota()
        self.assertEqual(covers._deezer_cover_url("a", "b"), "")
        self.assertEqual(covers._deezer_cache, {})

    def test_volume_is_clamped_in_the_file_but_refused_in_the_window(self):
        raw = {"listenbrainz_user": "x", "volume_percent": 500}
        self.assertEqual(app.validate_config(raw, require_user=True)["volume_percent"], 100)
        with self.assertRaises(app.ConfigError):
            app.validate_config(raw, require_user=True, strict=True)

    def test_text_fits(self):
        self.assertEqual(window.ellipsize("abcdef", len, 4), "abc…")
        self.assertEqual(window.wrap_ellipsize("aa bb cc dd ee", len, 5, 2), "aa bb\ncc d…")


if __name__ == "__main__":
    unittest.main()
