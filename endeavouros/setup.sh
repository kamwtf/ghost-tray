#!/usr/bin/env bash
# setup.sh — ghost-tray installer for EndeavourOS / Arch.
# (pacman, AUR Spotify via yay/paru, Spicetify, Rust spotify-adblock,
#  app venv, config, systemd user service).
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

# ---------------------------------------------------------------- helpers
find_aur_helper() {
  local helper
  for helper in yay paru; do
    if command -v "$helper" >/dev/null 2>&1; then
      printf '%s' "$helper"
      return 0
    fi
  done
  return 1
}

AUR_HELPER=""
resolve_aur_helper() {
  if [[ -n "$AUR_HELPER" ]]; then
    return 0
  fi
  local helper
  if helper="$(find_aur_helper)"; then
    AUR_HELPER="$helper"
    return 0
  fi
  say "no AUR helper (yay/paru) found; building yay from source"
  local tmp
  tmp="$(mktemp -d)"
  if git clone --depth=1 https://aur.archlinux.org/yay.git "$tmp/yay" >/dev/null 2>&1 \
    && (cd "$tmp/yay" && makepkg -si --noconfirm >&2); then
    rm -rf "$tmp"
    if helper="$(find_aur_helper)"; then
      AUR_HELPER="$helper"
      return 0
    fi
  else
    rm -rf "$tmp"
  fi
  warn "could not install an AUR helper (yay/paru); install one or the AUR 'spotify' package manually"
  return 1
}

# ---------------------------------------------------------------- 1. system packages
PKGS=(base-devel python python-pip tk curl gnupg ca-certificates git)
if command -v pacman >/dev/null 2>&1; then
  say "installing system packages: ${PKGS[*]}"
  $SUDO pacman -S --needed --noconfirm "${PKGS[@]}"
else
  die "pacman not found; this setup.sh is the EndeavourOS / Arch build"
fi

# ---------------------------------------------------------------- 2. Spotify (AUR)
spotify_installed() {
  if command -v spotify >/dev/null 2>&1; then
    return 0
  fi
  pacman -Qq spotify >/dev/null 2>&1 || pacman -Qq spotify-client >/dev/null 2>&1
}

install_spotify() {
  if ! resolve_aur_helper; then
    return 1
  fi
  say "installing Spotify from AUR with $AUR_HELPER"
  "$AUR_HELPER" -S --noconfirm spotify \
    || warn "spotify install failed; install the AUR 'spotify' package manually"
}

remove_spotify() {
  say "removing spotify"
  local pkg
  for pkg in spotify spotify-client; do
    if pacman -Qq "$pkg" >/dev/null 2>&1; then
      $SUDO pacman -Rns --noconfirm "$pkg" || warn "failed to remove $pkg"
      return 0
    fi
  done
  warn "Spotify is not a pacman package (flatpak?); remove it manually if needed"
}

SPOTIFY_SKIPPED=0
if spotify_installed; then
  c="$(choose "Spotify is already installed. [K]eep / [R]einstall / [X] remove and skip? [K]" k krx)"
  case "$c" in
    r)
      install_spotify || true
      ;;
    x)
      remove_spotify
      SPOTIFY_SKIPPED=1
      ;;
    *)
      say "keeping existing Spotify: $(command -v spotify || echo 'spotify (installed)')"
      ;;
  esac
else
  install_spotify || true
fi

# ---------------------------------------------------------------- 3. Spicetify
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

remove_spicetify() {
  say "removing spicetify"
  if pacman -Qq spicetify-cli >/dev/null 2>&1; then
    $SUDO pacman -Rns --noconfirm spicetify-cli || warn "failed to remove spicetify-cli package"
  fi
  rm -rf "$HOME/.spicetify" "$HOME/.config/spicetify" "$HOME/.local/bin/spicetify"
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
    c="$(choose "Spicetify already installed (${SPICETIFY}). [K]eep / [R]einstall / [X] remove? [K]" k krx)"
    case "$c" in
      r)
        remove_spicetify
        install_spicetify
        ;;
      x)
        remove_spicetify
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
if [[ "$SPOTIFY_SKIPPED" != "1" && -n "$SPICETIFY" ]]; then
  EXT_DIR="$HOME/.config/spicetify/Extensions"
  if [[ -f "$REPO_DIR/ghost-bridge.js" ]]; then
    install -d "$EXT_DIR"
    SPOTIFY_PATH="$(awk -F= '/^spotify_path/{gsub(/[[:space:]]/,"",$2); print $2}' "$HOME/.config/spicetify/config-xpui.ini" 2>/dev/null || true)"
    if [[ -z "$SPOTIFY_PATH" || ! -d "$SPOTIFY_PATH" ]]; then
      for p in /opt/spotify /usr/share/spotify; do
        if [[ -f "$p/Apps/xpui/xpui-routes-search.js" ]]; then
          SPOTIFY_PATH="$p"
          break
        fi
      done
    fi
    SEARCH_FILE="$SPOTIFY_PATH/Apps/xpui/xpui-routes-search.js"
    SEARCH_HASH=""
    if [[ -f "$SEARCH_FILE" ]]; then
      SEARCH_HASH="$(sed -nE 's/.*"searchTracks","query","([0-9a-f]{64})".*/\1/p' "$SEARCH_FILE" | head -n1)"
    fi
    if [[ -n "$SEARCH_HASH" ]]; then
      python3 - "$REPO_DIR/ghost-bridge.js" "$EXT_DIR/ghost-bridge.js" "$SEARCH_HASH" <<'PY'
