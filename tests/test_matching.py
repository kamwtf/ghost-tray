import tempfile
import unittest
from pathlib import Path

from helpers import LOG, app
from ghost_tray import window
from ghost_tray.matching import MATCH_THRESHOLD, match_score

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
