<div align="center">
  <img src="assets/icon.svg" width="96" alt="ghost-tray logo" />
  <h1>ghost-tray</h1>
  <p><strong>Mirror what you're playing on ListenBrainz to your local Spotify — silently, automatically, on a free account.</strong></p>
  <p>
    <a href="https://github.com/kamwtf/ghost-tray/releases/latest/download/ghost-tray-linux-mint.zip">
      <img alt="Download for Linux Mint" src="https://img.shields.io/badge/Download-Linux%20Mint-87cf3e?style=for-the-badge&logo=linuxmint&logoColor=white">
    </a>
    <a href="https://github.com/kamwtf/ghost-tray/releases/latest/download/ghost-tray-endeavouros.zip">
      <img alt="Download for EndeavourOS" src="https://img.shields.io/badge/Download-EndeavourOS-7f7fff?style=for-the-badge&logo=archlinux&logoColor=white">
    </a>
  </p>
  <p>
    <a href="https://github.com/kamwtf/ghost-tray/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/kamwtf/ghost-tray?style=flat-square&color=3ddc97"></a>
    <img alt="Platforms" src="https://img.shields.io/badge/platform-Linux%20Mint%20%7C%20EndeavourOS-2a313a?style=flat-square">
    <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&logo=python&logoColor=white">
    <img alt="Spotify Free and Premium" src="https://img.shields.io/badge/Spotify-Free%20%26%20Premium-1db954?style=flat-square&logo=spotify&logoColor=white">
  </p>
  <img src="assets/screenshot.png" alt="ghost-tray window: a mirrored song with its cover, the connection steps when Spotify is closed, and the history" width="720">
</div>

---

**ghost-tray** watches your ListenBrainz “playing now” status and quietly starts the same track in the local Spotify desktop client. Playback happens inside the real Spotify client through a small Spicetify extension, so there are **no Spotify Web API calls, no developer app, and no Premium requirement** — a free Spotify account is enough.

> Unlike scrobbling farms, ghost-tray only mirrors what you are genuinely listening to right now. When ListenBrainz goes quiet, Spotify pauses.

## Pick your edition

Two self-contained editions. Same app, installer and docs tailored to each distro — download only the one you need.

