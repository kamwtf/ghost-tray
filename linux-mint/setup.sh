#!/usr/bin/env bash
# setup.sh — ghost-tray installer for Linux Mint (apt, Spotify deb repo,
# Spicetify, Rust spotify-adblock, app venv, config, systemd user service).
#
# If a component is already installed, the script asks whether to keep it,
# reinstall/rebuild it, or remove it. Run with --yes to accept the defaults
# (keep/replace) without prompting.
set -euo pipefail

APP_DIR="${HOME}/.local/share/ghost-tray"
CFG_DIR="${HOME}/.config/ghost-tray"
CFG_FILE="${CFG_DIR}/config.json"
UNIT_DIR="${HOME}/.config/systemd/user"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NONINTERACTIVE=0
if [[ "${1:-}" == "--yes" || "${1:-}" == "-y" ]]; then
  NONINTERACTIVE=1
fi

SUDO=""
if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  SUDO="sudo"
fi

say() { printf '[ghost-tray] %s\n' "$*"; }
warn() { printf '[ghost-tray] WARN: %s\n' "$*" >&2; }
die() { printf '[ghost-tray] ERROR: %s\n' "$*" >&2; exit 1; }

# choose "prompt" "default" "valid letters" -> prints the lowercase choice.
choose() {
  local prompt="$1" default="$2" valid="$3" reply
  if [[ "$NONINTERACTIVE" == "1" || ! -t 0 ]]; then
    printf '%s' "$default"
    return 0
  fi
  while true; do
    printf '%s ' "$prompt" >&2
    read -r reply || reply=""
    reply="${reply:-$default}"
    reply="$(printf '%s' "$reply" | tr '[:upper:]' '[:lower:]')"
    case "$valid" in
      *"$reply"*)
        printf '%s' "$reply"
        return 0
        ;;
    esac
    say "Please answer one of: ${valid} (default: ${default})" >&2
  done
}

# ---------------------------------------------------------------- 1. system packages
PKGS=(python3 python3-venv python3-pip python3-tk python3-gi gir1.2-gtk-3.0
  gir1.2-ayatanaappindicator3-0.1 curl gnupg ca-certificates git make gcc)
if command -v apt-get >/dev/null 2>&1; then
  say "installing system packages: ${PKGS[*]}"
  # One broken third-party repository must not stop the whole setup.
  $SUDO apt-get update || warn "apt-get update reported a problem; carrying on"
  $SUDO apt-get install -y "${PKGS[@]}"
else
  die "apt-get not found; this setup.sh is the Linux Mint / Ubuntu build"
fi

# ---------------------------------------------------------------- 2. Spotify (official deb repo)
spotify_installed() {
  command -v spotify >/dev/null 2>&1 || dpkg -s spotify-client >/dev/null 2>&1
}

# Spotify replaces its signing key about once a year; without the current one
# apt can neither install nor update Spotify. This one expires in February 2027.
# The current key is listed at https://www.spotify.com/download/linux/
SPOTIFY_KEY_URL="https://download.spotify.com/debian/pubkey_5384CE82BA52C83A.asc"
SPOTIFY_KEYRING="/etc/apt/keyrings/spotify.gpg"
SPOTIFY_LIST="/etc/apt/sources.list.d/spotify.list"

install_spotify_key() {
  local tmp ok=1
  tmp="$(mktemp -d)"
  if curl -fsSL "$SPOTIFY_KEY_URL" -o "$tmp/key.asc" \
    && gpg --dearmor --yes -o "$tmp/key.gpg" "$tmp/key.asc"; then
    $SUDO install -d -m 0755 "$(dirname "$SPOTIFY_KEYRING")" \
      && $SUDO install -m 0644 "$tmp/key.gpg" "$SPOTIFY_KEYRING" && ok=0
  fi
  rm -rf "$tmp"
  [[ "$ok" == "0" ]] || warn "could not fetch Spotify's signing key"
  return "$ok"
}

install_spotify() {
  say "adding the Spotify apt repository and installing spotify-client"
  install_spotify_key || true
  echo "deb [signed-by=${SPOTIFY_KEYRING}] https://repository.spotify.com stable non-free" \
    | $SUDO tee "$SPOTIFY_LIST" >/dev/null
  $SUDO apt-get update || warn "apt-get update reported a problem; carrying on"
  # shellcheck disable=SC2086
  $SUDO apt-get install -y ${1:-} spotify-client || warn "spotify-client install failed; install Spotify manually"
}

