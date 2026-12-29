# ghost-tray — EndeavourOS / Arch edition

> New here? See [EXPLANATION.md](EXPLANATION.md) for a plain-English step-by-step guide, including where the config file lives.

Mirrors whatever is actually playing on another app (via ListenBrainz "playing now") onto the local Spotify desktop client. Playback is driven **inside** the Spotify client by a Spicetify extension (`ghost-bridge.js`), so **no Spotify Web API playback calls** are made and **free Spotify accounts work** — no Spotify token or developer app needed. The real client streams the track, so play counts, presence, and Wrapped reflect real listening. Pauses when ListenBrainz goes quiet. No farming loops.

## How to use it — the short version

1. **Install.** Open a terminal in this folder and run `./setup.sh`. It installs the packages, Spotify, Spicetify, the ghost-bridge extension, and adblock, builds the app environment, creates the config, and enables the background service.
2. **Enter your username.** The ghost-tray window opens by itself the first time; type your ListenBrainz username and press **Save**. (Or set `listenbrainz_user` in `~/.config/ghost-tray/config.json`.)
3. **Restart Spotify once** so Spicetify loads `ghost-bridge.js`.
4. **That's all.** It now starts by itself at every desktop login. To start it by hand: `systemctl --user start ghost-tray.service`.
5. **Use it.** Play music in your other app like normal. Within ~5 seconds the Spotify desktop client starts the same track silently (volume 0). When you stop listening, it pauses and your own Spotify volume comes back. That's it.

Launch Spotify with `spotify-adblock` (or its menu entry) to keep it ad-free; the mirror works either way.

## What you need first

- EndeavourOS or another Arch-based system with a normal desktop login.
- A Spotify account (Free or Premium), logged into the Spotify desktop client on this machine.
- Your music app submitting "playing now" updates to ListenBrainz (https://listenbrainz.org), plus your ListenBrainz username. A user token is optional.
- Internet access for the installer (pacman, AUR Spotify, Spicetify installer, Rust toolchain/spotify-adblock source).
- An AUR helper (`yay` or `paru`) is recommended; setup builds `yay` automatically if neither is installed.

## What setup.sh does on EndeavourOS

- `pacman -S --needed`: `base-devel`, `python`, `python-pip`, `tk`, `python-gobject`, `gtk3`, `libayatana-appindicator` (tray menu), `curl`, `gnupg`, `ca-certificates`, `git`.
- Installs Spotify (`spotify` AUR package) with `yay` or `paru` (building `yay` if needed).
- Installs Spicetify CLI via its installer, copies `ghost-bridge.js` into `~/.config/spicetify/Extensions/` (refreshing the internal search hash from the installed Spotify under `/opt/spotify` or `/usr/share/spotify`), registers it, gives your user group write access to Spotify's program folder (Spicetify needs it), and applies Spicetify.
- Builds `spotify-adblock` from source with Rust/Cargo into `/usr/local/lib/spotify-adblock.so`, writes `/etc/spotify-adblock/config.toml`, and writes the `/usr/local/bin/spotify-adblock` wrapper.
- Copies `ghost_tray` to `~/.local/share/ghost-tray/ghost_tray`, creates a venv with `requests`, `pystray`, `Pillow`, adds a ghost-tray launcher to the app menu, writes the config template, installs `ghost-tray.service` under systemd --user, and starts it with your desktop session (`~/.config/autostart/ghost-tray.desktop`).
- If Spotify, Spicetify, spotify-adblock, app files, or the config already exist, setup asks whether to keep, reinstall/rebuild, replace, or remove them (use `--yes` to accept defaults and migrate old Last.fm/Spotify keys).

## Config keys

Edit `~/.config/ghost-tray/config.json`:

| key | meaning |
|---|---|
| `listenbrainz_user` | ListenBrainz username (required) |
| `listenbrainz_token` | optional ListenBrainz user token for authenticated requests |
| `bridge_url` | local address ghost-tray listens on for the bridge extension (default `http://127.0.0.1:9100`); re-run `./setup.sh` after changing it |
| `poll_interval` | seconds between ListenBrainz polls (default 5, minimum 1) |
| `min_track_seconds` | skip Spotify tracks shorter than this (default 10, 0 = never skip) |
| `lead_in_seconds` | start position inside the track (default 2, 0 = from the start) |
| `volume_percent` | Spotify volume while mirroring (default 0, silent); your own volume is restored afterwards |
| `bridge_token` | secret shared with the Spotify extension; written by setup, leave it alone |


## Optional: scrobble songs Spotify doesn't have to a second Last.fm account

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

## Day to day

- Tray icon (black and white glass ghost): bright ghost = mirroring, dim ghost = idle, ghost with a pause badge = paused, ghost with a ! badge = error (bridge unavailable or other problem). Menu: Open window, Pause/Resume, Quit. Left-click opens the window where the desktop's tray supports activation; the menu's Open window item always does.
- Window: the song with its cover and progress. **Wrong song?** lets you pick the right Spotify track (remembered for that song) or never mirror it. The buttons at the top open the history, a mini bar and Settings. If something breaks, the window shows each step from your music app to Spotify and which one failed. The log is in `~/.config/ghost-tray/ghost-tray.log`.
- If the tray icon is missing, open the window with `cd ~/.local/share/ghost-tray && venv/bin/python -m ghost_tray`. If the app is already running, this opens its existing window instead of starting a second copy.
- Quit pauses Spotify before exiting.
- The line at the bottom of the window shows whether ListenBrainz and Spotify are connected; click it for details.
- If you start other music in Spotify yourself, ghost-tray steps aside and leaves it alone. Skipped songs show the reason.
- If you press play on Spotify's notification or a media key by accident, only the song left there plays; Autoplay is stopped after it. Pick any other music in Spotify and it plays on as normal.
- A song on repeat is mirrored again once ListenBrainz logs the second play.
- If the tray icon does not appear, the tkinter status window opens on its own.
- On Hyprland/Sway without a StatusNotifier host, add `exec systemctl --user import-environment WAYLAND_DISPLAY DISPLAY XDG_RUNTIME_DIR` to your compositor config so the service can see the display.
- After a Spotify update, re-run `./setup.sh` and restart Spotify.

## Logs and control

```bash
systemctl --user status ghost-tray.service
journalctl --user -u ghost-tray.service -f
tail -n 50 ~/.config/ghost-tray/ghost-tray.log
systemctl --user restart ghost-tray.service
curl -s http://127.0.0.1:9100/health   # {"ok":true,"extension_connected":true} when Spotify is connected
```

## Fixes

- Spotify updated and Spicetify/bridge looks gone, or search starts returning no matches: re-run `./setup.sh` to refresh Spicetify and the extension, then relaunch Spotify through `spotify-adblock`.
- Spotify is flatpak instead of the AUR `spotify` package: this installer uses the AUR package; remove the flatpak to avoid two clients.
- `spotify-adblock` build fails: re-run `./setup.sh` and choose rebuild (`r`), or use plain Spotify.
- The window says Spotify has an outdated ghost-bridge: re-run `./setup.sh`, then restart Spotify.
- Change any config value: edit the JSON, then `systemctl --user restart ghost-tray.service`.
