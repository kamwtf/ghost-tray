# ghost-tray — plain English guide (EndeavourOS / Arch)

ghost-tray watches what you are listening to on **ListenBrainz** and makes your
**Spotify desktop app** silently play the same track. Spotify really streams it
(volume 0), so your Spotify listening history stays realistic. When your other
music app stops, Spotify pauses.

It works on **free Spotify accounts** and needs **no Spotify login/token**. It
talks to a small Spicetify extension (`ghost-bridge.js`) running inside Spotify,
which controls playback with `Spicetify.Player` and does track search through
Spotify's own logged-in client session.

---

## 1. What you need first

- EndeavourOS or another Arch-based system (pacman) with a normal desktop login.
- Spotify desktop app installed and logged in (Free or Premium both work). Setup
  installs the AUR `spotify` package with `yay` or `paru`; remove any Flatpak
  Spotify to avoid two clients.
- Your other music app sending "playing now" updates to **ListenBrainz**
  (https://listenbrainz.org). You only need your ListenBrainz **username**.
  A ListenBrainz user token is optional.
- Internet access during install (pacman, AUR, Spicetify, Rust build for the
  adblocker).

---

## 2. Install

Open a terminal in this folder and run:

```bash
./setup.sh
```

The script:

1. Installs system packages with `pacman` (`base-devel`, `python`,
   `python-pip`, `tk`, `curl`, `gnupg`, `ca-certificates`, `git`).
2. Installs Spotify from the AUR (`spotify`) using `yay` or `paru`, or builds
   `yay` if no AUR helper is installed. Then installs Spicetify and builds
   spotify-adblock from source.
3. Copies `ghost-bridge.js` into `~/.config/spicetify/Extensions/`, refreshes
   its internal search hash from the installed Spotify, registers it in
   Spicetify, lets your user group write to Spotify's program folder, and
   applies Spicetify.
4. Copies the tray app to `~/.local/share/ghost-tray`, builds its Python venv,
   and adds ghost-tray to your app menu (Sound & Video).
5. Creates the config file and starts `ghost-tray.service` with your desktop.

**If something is already installed**, setup asks what to do:

| Prompt | Choices |
|---|---|
| Spotify already installed | `k` keep · `r` reinstall from AUR · `x` remove and skip |
| Spicetify already installed | `k` keep · `r` reinstall (keeps themes) · `x` remove (moves your themes to a backup folder) |
| spotify-adblock already installed | `k` keep · `r` rebuild · `x` remove |
| App files already installed | `r` replace · `k` keep |
| Config already exists | `k` keep (migrates old Last.fm/Spotify keys) · `r` replace with fresh template |

Press Enter to accept the default shown in brackets. To run with no questions
and accept all defaults: `./setup.sh --yes`.

After setup, **restart Spotify once** so the extension loads.

---

## 3. Where the config is

One file:

```
~/.config/ghost-tray/config.json
```

`~/.config` is a hidden folder. Open it in a terminal with:

```bash
nano ~/.config/ghost-tray/config.json
```

(Or in a file manager, press `Ctrl+H` to show hidden files.)

### What to put in it

You only **must** fill in:

- `listenbrainz_user` — your ListenBrainz username

Example:

```json
{
  "listenbrainz_user": "your_listenbrainz_name",
  "listenbrainz_token": "",
  "bridge_url": "http://127.0.0.1:9100",
  "poll_interval": 5.0,
  "min_track_seconds": 10.0,
  "lead_in_seconds": 2.0,
  "volume_percent": 0,
  "bridge_token": "(filled in by setup)"
}
```

Save the file (`Ctrl+O`, Enter, then `Ctrl+X` in nano).

### All config keys

| Key | What it means |
|---|---|
| `listenbrainz_user` | Your ListenBrainz username (required) |
| `listenbrainz_token` | Optional ListenBrainz user token from https://listenbrainz.org/settings/ ; leave empty normally |
| `bridge_url` | local address ghost-tray listens on for the bridge extension (default `http://127.0.0.1:9100`); re-run `./setup.sh` after changing it |
| `poll_interval` | Seconds between ListenBrainz checks (default 5, minimum 1) |
| `min_track_seconds` | Ignore tracks shorter than this many seconds (default 10, 0 = never skip) |
| `lead_in_seconds` | Start position inside the Spotify track (default 2, 0 = from the start) |
| `volume_percent` | Spotify volume while mirroring (default 0 = silent); your own volume is restored afterwards |
| `bridge_token` | secret shared with the Spotify extension; written by setup, leave it alone |


### Optional: scrobble songs Spotify doesn't have to a second Last.fm account

Spotify scrobbles what it plays to your main Last.fm account by itself. Songs
ghost-tray can't find on Spotify never get there, so ghost-tray can send those
to another ("alt") Last.fm account instead.

1. Create a Last.fm API account at https://www.last.fm/api/account/create
   (any account can own it) and note the **API key** and **shared secret**.
2. Open the window, press the gear, then **Last.fm alt account…**. Enter your alt
   account's username, the API key and the shared secret, and press **Connect**.
   Last.fm opens in your browser: log in there as the **alt** account, allow access,
   then press **Finish**. It applies at once, with no restart. If you allow access from
   a different account, ghost-tray notices and asks you to try again.

   No window? The same thing works in a terminal:

   ```bash
   cd ~/.local/share/ghost-tray && venv/bin/python -m ghost_tray lastfm-login
   systemctl --user restart ghost-tray.service
   ```

It saves the key, secret and session key in `config.json` (readable by you only).
Keep them out of chats, screenshots and git.

How it decides: it reads your finished ListenBrainz listens (the ones your music
app's scrobbler already counted, with their real timestamps). A listen made on
Spotify itself is skipped. Every other listen is scrobbled to the alt account
only if Spotify has no match for it (or you picked "never mirror" under **Wrong
song?**). While Spotify is closed the check waits, and nothing older than 13 days
is sent. Only listens made after you turn it on are copied, never older history.
What was sent is remembered in `~/.config/ghost-tray/alt-scrobbles.json`, so
nothing is scrobbled twice. Turn it off with `"lastfm_alt_enabled": false`.

| Key | What it means |
|---|---|
| `lastfm_alt_enabled` | `true` to scrobble songs that aren't on Spotify to the alt account |
| `lastfm_alt_api_key` / `lastfm_alt_api_secret` | your Last.fm API key and shared secret |
| `lastfm_alt_session_key` | written by `lastfm-login`; a permanent key for the alt account |
| `lastfm_alt_user` | the alt account's name (shown in the log) |

No Spotify client ID, secret, redirect URI, device name, or token is needed.

---

## 4. Start it

```bash
systemctl --user restart ghost-tray.service
```

It starts by itself with your desktop (through
`~/.config/autostart/ghost-tray.desktop`) and restarts if it crashes.

Check it is running:

```bash
systemctl --user status ghost-tray.service
```

Quick bridge check (with the service running):

```bash
curl -s http://127.0.0.1:9100/health
```

It should print `{"ok": true, "extension_connected": true}`. If
`extension_connected` is `false` or the request fails, the extension is not
connected inside Spotify; see troubleshooting.

---

## 5. Day-to-day use

Just play music in your other app like normal. Within about 5 seconds Spotify
starts the same track silently. When you stop playing, Spotify pauses.

- **Tray icon:** a matte black-and-white glass ghost. Bright ghost = mirroring, dim ghost = idle, ghost with a pause badge = paused, ghost with a ! badge = error.
- **Tray menu:** Open window (shows status + settings), Pause/Resume, Quit.
- **Window:** the song with its album cover (from Deezer's public search, or
  Spotify's own) and progress. If the wrong track plays, press **Wrong song?**
  and pick the right one; it is remembered in `~/.config/ghost-tray/matches.json`.
  The buttons at the top open the history, a mini bar, Settings and Quit. If
  something breaks, the window shows every step and which one failed.
- **Settings in the window:** edit ListenBrainz username/token, poll interval,
  skip-under seconds, start position, or volume percent (open them with the
  gear), then click **Save**. Changes are written to
  `~/.config/ghost-tray/config.json` and applied immediately — no service
  restart needed.
- **Quit** pauses Spotify before exiting.

If the tray icon does not appear (for example under Hyprland/Sway without a
StatusNotifier host), launch the app again with
`cd ~/.local/share/ghost-tray && venv/bin/python -m ghost_tray`; it opens the
running app's window instead of starting a second copy. If the service cannot
see the display, add this to your compositor config:

```bash
exec systemctl --user import-environment WAYLAND_DISPLAY DISPLAY XDG_RUNTIME_DIR
```

---

## 6. Logs and useful commands

```bash
# live service logs
journalctl --user -u ghost-tray.service -f

# tail the log file
tail -n 50 ~/.config/ghost-tray/ghost-tray.log

# restart after editing config.json
systemctl --user restart ghost-tray.service

# stop and disable at login
systemctl --user stop ghost-tray.service
systemctl --user disable ghost-tray.service
rm -f ~/.config/autostart/ghost-tray.desktop
```

---

## 7. How it works (simple version)

- Every few seconds ghost-tray asks ListenBrainz for your current track using
  `GET https://api.listenbrainz.org/1/user/<username>/playing-now`.
- Every 30 seconds it also asks for your recent history using
  `GET https://api.listenbrainz.org/1/user/<username>/listens?count=5`
  (shown as "Recent" in the status window).
- If a track is playing, ghost-tray asks the local bridge (`ghost-bridge.js`
  inside Spotify) to search Spotify using Spotify's own internal search, scores
  the results, and picks the best match.
- ghost-tray tells the bridge to set the volume and play that track via
  `Spicetify.Player.playUri(...)`. No Spotify Web API playback call is made, so
  free accounts are not blocked by the Web API 403.
- If nothing is playing on ListenBrainz, ghost-tray tells the bridge to pause
  and goes idle, then restores your own Spotify volume.
- On every check it also asks Spotify what is really playing. When the mirrored
  song ends it pauses, so Autoplay can't run on; if you put on something else
  yourself, it leaves Spotify alone.
- Tracks with no good match or shorter than `min_track_seconds` are skipped
  until something else starts playing.

The bridge works "backwards": Spotify's renderer cannot open a listening
socket, so ghost-tray listens on `127.0.0.1:9100` (local machine only) and the
extension long-polls it: each `/poll` request is held open until a command
is ready (or 20 s pass), so the bridge is idle between commands and replies
are near-instant. The app queues commands (`state`, `search`,
`play`, `pause`, `volume`); the extension executes them inside
Spotify and posts the results back to `/reply`. `/health` shows whether the
extension is connected. Web pages are refused: only Spotify's own page may
call the bridge from a browser, and `/poll` and `/reply` need a secret that setup
writes into the config and the extension. Search uses Spotify's internal `searchTracks` GraphQL
query, so it avoids the Web API rate limit.

---

## 8. Updating, reinstalling, or removing

- **Update:** copy the new files into this folder and run `./setup.sh` again.
  Answer `r` to replace app files; answer `k` to keep your config.
- **After a Spotify update:** Spicetify patches can be overwritten. Run
  `./setup.sh` again and restart Spotify. This is the only routine maintenance step.
- **Reconfigure:** edit `~/.config/ghost-tray/config.json` and run
  `systemctl --user restart ghost-tray.service`, or open the tray menu's
  **Open window**, open Settings with the gear, change them, and click **Save**
  (applies immediately).
- **Remove ghost-tray completely:**

```bash
systemctl --user disable --now ghost-tray.service
rm -f ~/.config/autostart/ghost-tray.desktop
rm -f ~/.config/systemd/user/ghost-tray.service
systemctl --user daemon-reload
rm -rf ~/.local/share/ghost-tray ~/.config/ghost-tray
rm -f ~/.local/share/applications/ghost-tray.desktop ~/.local/share/icons/hicolor/*/apps/ghost-tray.png
# optional: remove the extension
rm -f ~/.config/spicetify/Extensions/ghost-bridge.js
spicetify config extensions ghost-bridge.js- && spicetify apply
```

---

## 9. Troubleshooting

| Problem | What to do |
|---|---|
| Log says `ghost-bridge unreachable` or `extension is not connected` | Make sure the ghost-tray service is running, Spotify is running, and `ghost-bridge.js` is in `~/.config/spicetify/Extensions/`. Then run `./setup.sh` again and fully quit/reopen Spotify. Check with `curl -s http://127.0.0.1:9100/health`. |
| `extension_connected` is `false` or `curl` to `:9100/health` fails | If curl fails entirely, restart the service (`systemctl --user restart ghost-tray.service`). If it prints `extension_connected: false`, the extension is not loaded: run `spicetify config extensions ghost-bridge.js` (if not already listed in `~/.config/spicetify/config-xpui.ini`), then `spicetify apply`; fully quit and reopen Spotify. |
| "Spotify search failed" after a Spotify update | Spotify changed its internal search query. Re-run `./setup.sh` and restart Spotify. |
| "Spotify has an outdated ghost-bridge" | The extension doesn't have the current secret. Re-run `./setup.sh` and restart Spotify. |
| Window opens with "set your ListenBrainz username in Settings" | Type your ListenBrainz username in **Settings** and click **Save**, or edit `~/.config/ghost-tray/config.json`. |
| ListenBrainz user not found | Check the spelling of `listenbrainz_user`. |
| Nothing plays when your app is playing | Make sure your app sends "playing now" updates to ListenBrainz and your ListenBrainz profile shows the track as playing now. Also check the log for `skip: no spotify match`. |
| `skip: no spotify match` | Spotify search did not find a close enough track; try playing a more popular release or check the log. |
| Spotify is installed as a Flatpak | Remove the Flatpak and run `./setup.sh` again so the AUR `spotify` package and Spicetify use the same client. |
| `spotify-adblock` build fails | Ensure internet access and re-run `./setup.sh`; choose `r` to rebuild, or use plain Spotify. |
| Tray icon missing on Hyprland/Sway | Add `exec systemctl --user import-environment WAYLAND_DISPLAY DISPLAY XDG_RUNTIME_DIR` to your compositor config, or the tkinter status window still works as a normal app. |
| No tray icon | Right-click the tray/notification area or open the app; the status window still works. You can also run `cd ~/.local/share/ghost-tray && venv/bin/python -m ghost_tray` to open the running app's window. |
| Window says `State: error` while Spotify is clearly playing | Usually an old second copy of ghost-tray was launched while the background service was already running; only one can listen on port 9100. Newer versions open the existing window instead. Kill any stray copy (`pkill -f 'python.*ghost_tray'`, then `systemctl --user restart ghost-tray.service`). |
| Login/token errors in old notes | Not needed anymore — no Spotify token or login step exists in this version. |