SPOTIFY_SKIPPED=0
if spotify_installed; then
  c="$(choose "Spotify is already installed. [K]eep / [R]einstall / [X] remove and skip? [K]" k krx)"
  case "$c" in
    r)
      install_spotify --reinstall
      ;;
    x)
      say "removing spotify-client"
      $SUDO apt-get remove -y spotify-client || warn "failed to remove spotify-client"
      SPOTIFY_SKIPPED=1
      ;;
    *)
      say "keeping existing Spotify: $(command -v spotify || echo spotify-client)"
      # Our own older setups installed a key that has expired since.
      if grep -qsF "$SPOTIFY_KEYRING" "$SPOTIFY_LIST"; then
        install_spotify_key || true
      fi
      ;;
  esac
else
  install_spotify
fi

# ---------------------------------------------------------------- 3. config
# Before Spicetify: the extension needs the bridge address and secret from it.
install -d "$CFG_DIR"
write_config_template() {
  cat >"$CFG_FILE" <<'JSON'
{
  "listenbrainz_user": "",
  "listenbrainz_token": "",
  "bridge_url": "http://127.0.0.1:9100",
  "poll_interval": 5.0,
  "min_track_seconds": 10.0,
  "lead_in_seconds": 2.0,
  "volume_percent": 0,
  "bridge_token": ""
}
JSON
  chmod 600 "$CFG_FILE"
}

migrate_config() {
  python3 - "$CFG_FILE" <<'PY'
import json
import sys

path = sys.argv[1]
try:
    with open(path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
except Exception as exc:
    print(f"cannot read/parse {path}: {exc}", file=sys.stderr)
    raise SystemExit(1)
if not isinstance(cfg, dict):
    print(f"{path}: top-level JSON must be an object", file=sys.stderr)
    raise SystemExit(1)

defaults = {
    "listenbrainz_user": "",
    "listenbrainz_token": "",
    "bridge_url": "http://127.0.0.1:9100",
    "poll_interval": 5.0,
    "min_track_seconds": 10.0,
    "lead_in_seconds": 2.0,
    "volume_percent": 0,
}
obsolete = (
    "lastfm_api_key",
    "lastfm_user",
    "spotify_client_id",
    "spotify_client_secret",
    "spotify_redirect_uri",
    "device_name",
    "log_lines",
)
changed = False
for old in obsolete:
    if old in cfg:
        cfg.pop(old)
        changed = True
for key, value in defaults.items():
    if key not in cfg:
        cfg[key] = value
        changed = True
if changed:
    # Atomic and private from the start: the file holds tokens.
    import os
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    print(f"migrated {path}")
PY
}

if [[ ! -f "$CFG_FILE" ]]; then
  say "writing config template: $CFG_FILE"
  write_config_template
else
  c="$(choose "Config already exists at $CFG_FILE. [K]eep (and add any new keys/migrate old last.fm keys) / [R]eplace with a fresh template? [K]" k kr)"
  if [[ "$c" == "r" ]]; then
    say "replacing config: $CFG_FILE"
    write_config_template
  else
    say "keeping existing config: $CFG_FILE"
    migrate_config || warn "could not migrate config; edit $CFG_FILE by hand"
    chmod 600 "$CFG_FILE" 2>/dev/null || true
  fi
fi

# The secret that proves requests to the local bridge come from our extension.
BRIDGE_INFO="$(python3 - "$CFG_FILE" <<'PY'
import json
import os
import secrets
import sys

path = sys.argv[1]
with open(path, "r", encoding="utf-8") as fh:
    cfg = json.load(fh)
if not str(cfg.get("bridge_token") or "").strip():
    cfg["bridge_token"] = secrets.token_urlsafe(24)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
print(str(cfg.get("bridge_url") or "http://127.0.0.1:9100").rstrip("/"))
print(cfg["bridge_token"])
PY
)" || die "$CFG_FILE is not valid JSON; fix it, or re-run and choose to replace it"
BRIDGE_URL="${BRIDGE_INFO%%$'\n'*}"
BRIDGE_TOKEN="${BRIDGE_INFO##*$'\n'}"

# ---------------------------------------------------------------- 4. Spicetify
SPICETIFY_CFG="$HOME/.config/spicetify"

