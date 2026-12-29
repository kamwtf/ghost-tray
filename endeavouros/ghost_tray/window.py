"""The ghost-tray window.

Views: home (the cover; turns into the signal path when something is broken),
status, history, match (pick the right Spotify track), settings, welcome
(first run) and mini (a small bar). Everything here runs on Tk's thread; slow
work is done by `_background`, and its result is picked up by `_poll`.
"""
from __future__ import annotations

import base64
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
import tkinter as tk
from typing import Any, Callable

from . import glass, lastfm
from .app import (
    COVER_SIZE,
    ConfigError,
    Engine,
    Snapshot,
    tray_host_available,
    validate_config,
)

SETTINGS = (
    ("listenbrainz_user", "ListenBrainz username", "Required", None),
    ("listenbrainz_token", "ListenBrainz token", "Optional", "•"),
    ("poll_interval", "Poll every", "Seconds, minimum 1", None),
    ("volume_percent", "Volume while mirroring", "Percent, 0 is silent", None),
    ("min_track_seconds", "Skip tracks shorter than", "Seconds, 0 never skips", None),
    ("lead_in_seconds", "Start position", "Seconds into the track", None),
)
LASTFM_SETTINGS = (
    ("lastfm_alt_user", "Last.fm username", "Your alt account", None),
    ("lastfm_alt_api_key", "API key", "last.fm/api/account/create", None),
    ("lastfm_alt_api_secret", "Shared secret", "From the same page", "•"),
)
LASTFM_HELP = "Songs that aren't on Spotify are scrobbled to this account."