| | 🍃 **Linux Mint** | 🚀 **EndeavourOS / Arch** |
|---|---|---|
| **Download** | [ghost-tray-linux-mint.zip](https://github.com/kamwtf/ghost-tray/releases/latest/download/ghost-tray-linux-mint.zip) | [ghost-tray-endeavouros.zip](https://github.com/kamwtf/ghost-tray/releases/latest/download/ghost-tray-endeavouros.zip) |
| **Package stack** | `apt`, official Spotify repo, Spicetify, `spotify-adblock` | `pacman`, AUR Spotify via `yay`/`paru`, Spicetify, `spotify-adblock` |
| **Docs** | [README](linux-mint/README.md) · [Plain-English guide](linux-mint/EXPLANATION.md) | [README](endeavouros/README.md) · [Plain-English guide](endeavouros/EXPLANATION.md) |
| **Source** | [`linux-mint/`](linux-mint) | [`endeavouros/`](endeavouros) |

## Install in one go

### 🍃 Linux Mint

```bash
curl -LO https://github.com/kamwtf/ghost-tray/releases/latest/download/ghost-tray-linux-mint.zip
unzip ghost-tray-linux-mint.zip && cd ghost-tray-linux-mint
./setup.sh
```

### 🚀 EndeavourOS

```bash
curl -LO https://github.com/kamwtf/ghost-tray/releases/latest/download/ghost-tray-endeavouros.zip
unzip ghost-tray-endeavouros.zip && cd ghost-tray-endeavouros
./setup.sh
```

The installer is interactive: it asks whether to keep, replace, rebuild or remove anything already installed (`./setup.sh --yes` accepts the defaults). It sets up Spotify, Spicetify, `spotify-adblock`, the `ghost-bridge.js` extension, a Python virtual environment and the `ghost-tray.service` user service.

After it finishes:

1. Enter your ListenBrainz username in the window that opens (or set `listenbrainz_user` in `~/.config/ghost-tray/config.json`).
2. Restart Spotify once so Spicetify loads `ghost-bridge.js`.
3. Start the service if it isn't running yet:

   ```bash
   systemctl --user start ghost-tray.service
   ```

4. Play music in your other app. Within a few seconds Spotify mirrors it silently.

## Why ghost-tray?

- **Free Spotify accounts work.** No Spotify token, Web API playback or developer dashboard needed.
- **Real playback, real history.** Spotify's own client streams the track, so play counts, presence and Wrapped reflect real listening.
- **ListenBrainz in, nothing else needed.** A ListenBrainz username is enough; a user token is optional.
- **Optional alt Last.fm account.** Songs Spotify doesn't have can be scrobbled to a second Last.fm account (Settings → **Last.fm alt account…**; see the edition READMEs).
- **Thorough matching.** Several searches per song (full title, cleaned title + main artist, title only), live/remix/sped-up/re-recorded versions kept apart, and length, album and greyed-out tracks used to pick the right copy.
- **Localhost bridge.** The Python app listens on `127.0.0.1:9100`; the Spicetify extension polls it and drives `Spicetify.Player` inside Spotify.
- **Cover-first window.** Big album art (from Deezer's public search, no account or key; falls back to Spotify's own cover) with live progress, a history of what was mirrored or skipped and why, a mini bar, and **Wrong song?** to correct a match for good. When something breaks, it shows exactly which step failed.
- **Tray controls.** A glass ghost: bright = mirroring, dim = idle, pause badge = paused, ! badge = error. Menu: **Open window**, **Pause/Resume**, **Quit**. Quit pauses Spotify before exiting.
- **Plays nice with re-runs.** Existing Spotify, Spicetify, adblock, app files or config are detected before setup touches them.
- **Safe by default.** Mirrors silently at 0% volume, starts 2 s in, and skips clips shorter than 10 s; all adjustable.

## How it works

```text
Music app  ──▶  ListenBrainz  ──▶  ghost-tray  ◀──▶  127.0.0.1:9100  ◀──▶  ghost-bridge.js
(playing now)   (playing-now +     Python tray      reverse-polling        inside Spotify
                 recent listens)   + dark window    local HTTP bridge      via Spicetify
```

1. **ListenBrainz** tells ghost-tray what you are playing now, plus a few recent listens to cover track changes.
2. **ghost-tray** finds a matching track in Spotify using Spotify's internal `searchTracks` GraphQL query, sent to the extension.
3. **ghost-bridge.js** long-polls `/poll` (the request waits until there is a command, so it is idle between tracks), calls `Spicetify.Player.playUri` / `seek` / `pause`, and reports results back to `/reply`.
4. On every check ghost-tray also asks Spotify what is really playing. It pauses when the song ends or ListenBrainz goes quiet, and steps aside if you put on something else yourself.

## Configuration

Config lives at `~/.config/ghost-tray/config.json` and can be edited there or live in the status window.

| Key | Default | What it does |
|---|---|---|
| `listenbrainz_user` | — | ListenBrainz username (required) |
| `listenbrainz_token` | `""` | Optional ListenBrainz user token |
| `bridge_url` | `http://127.0.0.1:9100` | Local address shared with `ghost-bridge.js`; re-run `setup.sh` after changing it |
| `poll_interval` | `5` | Seconds between ListenBrainz polls (minimum 1) |
| `min_track_seconds` | `10` | Skip Spotify tracks shorter than this (0 = never skip) |
| `lead_in_seconds` | `2` | Start position inside the mirrored track (0 = from the start) |
| `volume_percent` | `0` | Spotify volume while mirroring (0 = silent); your own volume is restored afterwards |
| `bridge_token` | set by setup | Secret shared with `ghost-bridge.js`; leave it alone |
| `lastfm_alt_enabled` | `false` | Scrobble songs that aren't on Spotify to a second Last.fm account; set it up in Settings → **Last.fm alt account…** |

## Quick checks

```bash
# Is the service running?
systemctl --user status ghost-tray.service

# Is the Spicetify extension connected?
curl -s http://127.0.0.1:9100/health
# {"ok": true, "extension_connected": true}

# Recent activity
tail -n 50 ~/.config/ghost-tray/ghost-tray.log
```

- **Tray icon missing?** Launch the app again with `cd ~/.local/share/ghost-tray && venv/bin/python -m ghost_tray` — it opens the running window instead of starting a second copy.
- **Spotify updated?** Re-run the edition's `setup.sh` and restart Spotify through `spotify-adblock`.
- **Something stuck?** `systemctl --user restart ghost-tray.service`, then check `/health`.

Each edition's [EXPLANATION.md](linux-mint/EXPLANATION.md) has a plain-English walkthrough, troubleshooting table and every command.

## Repository layout

```text
ghost-tray/
├── assets/                 logo and status-window screenshot
├── linux-mint/             self-contained Linux Mint edition
│   ├── ghost_tray/         Python tray app, engine, bridge server, dark GUI
│   ├── ghost-bridge.js     Spicetify extension
│   ├── setup.sh            Mint installer (apt)
│   ├── ghost-tray.service  systemd user service
│   ├── README.md           setup, config, logs
│   └── EXPLANATION.md      plain-English guide
└── endeavouros/            self-contained EndeavourOS / Arch edition
    ├── ghost_tray/         same app
    ├── ghost-bridge.js     same extension
    ├── setup.sh            Arch installer (pacman + AUR)
    ├── ghost-tray.service
    ├── README.md
    └── EXPLANATION.md
```

## Development

The app, extension and service file are the same in both editions. Edit them in
`linux-mint/`, then copy them across and run the tests (they use a fake
ListenBrainz and a fake Spotify):

```bash
tools/sync-editions.sh
cd tests && python3 -m unittest
```

## Notes

- Linux only (X11 or a Wayland desktop with a StatusNotifier tray). Tested on Linux Mint; the EndeavourOS edition mirrors the same app with Arch packaging.
- Requires the Spotify **desktop** client (not Flatpak for the Mint installer) and [Spicetify](https://spicetify.app/).
- Not affiliated with ListenBrainz, Spotify, Linux Mint or EndeavourOS.
