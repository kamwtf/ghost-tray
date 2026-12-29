"""Decide whether a search result really is the track ListenBrainz reports.

Title and artist must each be close enough on their own: a perfect artist can
not make up for a different song, and a live/remix/cover version is not the
same recording as the original. Length and album, when both sides know them,
break ties between otherwise equal candidates.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from typing import Any, Iterable

MATCH_THRESHOLD = 0.75
MIN_TITLE = 0.8
MIN_ARTIST = 0.75
GOOD_ENOUGH = 0.93  # a match this good needs no further searching

# "Song (Live)", "Song [Remix]", "Song {Demo}" or "Song - Live at ..."
_BRACKETS = re.compile(r"[(\[{]([^()\[\]{}]*)[)\]}]")
_DASH = re.compile(r"\s[-–—~|]\s")
# Tags that describe the same recording.
_NEUTRAL = re.compile(
    r"^(feat|ft|featuring|with|prod)\b"
    r"|\b(re-?master(ed)?|re-?mastered version|mono|stereo|explicit|clean|bonus( track)?"
    r"|deluxe( edition| version)?|expanded( edition)?|anniversary( edition)?"
    r"|radio (edit|version|mix)|single (version|edit|mix)|album (version|edit|mix)"
    r"|original (version|mix|edit)|lp version|45 version|7 inch|7\"|digital(ly)? remaster"
    r"|from (the )?.*(soundtrack|motion picture|film|movie|series|musical|ost)"
    r"|(original )?(motion picture )?soundtrack( version)?|ost"
    r"|\d{4}( mix| version| edit)?)\b"
    r"|^from\s",
    re.I,
)
# Tags that describe a different recording.
_VARIANTS = {
    "live": r"\b(live|en vivo|ao vivo|en directo|unplugged|mtv|session|bbc|concert)\b",
    "remix": r"\b(remix|rmx|rework|bootleg|mashup|vip|dub|flip|refix|extended( mix)?|club mix)\b",
    "acoustic": r"\b(acoustic|stripped|piano version|orchestral)\b",
    "instrumental": r"\b(instrumental|inst|off vocal)\b",
    "acapella": r"\b(a ?cappella|acapella|vocals only)\b",
    "karaoke": r"\b(karaoke|backing track|made famous|originally performed|in the style)\b",
    "cover": r"\b(cover|tribute)\b",
    "demo": r"\b(demo|rough mix|early version|alternate (take|version)|outtake)\b",
    "speed": r"\b(sped up|speed up|slowed|nightcore|reverb|8d|daycore)\b",
    "rerecord": r"\b(re-?recorded|taylors version|re-?record)\b",
    "clip": r"\b(intro|interlude|skit|snippet|preview)\b",
}
_FEAT = re.compile(r"\s(?:feat\.?|ft\.?|featuring)\s.*$", re.I)
_ARTIST_SPLIT = re.compile(
    r"\s*[,;/&+×]\s*|\s+(?:feat\.?|ft\.?|featuring|with|and|vs\.?|x)\s+", re.I
)
_ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6",
          "vii": "7", "viii": "8", "ix": "9", "x": "10"}
_WORDS = {"pt": "part", "vol": "volume", "no": "number", "nr": "number", "n": "and",
          "&": "and", "+": "and"}
_NUMBERED = {"part", "volume", "number", "chapter", "act", "op", "book"}


def norm_text(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text)
    # Drop Latin accents only (é -> e); other scripts need their marks.
    folded = "".join(ch for ch in folded if not "\u0300" <= ch <= "\u036f")
    folded = unicodedata.normalize("NFC", folded).casefold()
    folded = folded.replace("ß", "ss").replace("ø", "o").replace("æ", "ae").replace("ł", "l")
    folded = re.sub(r"['’‘`´]", "", folded)
    # "R.E.M." -> "rem", "A.D.H.D" -> "adhd"
    folded = re.sub(r"\b(?:\w\.){2,}", lambda m: m.group(0).replace(".", ""), folded)
    folded = folded.replace("&", " and ").replace("+", " and ")
    cleaned = "".join(
        ch if ch.isalnum() or unicodedata.category(ch).startswith("M") else " "
        for ch in folded
    )
    return " ".join(cleaned.split())


def _canon(text: str) -> str:
    """norm_text plus spelling that varies between services ("Pt. II" -> "part 2")."""
    words = norm_text(text).split()
    out: list[str] = []
    for word in words:
        word = _WORDS.get(word, word)
        if out and out[-1] in _NUMBERED and word in _ROMAN:
            word = _ROMAN[word]
        out.append(word)
    return " ".join(out)


def _split_title(title: str) -> tuple[str, set[str]]:
    """Return (title without same-recording tags, set of version markers)."""
    variants: set[str] = set()

    def note(tag: str) -> bool:
        """Record version markers; True if the tag can be dropped."""
        text = norm_text(tag)
        found = {name for name, rx in _VARIANTS.items() if re.search(rx, text, re.I)}
        variants.update(found)
        return bool(found) or bool(_NEUTRAL.search(text))

    core = title
    for _ in range(3):  # nested brackets: "Song (Edit) [Remastered]"
        new = _BRACKETS.sub(lambda m: " " if note(m.group(1)) else m.group(0), core)
        if new == core:
            break
        core = new
    parts = _DASH.split(core)
    kept = parts[:1] + [p for p in parts[1:] if not note(p)]
    core = _FEAT.sub("", " - ".join(kept)).strip()
    if not norm_text(core):
        return title, variants
    return core, variants


def _ratio(x: str, y: str) -> float:
    return difflib.SequenceMatcher(None, x, y, autojunk=False).ratio()


def _similar(a: str, b: str) -> float:
    na, nb = _canon(a), _canon(b)
    if not na or not nb:
        # Titles made only of symbols ("???", "÷"): compare them literally.
        return 1.0 if a.strip().casefold() == b.strip().casefold() else 0.0
    if na == nb or na.replace(" ", "") == nb.replace(" ", ""):
        return 1.0
    best = _ratio(na, nb)
    # Word order and small extra words ("The Song" / "Song, The").
    wa, wb = sorted(na.split()), sorted(nb.split())
    if wa == wb:
        best = max(best, 0.97)
    return best


def title_score(a: str, b: str) -> float:
    core_a, var_a = _split_title(a)
    core_b, var_b = _split_title(b)
    if var_a != var_b:
        return 0.0
    # "Part 1" and "Part 2" look alike but are different tracks.
    nums = [sorted(t for t in _canon(c).split() if t.isdigit()) for c in (core_a, core_b)]
    if nums[0] != nums[1]:
        return 0.0
    return _similar(core_a, core_b)


def _has_latin(text: str) -> bool:
    return any("a" <= ch <= "z" for ch in norm_text(text))


def _artist_parts(s: str) -> list[str]:
    out = [norm_text(p) for p in [s, *_ARTIST_SPLIT.split(s)]]
    out = [p[4:] if p.startswith("the ") else p for p in out if p]
    return list(dict.fromkeys(out))


def artist_score(a: str, b: str) -> float:
    pa, pb = _artist_parts(a), _artist_parts(b)
    if not pa or not pb:
        return _similar(a, b)
    best = 0.0
    for x in pa:
        for y in pb:
            if x == y or x.replace(" ", "") == y.replace(" ", ""):
                return 1.0
            best = max(best, _ratio(x, y))
    return best


def primary_artist(artist: str) -> str:
    """The first credited artist: "A feat. B" -> "A"."""
    parts = [p for p in _ARTIST_SPLIT.split(artist) if p.strip()]
    return parts[0].strip() if parts else artist.strip()


def core_title(title: str) -> str:
    """The title without version tags, for searching."""
    return _split_title(title)[0]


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


def candidate_score(
    name: str, artist: str, item: dict[str, Any], duration_ms: int = 0, album: str = ""
) -> float:
    """match_score, nudged by length and album when both sides know them."""
    score = match_score(name, artist, str(item.get("name") or ""), str(item.get("artist") or ""))
    if not score:
        return 0.0
    if item.get("playable") is False:
        score -= 0.3  # greyed out in Spotify (region or licence)
    try:
        length = int(item.get("duration_ms") or 0)
    except (TypeError, ValueError):
        length = 0
    if duration_ms > 0 and length > 0:
        off = abs(length - duration_ms)
        if off <= 2_000:
            score += 0.03
        elif off > 60_000:
            score -= 0.2  # almost certainly another version
        elif off > 15_000:
            score -= 0.1
    cand_album = str(item.get("album") or "")
    if album and cand_album:
        if title_score(album, cand_album) >= 0.9:
            score += 0.02
        elif re.search(r"\b(karaoke|tribute|hits of|made famous|workout|lullaby)\b",
                       norm_text(cand_album)):
            score -= 0.1
    return max(0.0, min(1.0, score))


def rank(
    name: str, artist: str, items: Iterable[dict[str, Any]], duration_ms: int = 0,
    album: str = "",
) -> list[tuple[float, dict[str, Any]]]:
    """Candidates best first (each URI once), with their scores."""
    seen: dict[str, tuple[float, int, dict[str, Any]]] = {}
    for order, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        uri = str(item.get("uri") or "")
        if not uri:
            continue
        score = candidate_score(name, artist, item, duration_ms, album)
        if uri not in seen or score > seen[uri][0]:
            seen[uri] = (score, seen.get(uri, (0, order))[1], item)
    # Ties keep Spotify's own order (it puts the most popular copy first).
    ordered = sorted(seen.values(), key=lambda t: (-t[0], t[1]))
    return [(score, item) for score, _, item in ordered]


def search_queries(name: str, artist: str) -> list[str]:
    """Search terms to try in turn, most specific first, without repeats."""
    core = core_title(name)
    lead = primary_artist(artist)
    queries = [
        f"{name} {artist}",
        f"{core} {lead}",
        f'track:"{core}" artist:"{lead}"',
        core,
    ]
    out: list[str] = []
    seen: set[str] = set()
    for q in queries:
        key = norm_text(q)
        if key and key not in seen:
            seen.add(key)
            out.append(q.strip())
    return out