# Put Spotify back to normal and move the user's Spicetify folder aside.
retire_spicetify() {
  local kept
  "$SPICETIFY" restore \
    || warn "could not restore Spotify; reinstall Spotify if it still looks modified"
  remove_spicetify
  if [[ -d "$SPICETIFY_CFG" ]]; then
    kept="${SPICETIFY_CFG}.backup-$(date +%Y%m%d-%H%M%S)"
    mv "$SPICETIFY_CFG" "$kept"
    say "your themes and settings were kept in $kept"
  fi
}

find_spicetify() {
  local p=""
  p="$(command -v spicetify || true)"
  if [[ -z "$p" && -x "$HOME/.spicetify/spicetify" ]]; then
    p="$HOME/.spicetify/spicetify"
  fi
  if [[ -z "$p" && -x "$HOME/.local/bin/spicetify" ]]; then
    p="$HOME/.local/bin/spicetify"
  fi
  printf '%s' "$p"
}

install_spicetify() {
  say "installing spicetify-cli"
  curl -fsSL https://raw.githubusercontent.com/spicetify/cli/master/install.sh | sh \
    || warn "spicetify installer failed; see https://spicetify.app/docs/getting-started"
}

# Removes the program only. Themes, extensions and settings live in
# ~/.config/spicetify and are left alone.
remove_spicetify() {
  say "removing the spicetify program"
  rm -rf "$HOME/.spicetify" "$HOME/.local/bin/spicetify"
  if [[ -e /usr/local/bin/spicetify ]]; then
    $SUDO rm -f /usr/local/bin/spicetify || true
  fi
}

SPICETIFY="$(find_spicetify)"
if [[ -n "$SPICETIFY" || -d "$HOME/.config/spicetify" ]]; then
  if [[ -z "$SPICETIFY" ]]; then
    say "Spicetify config found but the CLI is missing; reinstalling it"
    install_spicetify
  else
    c="$(choose "Spicetify already installed (${SPICETIFY}). [K]eep / [R]einstall (keeps themes and settings) / [X] remove (moves them to a backup)? [K]" k krx)"
    case "$c" in
      r)
        remove_spicetify
        install_spicetify
        ;;
      x)
        retire_spicetify
        ;;
      *)
        say "keeping existing Spicetify"
        ;;
    esac
  fi
else
  install_spicetify
fi

SPICETIFY="$(find_spicetify)"
EXT_DIR="$SPICETIFY_CFG/Extensions"

find_spotify_dir() {
  local p
  p="$(sed -nE 's/^spotify_path[[:space:]]*=[[:space:]]*(.*[^[:space:]])[[:space:]]*$/\1/p' \
    "$SPICETIFY_CFG/config-xpui.ini" 2>/dev/null | head -n1 || true)"
  for p in "$p" /usr/share/spotify /opt/spotify; do
    if [[ -n "$p" && -d "$p/Apps" ]]; then
      printf '%s' "$p"
      return 0
    fi
  done
}

# Spicetify runs as you, but the package belongs to root. Give your own group
# write access to just the two places it changes. A Spotify update resets this.
make_spotify_writable() {
  local dir="$1" group
  if [[ -w "$dir" && -w "$dir/Apps" ]] \
    && [[ -z "$(find "$dir/Apps" ! -writable -print -quit 2>/dev/null)" ]]; then
    return 0
  fi
  group="$(id -gn)"
  say "letting Spicetify change $dir (write access for group $group)"
  $SUDO chgrp "$group" "$dir" && $SUDO chmod g+rwx "$dir" \
    && $SUDO chgrp -R "$group" "$dir/Apps" && $SUDO chmod -R g+rwX "$dir/Apps" \
    || warn "could not make $dir writable; spicetify will probably fail"
}

# The hash of Spotify's own search query, if this Spotify version exposes it.
search_hash() {
  local file="$1/Apps/xpui/xpui-routes-search.js"
  if [[ -f "$file" ]]; then
    sed -nE 's/.*"searchTracks","query","([0-9a-f]{64})".*/\1/p' "$file" | head -n1
  fi
}

