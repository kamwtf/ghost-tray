import time
import unittest

from helpers import app, make_engine, song, track, wait_for


class EngineTest(unittest.TestCase):
    def setup_engine(self, library=None, **config):
        library = [track()] if library is None else library
        self.engine, self.spotify, self.lb = make_engine(library, **config)
        self.addCleanup(self.engine.bridge.close)
        self.addCleanup(setattr, self.spotify, "closed", True)

    def start(self, library=None, **config):
        self.setup_engine(library, **config)
        self.lb.playing = song()
        self.engine._tick()
        self.assertEqual(self.shown()[0], "mirroring")

    def shown(self):
        snap = self.engine.snapshot()
        return snap.state, snap.name, snap.note

    def near_end(self):
        """Pretend the track has been running until just before its end."""
        play = self.engine._play
        self.engine._tick()
        play.progress_ms = play.duration_ms - 1000

    def test_mirrors_silently_and_gives_the_volume_back(self):
        self.start()
        self.assertEqual((self.spotify.playing, self.spotify.volume), (True, 0))
        self.lb.playing = None
        self.engine._tick()
        self.assertEqual((self.spotify.playing, self.spotify.volume), (False, 70))
        self.assertEqual(self.shown(), ("idle", "", ""))

    def test_volume_survives_a_crash(self):
        self.start()
        again = app.Engine(self.engine.cfg, self.engine.config_file, self.engine.log)
        self.assertEqual(again._saved_volume, 70)

    def test_a_volume_the_user_picks_meanwhile_is_kept(self):
        self.start()
        self.spotify.volume = 40
        self.engine._tick()
        self.lb.playing = None
        self.engine._tick()
        self.assertEqual(self.spotify.volume, 40)

    def test_autoplay_after_the_track_is_stopped(self):
        self.start()
        self.near_end()
        self.spotify.load("spotify:track:other", "Something Else", "Someone")
        self.engine._tick()
        self.assertFalse(self.spotify.playing)
        self.assertIn("Finished", self.shown()[2])
        self.engine._tick()  # still reported by ListenBrainz: must not replay
        self.assertFalse(self.spotify.playing)

    def test_repeat_is_mirrored_once_listenbrainz_logs_it_again(self):
        self.start()
        self.near_end()
        self.spotify.playing = False
        self.engine._tick()
        self.assertIn("Finished", self.shown()[2])
        self.engine._clock.began_wall -= 300
        self.engine._recent_raw = [song(listened_at=int(time.time()) - 20)]
        self.engine._tick()
        self.assertTrue(self.spotify.playing)
        self.assertGreaterEqual(self.spotify.position, 19_000)

    def test_steps_aside_when_the_user_picks_other_music(self):
        self.start()
        self.engine._tick()
        self.spotify.load("spotify:track:mine", "My Song", "Me")
        self.engine._tick()
        self.assertEqual((self.spotify.playing, self.spotify.volume), (True, 70))
        self.assertIn("using Spotify", self.shown()[2])

    def test_does_not_interrupt_audible_spotify(self):
        self.setup_engine()
        self.spotify.load("spotify:track:mine", "My Song", "Me")
        self.lb.playing = song()
        self.engine._tick()
        self.assertEqual((self.spotify.uri, self.spotify.volume), ("spotify:track:mine", 70))
        self.spotify.playing = False
        self.engine._tick()
        self.assertEqual(self.shown()[0], "mirroring")

    def test_music_reported_by_spotify_itself_is_left_alone(self):
        self.setup_engine()
        self.lb.playing = song(on_spotify=True)
        self.engine._tick()
        self.assertNotIn("play", self.spotify.commands)

    def test_changes_to_the_next_track(self):
        self.start([track(), track("spotify:track:2", "Ivy")])
        self.lb.playing = song("Ivy")
        self.engine._tick()
        self.assertEqual((self.spotify.uri, self.spotify.volume), ("spotify:track:2", 0))
        self.lb.playing = None
        self.engine._tick()
        self.assertEqual(self.spotify.volume, 70)

    def test_spotify_closing_is_noticed_and_recovered_from(self):
        self.start()
        self.spotify.online = False
        self.engine.bridge.CONNECTED_GRACE = 0.1
        time.sleep(0.4)
        self.engine._tick()
        state, _, note = self.shown()
        self.assertEqual(state, "error")
        self.assertIn("isn't connected", note)
        self.spotify.online, self.spotify.playing = True, False
        wait_for(self.engine.bridge.extension_connected)
        self.engine._tick()
        self.assertEqual((self.shown()[0], self.spotify.playing), ("mirroring", True))

    def test_failed_pause_is_shown_and_retried(self):
        self.start()
        self.spotify.pause_works = False
        self.engine.set_paused(True)
        wait_for(lambda: "Couldn't pause" in self.shown()[2])
        self.spotify.pause_works = True
        self.engine._tick()
        self.assertFalse(self.spotify.playing)
        self.assertEqual(self.shown()[2], "")

    def test_pause_does_not_wait_for_the_engine_thread(self):
        self.start()
        self.engine.set_paused(True)  # note: no tick
        wait_for(lambda: not self.spotify.playing, timeout=1.5)

    def test_slow_cover_does_not_block_and_a_late_one_is_dropped(self):
        self.setup_engine()
        self.engine.covers.find = lambda *a: (time.sleep(0.6), b"late")[1]
        self.engine._show_cover(b"old")
        self.lb.playing = song()
        began = time.monotonic()
        self.engine._tick()
        self.assertLess(time.monotonic() - began, 0.5)
        self.assertIsNone(self.engine.snapshot().cover)
        self.lb.playing = None
        self.engine._tick()
        time.sleep(0.8)
        self.assertIsNone(self.engine.snapshot().cover)

    def test_resume_rejoins_where_the_music_is(self):
        self.start()
        self.engine.set_paused(True)
        wait_for(lambda: not self.spotify.playing)
        self.engine._clock.began -= 60
        self.engine.set_paused(False)
        self.engine._tick()
        self.assertGreaterEqual(self.spotify.position, 60_000)

    def test_short_outage_is_ridden_out_and_a_long_one_pauses(self):
        self.start()
        self.lb.error = app.ListenBrainzError("down")
        self.engine._tick()
        self.assertTrue(self.spotify.playing)
        self.engine._lb_last_ok -= 60
        self.engine._tick()
        self.assertFalse(self.spotify.playing)
        self.assertEqual(self.shown()[0], "error")
        self.assertIs(self.engine.snapshot().listenbrainz_ok, False)

    def test_unknown_user_is_reported_at_once(self):
        self.setup_engine()
        self.lb.error = app.ListenBrainzError("404", "No such user", permanent=True)
        self.engine._tick()
        self.assertEqual(self.shown(), ("error", "", "No such user"))

    def test_no_match_and_broken_search_are_told_apart(self):
        self.setup_engine([])
        self.lb.playing = song()
        self.engine._tick()
        self.assertEqual(self.shown(), ("skipped", "Nights", "No match on Spotify"))
        self.spotify.search_works = False
        self.lb.playing = song("Ivy")
        self.engine._tick()
        self.assertEqual(self.shown()[0], "error")
        self.assertIn("setup.sh", self.shown()[2])

    def test_wrong_song_can_be_corrected_and_is_remembered(self):
        right = track("spotify:track:9", "Nights (Extended)", "Someone Else")
        self.start([track(), right])
        self.engine.choose_match("Nights", "Frank Ocean", right)
        self.engine._tick()
        self.assertEqual((self.spotify.uri, self.spotify.volume), ("spotify:track:9", 0))
        self.engine._tick()  # its different name must not look like the user's music
        self.assertEqual(self.shown()[0], "mirroring")
        again = app.Engine(self.engine.cfg, self.engine.config_file, self.engine.log)
        self.assertEqual(again.match_choice("Nights", "Frank Ocean")[1]["uri"], "spotify:track:9")
        self.engine.choose_match("Nights", "Frank Ocean", None)
        self.engine._tick()
        self.assertFalse(self.spotify.playing)
        self.assertEqual(self.shown()[0], "skipped")
        self.engine.choose_match("Nights", "Frank Ocean", None, automatic=True)
        self.engine._tick()
        self.assertEqual(self.spotify.uri, "spotify:track:1")

    def autoplay(self):
        """The song in Spotify runs out and Autoplay loads another."""
        self.engine._left.progress_ms = 299_000
        self.spotify.load("spotify:track:auto", "Autoplay", "Someone")

    def press_play_after_the_music_stopped(self):
        self.start([track(), track("spotify:track:2", "Ivy")])
        self.lb.playing = None
        self.engine._tick()
        self.spotify.playing = True
        self.engine._tick()

    def test_accidental_play_does_not_run_on(self):
        self.press_play_after_the_music_stopped()
        self.assertTrue(self.spotify.playing)  # the song itself may finish
        self.autoplay()
        self.engine._tick()
        self.assertFalse(self.spotify.playing)
        self.spotify.playing = True  # pressed again: same rule for this song
        self.engine._tick()
        self.assertTrue(self.spotify.playing)
        self.engine._left.progress_ms = 299_000
        self.spotify.load("spotify:track:auto2", "More", "Someone")
        self.engine._tick()
        self.assertFalse(self.spotify.playing)

    def test_accidental_play_is_stopped_even_if_spotify_hides_the_length(self):
        self.setup_engine()
        self.spotify.duration = 0
        self.lb.playing = song()
        self.engine._tick()
        self.lb.playing = None
        self.engine._tick()
        self.spotify.playing = True
        self.engine._tick()
        self.autoplay()
        self.engine._tick()
        self.assertFalse(self.spotify.playing)

    def test_accidental_play_does_not_block_the_next_song(self):
        self.press_play_after_the_music_stopped()
        self.lb.playing = song("Ivy")
        self.engine._tick()
        self.assertEqual((self.spotify.uri, self.spotify.volume), ("spotify:track:2", 0))
        self.lb.playing = None
        self.engine._tick()
        self.assertEqual((self.spotify.playing, self.spotify.volume), (False, 70))

    def test_music_the_user_picks_after_a_pause_is_left_alone(self):
        self.press_play_after_the_music_stopped()
        self.spotify.load("spotify:track:mine", "My Song", "Me")
        self.engine._tick()
        self.spotify.load("spotify:track:mine2", "My Next Song", "Me")
        self.engine._tick()
        self.assertTrue(self.spotify.playing)
        self.assertIsNone(self.engine._left)

    def test_picking_music_long_after_a_song_ended_is_left_alone(self):
        self.start()
        self.near_end()
        self.spotify.playing, self.spotify.position = False, 300_000
        self.engine._tick()
        self.engine._tick()
        self.spotify.load("spotify:track:mine", "My Song", "Me")
        self.engine._tick()
        self.assertTrue(self.spotify.playing)

    def test_pause_and_play_in_spotify_goes_back_to_silent(self):
        self.start()
        self.engine._tick()
        self.spotify.playing = False
        self.engine._tick()
        self.assertIn("Paused in Spotify", self.shown()[2])
        self.spotify.playing = True
        self.engine._tick()
        self.assertEqual((self.shown()[0], self.spotify.volume), ("mirroring", 0))

    def test_spotify_is_not_watched_while_mirroring_is_paused(self):
        self.start()
        self.engine.set_paused(True)
        wait_for(lambda: not self.spotify.playing)
        self.engine._tick()
        self.spotify.playing = True
        self.engine._tick()
        self.spotify.load("spotify:track:auto", "Autoplay", "Someone")
        self.engine._tick()
        self.assertTrue(self.spotify.playing)

    def test_autoplay_after_a_crossfade_is_stopped(self):
        self.start()
        self.spotify.position = 292_000
        self.engine._tick()
        self.spotify.load("spotify:track:auto", "Autoplay", "Someone")
        self.engine._tick()
        self.assertFalse(self.spotify.playing)

    def test_a_song_played_again_after_a_skipped_one_is_mirrored(self):
        self.start()
        self.lb.playing = song("Unknown Song")
        self.engine._tick()
        self.engine._clock.began -= 310
        self.lb.playing = song()
        self.engine._tick()
        self.assertEqual((self.shown()[0], self.spotify.position), ("mirroring", 2000))

    def test_a_slow_answer_at_audible_volume_is_recovered_from(self):
        self.start(volume_percent=30)
        self.engine._tick()
        command = self.engine.bridge._command

        def fail(*_args, **_kw):
            raise app.BridgeError("timed out")

        self.engine.bridge._command = fail
        self.engine._tick()
        self.engine.bridge._command = command
        self.engine._tick()
        self.assertEqual((self.shown()[0], self.spotify.volume), ("mirroring", 30))
        self.lb.playing = None
        self.engine._tick()
        self.assertEqual((self.spotify.playing, self.spotify.volume), (False, 70))

    def test_restart_after_a_crash_does_not_make_silent_music_audible(self):
        self.start()
        again = app.Engine(self.engine.cfg, self.engine.config_file, self.engine.log)
        again.bridge, again.listenbrainz = self.engine.bridge, self.lb
        self.lb.playing = None
        again._tick()
        self.assertEqual((self.spotify.playing, self.spotify.volume), (False, 70))

    def test_a_song_paused_in_spotify_stays_paused_after_an_outage(self):
        self.start()
        self.engine._tick()
        self.spotify.playing = False
        self.engine._tick()
        self.lb.error = app.ListenBrainzError("down")
        self.engine._lb_last_ok -= 60
        self.engine._tick()
        self.lb.error = None
        self.engine._tick()
        self.assertFalse(self.spotify.playing)

    def test_a_song_put_on_instead_of_an_unplayable_one_is_stopped(self):
        self.start()
        self.spotify.load("spotify:track:other", "Other", "Someone")
        self.engine._play.sent -= 13
        self.engine._tick()
        self.assertEqual((self.spotify.playing, self.spotify.volume), (False, 70))

    def test_gives_up_on_a_song_that_never_starts(self):
        self.setup_engine()
        self.lb.playing = song()
        for _ in range(12):
            self.engine._tick()
            self.spotify.playing = False
            if self.engine._play:
                self.engine._play.sent -= 13
        self.assertEqual(self.spotify.commands.count("play"), app.MAX_STARTS)
        self.assertEqual(self.shown(), ("skipped", "Nights", "Spotify can't play this song"))

    def test_absurd_numbers_are_refused_or_limited(self):
        for key in app.NUMBER_RULES:
            with self.assertRaises(app.ConfigError):
                app.validate_config({key: "1e308"}, require_user=False, strict=True)
            limited = app.validate_config({key: "1e308"}, require_user=False)
            self.assertLessEqual(limited[key], 86400)

    def test_history_and_progress(self):
        self.start()
        self.spotify.position = 60_000
        self.engine._tick()
        snap = self.engine.snapshot()
        self.assertEqual(snap.duration_ms, 300_000)
        self.assertAlmostEqual(snap.position_ms, 60_000, delta=1500)
        self.lb.playing = song("Unknown Song")
        self.engine._tick()
        snap = self.engine.snapshot()
        self.assertEqual([(h.name, h.outcome) for h in snap.history],
                         [("Unknown Song", "No match"), ("Nights", "Mirrored")])
        self.assertEqual(snap.duration_ms, 0)

    def test_quit_pauses_and_restores(self):
        self.start()
        self.engine.request_stop()
        self.engine._shutdown()
        self.assertEqual((self.spotify.playing, self.spotify.volume), (False, 70))

    def test_run_loop_end_to_end(self):
        self.setup_engine(poll_interval=1)
        import threading
        self.lb.playing = song()
        thread = threading.Thread(target=self.engine.run, daemon=True)
        thread.start()
        wait_for(lambda: self.spotify.playing)
        self.engine.request_stop()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(self.spotify.playing)


if __name__ == "__main__":
    unittest.main()