import re, sys
src, dst, new_hash = sys.argv[1:4]
text = open(src, encoding="utf-8").read()
text = re.sub(
    r'(const DEFAULT_SEARCH_TRACKS_HASH\s*=\s*")[0-9a-f]{64}(")',
    lambda m: m.group(1) + new_hash + m.group(2),
    text,
    count=1,
)
open(dst, "w", encoding="utf-8").write(text)
PY
      chmod 644 "$EXT_DIR/ghost-bridge.js"
      say "installed ghost-bridge.js extension into $EXT_DIR (search hash from Spotify)"
    else
      install -m 0644 "$REPO_DIR/ghost-bridge.js" "$EXT_DIR/ghost-bridge.js"
      say "installed ghost-bridge.js extension into $EXT_DIR (built-in search hash)"
    fi
    if [[ ! -f "$HOME/.config/spicetify/config-xpui.ini" ]] \
      || ! grep -q "ghost-bridge.js" "$HOME/.config/spicetify/config-xpui.ini"; then
      "$SPICETIFY" config extensions ghost-bridge.js >/dev/null 2>&1 \
        || warn "could not register ghost-bridge.js in spicetify config"
    fi
  else
    warn "ghost-bridge.js missing from source folder; tray app will not be able to control Spotify"
  fi
  say "applying spicetify (backup + apply) with $SPICETIFY"
  "$SPICETIFY" backup apply \
    || warn "spicetify backup apply failed; launch Spotify once, then run: spicetify backup apply"
elif [[ "$SPOTIFY_SKIPPED" == "1" ]]; then
  warn "Spotify was removed; skipping spicetify apply and ghost-bridge extension"
elif [[ -z "$SPICETIFY" ]]; then
  warn "Spicetify is not installed; ghost-bridge extension was not installed and the tray app cannot control Spotify"
fi

# ---------------------------------------------------------------- 4. spotify-adblock (built from source)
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
    local rustup_bin
    rustup_bin="$(command -v rustup || true)"
    [[ -z "$rustup_bin" ]] && rustup_bin="$HOME/.cargo/bin/rustup"
    "$rustup_bin" toolchain install stable >/dev/null 2>&1 || true
    "$rustup_bin" default stable >/dev/null 2>&1 || true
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

# ---------------------------------------------------------------- 5. app files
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

# ---------------------------------------------------------------- 6. venv
if [[ ! -x "$APP_DIR/venv/bin/python" ]]; then
  say "creating venv at $APP_DIR/venv"
  python3 -m venv "$APP_DIR/venv"
else
  say "reusing existing venv at $APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install --quiet --upgrade pip wheel
"$APP_DIR/venv/bin/pip" install --quiet requests pystray Pillow
"$APP_DIR/venv/bin/python" -c 'import tkinter' \
  || die "tkinter missing; install: sudo pacman -S --needed tk"

# ---------------------------------------------------------------- 6b. app menu launcher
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

# ---------------------------------------------------------------- 7. config
write_config_template() {
  cat >"$CFG_FILE" <<'JSON'
{
  "listenbrainz_user": "",
  "listenbrainz_token": "",
  "bridge_url": "http://127.0.0.1:9100",
  "poll_interval": 5.0,
  "min_track_seconds": 10.0,
  "lead_in_seconds": 2.0,
  "volume_percent": 0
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
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")
    print(f"migrated {path}")
PY
}

if [[ ! -f "$CFG_FILE" ]]; then
  say "writing config template: $CFG_FILE"
  write_config_template
else
  c="$(choose "Config already exists at $CFG_FILE. [K]eep (and add any new keys/migrate old last.fm/Spotify keys) / [R]eplace with a fresh template? [K]" k kr)"
  if [[ "$c" == "r" ]]; then
    say "replacing config: $CFG_FILE"
    write_config_template
  else
    say "keeping existing config: $CFG_FILE"
    migrate_config || warn "could not migrate config; edit $CFG_FILE by hand"
    chmod 600 "$CFG_FILE" 2>/dev/null || true
  fi
fi

# ---------------------------------------------------------------- 8. systemd unit
install -m 0644 "$REPO_DIR/ghost-tray.service" "$UNIT_DIR/ghost-tray.service"
systemctl --user daemon-reload
systemctl --user enable ghost-tray.service
loginctl enable-linger "$USER" >/dev/null 2>&1 || true

# ---------------------------------------------------------------- 9. gate the first start
configured=0
if "$APP_DIR/venv/bin/python" - "$CFG_FILE" <<'PY'
import json
import sys

cfg = json.load(open(sys.argv[1], encoding="utf-8"))
ok = bool(str(cfg.get("listenbrainz_user") or "").strip())
sys.exit(0 if ok else 1)
PY
then
  configured=1
fi

if [[ "$configured" == "1" ]]; then
  say "config present; restarting service"
  systemctl --user restart ghost-tray.service
else
  say "service enabled, not started yet. Finish these steps:"
  say "  1. edit $CFG_FILE (set listenbrainz_user)"
  say "  2. launch Spotify (restart it once so the ghost-bridge extension loads)"
  say "  3. systemctl --user start ghost-tray.service"
fi

say "done. app=$APP_DIR config=$CFG_FILE"
say "restart Spotify once so Spicetify loads ghost-bridge.js; check with: curl -s http://127.0.0.1:9100/health"
if [[ "$SPOTIFY_SKIPPED" != "1" ]]; then
  say "adblock note: launch Spotify with 'spotify-adblock' so the wrapper and Spicetify both stick."
fi