# Copy the extension with this machine's bridge address, secret and hash.
install_extension() {
  install -d "$EXT_DIR"
  BRIDGE_URL="$BRIDGE_URL" BRIDGE_TOKEN="$BRIDGE_TOKEN" SEARCH_HASH="$1" \
    python3 - "$REPO_DIR/ghost-bridge.js" "$EXT_DIR/ghost-bridge.js" <<'PY'
import json
import os
import re
import sys

src, dst = sys.argv[1:3]
text = open(src, encoding="utf-8").read()
values = {
    "BASE": os.environ["BRIDGE_URL"],
    "TOKEN": os.environ["BRIDGE_TOKEN"],
    "DEFAULT_SEARCH_TRACKS_HASH": os.environ["SEARCH_HASH"],
}
for name, value in values.items():
    if value:
        text, count = re.subn(
            rf'(const {name}\s*=\s*)"[^"]*"',
            lambda m: m.group(1) + json.dumps(value),
            text,
            count=1,
        )
        if not count:
            raise SystemExit(f"{name} not found in {src}")
if os.path.exists(dst):
    os.unlink(dst)
fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(text)
PY
}

# "backup apply" refuses to run on a Spotify that is already modified, which is
# the normal case when updating; a plain "apply" then installs the new files.
apply_spicetify() {
  "$SPICETIFY" backup apply || "$SPICETIFY" apply
}

if [[ "$SPOTIFY_SKIPPED" == "1" ]]; then
  warn "Spotify was removed; skipping spicetify apply and ghost-bridge extension"
elif [[ -z "$SPICETIFY" ]]; then
  warn "Spicetify is not installed; ghost-bridge extension was not installed and the tray app cannot control Spotify"
elif [[ ! -f "$REPO_DIR/ghost-bridge.js" ]]; then
  warn "ghost-bridge.js missing from source folder; tray app will not be able to control Spotify"
else
  SPOTIFY_DIR="$(find_spotify_dir)"
  if [[ -n "$SPOTIFY_DIR" ]]; then
    make_spotify_writable "$SPOTIFY_DIR"
  else
    warn "could not find Spotify's program folder"
  fi
  HASH="$(search_hash "$SPOTIFY_DIR")"
  install_extension "$HASH"
  say "installed ghost-bridge.js extension into $EXT_DIR"
  if ! grep -q "ghost-bridge.js" "$SPICETIFY_CFG/config-xpui.ini" 2>/dev/null; then
    "$SPICETIFY" config extensions ghost-bridge.js >/dev/null 2>&1 \
      || warn "could not register ghost-bridge.js in spicetify config"
  fi
  say "applying spicetify with $SPICETIFY"
  if apply_spicetify; then
    # Spotify's files are only unpacked by the first apply, so look again.
    NEW_HASH="$(search_hash "$SPOTIFY_DIR")"
    if [[ -n "$NEW_HASH" && "$NEW_HASH" != "$HASH" ]]; then
      install_extension "$NEW_HASH"
      "$SPICETIFY" apply || warn "spicetify apply failed; run: spicetify apply"
    fi
  else
    warn "SPICETIFY FAILED, so ghost-tray cannot control Spotify yet."
    warn "Open Spotify once, log in, close it, then run ./setup.sh again."
  fi
fi

# ---------------------------------------------------------------- 5. spotify-adblock (built from source)
cargo_is_new_enough() {
  local cargo="$1" ver major minor
  ver="$("$cargo" --version 2>/dev/null | awk '{print $2}')" || return 1
  major="${ver%%.*}"
  minor="${ver#*.}"
  minor="${minor%%.*}"
  [[ "$major" =~ ^[0-9]+$ && "$minor" =~ ^[0-9]+$ ]] || return 1
  if (( major > 1 || (major == 1 && minor >= 85) )); then
    return 0
  fi
  return 1
}

ensure_cargo() {
  export PATH="$HOME/.cargo/bin:$PATH"
  local cargo
  cargo="$(command -v cargo || true)"
  if [[ -n "$cargo" ]] && cargo_is_new_enough "$cargo"; then
    return 0
  fi
  if [[ -n "$cargo" ]]; then
    say "existing cargo is too old for spotify-adblock; installing a current Rust toolchain in ~/.cargo" >&2
  else
    say "installing Rust toolchain (needed to build spotify-adblock)" >&2
  fi
  if ! command -v rustup >/dev/null 2>&1 && [[ ! -x "$HOME/.cargo/bin/rustup" ]]; then
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
      | sh -s -- -y --profile minimal --default-toolchain stable \
      || { warn "rustup install failed"; return 1; }
  else
    "$HOME/.cargo/bin/rustup" toolchain install stable >/dev/null 2>&1 || true
    "$HOME/.cargo/bin/rustup" default stable >/dev/null 2>&1 || true
  fi
  export PATH="$HOME/.cargo/bin:$PATH"
  cargo="$(command -v cargo || true)"
  if [[ -n "$cargo" ]] && cargo_is_new_enough "$cargo"; then
    return 0
  fi
  warn "no suitable cargo found after rustup install"
  return 1
}