def clock(ms: int) -> str:
    minutes, seconds = divmod(max(0, ms) // 1000, 60)
    return f"{minutes}:{seconds:02d}"


def open_spotify() -> str | None:
    """Start the Spotify client. Returns a problem to show, or None."""
    program = shutil.which("spotify-adblock") or shutil.which("spotify")
    if program is None:
        return "Spotify isn't installed. Run setup.sh."
    command = [program]
    if shutil.which("systemd-run"):
        # Outside our own service, or restarting ghost-tray would close Spotify.
        env = [
            f"--setenv={k}={os.environ[k]}"
            for k in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "PATH")
            if os.environ.get(k)
        ]
        unit = ["systemd-run", "--user", "--quiet", "--collect", *env, program]
        try:
            if subprocess.run(unit, capture_output=True, timeout=10).returncode == 0:
                return None
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        subprocess.Popen(
            command, start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        return f"Could not start Spotify: {exc}"
    return None


def pick_font(root: tk.Misc) -> str:
    from tkinter import font as tkfont

    families = set(tkfont.families(root))
    for name in ("Inter", "Ubuntu", "Noto Sans", "Cantarell", "DejaVu Sans"):
        if name in families:
            return name
    return "Helvetica"


def ago(ts: int, now: float) -> str:
    if ts <= 0:
        return ""
    secs = max(0, int(now - ts))
    if secs < 60:
        return "now"
    if secs < 3600:
        return f"{secs // 60} min"
    if secs < 86400:
        return f"{secs // 3600} h"
    return f"{secs // 86400} d"


def ellipsize(text: str, measure: Callable[[str], int], width: int) -> str:
    """Shorten text to fit `width` pixels, ending in an ellipsis if cut."""
    if measure(text) <= width:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if measure(text[:mid].rstrip() + "…") <= width:
            low = mid
        else:
            high = mid - 1
    return text[:low].rstrip() + "…"


def wrap_ellipsize(text: str, measure: Callable[[str], int], width: int, lines: int) -> str:
    """Wrap text at words into at most `lines` lines; the last one is cut."""
    words = text.split()
    out: list[str] = []
    while words and len(out) < lines - 1:
        line = words.pop(0)
        while words and measure(f"{line} {words[0]}") <= width:
            line += " " + words.pop(0)
        out.append(ellipsize(line, measure, width))
    if words:
        out.append(ellipsize(" ".join(words), measure, width))
    return "\n".join(out)


class Tooltip:
    """Small label shown after hovering over (or focusing) a widget."""

    DELAY_MS = 500

    def __init__(self, widget: tk.Widget, text: str = "", font: Any = None) -> None:
        self.widget = widget
        self.text = text
        self.font = font
        self._job: str | None = None
        self._tip: tk.Toplevel | None = None
        for event in ("<Enter>", "<FocusIn>"):
            widget.bind(event, self._schedule, add="+")
        for event in ("<Leave>", "<FocusOut>", "<ButtonPress>", "<Unmap>", "<Destroy>"):
            widget.bind(event, self._hide, add="+")

    def _schedule(self, _event: Any = None) -> None:
        self._hide()
        if self.text:
            self._job = self.widget.after(self.DELAY_MS, self._show)

    def _show(self) -> None:
        self._job = None
        tip = self._tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        tk.Label(
            tip, text=self.text, bg="#242424", fg="#f2f2f2", font=self.font,
            padx=8, pady=4, justify="left", wraplength=360,
        ).pack()
        tip.update_idletasks()
        x = min(self.widget.winfo_rootx(), tip.winfo_screenwidth() - tip.winfo_reqwidth() - 4)
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        if y + tip.winfo_reqheight() > tip.winfo_screenheight():
            y = self.widget.winfo_rooty() - tip.winfo_reqheight() - 6
        tip.wm_geometry(f"+{max(0, x)}+{max(0, y)}")

    def _hide(self, _event: Any = None) -> None:
        if self._job is not None:
            self.widget.after_cancel(self._job)
            self._job = None
        if self._tip is not None:
            self._tip.destroy()
            self._tip = None


class GlassButton(tk.Label):
    """Button using pre-rendered glass tiles (normal + hover). Reachable with
    Tab and pressed with Space or Enter, like any other button."""

    def __init__(
        self,
        parent: tk.Misc,
        images: tuple[tk.PhotoImage, tk.PhotoImage],
        command: Callable[[], None],
        bg: str,
        tip: str = "",
        tip_font: Any = None,
        **kw: Any,
    ) -> None:
        super().__init__(
            parent, image=images[0], bg=bg, bd=0, cursor="hand2", takefocus=1,
            padx=0, pady=0, highlightthickness=2, highlightbackground=bg,
            highlightcolor="#f2f2f2", **kw,
        )
        self.images = images
        self.command = command
        self._hover = False
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<ButtonRelease-1>", self._click)
        for key in ("<Return>", "<KP_Enter>", "<space>"):
            self.bind(key, self._press)
        self.tooltip = Tooltip(self, tip, tip_font)

    def set_images(self, images: tuple[tk.PhotoImage, tk.PhotoImage]) -> None:
        if images is not self.images:
            self.images = images
            self.configure(image=images[1 if self._hover else 0])

    def _set_hover(self, on: bool) -> None:
        self._hover = on
        self.configure(image=self.images[1 if on else 0])

    def _click(self, event: Any) -> None:
        if 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height():
            self.command()

    def _press(self, _event: Any) -> str:
        self.command()
        return "break"


class StatusWindow:
    BG = glass.BG
    TEXT = "#f2f2f2"
    MUTED = "#a3a3a3"
    LINE = "#242424"
    WARN = glass.WARN
    ENTRY_BG = "#0b0b0b"
    WIDTH = COVER_SIZE
    ROWS = 6  # history rows
    CHOICES = 5  # match rows
    TITLES = {
        "status": "Connection", "history": "History", "match": "Which song is it?",
        "settings": "Settings", "lastfm": "Last.fm alt account",
    }

    def __init__(
        self,
        root: tk.Tk,
        engine: Engine,
        log: logging.Logger,
        holder: dict[str, Any],
    ) -> None:
        self.root = root
        self.engine = engine
        self.log = log
        self.holder = holder
        self.on_quit: Callable[[], None] | None = None
        self.font = pick_font(root)
        self._shown: dict[str, Any] = {}
        self._fonts: dict[tuple[str, int, str], Any] = {}
        self._images: dict[Any, tk.PhotoImage] = {}
        self._cover_seq = -1
        self._jobs: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._checking = False
        self._leave_job: str | None = None
        self._match_track: tuple[str, str] = ("", "")
        self._match_run = 0
        self._lastfm_login: tuple[str, str, str] | None = None  # (key, secret, token)
        self.view = ""
        self._build()
        self.show_view("home" if engine.cfg.get("listenbrainz_user") else "welcome")

    # ---------------------------------------------------------------- helpers
    def _photo(self, key: Any, draw: Callable[[], Any]) -> tk.PhotoImage:
        if key not in self._images:
            self._images[key] = tk.PhotoImage(
                master=self.root, data=glass.png_b64(draw()), format="png")
        return self._images[key]

    def _tile(self, glyph: Any, size: int) -> tuple[tk.PhotoImage, tk.PhotoImage]:
        return tuple(  # type: ignore[return-value]
            self._photo(
                (glyph, size, h),
                lambda h=h: glass.glass(size, size, size * 3 // 10, glyph, bg=self.BG, hover=h))
            for h in (False, True))

    def _pill(
        self, width: int, glyph: Any = None, primary: bool = False
    ) -> tuple[tk.PhotoImage, tk.PhotoImage]:
        return tuple(  # type: ignore[return-value]
            self._photo(
                ("pill", width, glyph, primary, h),
                lambda h=h: glass.pill(width, 42, glyph, self.BG, h, primary))
            for h in (False, True))

    def _f(self, size: int, weight: str = "normal") -> tuple[str, int, str]:
        return (self.font, size, weight)

    def _measure(self, size: int, weight: str = "normal") -> Callable[[str], int]:
        from tkinter import font as tkfont

        spec = self._f(size, weight)
        if spec not in self._fonts:
            self._fonts[spec] = tkfont.Font(root=self.root, font=spec)
        return self._fonts[spec].measure

    def _label(
        self, parent: tk.Misc, size: int = 10, color: str | None = None,
        weight: str = "normal", **kw: Any,
    ) -> tk.Label:
        kw.setdefault("anchor", "w")
        kw.setdefault("justify", "left")
        return tk.Label(
            parent, bg=self.BG, fg=color or self.TEXT, font=self._f(size, weight), bd=0, **kw)

    def _frame(self, parent: tk.Misc) -> tk.Frame:
        return tk.Frame(parent, bg=self.BG)

    def _icon(self, parent: tk.Misc, glyph: Any, command: Any, tip: str, size: int = 32) -> GlassButton:
        return GlassButton(parent, self._tile(glyph, size), command, self.BG, tip, self._f(9))

    def _button(
        self, parent: tk.Misc, text: str, command: Any, width: int,
        glyph: Any = None, primary: bool = False,
    ) -> GlassButton:
        return GlassButton(
            parent, self._pill(width, glyph, primary), command, self.BG, text=text,
            compound="center", font=self._f(10, "bold"), fg="#000000" if primary else self.TEXT)

    def _text(
        self, label: tk.Label, text: str, size: int, weight: str = "normal",
        width: int | None = None, lines: int = 1, **options: Any,
    ) -> None:
        """Set a label's text, cut to fit; does nothing if it is unchanged."""
        value = (text, width, tuple(options.items()))
        if self._shown.get(str(label)) != value:
            self._shown[str(label)] = value
            fitted = wrap_ellipsize(text, self._measure(size, weight), width or self.WIDTH, lines)
            label.configure(text=fitted, **options)

    def _background(self, work: Callable[[], Any], done: Callable[[Any, Exception | None], None]) -> None:
        def run() -> None:
            result, error = None, None
            try:
                result = work()
            except Exception as exc:
                error = exc
            self._jobs.put(lambda: done(result, error))

        threading.Thread(target=run, name="window-work", daemon=True).start()

    # ---------------------------------------------------------------- layout
    def _build(self) -> None:
        root = self.root
        root.title("ghost-tray")
        root.configure(bg=self.BG)
        root.resizable(False, False)
        try:
            root.iconphoto(True, self._photo("icon", lambda: glass.tray_icon("mirroring")))
        except tk.TclError:
            pass
        outer = tk.Frame(root, bg=self.BG, padx=18, pady=14)
        outer.pack(fill="both", expand=True)
        # Fixed width so the window doesn't jump around as text changes.
        tk.Frame(outer, bg=self.BG, width=self.WIDTH, height=0).pack()

        self.header = self._frame(outer)
        self.back_button = self._icon(self.header, glass.back, self._back, "Back")
        self.logo = tk.Label(
            self.header, bg=self.BG, bd=0,
            image=self._photo("logo", lambda: glass.glass(28, 28, 8, glass.ghost)))
        self.heading = self._label(self.header, 12, weight="bold")
        self._icon(self.header, glass.power, self._quit, "Quit (pauses Spotify first)").pack(side="right")
        self.nav = self._frame(self.header)
        for glyph, view, tip in (
            (glass.history, "history", "History"),
            (glass.shrink, "mini", "Mini bar"),
            (glass.gear, "settings", "Settings"),
        ):
            self._icon(self.nav, glyph, lambda v=view: self.show_view(v), tip).pack(side="left")

        self.body = self._frame(outer)
        self.views = {
            name: self._frame(self.body)
            for name in (
                "main", "status", "history", "match", "settings", "lastfm", "welcome", "mini")
        }
        self._build_main(self.views["main"])
        self._build_status(self.views["status"])
        self._build_history(self.views["history"])
        self._build_match(self.views["match"])
        self._build_settings(self.views["settings"])
        self._build_lastfm(self.views["lastfm"])
        self._build_welcome(self.views["welcome"])
        self._build_mini(self.views["mini"])
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.bind("<Escape>", lambda e: self.view != "welcome" and self._back())

    def _build_main(self, view: tk.Frame) -> None:
        self.no_cover = self._photo("no-cover", lambda: glass.cover(None, COVER_SIZE, self.BG))
        self.cover_label = tk.Label(view, image=self.no_cover, bg=self.BG, bd=0)
        self.cover_label.pack()
        self.title_label = self._label(view, 17, weight="bold")
        self.title_label.pack(fill="x", pady=(12, 0))
        self.title_tip = Tooltip(self.title_label, font=self._f(9))
        self.artist_label = self._label(view, 12, self.MUTED)
        self.artist_label.pack(fill="x", pady=(2, 0))
        self.bar = tk.Canvas(view, width=self.WIDTH, height=4, bg=self.BG, highlightthickness=0, bd=0)
        self.bar.pack(pady=(12, 5))
        times = self._frame(view)
        times.pack(fill="x")
        self.elapsed = self._label(times, 9, self.MUTED)
        self.elapsed.pack(side="left")
        self.length = self._label(times, 9, self.MUTED)
        self.length.pack(side="right")
        self.state_label = self._label(times, 9, self.TEXT, anchor="center", justify="center")
        self.state_label.pack(fill="x", expand=True)
        row = self._frame(view)
        row.pack(fill="x", pady=(12, 0))
        self.toggle_button = self._button(row, "Pause mirroring", self._toggle, 200, glass.pause, True)
        self.toggle_button.pack(side="left")
        self.wrong_button = self._button(row, "Wrong song?", self._open_match, 134)
        self.wrong_button.pack(side="right")
        self.links = GlassButton(
            view, self._blank(), lambda: self.show_view("status"), self.BG,
            "Show the connection step by step", self._f(9), text="", compound="center",
            fg=self.MUTED, font=self._f(9))
        self.links.pack(pady=(8, 0))

    def _blank(self) -> tuple[tk.PhotoImage, tk.PhotoImage]:
        from PIL import Image

        img = self._photo("blank", lambda: Image.new("RGBA", (220, 20), (0, 0, 0, 255)))
        return (img, img)

    def _build_status(self, view: tk.Frame) -> None:
        self.status_title = self._label(view, 16, weight="bold")
        self.status_title.pack(fill="x", pady=(6, 0))
        self.status_note = self._label(view, 10, self.MUTED)
        self.status_note.pack(fill="x", pady=(4, 14))
        self.steps: list[tuple[tk.Label, tk.Frame | None, tk.Label]] = []
        names = ("Your music app", "ListenBrainz", "Match", "Spotify", "Silent playback")
        for i, name in enumerate(names):
            row = self._frame(view)
            row.pack(fill="x")
            rail = tk.Frame(row, bg=self.BG, width=28)
            rail.pack(side="left", fill="y")
            mark = tk.Label(rail, bg=self.BG, bd=0)
            mark.pack()
            line = None
            if i < len(names) - 1:
                line = tk.Frame(rail, bg=self.LINE, width=2)
                line.pack(fill="y", expand=True)
            text = self._frame(row)
            text.pack(side="left", fill="x", expand=True, padx=(12, 0), pady=(3, 16))
            self._label(text, 11, weight="bold", text=name).pack(fill="x")
            detail = self._label(text, 9, self.MUTED)
            detail.pack(fill="x", pady=(2, 0))
            self.steps.append((mark, line, detail))
        row = self._frame(view)
        row.pack(fill="x", pady=(6, 0))
        self._button(row, "Open Spotify", self._open_spotify, 170, primary=True).pack(side="left")
        self._button(row, "Try again", self._retry, 164).pack(side="right")

    def _build_history(self, view: tk.Frame) -> None:
        self._label(view, 10, self.MUTED, text="What was mirrored, and why anything was not.").pack(
            fill="x", pady=(6, 10))
        self.rows: list[tuple[tk.Label, tk.Label, tk.Label, tk.Label, Tooltip]] = []
        self.row_lines: list[tk.Frame] = []
        for _ in range(self.ROWS):
            line = tk.Frame(view, bg=self.LINE, height=1)
            line.pack(fill="x")
            self.row_lines.append(line)
            row = self._frame(view)
            row.pack(fill="x", pady=8)
            side = self._frame(row)
            side.pack(side="right")
            outcome = self._label(side, 9, weight="bold", anchor="e")
            outcome.pack(fill="x")
            when = self._label(side, 9, self.MUTED, anchor="e")
            when.pack(fill="x")
            text = self._frame(row)
            text.pack(side="left", fill="x", expand=True)
            name = self._label(text, 10, weight="bold")
            name.pack(fill="x")
            artist = self._label(text, 9, self.MUTED)
            artist.pack(fill="x")
            self.rows.append((name, artist, outcome, when, Tooltip(name, font=self._f(9))))

    def _build_match(self, view: tk.Frame) -> None:
        self.match_intro = self._label(view, 10, self.MUTED)
        self.match_intro.pack(fill="x", pady=(6, 10))
        self.choices: list[tuple[GlassButton, dict[str, Any]]] = []
        self.match_list = self._frame(view)
        self.match_list.pack(fill="x")
        self.match_message = self._label(view, 10, self.MUTED)
        self.match_message.pack(fill="x", pady=(6, 10))
        row = self._frame(view)
        row.pack(fill="x")
        self._button(row, "Never mirror it", lambda: self._choose(None), 170).pack(side="left")
        self._button(row, "Match by itself", lambda: self._choose(None, True), 164).pack(side="right")

    def _entry(self, parent: tk.Misc, var: tk.StringVar, submit: Any, show: str = "", **kw: Any) -> tk.Entry:
        entry = tk.Entry(
            parent, textvariable=var, show=show, bg=self.ENTRY_BG, fg=self.TEXT,
            insertbackground=self.TEXT, relief="flat", bd=6, highlightthickness=1,
            highlightbackground="#3a3a3a", highlightcolor=self.TEXT, **kw)
        for key in ("<Return>", "<KP_Enter>"):
            entry.bind(key, lambda e: submit())
        return entry

    def _build_settings(self, view: tk.Frame) -> None:
        self.vars: dict[str, tk.StringVar] = {}
        grid = self._frame(view)
        grid.pack(fill="x", pady=(8, 0))
        grid.grid_columnconfigure(0, weight=1)
        for i, (key, title, hint, show) in enumerate(SETTINGS):
            var = self.vars[key] = tk.StringVar()
            self._label(grid, 10, weight="bold", text=title).grid(
                row=i * 2, column=0, sticky="w", pady=(12 if i else 0, 0))
            self._label(grid, 9, self.MUTED, text=hint).grid(row=i * 2 + 1, column=0, sticky="w")
            self._entry(grid, var, self._save_settings, show or "", width=15, font=self._f(10)).grid(
                row=i * 2, column=1, rowspan=2, sticky="e", pady=(12 if i else 0, 0))
        self.settings_message = self._label(view, 9, self.MUTED)
        self.settings_message.pack(fill="x", pady=(12, 6))
        self._button(view, "Save", self._save_settings, self.WIDTH - 4, primary=True).pack()
        self._button(
            view, "Last.fm alt account…", lambda: self.show_view("lastfm"), self.WIDTH - 4,
        ).pack(pady=(8, 0))

    def _build_lastfm(self, view: tk.Frame) -> None:
        self._label(view, 9, self.MUTED, text=LASTFM_HELP).pack(fill="x", pady=(6, 0))
        self.lastfm_vars: dict[str, tk.StringVar] = {}
        grid = self._frame(view)
        grid.pack(fill="x", pady=(8, 0))
        grid.grid_columnconfigure(0, weight=1)
        for i, (key, title, hint, show) in enumerate(LASTFM_SETTINGS):
            var = self.lastfm_vars[key] = tk.StringVar()
            self._label(grid, 10, weight="bold", text=title).grid(
                row=i * 2, column=0, sticky="w", pady=(12 if i else 0, 0))
            self._label(grid, 9, self.MUTED, text=hint).grid(row=i * 2 + 1, column=0, sticky="w")
            self._entry(grid, var, self._save_lastfm, show or "", width=15, font=self._f(10)).grid(
                row=i * 2, column=1, rowspan=2, sticky="e", pady=(12 if i else 0, 0))
        self.lastfm_on = tk.BooleanVar()
        tk.Checkbutton(
            view, text="Scrobble songs that aren't on Spotify", variable=self.lastfm_on,
            bg=self.BG, fg=self.TEXT, activebackground=self.BG, activeforeground=self.TEXT,
            selectcolor=self.ENTRY_BG, highlightthickness=0, bd=0, font=self._f(10),
            anchor="w",
        ).pack(fill="x", pady=(12, 0))
        self.lastfm_status = self._label(view, 9, self.MUTED)
        self.lastfm_status.pack(fill="x", pady=(10, 0))
        self.lastfm_message = self._label(view, 9, self.MUTED)
        self.lastfm_message.pack(fill="x", pady=(4, 6))
        row = self._frame(view)
        row.pack(fill="x")
        half = (self.WIDTH - 12) // 2
        self.lastfm_connect = self._button(row, "Connect", self._connect_lastfm, half)
        self.lastfm_connect.pack(side="left")
        self._button(row, "Save", self._save_lastfm, half, primary=True).pack(side="right")

    def _build_welcome(self, view: tk.Frame) -> None:
        # step 1: who are you
        one = self.welcome_user = self._frame(view)
        self._label(one, 18, weight="bold", text="Who are you on\nListenBrainz?").pack(
            fill="x", pady=(16, 8))
        self._label(
            one, 10, self.MUTED, wraplength=self.WIDTH,
            text="ghost-tray follows what this account is playing and starts it silently in Spotify.",
        ).pack(fill="x", pady=(0, 18))
        self._label(one, 10, weight="bold", text="Username").pack(fill="x", pady=(0, 6))
        self.welcome_name = tk.StringVar()
        self.welcome_entry = self._entry(one, self.welcome_name, self._welcome_next, font=self._f(12))
        self.welcome_entry.pack(fill="x", ipady=4)
        self.welcome_message = self._label(one, 9, self.MUTED)
        self.welcome_message.pack(fill="x", pady=(8, 24))
        self._button(one, "Next: connect Spotify", self._welcome_next, self.WIDTH - 4, primary=True).pack()
        # step 2: Spotify
        two = self.welcome_spotify = self._frame(view)
        self.connect_title = self._label(two, 18, weight="bold")
        self.connect_title.pack(fill="x", pady=(16, 8))
        self.connect_note = self._label(two, 10, self.MUTED)
        self.connect_note.pack(fill="x", pady=(0, 24))
        self._button(two, "Open Spotify", self._open_spotify, 170).pack(side="left")
        self._button(two, "Finish", lambda: self.show_view("home"), 164, primary=True).pack(side="right")
        one.pack(fill="x")

    def _build_mini(self, view: tk.Frame) -> None:
        self.no_thumb = self._photo("no-thumb", lambda: glass.cover(None, 44, self.BG))
        self.mini_cover = tk.Label(view, image=self.no_thumb, bg=self.BG, bd=0)
        self.mini_cover.pack(side="left")
        self._icon(view, glass.grow, lambda: self.show_view("home"), "Full window", 40).pack(side="right")
        self.mini_toggle = self._icon(view, glass.pause, self._toggle, "Pause mirroring", 40)
        self.mini_toggle.pack(side="right", padx=(0, 4))
        text = self._frame(view)
        text.pack(side="left", fill="x", expand=True, padx=(12, 8))
        self.mini_title = self._label(text, 11, weight="bold")
        self.mini_title.pack(fill="x")
        self.mini_artist = self._label(text, 9, self.MUTED)
        self.mini_artist.pack(fill="x")

    # ---------------------------------------------------------------- views
    def show_view(self, name: str) -> None:
        if self._leave_job is not None:
            self.root.after_cancel(self._leave_job)
            self._leave_job = None
        self._checking = False  # leaving a form cancels a running check
        self._match_run += 1
        self.view = name
        if name == "settings":
            self._load_settings()
            self._text(self.settings_message, "", 9)
        if name == "lastfm":
            self._load_lastfm()
            self._lastfm_say("", False)
        self.header.pack_forget()
        self.body.pack_forget()
        if name != "mini":
            self.header.pack(fill="x", pady=(0, 10))
        self.body.pack(fill="x")
        for widget in (self.back_button, self.logo, self.heading, self.nav):
            widget.pack_forget()
        self.heading.configure(text=self.TITLES.get(name, "ghost-tray"))
        (self.back_button if name in self.TITLES else self.logo).pack(side="left")
        self.heading.pack(side="left", padx=(8, 0))
        if name == "home":
            self.nav.pack(side="right")
        self.refresh_now()
        if name == "welcome":
            self.welcome_entry.focus_set()
        else:
            self.root.focus_set()

    def _panel(self, snap: Snapshot) -> str:
        """The frame for the current view: home becomes the signal path while
        something needs fixing."""
        if self.view != "home":
            return self.view
        return "status" if snap.state == "error" and not snap.paused else "main"

    # ---------------------------------------------------------------- actions
    def _toggle(self) -> None:
        self.engine.set_paused(not self.engine.paused)
        self.refresh_now()

    def _quit(self) -> None:
        if self.on_quit:
            self.on_quit()

    def _on_close(self) -> None:
        # With a visible tray icon, closing the window only hides it; without
        # one there would be no way back, so it ends the app.
        if self.holder.get("can_hide") and tray_host_available():
            self.hide()
        else:
            self._quit()

    def _retry(self) -> None:
        self.engine.wake()
        self._text(self.status_note, "Checking again…", 10)

    def _open_spotify(self) -> None:
        note = self.connect_note if self.view == "welcome" else self.status_note
        self._text(note, "Opening Spotify…", 10)

        def done(problem: str | None, error: Exception | None) -> None:
            if problem or error:
                self._text(note, problem or str(error), 10, lines=3)

        self._background(open_spotify, done)

    # ---------------------------------------------------------------- matching
    def _open_match(self) -> None:
        snap = self.engine.snapshot()
        if not snap.name:
            return
        self._match_track = track = (snap.name, snap.artist)
        self.show_view("match")
        run = self._match_run
        self._text(self.match_intro, f"{snap.name} by {snap.artist}", 10, lines=2)
        self._text(self.match_message, "Searching Spotify…", 10, lines=2)
        self._fill_choices([])

        def done(items: list[dict[str, Any]] | None, error: Exception | None) -> None:
            if run != self._match_run:
                return
            if error is not None:
                self.log.info("search for a manual match failed: %s", error)
                self._text(self.match_message, "Spotify can't be searched right now.", 10, lines=2)
                return
            self._fill_choices((items or [])[: self.CHOICES])
            self._text(
                self.match_message,
                "Your choice is remembered for this song." if items else "Spotify found nothing.",
                10, lines=2)

        self._background(lambda: self.engine.bridge.search(*track), done)

    def _fill_choices(self, items: list[dict[str, Any]]) -> None:
        for button, _ in self.choices:
            button.destroy()
        self.choices = []
        chosen, current = self.engine.match_choice(*self._match_track)
        width = self.WIDTH - 4
        for item in items:
            duration = clock(int(item.get("duration_ms") or 0))
            picked = chosen and current is not None and current["uri"] == item["uri"]
            name = ellipsize(str(item.get("name") or ""), self._measure(10, "bold"), width - 100)
            artist = ellipsize(str(item.get("artist") or ""), self._measure(10, "bold"), width - 90)
            button = GlassButton(
                self.match_list,
                tuple(  # type: ignore[arg-type]
                    self._photo(("choice", h), lambda h=h: glass.pill(width, 54, None, self.BG, h))
                    for h in (False, True)),
                lambda i=item: self._choose(i), self.BG,
                text=f"{'✓ ' if picked else ''}{name}  {duration}\n{artist}", compound="center",
                font=self._f(10, "bold" if picked else "normal"), fg=self.TEXT)
            button.pack(pady=(0, 4))
            self.choices.append((button, item))

    def _choose(self, item: dict[str, Any] | None, automatic: bool = False) -> None:
        try:
            self.engine.choose_match(*self._match_track, item, automatic)
        except OSError as exc:
            self._text(self.match_message, f"Could not save: {exc}", 10, lines=2)
            return
        self.show_view("home")

    def _back(self) -> None:
        self.show_view("settings" if self.view == "lastfm" else "home")

    # ---------------------------------------------------------------- Last.fm
    def _load_lastfm(self) -> None:
        cfg = self.engine.cfg
        for key, var in self.lastfm_vars.items():
            var.set(str(cfg.get(key) or ""))
        self.lastfm_on.set(bool(cfg.get("lastfm_alt_enabled")))
        self._lastfm_login = None
        self.lastfm_connect.configure(text="Connect")
        self._refresh_lastfm()

    def _refresh_lastfm(self) -> None:
        self._text(self.lastfm_status, self.engine.alt_status(), 9, lines=2)

    def _lastfm_say(self, text: str, error: bool) -> None:
        self._text(self.lastfm_message, text, 9, lines=3, fg=self.WARN if error else self.MUTED)

    def _lastfm_values(self) -> dict[str, Any]:
        values: dict[str, Any] = {k: v.get().strip() for k, v in self.lastfm_vars.items()}
        values["lastfm_alt_enabled"] = bool(self.lastfm_on.get())
        cfg = self.engine.cfg
        # A session belongs to one API key and one account: changing either
        # means connecting again.
        if (
            values["lastfm_alt_api_key"] != cfg.get("lastfm_alt_api_key")
            or values["lastfm_alt_api_secret"] != cfg.get("lastfm_alt_api_secret")
            or (values["lastfm_alt_user"].casefold()
                != str(cfg.get("lastfm_alt_user") or "").casefold())
        ):
            values["lastfm_alt_session_key"] = ""
        return values

    def _save_lastfm(self) -> None:
        values = self._lastfm_values()
        try:
            self.engine.apply_settings(values)
        except Exception as exc:
            self._lastfm_say(f"Could not save: {exc}", True)
            return
        self._load_lastfm()
        if values["lastfm_alt_enabled"] and not self.engine.cfg.get("lastfm_alt_session_key"):
            self._lastfm_say("Saved. Press Connect to link the account.", False)
        else:
            self._lastfm_say("Saved", False)

    def _connect_lastfm(self) -> None:
        if self._checking:
            return
        if self._lastfm_login is not None:
            self._finish_lastfm()
            return
        values = self._lastfm_values()
        key, secret = values["lastfm_alt_api_key"], values["lastfm_alt_api_secret"]
        if not key or not secret:
            self._lastfm_say("Fill in the API key and shared secret first.", True)
            return
        self._checking = True
        self._lastfm_say("Asking Last.fm…", False)

        def start() -> tuple[str, str]:
            client = lastfm.LastfmClient(key, secret)
            token = client.get_token()
            url = client.auth_url(token)
            import webbrowser

            try:
                webbrowser.open(url)
            except Exception:
                pass
            return token, url

        def done(result: tuple[str, str] | None, error: Exception | None) -> None:
            self._checking = False
            if self.view != "lastfm":
                return
            if error is not None or result is None:
                self._lastfm_say(f"Last.fm said no: {error}", True)
                return
            token, url = result
            self._lastfm_login = (key, secret, token)
            self.lastfm_connect.configure(text="Finish")
            who = values["lastfm_alt_user"] or "your alt account"
            self._lastfm_say(
                f"In the browser, log in as {who} and allow access, then press Finish. "
                f"No browser? Open {url}", False)
            self.log.info("Last.fm login page: %s", url)

        self._background(start, done)

    def _finish_lastfm(self) -> None:
        assert self._lastfm_login is not None
        key, secret, token = self._lastfm_login
        values = self._lastfm_values()
        wanted = values["lastfm_alt_user"]
        self._checking = True
        self._lastfm_say("Checking with Last.fm…", False)

        def done(result: tuple[str, str] | None, error: Exception | None) -> None:
            self._checking = False
            if self.view != "lastfm":
                return
            if error is not None or result is None:
                text = str(error)
                if getattr(error, "code", 0) == 14:  # token not authorised yet
                    text = "Access isn't allowed yet. Allow it in the browser, then press Finish."
                self._lastfm_say(text, True)
                return
            session_key, name = result
            if wanted and name and name.casefold() != wanted.casefold():
                self._lastfm_login = None
                self.lastfm_connect.configure(text="Connect")
                self._lastfm_say(
                    f"You allowed access as {name}, not {wanted}. Log out of Last.fm, "
                    f"log in as {wanted}, and press Connect again.", True)
                return
            updates = {
                **values,
                "lastfm_alt_api_key": key,
                "lastfm_alt_api_secret": secret,
                "lastfm_alt_session_key": session_key,
                "lastfm_alt_user": name or wanted,
                "lastfm_alt_enabled": True,
            }
            try:
                self.engine.apply_settings(updates)
            except Exception as exc:
                self._lastfm_say(f"Could not save: {exc}", True)
                return
            self._load_lastfm()
            self._lastfm_say("Connected. Songs Spotify doesn't have will be scrobbled here.", False)

        self._background(lambda: lastfm.LastfmClient(key, secret).get_session(token), done)

    # ---------------------------------------------------------------- settings
    def _load_settings(self) -> None:
        """Fill the fields from the saved settings (drops unsaved edits)."""
        for key, var in self.vars.items():
            value = self.engine.cfg.get(key, "")
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            var.set(str(value))

    def _submit(
        self, values: dict[str, str], say: Callable[[str, bool], None], saved: Callable[[str], None]
    ) -> None:
        """Check the values, then the account online, then save."""
        if self._checking:
            return
        old = self.engine.cfg
        try:
            cfg = validate_config({**old, **values}, require_user=True, strict=True)
        except ConfigError as exc:
            say(f"{exc}.", True)
            return

        def save(message: str) -> None:
            try:
                self.engine.apply_settings(values)
            except Exception as exc:
                say(f"Could not save: {exc}", True)
                return
            saved(message)

        user, token = cfg["listenbrainz_user"], cfg["listenbrainz_token"]
        if (user, token) == (old.get("listenbrainz_user"), old.get("listenbrainz_token")):
            save("Saved")
            return
        self._checking = True
        view = self.view
        say("Checking your account…", False)

        def done(problem: str | None, error: Exception | None) -> None:
            if not self._checking or self.view != view:
                return  # the form was closed: treat it as cancelled
            self._checking = False
            if error is not None:  # offline: don't block saving
                self.log.info("could not check the account: %s", error)
                save("Saved, but ListenBrainz can't be reached to check the name")
            elif problem:
                say(problem, True)
            else:
                save("Saved")

        self._background(lambda: self.engine.check_account(user, token), done)

    def _save_settings(self) -> None:
        def say(text: str, error: bool) -> None:
            self._text(self.settings_message, text, 9, lines=3, fg=self.WARN if error else self.MUTED)

        def saved(message: str) -> None:
            self._load_settings()  # show the values as they were stored
            say(message, False)
            if self._leave_job is not None:
                self.root.after_cancel(self._leave_job)
            self._leave_job = self.root.after(
                1200 if message == "Saved" else 3500, lambda: self.show_view("home"))

        self._submit({k: v.get().strip() for k, v in self.vars.items()}, say, saved)

    def _welcome_next(self) -> None:
        def say(text: str, error: bool) -> None:
            self._text(self.welcome_message, text, 9, lines=3, fg=self.WARN if error else self.MUTED)

        def saved(_message: str) -> None:
            self.welcome_user.pack_forget()
            self.welcome_spotify.pack(fill="x")
            self.refresh_now()

        self._submit({"listenbrainz_user": self.welcome_name.get().strip()}, say, saved)

    # ---------------------------------------------------------------- window
    def show(self) -> None:
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.attributes("-topmost", True)
            self.root.after(200, lambda: self.root.attributes("-topmost", False))
        except tk.TclError:
            pass
        self.refresh_now()

    def hide(self) -> None:
        self.root.withdraw()

    def start_poll(self) -> None:
        self._poll()

    def run_jobs(self) -> None:
        while True:
            try:
                job = self._jobs.get_nowait()
            except queue.Empty:
                return
            job()

    def _poll(self) -> None:
        try:
            if self.holder.get("quit"):
                self.root.destroy()
                return
            self.run_jobs()
            if self.holder.get("show"):
                self.holder["show"] = False
                self.show()
            elif self.root.state() != "withdrawn":
                self.refresh_now()
        except tk.TclError:
            return
        finally:
            try:
                self.root.after(250, self._poll)
            except tk.TclError:
                pass

    # ---------------------------------------------------------------- refresh
    def refresh_now(self) -> None:
        snap = self.engine.snapshot()
        panel = self._panel(snap)
        if self._shown.get("panel") != panel:
            self._shown["panel"] = panel
            for name, frame in self.views.items():
                if name != panel:
                    frame.pack_forget()
            self.views[panel].pack(fill="x")
        self._refresh_cover(snap)
        refresh = {
            "main": self._refresh_main, "status": self._refresh_status,
            "history": self._refresh_history, "welcome": self._refresh_welcome,
            "mini": self._refresh_mini, "lastfm": lambda _snap: self._refresh_lastfm(),
        }.get(panel)
        if refresh is not None:
            refresh(snap)

    def _refresh_cover(self, snap: Snapshot) -> None:
        if snap.cover_seq == self._cover_seq:
            return
        self._cover_seq = snap.cover_seq
        big, small = self.no_cover, self.no_thumb
        if snap.cover:
            try:
                big = tk.PhotoImage(
                    master=self.root, data=base64.b64encode(snap.cover).decode("ascii"), format="png")
                small = tk.PhotoImage(
                    master=self.root, data=glass.png_b64(glass.thumbnail(snap.cover, 44)), format="png")
            except (tk.TclError, OSError, ValueError):
                big, small = self.no_cover, self.no_thumb
        self.cover_label.configure(image=big)
        self.mini_cover.configure(image=small)
        self._cover_images = (big, small)  # Tk does not keep them alive

    def _headline(self, snap: Snapshot) -> tuple[str, str, str]:
        """(title, artist, one line about what is going on)"""
        if snap.paused:
            status = snap.note or "Paused"
        elif snap.state == "mirroring":
            volume = self.engine.volume
            status = snap.note or ("Mirroring silently" if volume == 0 else f"Mirroring at {volume}%")
        else:
            status = snap.note
        if snap.name:
            return snap.name, snap.artist, status
        if snap.paused:
            return "Paused", "Resume to mirror again", snap.note
        return "Nothing playing", "Waiting for ListenBrainz", status

    def _refresh_main(self, snap: Snapshot) -> None:
        title, artist, status = self._headline(snap)
        self._text(self.title_label, title, 17, "bold", lines=2)
        self._text(self.artist_label, artist, 12)
        self.title_tip.text = f"{title}\n{artist}" if snap.name else ""
        playing = snap.duration_ms > 0
        self._text(self.elapsed, clock(snap.position_ms) if playing else "", 9)
        self._text(self.length, clock(snap.duration_ms) if playing else "", 9)
        self._text(self.state_label, status, 9, width=self.WIDTH - (90 if playing else 0), lines=2)
        filled = round(self.WIDTH * snap.position_ms / snap.duration_ms) if playing else 0
        if self._shown.get("bar") != (playing, filled):
            self._shown["bar"] = (playing, filled)
            self.bar.delete("all")
            self.bar.create_rectangle(0, 0, self.WIDTH, 4, fill="#2a2a2a", outline="")
            if filled:
                self.bar.create_rectangle(0, 0, filled, 4, fill=self.TEXT, outline="")
        self.toggle_button.set_images(self._pill(200, glass.play if snap.paused else glass.pause, True))
        self._text(self.toggle_button, "Resume mirroring" if snap.paused else "Pause mirroring", 10, "bold")
        self._text(
            self.wrong_button, "Find it myself" if snap.state == "skipped" else "Wrong song?",
            10, "bold", fg=self.TEXT if snap.name else "#6b6b6b")
        # Shape as well as brightness, so it doesn't rely on shade alone.
        mark = {True: "●", False: "✕", None: "○"}
        self._text(
            self.links,
            f"{mark[snap.listenbrainz_ok]} ListenBrainz  ·  {mark[snap.spotify_ok]} Spotify", 9)

    def _refresh_status(self, snap: Snapshot) -> None:
        lb, spotify = snap.listenbrainz_ok, snap.spotify_ok
        song = f"{snap.name} by {snap.artist}" if snap.name else ""
        recognised = bool(lb and song)
        skipped = snap.state == "skipped"
        matched = snap.state == "mirroring" or (snap.paused and bool(song))
        steps = (
            ("ok", song) if recognised else ("wait", "Nothing playing that ListenBrainz knows of"),
            ("ok", "Answering") if lb else
            ("wait", "Not checked yet") if lb is None else ("bad", "Not answering, or it doesn't know this account"),
            ("bad", snap.note) if skipped else
            ("ok", "Found on Spotify") if matched else ("wait", "Checked when a song plays"),
            ("ok", "Connected") if spotify else
            ("bad", "Not open, or missing the ghost-bridge extension"),
            ("wait", "Paused by you") if snap.paused else
            ("ok", self._headline(snap)[2]) if snap.state == "mirroring" else
            ("wait", snap.note if recognised and not skipped and snap.state != "error" and snap.note
             else "Starts when everything above is ready"),
        )
        if snap.state == "error" and not snap.paused:
            title, note = "Not mirroring", snap.note
            if not spotify and lb is not False:
                title = "Spotify isn't connected"
                note = note.removeprefix("Spotify isn't connected. ")
            elif lb is False:
                title = "ListenBrainz isn't working"
        elif not spotify:
            title, note = "Spotify isn't connected", "Songs can't be mirrored until it is."
        else:
            title, note = "Everything is connected", self._headline(snap)[2] or "Waiting for music."
        self._text(self.status_title, title, 16, "bold", lines=2)
        if self._shown.get("status-note") != (title, note, snap.last_poll):
            # Not on every refresh: "Opening Spotify…" must stay readable.
            self._shown["status-note"] = (title, note, snap.last_poll)
            self._text(self.status_note, note, 10, lines=3)
        for i, ((state, detail), (mark, line, label)) in enumerate(zip(steps, self.steps)):
            if self._shown.get(f"step{i}") != state:
                self._shown[f"step{i}"] = state
                mark.configure(image=self._photo(("step", state), lambda s=state: glass.step(s)))
                if line is not None:
                    line.configure(bg=self.TEXT if state == "ok" else "#3a3a3a")
            self._text(label, detail, 9, width=self.WIDTH - 44, lines=2)

    def _refresh_history(self, snap: Snapshot) -> None:
        now = time.time()
        entries = [(h.name, h.artist, h.outcome, h.ok, h.at) for h in snap.history]
        # Older plays, from before ghost-tray was started.
        oldest = min((h.at for h in snap.history), default=now + 60) - 60
        seen = {(e[0], e[1]) for e in entries}
        entries += [
            (n, a, "Listened", True, float(at)) for n, a, at in snap.recent
            if at < oldest and (n, a) not in seen
        ]
        for i, (name_l, artist_l, outcome_l, when_l, tip) in enumerate(self.rows):
            if i < len(entries):
                name, artist, outcome, ok, at = entries[i]
            else:
                name, artist, outcome, ok, at = ("Nothing yet" if i == 0 else "", "", "", True, 0.0)
            self.row_lines[i].configure(bg=self.LINE if name else self.BG)
            room = self.WIDTH - self._measure(9, "bold")(outcome) - 16
            self._text(name_l, name, 10, "bold", width=room)
            self._text(artist_l, artist, 9, width=room)
            color = self.WARN if not ok else self.MUTED if outcome == "Listened" else self.TEXT
            self._text(outcome_l, outcome, 9, "bold", fg=color)
            self._text(when_l, ago(int(at), now), 9)
            tip.text = f"{name}\n{artist}" if artist else ""

    def _refresh_welcome(self, snap: Snapshot) -> None:
        self._text(
            self.connect_title,
            "Spotify is connected" if snap.spotify_ok else "Now open Spotify", 18, "bold", lines=2)
        if self._shown.get("connect") != snap.spotify_ok:
            self._shown["connect"] = snap.spotify_ok
            self._text(
                self.connect_note,
                "All set. Play something in your music app." if snap.spotify_ok else
                "If it is already open, close it completely and open it again. This page "
                "updates by itself.", 10, lines=4)

    def _refresh_mini(self, snap: Snapshot) -> None:
        title, artist, status = self._headline(snap)
        problem = snap.state != "mirroring" and bool(status)
        room = self.WIDTH - 44 - 2 * 46 - 24
        self._text(self.mini_title, title, 11, "bold", width=room)
        self._text(
            self.mini_artist, status if problem else artist, 9, width=room,
            fg=self.WARN if snap.state == "error" and not snap.paused else self.MUTED)
        self.mini_toggle.set_images(self._tile(glass.play if snap.paused else glass.pause, 40))
        self.mini_toggle.tooltip.text = "Resume mirroring" if snap.paused else "Pause mirroring"
