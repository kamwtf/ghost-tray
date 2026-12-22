"""Decide whether a search result really is the track ListenBrainz reports.

Title and artist must each be close enough on their own: a perfect artist can
not make up for a different song, and a live/remix/cover version is not the
same recording as the original.
"""
from __future__ import annotations

import difflib
import re
import unicodedata

MATCH_THRESHOLD = 0.75
MIN_TITLE = 0.8
MIN_ARTIST = 0.75

# "Song (Live)", "Song [Remix]" or "Song - Live at ..."
_BRACKETS = re.compile(r"[(\[]([^()\[\]]*)[)\]]")
_DASH = re.compile(r"\s[-–—]\s")
# Tags that describe the same recording.
_NEUTRAL = re.compile(
    r"^(feat|ft|featuring|with)\b"
    r"|\b(re-?master(ed)?|mono|stereo|explicit|clean|bonus track|deluxe|radio edit"
    r"|(album|single|original) (version|mix|edit))\b",
    re.I,
)
# Tags that describe a different recording.
_VARIANTS = {
    "live": r"\b(live|en vivo|ao vivo|unplugged|mtv)\b",
    "remix": r"\b(remix|rmx|rework|bootleg|mashup)\b",
    "acoustic": r"\bacoustic\b",
    "instrumental": r"\binstrumental\b",
    "karaoke": r"\b(karaoke|backing track|made famous|originally performed)\b",
    "cover": r"\b(cover|tribute|in the style of)\b",
    "demo": r"\bdemo\b",
    "speed": r"\b(sped up|slowed|nightcore|reverb)\b",
}
_FEAT = re.compile(r"\s(?:feat\.?|ft\.?|featuring)\s.*$", re.I)
_ARTIST_SPLIT = re.compile(
    r"\s*[,;/&+×]\s*|\s+(?:feat\.?|ft\.?|featuring|with|and|vs\.?|x)\s+", re.I
)


def norm_text(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text)
    # Drop Latin accents only (é -> e); other scripts need their marks.
    folded = "".join(ch for ch in folded if not "\u0300" <= ch <= "\u036f")
    folded = unicodedata.normalize("NFC", folded).casefold()
    folded = re.sub(r"['’`]", "", folded)
    cleaned = "".join(
        ch if ch.isalnum() or unicodedata.category(ch).startswith("M") else " "
        for ch in folded
    )
    return " ".join(cleaned.split())


def _split_title(title: str) -> tuple[str, set[str]]:
    """Return (title without same-recording tags, set of version markers)."""
    variants: set[str] = set()

    def note(tag: str) -> bool:
        """Record version markers; True if the tag can be dropped."""
        found = {name for name, rx in _VARIANTS.items() if re.search(rx, tag, re.I)}
        variants.update(found)
        return bool(found) or bool(_NEUTRAL.search(tag.strip()))

    core = _BRACKETS.sub(lambda m: " " if note(m.group(1)) else m.group(0), title)
    parts = _DASH.split(core)
    kept = parts[:1] + [p for p in parts[1:] if not note(p)]
    core = _FEAT.sub("", " - ".join(kept)).strip()
    return core or title, variants


def _similar(a: str, b: str) -> float:
    na, nb = norm_text(a), norm_text(b)
    if not na or not nb:
        # Titles made only of symbols ("???", "÷"): compare them literally.
        return 1.0 if a.strip().casefold() == b.strip().casefold() else 0.0
    return difflib.SequenceMatcher(None, na, nb, autojunk=False).ratio()


def title_score(a: str, b: str) -> float:
    core_a, var_a = _split_title(a)
    core_b, var_b = _split_title(b)
    if var_a != var_b:
        return 0.0
    # "Part 1" and "Part 2" look alike but are different tracks.
    nums = [sorted(t for t in norm_text(c).split() if t.isdigit()) for c in (core_a, core_b)]
    if nums[0] != nums[1]:
        return 0.0
    return _similar(core_a, core_b)


def _has_latin(text: str) -> bool:
    return any("a" <= ch <= "z" for ch in norm_text(text))


def artist_score(a: str, b: str) -> float:
    def parts(s: str) -> list[str]:
        out = [norm_text(p) for p in [s, *_ARTIST_SPLIT.split(s)]]
        return [p[4:] if p.startswith("the ") else p for p in out if p]

    pa, pb = parts(a), parts(b)
    if not pa or not pb:
        return _similar(a, b)
    best = 0.0
    for x in pa:
        for y in pb:
            if x == y:
                return 1.0
            best = max(best, difflib.SequenceMatcher(None, x, y, autojunk=False).ratio())
    return best


def match_score(name: str, artist: str, cand_name: str, cand_artist: str) -> float:
    """0..1 similarity; 0 when the title or the artist does not match."""
    title = title_score(name, cand_name)
    if title < MIN_TITLE:
        return 0.0
    who = artist_score(artist, cand_artist)
    if who < MIN_ARTIST:
        # The same artist can be listed in another script (방탄소년단 / BTS).
        if title == 1.0 and _has_latin(artist) != _has_latin(cand_artist):
            who = 0.6
        else:
            return 0.0
    return title * 0.6 + who * 0.4