build_adblock() {
  say "building spotify-adblock from source"
  ensure_cargo || { warn "Rust/Cargo unavailable; spotify-adblock skipped"; return 1; }
  local tmp so cfg
  tmp="$(mktemp -d)"
  if git clone --depth=1 https://github.com/abba23/spotify-adblock.git "$tmp/spotify-adblock"; then
    if make -C "$tmp/spotify-adblock"; then
      so="$(find "$tmp/spotify-adblock/target" -type f -name '*.so' -print -quit)"
      if [[ -n "$so" ]]; then
        $SUDO install -Dm644 "$so" /usr/local/lib/spotify-adblock.so
        cfg="$tmp/spotify-adblock/config.toml"
        if [[ -f "$cfg" ]]; then
          $SUDO install -Dm644 "$cfg" /etc/spotify-adblock/config.toml
        fi
        $SUDO tee /usr/local/bin/spotify-adblock >/dev/null <<'WRAP'
#!/bin/sh
exec env LD_PRELOAD=/usr/local/lib/spotify-adblock.so spotify "$@"
WRAP
        $SUDO chmod 755 /usr/local/bin/spotify-adblock
        say "installed /usr/local/bin/spotify-adblock"
      else
        warn "spotify-adblock built but no .so found; adblock skipped"
      fi
    else
      warn "spotify-adblock make failed; adblock skipped"
    fi
  else
    warn "spotify-adblock clone failed; adblock skipped"
  fi
  rm -rf "$tmp"
}

remove_adblock() {
  say "removing spotify-adblock"
  $SUDO rm -f /usr/local/lib/spotify-adblock.so /usr/local/bin/spotify-adblock \
    /etc/spotify-adblock/config.toml
  $SUDO rmdir /etc/spotify-adblock 2>/dev/null || true
}

if [[ -f /usr/local/lib/spotify-adblock.so || -x /usr/local/bin/spotify-adblock ]]; then
  c="$(choose "spotify-adblock already installed. [K]eep / [R]ebuild / [X] remove? [K]" k krx)"
  case "$c" in
    r)
      remove_adblock
      build_adblock || true
      ;;
    x)
      remove_adblock
      ;;
    *)
      say "keeping existing spotify-adblock"
      ;;
  esac
else
  build_adblock || true
fi

# ---------------------------------------------------------------- 6. app files
[[ -f "$REPO_DIR/ghost_tray/app.py" ]] \
  || die "run setup.sh from the ghost-tray source folder"
install -d "$APP_DIR" "$CFG_DIR" "$UNIT_DIR"

if [[ -d "$APP_DIR/ghost_tray" ]]; then
  c="$(choose "Existing app files in $APP_DIR/ghost_tray. [R]eplace / [K]eep? [R]" r rk)"
  if [[ "$c" == "r" ]]; then
    rm -rf "$APP_DIR/ghost_tray"
    cp -R "$REPO_DIR/ghost_tray" "$APP_DIR/ghost_tray"
  else
    say "keeping existing app files in $APP_DIR/ghost_tray"
  fi
else
  cp -R "$REPO_DIR/ghost_tray" "$APP_DIR/ghost_tray"
fi
find "$APP_DIR/ghost_tray" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
for doc in README.md EXPLANATION.md ghost-bridge.js; do
  if [[ -f "$REPO_DIR/$doc" ]]; then
    install -m 0644 "$REPO_DIR/$doc" "$APP_DIR/$doc"
  fi
done

# ---------------------------------------------------------------- 7. venv
# It must see the system packages: the tray menu needs GTK's Python bindings,
# which pip can't provide. Older versions made one without, so rebuild those.
if [[ ! -x "$APP_DIR/venv/bin/python" ]] \
  || ! grep -qi '^include-system-site-packages *= *true' "$APP_DIR/venv/pyvenv.cfg"; then
  say "creating venv at $APP_DIR/venv"
  # The distro's own Python: a pyenv/conda one would not find those packages.
  "${PYTHON:-/usr/bin/python3}" -m venv --clear --system-site-packages "$APP_DIR/venv"
else
  say "reusing existing venv at $APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install --quiet --upgrade pip wheel
"$APP_DIR/venv/bin/pip" install --quiet -r "$REPO_DIR/requirements.txt"
"$APP_DIR/venv/bin/python" -c 'import gi; gi.require_version("Gtk", "3.0"); from gi.repository import Gtk' 2>/dev/null \
  || warn "GTK bindings missing; the tray icon will have no menu"
