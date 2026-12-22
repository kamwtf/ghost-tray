import tkinter as tk
import unittest

from helpers import LOG, app, make_engine, song, track, wait_for
from ghost_tray import window

LONG = 'Symphony No. 9 in D Minor, Op. 125 "Choral": IV. Finale. Presto - Allegro assai'

try:
    tk.Tk().destroy()
    DISPLAY = True
except tk.TclError:
    DISPLAY = False


@unittest.skipUnless(DISPLAY, "needs a display (try xvfb-run)")
class WindowTest(unittest.TestCase):
    def setUp(self):
        self.engine, self.spotify, self.lb = make_engine([track()])
        self.engine.check_account = lambda user, token: "No such user" if user == "typo" else None
        self.open()
        self.addCleanup(self.engine.bridge.close)
        self.addCleanup(setattr, self.spotify, "closed", True)

    def open(self):
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)
        self.window = window.StatusWindow(self.root, self.engine, LOG, {})

    def pump(self, check=lambda: True):
        def step():
            self.window.run_jobs()
            self.window.refresh_now()
            self.root.update()
            return check()
        wait_for(step)

    def panel(self):
        self.pump()
        return self.window._shown["panel"]

    def play(self, name="Nights"):
        self.lb.playing = song(name)
        self.engine._tick()

    def test_home_shows_the_song_and_its_progress(self):
        self.play()
        self.assertEqual(self.panel(), "main")
        self.assertEqual(self.window.title_label.cget("text"), "Nights")
        self.assertEqual(self.window.length.cget("text"), "5:00")
        self.assertEqual(self.window.state_label.cget("text"), "Mirroring silently")

    def test_home_becomes_the_signal_path_when_something_breaks(self):
        self.play()
        self.lb.error = app.ListenBrainzError("404", "No such user", permanent=True)
        self.engine._tick()
        self.assertEqual(self.panel(), "status")
        self.lb.error = None
        self.engine._tick()
        self.assertEqual(self.panel(), "main")

    def test_width_never_changes(self):
        self.play()
        widths = set()
        for state in ("mirroring", "skipped", "error"):
            self.engine._set_state(state, track=(LONG, LONG), note=LONG)
            self.engine._record((LONG, LONG), "You used Spotify", False)
            for view in ("home", "status", "history", "match", "settings", "mini"):
                self.window.show_view(view)
                self.pump()
                self.root.update()
                widths.add(self.root.winfo_reqwidth())
        self.assertEqual(widths, {self.window.WIDTH + 36})

    def test_first_run(self):
        self.engine.cfg["listenbrainz_user"] = ""
        self.open()
        self.assertEqual(self.panel(), "welcome")
        self.window._welcome_next()
        self.assertIn("required", self.window.welcome_message.cget("text"))
        self.window.welcome_name.set("typo")
        self.window._welcome_next()
        self.pump(lambda: "No such user" in self.window.welcome_message.cget("text"))
        self.assertEqual(self.engine.cfg["listenbrainz_user"], "")
        self.window.welcome_name.set("me")
        self.window._welcome_next()
        self.pump(lambda: self.window.welcome_spotify.winfo_ismapped())
        self.assertEqual(self.engine.cfg["listenbrainz_user"], "me")

    def test_settings_refuse_mistakes_and_save(self):
        self.window.show_view("settings")
        self.window.vars["volume_percent"].set("500")
        self.window._save_settings()
        self.assertIn("0 to 100", self.window.settings_message.cget("text").replace("\n", " "))
        self.window.vars["volume_percent"].set("30")
        self.window._save_settings()
        self.assertEqual(self.engine.cfg["volume_percent"], 30)

    def test_picking_the_right_song(self):
        self.play()
        self.window._open_match()
        self.pump(lambda: len(self.window.choices) == 1)
        self.window.choices[0][0].command()
        self.assertEqual(self.window.view, "home")
        self.assertEqual(self.engine.match_choice("Nights", "Frank Ocean")[1]["uri"], "spotify:track:1")

    def test_buttons_work_from_the_keyboard(self):
        self.play()
        self.pump()
        self.window.toggle_button.focus_force()
        self.root.update()
        self.window.toggle_button.event_generate("<space>")
        self.pump(lambda: self.engine.paused)
        self.assertEqual(self.window.toggle_button.cget("text"), "Resume mirroring")

    def test_history_lists_what_happened(self):
        self.play()
        self.play("Unknown")
        self.window.show_view("history")
        self.pump()
        self.assertEqual([r[2].cget("text") for r in self.window.rows[:2]], ["No match", "Mirrored"])


if __name__ == "__main__":
    unittest.main()