"$APP_DIR/venv/bin/python" -c 'import tkinter' \
  || die "tkinter missing; install: sudo apt-get install -y python3-tk"

# ---------------------------------------------------------------- 7b. app menu launcher
# A .desktop entry so ghost-tray shows up in the desktop's app menu. Launching
# it while the service runs just opens the running app's window.
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
DESKTOP_FILE="$DATA_HOME/applications/ghost-tray.desktop"
ICON_DIR="$DATA_HOME/icons/hicolor"
install -d "$DATA_HOME/applications"
ICON="audio-x-generic"
if "$APP_DIR/venv/bin/python" - "$APP_DIR" "$ICON_DIR" <<'PY'
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from ghost_tray import glass

for size in (48, 64, 128, 256):
    out = Path(sys.argv[2]) / f"{size}x{size}" / "apps"
    out.mkdir(parents=True, exist_ok=True)
    glass.glass(
        size, size, max(10, size * 22 // 100), glass.ghost, bg=None, base="#141414"
    ).save(out / "ghost-tray.png")
PY
then
  # Absolute path: ~/.local/share/icons/hicolor usually has no index.theme,
  # so a bare icon name is not always found there.
  ICON="$ICON_DIR/256x256/apps/ghost-tray.png"
else
  warn "could not draw the menu icon; using a generic audio icon"
fi
cat >"$DESKTOP_FILE" <<DESKTOP
[Desktop Entry]
Type=Application
Name=ghost-tray
GenericName=ListenBrainz to Spotify mirror
Comment=Silently mirror what you play on ListenBrainz in Spotify
Exec="$APP_DIR/venv/bin/python" -m ghost_tray
Path=$APP_DIR
Icon=$ICON
Terminal=false
Categories=AudioVideo;Audio;
Keywords=spotify;listenbrainz;mirror;music;scrobble;
StartupNotify=false
DESKTOP
chmod 644 "$DESKTOP_FILE"
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$DATA_HOME/applications" >/dev/null 2>&1 || true
fi
say "added ghost-tray to the app menu ($DESKTOP_FILE)"

# ---------------------------------------------------------------- 8. start with the desktop
# Older versions started at boot, before there was a display to draw on.
systemctl --user disable ghost-tray.service >/dev/null 2>&1 || true
install -m 0644 "$REPO_DIR/ghost-tray.service" "$UNIT_DIR/ghost-tray.service"
systemctl --user daemon-reload
systemctl --user enable ghost-tray.service
AUTOSTART_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
install -d "$AUTOSTART_DIR"
cat >"$AUTOSTART_DIR/ghost-tray.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=ghost-tray
Comment=Start the ghost-tray service with the desktop
Exec=sh -c "systemctl --user import-environment DISPLAY WAYLAND_DISPLAY XAUTHORITY XDG_CURRENT_DESKTOP XDG_SESSION_TYPE; systemctl --user reset-failed ghost-tray.service; systemctl --user start ghost-tray.service"
NoDisplay=true
Terminal=false
DESKTOP
if [[ -e "/var/lib/systemd/linger/$(id -un)" ]]; then
  say "note: older versions turned on 'lingering' for your account. ghost-tray no longer needs it;"
  say "      if nothing else does, turn it off with: loginctl disable-linger"
fi

# ---------------------------------------------------------------- 9. start now
if [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
  systemctl --user import-environment DISPLAY WAYLAND_DISPLAY XAUTHORITY \
    XDG_CURRENT_DESKTOP XDG_SESSION_TYPE 2>/dev/null || true
  systemctl --user reset-failed ghost-tray.service >/dev/null 2>&1 || true
  systemctl --user restart ghost-tray.service \
    || warn "could not start ghost-tray; see: journalctl --user -u ghost-tray.service"
  say "ghost-tray is running. If no username is set yet, its window opens so you can enter it."
else
  say "no desktop session here; ghost-tray starts at your next desktop login"
fi

say "done. app=$APP_DIR config=$CFG_FILE"
say "restart Spotify once so Spicetify loads ghost-bridge.js; check with: curl -s $BRIDGE_URL/health"
if [[ "$SPOTIFY_SKIPPED" != "1" ]]; then
  say "adblock note: launch Spotify with 'spotify-adblock' so the wrapper and Spicetify both stick."
fi
