"""Multi-source song resolver.

YouTube is the primary search/playback resolver, followed by Audius and SoundCloud.
Configured healthy sources are searched concurrently and the first playable result is returned.
Each candidate is checked for relevance and unwanted alternate versions before playback. Sources
that fail are temporarily cooled down and tried after healthy sources.

YouTube metadata is searched with yt-dlp flat search only. Playable audio is
resolved by a private Cobalt service, so no Google API key, YouTube cookies, or
YouTube player extraction from this host is required.

Env options (all optional):
  COBALT_API_URL    Cobalt endpoint (default http://cobalt.railway.internal:9000/)
  SOURCE_ORDER      e.g. "youtube,audius,soundcloud"   (subset / tie-break preference)
  SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET  optional Spotify catalog lookup credentials
  JAMENDO_CLIENT_ID free Jamendo key (enables the "jamendo" source)
  ENABLE_YOUTUBE                  set to 0 to disable YouTube (enabled by default)
  YOUTUBE_FIRST                   try YouTube before alternates (default 1)
  YOUTUBE_FIRST_TIMEOUT           seconds reserved for YouTube before fallback (default 40)
  RESOLVE_TIMEOUT   max seconds spent on one search (default 55)
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from difflib import SequenceMatcher

from yt_dlp import YoutubeDL

import cobalt

ROOT = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")
HTTP_TIMEOUT = 8
DEADLINE = int(os.environ.get("RESOLVE_TIMEOUT", "55"))
YOUTUBE_FIRST = os.environ.get("YOUTUBE_FIRST", "1").strip().lower() not in {
    "0", "false", "no", "off",
}
try:
    YOUTUBE_FIRST_TIMEOUT = max(5, int(os.environ.get("YOUTUBE_FIRST_TIMEOUT", "40") or 40))
except ValueError:
    YOUTUBE_FIRST_TIMEOUT = 40
URL_RE = re.compile(r"^https?://", re.I)
# Optional HTTP proxy list (ideally residential) used ONLY for YouTube. YouTube
# stream links are locked to the IP that resolved them, so playback must use the
# same proxy. Accepts a comma/newline separated list and rotates on failures.
def _split_proxy_list(raw: str) -> list[str]:
    return list(dict.fromkeys(p.strip() for p in re.split(r"[\s,;]+", raw or "") if p.strip()))


class ProxyPool:
    """Round-robin proxy list with per-proxy cooldowns."""

    def __init__(self, proxies: list[str], cooldown: int = 300):
        self._proxies = list(dict.fromkeys(proxies))
        self._cooldown = cooldown
        self._bad_until: dict[str, float] = {}
        self._last_good: str | None = None
        self._cursor = 0
        self._lock = threading.Lock()

    def __bool__(self) -> bool:
        return bool(self._proxies)

    def __len__(self) -> int:
        return len(self._proxies)

    @staticmethod
    def label(proxy: str | None) -> str:
        if not proxy:
            return "direct"
        try:
            parsed = urllib.parse.urlsplit(proxy if "://" in proxy else f"http://{proxy}")
            return parsed.hostname + (f":{parsed.port}" if parsed.port else "")
        except Exception:
            return "proxy"

    def candidates(self) -> list[str | None]:
        with self._lock:
            now = time.time()
            alive = [p for p in self._proxies if self._bad_until.get(p, 0) <= now]
            if not alive:
                return [None]
            if self._last_good in alive:
                alive.remove(self._last_good)
                alive.insert(0, self._last_good)
            if len(alive) > 1:
                start = self._cursor % len(alive)
                alive = alive[start:] + alive[:start]
                self._cursor = (start + 1) % len(alive)
            return alive

    def mark_ok(self, proxy: str | None) -> None:
        if not proxy:
            return
        with self._lock:
            self._bad_until.pop(proxy, None)
            self._last_good = proxy

    def is_bad(self, proxy: str | None) -> bool:
        if not proxy:
            return False
        with self._lock:
            return self._bad_until.get(proxy, 0) > time.time()

    def mark_bad(self, proxy: str | None, reason: str = "") -> None:
        if not proxy:
            return
        with self._lock:
            self._bad_until[proxy] = time.time() + self._cooldown
        log(f"youtube proxy cooling down: {self.label(proxy)} ({reason[:80]})")

    def all_bad(self) -> bool:
        with self._lock:
            now = time.time()
            return bool(self._proxies) and all(
                self._bad_until.get(p, 0) > now for p in self._proxies
            )


try:
    _PROXY_COOLDOWN = int(os.environ.get("YT_PROXY_COOLDOWN", "300") or 300)
except ValueError:
    _PROXY_COOLDOWN = 300
PROXY_POOL = ProxyPool(
    _split_proxy_list(os.environ.get("YT_PROXY", "") + "," + os.environ.get("YT_PROXIES", "")),
    _PROXY_COOLDOWN,
)
YT_PROXY = PROXY_POOL.candidates()[0] if PROXY_POOL else None
# A YouTube URL can resolve successfully and still answer 403 to ffmpeg (IP-bound
# or PO-token protected). Probe every stream before playback; otherwise the bot
# only discovers the dead link after the stream has already started and stopped.
try:
    MIN_AUDIO_KBPS = float(os.environ.get("MIN_AUDIO_KBPS", "120") or 120)
except ValueError:
    MIN_AUDIO_KBPS = 120.0


class NotFound(Exception):
    """Source works, but has no (relevant) result. Does not penalise the source."""


class Unavailable(Exception):
    """No source could provide a playable stream."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors) or "no source available")
        self.errors = errors


def log(*a):
    print("[sources]", *a, flush=True)


def _preload_ytdlp_plugins():
    """Load yt-dlp plugins once before resolver threads start.

    yt-dlp's plugin registry is not safe to initialise concurrently: two search
    threads can both import getpot_bgutil_http and the loser raises
    "PoTokenProvider BgUtilHTTP already registered".
    """
    try:
        with YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True,
                        "noplaylist": True}) as ydl:
            ydl.get_info_extractor("Youtube")
    except Exception as e:
        log("yt-dlp plugin preload failed:", str(e)[:140])


_preload_ytdlp_plugins()


# ───────────────────────── helpers ─────────────────────────
def _open(url: str, headers: dict | None = None, timeout: float = HTTP_TIMEOUT,
          proxy: str | None = None):
    h = {"User-Agent": UA, "Accept": "*/*"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def get_json(url: str, timeout: float = HTTP_TIMEOUT):
    with _open(url, {"Accept": "application/json"}, timeout) as r:
        return json.loads(r.read(3_000_000).decode("utf-8", "replace"))


def playable(url: str, headers: dict | None = None, proxy: str | None = None) -> bool:
    """Verify that a URL returns readable media bytes, not just an HTTP response."""
    h = dict(headers or {})
    h.pop("Accept-Encoding", None)
    h["Range"] = "bytes=0-4095"
    try:
        with _open(url, h, proxy=proxy) as r:
            # A range request may be honoured (206) or ignored (200). Other statuses
            # are not evidence of a usable stream; in particular, 416 is not playable.
            if r.status not in (200, 206):
                return False
            content_type = (r.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type in {"text/html", "application/json", "text/json", "application/xml"}:
                return False
            chunk = r.read(4096)
            if not chunk:
                return False
            probe = chunk.lstrip().lower()
            if probe.startswith((b"<!doctype html", b"<html", b"{", b"[{")):
                return False
            # Some providers label HLS manifests as text/plain; accept them only
            # when the body is actually an HLS playlist.
            if content_type == "text/plain" and not probe.startswith(b"#extm3u"):
                return False
            return True
    except urllib.error.HTTPError:
        return False
    except Exception:
        return False


def _finish(info: dict, allow_low_quality: bool = False) -> dict:
    if not info.get("url"):
        raise RuntimeError("no stream url")
    source = info.get("source") or ""
    abr = asr = 0
    try:
        abr = float(info.get("abr") or 0)
        asr = int(info.get("asr") or 0)
    except (TypeError, ValueError):
        pass
    vcodec = str(info.get("vcodec") or "none").lower()
    muxed = vcodec not in {"none", ""}
    if not allow_low_quality:
        if abr and abr < MIN_AUDIO_KBPS:
            raise RuntimeError(f"{source}: audio bitrate below {MIN_AUDIO_KBPS:.0f} kbps ({abr:.0f} kbps)")
        if asr and asr < 32000:
            raise RuntimeError(f"{source}: sample rate too low ({asr} Hz)")
        # Audio-only is preferred. A muxed video with no audio bitrate info is
        # usually YouTube's low-quality 360p format 18.
        if muxed and not abr:
            raise RuntimeError(f"{source}: only a muxed video format is available")
    verify = True
    if verify and not playable(info["url"], info.get("headers") or {},
                               info.get("proxy")):
        raise RuntimeError(f"{source}: stream not reachable")
    return info


_STOP = {"official", "video", "audio", "lyrics", "lyric", "song", "full", "new", "hd",
         "the", "a", "of", "ft", "feat", "and", "by", "original", "version", "music",
         # Language/industry hints are not part of the song name.
         "hindi", "english", "bengali", "bangla", "odia", "oriya", "punjabi",
         "tamil", "telugu", "kannada", "malayalam", "marathi", "gujarati",
         "bhojpuri", "assamese", "urdu", "sanskrit", "sambalpuri", "haryanvi",
         "rajasthani", "konkani", "kashmiri", "nepali", "sinhala",
         "indian", "bollywood", "tollywood", "kollywood", "sandalwood"}


def _tokens(s: str) -> set[str]:
    return {t for t in re.findall(r"\w+", (s or "").lower()) if t not in _STOP}


def _channel_tokens(s: str) -> set[str]:
    # "ImagineDragonsVEVO" -> {"imagine", "dragons", "vevo"}
    return _tokens(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", s or ""))


def _token_match(qt: str, ct: str) -> float:
    if qt == ct:
        return 1.0
    if abs(len(qt) - len(ct)) > max(2, len(qt) // 3):
        return 0.0
    if len(qt) < 4 or len(ct) < 4:
        if abs(len(qt) - len(ct)) > 1 or qt[:1] != ct[:1]:
            return 0.0
    return SequenceMatcher(None, qt, ct).ratio()


def _coverage(query_tokens: set[str], have_tokens: set[str]) -> float:
    if not query_tokens:
        return 0.0
    total = 0.0
    for qt in query_tokens:
        best = max((_token_match(qt, ct) for ct in have_tokens), default=0.0)
        if best >= 0.8:
            total += best
    return total / len(query_tokens)


def _relevant(query: str, title: str, artist: str = "") -> bool:
    """Fail closed on weak matches, but tolerate small spelling mistakes."""
    q = _tokens(query)
    if not q:
        return False
    return _coverage(q, _tokens(f"{title} {artist}")) >= 0.7


# Hard variants are never played unless the user typed the keyword themselves.
_VARIANT_HARD = re.compile(
    r"\b(?:mix(?:es)?|remix(?:es)?|mashup|medley|tiktok|tik\s*tok|"
    r"reprised?|female\s+version|male\s+version|"
    r"acoustic(?:\s+version)?|piano\s+version|"
    r"lo[ -]?fi|fan[ -]?made|bootleg|rework|flip|"
    r"sped\s*up|speed\s*up|slowed(?:\s*\+\s*reverb)?|reverb|"
    r"nightcore|8d(?:\s+audio)?|karaoke|cover|live|instrumental|"
    r"bass\s*boost(?:ed)?|extended|dj\s*set|"
    r"edit(?:s|ed)?|status|whatsapp|shorts?|"
    r"reaction|parody|amv|anime|"
    r"ringtone|teaser|trailer|behind\s+the\s+scenes|"
    r"1\s*hour|hour\s+loop|loop|"
    r"ai\s*(?:cover|version)|"
    r"video\s*edit|fan\s*edit|"
    r"concert|festival|performance|unplugged|remake|"
    r"interview|podcast)\b|"
    r"कवर|रीमिक्स|रिमिक्स|स्लोड|रिवर्ब|8डी|"
    r"কভার|রিমিক্স|রিমিক্স|স্লোড|রিভার্ব|৮ডি|"
    r"ਕਵਰ|ਰੀਮਿਕਸ|ਸਲੋ|ਰੀਵਰਬ|8ਡੀ|"
    r"କଭର|ରିମିକ୍ସ|ସ୍ଲୋ|ରିଭର୍ବ|8ଡି|"
    r"கவர்|ரீமிக்ஸ்|ஸ்லோ|ரிவர்ப்|8டி|"
    r"కవర్|రీమిక్స్|స్లో|రివర్బ్|8డి", re.I
)
# Lyrics videos are a softer fallback: used only when nothing official exists.
_VARIANT_SOFT = re.compile(
    r"\b(?:lyrics?|lyric\s*video)\b|"
    r"लिरिक्स|লিরিক্স|ਲਿਰਿਕਸ|ଲିରିକ୍ସ|பாடல்\s*வரிகள்|సాహిత్యం", re.I
)
_OFFICIAL_TITLE = re.compile(
    r"\b(?:official\s*(?:music\s*)?(?:video|audio|visuali[sz]er)|"
    r"official\s+(?:lyric|lyrics)\s*video|official)\b", re.I
)
# Verified is the strongest signal, but it is not always present in flat search
# results. These are the channels that publish the real masters.
_LABEL_CHANNEL = re.compile(
    r"\b(?:t[- ]?series|sony music|zee music|tips|yrf|yash raj|saregama|"
    r"ishtar|speed records|white hill|desi music|saga music|times music|"
    r"ultra|wave music|srg|venus|eros|shemaroo|rajshri|aditya music|"
    r"lahari|think music|junglee|warner music|universal music|atlantic|"
    r"columbia|rca|capitol|interscope|republic|island|def jam|empire|"
    r"300 entertainment|vevo|topic|"
    # Bengali
    r"svf|eskay|grassroot|surinder|jeetz|amara muzik|asha audio|cozmik|"
    r"dhrubo|mayur|saregama bangla|sony music east|zee music bangla|"
    r"times music bangla|t[- ]?series bangla|rdc bangla|angel digital|"
    r"orion multimedia|pinky audio|soundtek|shemaroo bangla|rtv music|"
    r"anupam movie songs|"
    # Odia
    r"sarthak|dhoom music|tarang music|tarang tv|tarang cine|kanak music|"
    r"odiaone|sidharth music|astar music|suriya music|global music junction|"
    r"saregama odia|zee music odia|sony music odia|"
    r"t[- ]?series odia|aditya music odia|jagannath music|laxmi music|"
    r"bhabani music|rudra music|maa tarini music|"
    # Punjabi
    r"humble music|t[- ]?series apna punjab|rehaan records|moviebox|"
    r"vip records|finetouch|jass records|gold media|5911 records|"
    r"single track studios|burfi music|navrattan|ptc records|planet recordz|"
    r"lokdhun|gem tunes|saregama punjabi|zee music punjabi|"
    r"sony music punjabi|times music punjabi|ishtar punjabi|brown studios|"
    r"crown records|"
    # English / international
    r"fueled by ramen|big machine|young money|ovo|xo|good music|top dawg|"
    r"aftermath|shady|quality control|alamo|sub pop|xl recordings|domino|"
    r"88rising|monstercat|spinnin|armada|anjunabeats|defected|"
    r"ministry of sound|because music)\b", re.I
)
_LATIN_TEXT = re.compile(r"[A-Za-z]")
_NON_LATIN_TEXT = re.compile(r"[^\x00-\x7F]")

# Language hints are removed from coverage (so "jhumka odia" still matches "Jhumka")
# but they bias ranking towards that language's labels and script.
_LANG_HINTS = {
    "hindi": (["hindi", "हिंदी", "हिन्दी"],
              ["t-series", "sony music india", "zee music", "tips", "yrf",
               "saregama", "wave music", "srg", "aditya music"]),
    "english": (["english"],
                ["fueled by ramen", "big machine", "atlantic", "columbia", "rca",
                 "capitol", "interscope", "republic", "island", "universal music",
                 "warner music"]),
    "bengali": (["bengali", "bangla", "বাংলা"],
                ["svf", "eskay", "surinder", "grassroot", "amara muzik",
                 "saregama bangla", "zee music bangla", "sony music east",
                 "times music bangla", "rtv music", "anupam movie songs"]),
    "odia": (["odia", "oriya", "sambalpuri", "ଓଡ଼ିଆ", "ଓଡିଆ"],
             ["tarang", "sarthak", "dhoom music", "kanak music", "sidharth music",
              "amara muzik", "odiaone", "astar music", "suriya music",
              "global music junction"]),
    "punjabi": (["punjabi", "ਪੰਜਾਬੀ"],
                ["speed records", "white hill", "humble music", "saga music",
                 "ishtar punjabi", "rehaan", "moviebox", "t-series apna punjab",
                 "ptc records", "planet recordz"]),
    "tamil": (["tamil", "தமிழ்"],
              ["think music", "sony music south", "lahari", "aditya music",
               "divo", "saregama tamil"]),
    "telugu": (["telugu", "తెలుగు"],
               ["aditya music", "lahari", "sony music south", "zee music south",
                "saregama telugu", "mango music", "madhura audio"]),
}
_LANG_SCRIPTS = {
    "hindi": "\u0900-\u097F",
    "bengali": "\u0980-\u09FF",
    "punjabi": "\u0A00-\u0A7F",
    "odia": "\u0B00-\u0B7F",
    "tamil": "\u0B80-\u0BFF",
    "telugu": "\u0C00-\u0C7F",
}


def _language_bonus(query: str, title: str, channel: str) -> float:
    q = (query or "").lower()
    text = f"{title} {channel}".lower()
    bonus = 0.0
    for lang, (words, labels) in _LANG_HINTS.items():
        if not any(word in q for word in words):
            continue
        script = _LANG_SCRIPTS.get(lang)
        if (any(word in text for word in words)
                or any(label in text for label in labels)
                or (script and re.search(f"[{script}]", text))):
            bonus += 3.0
    return bonus


def _script_mismatch(query: str, text: str) -> bool:
    """Latin query with no token overlap against a title that contains native script."""
    if not _LATIN_TEXT.search(query or "") or not _NON_LATIN_TEXT.search(text or ""):
        return False
    return _coverage(_tokens(query), _tokens(text)) == 0


def _variant_unwanted(query: str, title: str, artist: str = "",
                      allow_soft: bool = False) -> bool:
    """Reject alternate edits named in either the title or the publishing channel."""
    text = f"{title} {artist}"
    if _VARIANT_HARD.search(text) and not _VARIANT_HARD.search(query):
        return True
    if _VARIANT_SOFT.search(text):
        # An official lyric video is still an official upload.
        return not (allow_soft or _VARIANT_SOFT.search(query)
                    or _OFFICIAL_TITLE.search(title or ""))
    return False


def _is_official(title: str, channel: str, query: str = "",
                 verified: bool = False, views: int = 0) -> bool:
    """Trust only platform-verified channels, known labels, Topic/VEVO, or the artist's own channel.

    A title that merely says "official" is not enough: re-uploads use that word too.
    A verified channel is not enough either when the query names an artist: verified
    cover artists upload the same title. Known labels, the artist's own channel, or
    a clearly popular upload are accepted instead.
    """
    ch = (channel or "").lower()
    q = _tokens(query)
    channel_tokens = _channel_tokens(channel)
    artist_match = False
    if len(q) >= 2 and 2 <= len(channel_tokens) <= 4:
        matched = sum(
            1 for ct in channel_tokens
            if any(_token_match(qt, ct) >= 0.8 for qt in q)
        )
        artist_match = matched == len(channel_tokens)
    try:
        views = int(views or 0)
    except (TypeError, ValueError):
        views = 0
    if verified:
        return (artist_match or len(q) < 3
                or bool(_LABEL_CHANNEL.search(ch)) or views >= 10_000_000)
    if _LABEL_CHANNEL.search(ch):
        return True
    return artist_match


def _match_score(query: str, title: str, artist: str = "",
                 duration: float = 0, verified: bool = False,
                 views: int = 0) -> float:
    q = _tokens(query)
    t = _tokens(title)
    a = _tokens(artist)
    if not q:
        return 0.0
    try:
        duration = float(duration or 0)
    except (TypeError, ValueError):
        duration = 0.0
    try:
        views = int(views or 0)
    except (TypeError, ValueError):
        views = 0
    overlap = _coverage(q, t | a)
    title_overlap = _coverage(q, t)
    score = overlap * 5 + title_overlap * 2
    if verified:
        score += 6
    if _is_official(title, artist, query, verified, views):
        score += 4
    if views:
        # Popular uploads are usually the real song; cap so it cannot hide official signals.
        score += min(14.0, math.log10(views) * 1.8)
    score += _language_bonus(query, title, artist)
    if duration:
        if duration < 90 or duration > 900:
            score -= 4
        elif 120 <= duration <= 600:
            score += 1
    if _variant_unwanted(query, title, artist):
        score -= 20
    return score


def _candidate_basic_ok(query: str, entry: dict, allow_soft: bool = False) -> bool:
    """Variant, live, view-count and duration checks; no title/query coverage."""
    title = entry.get("title") or ""
    artist = entry.get("artist") or entry.get("uploader") or entry.get("channel") or ""
    if _variant_unwanted(query, title, artist, allow_soft=allow_soft):
        return False
    if entry.get("live_status") in {"is_live", "is_upcoming"}:
        return False
    try:
        views = int(entry.get("view_count") or 0)
    except (TypeError, ValueError):
        views = 0
    # A handful of views is almost always a fresh re-upload, not the real song.
    if 0 < views < 1000:
        return False
    try:
        duration = float(entry.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    # Short clips are usually TikTok/Shorts edits; very long ones are loops.
    if duration and (duration < 45 or duration > 1200):
        return False
    return True


def _candidate_ok(query: str, entry: dict, min_coverage: float = 0.7,
                  allow_soft: bool = False) -> bool:
    if not _candidate_basic_ok(query, entry, allow_soft):
        return False
    title = entry.get("title") or ""
    artist = entry.get("artist") or entry.get("uploader") or entry.get("channel") or ""
    return _coverage(_tokens(query), _tokens(f"{title} {artist}")) >= min_coverage


# ───────────────────────── yt-dlp for alternate sources ─────────────────────────
def _ydl_opts(proxy: str | None = None) -> dict:
    o = {
        "format": "bestaudio[acodec=opus]/bestaudio[acodec!=none]/best[acodec!=none]/best",
        "format_sort": ["abr", "asr"],
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": 8,
        "retries": 1,
        "extractor_retries": 1,
        # Railway containers are IPv4-only in practice.
        "source_address": "0.0.0.0",
    }
    if proxy:
        o["proxy"] = proxy
    return o


def _extract_entries(opts: dict, target: str) -> list[dict]:
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(target, download=False)
    if not info:
        raise NotFound("no results")
    entries = [e for e in (info.get("entries") or [info]) if e]
    if not entries:
        raise NotFound("no results")
    return entries


def _ydl_entries(opts: dict, target: str) -> list[dict]:
    return _extract_entries(opts, target)


def _thumb_candidates(info: dict, source: str = "") -> list[str]:
    """Highest-resolution artwork first; maxres/maxres1-3 are 1280x720 HD stills."""
    urls: list[str] = []
    if source == "youtube" and info.get("id"):
        # maxresdefault is missing on some videos; maxres1/2/3 are still 1280x720.
        for name in ("maxresdefault", "maxres1", "maxres2", "maxres3",
                     "sddefault", "hqdefault"):
            urls.append(f"https://i.ytimg.com/vi/{info['id']}/{name}.jpg")
    for thumb in sorted(info.get("thumbnails") or [],
                        key=lambda x: x.get("width") or 0, reverse=True):
        if thumb.get("url"):
            urls.append(thumb["url"])
    if info.get("thumbnail"):
        urls.append(info["thumbnail"])
    return list(dict.fromkeys(url for url in urls if url))


def _norm(info: dict, source: str) -> dict:
    return {
        "title": info.get("title") or "Unknown",
        "url": info.get("url"),
        "page": info.get("webpage_url") or info.get("original_url") or "",
        "duration": int(info.get("duration") or 0),
        "artist": info.get("artist") or info.get("creator") or info.get("uploader") or info.get("channel") or "",
        "headers": info.get("http_headers") or {},
        "abr": info.get("abr"),
        "asr": info.get("asr"),
        "acodec": info.get("acodec"),
        "vcodec": info.get("vcodec"),
        "format_id": info.get("format_id"),
        "height": info.get("height"),
        "thumbnails": _thumb_candidates(info, source),
        "official": bool(info.get("official")),
        "source": source,
    }


# ───────────────────────── sources ─────────────────────────
# Cobalt stream URLs are cached for 30 minutes to make repeats instant.
_YT_CACHE: dict[str, tuple[float, dict]] = {}
_YT_CACHE_TTL = 1800  # stream URLs stay valid for hours; 30 min keeps repeats instant


def _youtube(target: str, fresh: bool = False) -> dict:
    """Resolve a YouTube query/link through Cobalt.

    yt-dlp is used for flat search only. Cobalt (a private Railway service)
    resolves the playable audio URL, so the bot never requests YouTube player
    streams from Railway's IP and never needs YouTube cookies.
    """
    cached = None if fresh else _YT_CACHE.get(target)
    if cached and time.time() - cached[0] < _YT_CACHE_TTL:
        return cached[1]

    try:
        info = asyncio.run(cobalt.resolve(target))
    except Exception as e:
        raise RuntimeError(f"youtube/cobalt: {str(e)[:180]}") from e

    info["source"] = "youtube"
    info["proxy"] = ""
    info["headers"] = info.get("headers") or {}
    info = _finish(info)
    _YT_CACHE[target] = (time.time(), info)
    log("youtube/cobalt pick:", f"{info.get('title', '')[:70]} | {info.get('duration') or 0}s")
    return info


def _soundcloud(q: str) -> dict:
    last: Exception | None = None
    entries = _ydl_entries(_ydl_opts(), f"scsearch10:{q}")
    candidates = sorted(entries, key=lambda e: _match_score(
        q, e.get("title", ""), e.get("artist") or e.get("uploader", "")), reverse=True)
    for e in candidates:
        if "preview" in f"{e.get('format_note', '')} {e.get('format_id', '')}".lower():
            continue
        info = _norm(e, "soundcloud")
        if not _relevant(q, info["title"], info["artist"]) or _variant_unwanted(q, info["title"], info["artist"]):
            continue
        try:
            return _finish(info)
        except Exception as ex:
            last = ex
    if last:
        raise last
    raise NotFound("soundcloud: no relevant result")


_audius_cache = {"hosts": [], "t": 0.0}


def _audius_hosts() -> list[str]:
    if _audius_cache["hosts"] and time.time() - _audius_cache["t"] < 3600:
        return list(_audius_cache["hosts"])
    hosts: list[str] = []
    try:
        hosts = [h.rstrip("/") for h in get_json("https://api.audius.co").get("data", [])]
        random.shuffle(hosts)
    except Exception as e:
        log("audius host list unavailable:", str(e)[:100])
    hosts = hosts or ["https://discoveryprovider.audius.co"]
    _audius_cache.update(hosts=hosts, t=time.time())
    return list(hosts)


def _audius(q: str) -> dict:
    last: Exception | None = None
    queries = [q]
    normalized = " ".join(t for t in re.findall(r"\w+", q) if t.lower() not in _STOP)
    if normalized and normalized.casefold() != q.casefold():
        queries.append(normalized)
    seen: set[tuple[str, str]] = set()
    for host in _audius_hosts()[:3]:
        for search in queries:
            try:
                d = get_json(
                    f"{host}/v1/tracks/search?query={urllib.parse.quote(search, safe='')}"
                    "&limit=10&app_name=musicbot"
                )
            except Exception as e:
                last = e
                continue
            for t in d.get("data", []):
                track_id = str(t.get("id") or "")
                track_key = (host, track_id)
                artist = (t.get("user") or {}).get("name", "")
                if (not track_id or track_key in seen or t.get("is_streamable") is False
                        or not _relevant(q, t.get("title", ""), artist)
                        or _variant_unwanted(q, t.get("title", ""), artist)):
                    continue
                seen.add(track_key)
                try:
                    return _finish({
                        "title": t.get("title") or "Unknown",
                        "url": f"{host}/v1/tracks/{track_id}/stream?app_name=musicbot",
                        "page": "https://audius.co" + (t.get("permalink") or ""),
                        "duration": int(t.get("duration") or 0),
                        "artist": artist,
                        "headers": {},
                        "source": "audius",
                    })
                except Exception as e:
                    last = e
    raise last or NotFound("audius: no relevant result")


def _jamendo(q: str) -> dict:
    cid = os.getenv("JAMENDO_CLIENT_ID", "")
    d = get_json("https://api.jamendo.com/v3.0/tracks/?client_id=%s&format=json&limit=5&audioformat=mp32&search=%s"
                 % (cid, urllib.parse.quote(q)))
    for t in d.get("results", []):
        if t.get("audio") and _relevant(q, t.get("name", ""), t.get("artist_name", "")):
            return _finish({"title": t.get("name") or "Unknown", "url": t["audio"], "page": t.get("shareurl", ""),
                            "duration": int(t.get("duration") or 0), "artist": t.get("artist_name", ""),
                            "headers": {}, "source": "jamendo"})
    raise NotFound("jamendo: no relevant result")


# ───────────────────────── Spotify catalogue lookup ─────────────────────────
_spotify_token_cache = {"token": "", "expires": 0.0}


def _spotify_catalog_query(q: str) -> str:
    """Use Spotify Web API for canonical title/artist matching only, never for audio streams."""
    client_id = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        return q

    try:
        cached = _spotify_token_cache
        if cached["token"] and time.time() < cached["expires"] - 30:
            token = cached["token"]
        else:
            credentials = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
            request = urllib.request.Request(
                "https://accounts.spotify.com/api/token",
                data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode(),
                headers={
                    "Authorization": f"Basic {credentials}",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": UA,
                },
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                auth = json.loads(response.read(100_000).decode("utf-8", "replace"))
            token = auth["access_token"]
            _spotify_token_cache.update(token=token, expires=time.time() + int(auth.get("expires_in", 3600)))

        params = urllib.parse.urlencode({"q": q, "type": "track", "market": "IN", "limit": 10})
        request = urllib.request.Request(
            f"https://api.spotify.com/v1/search?{params}",
            headers={"Authorization": f"Bearer {token}", "User-Agent": UA},
        )
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            data = json.loads(response.read(1_000_000).decode("utf-8", "replace"))

        tracks = (data.get("tracks") or {}).get("items") or []
        candidates = []
        for track in tracks:
            name = track.get("name") or ""
            artists = ", ".join(a.get("name", "") for a in track.get("artists", []) if a.get("name"))
            if (not name or not _relevant(q, name, artists)
                    or _variant_unwanted(q, name, artists)):
                continue
            candidates.append((_match_score(q, name, artists), name, artists))
        if not candidates:
            return q
        candidates.sort(key=lambda item: item[0], reverse=True)
        _, name, artists = candidates[0]
        canonical = f"{name} {artists}".strip()
        log(f"Spotify catalogue match: {canonical}")
        return canonical
    except Exception as e:
        log("Spotify catalogue lookup unavailable; using original query:", str(e)[:140])
        return q


# ───────────────────────── registry ─────────────────────────
class Source:
    def __init__(self, name, fn):
        self.name, self.fn = name, fn
        self.fails = 0
        self.dead_until = 0.0

    @property
    def alive(self) -> bool:
        return time.time() >= self.dead_until

    def good(self):
        self.fails, self.dead_until = 0, 0.0

    def bad(self):
        self.fails += 1
        self.dead_until = time.time() + min(30 * 2 ** (self.fails - 1), 600)  # 30s, 60s, ... max 10 min


def _build() -> list[Source]:
    # YouTube is the primary playback resolver by default. Set ENABLE_YOUTUBE=0 to disable it.
    s = []
    # Spotify is used only to identify the canonical track; it does not provide audio streams.
    youtube_enabled = os.environ.get("ENABLE_YOUTUBE", "1").strip().lower() in {"1", "true", "yes", "on"}
    if youtube_enabled:
        s.append(Source("youtube", lambda q: _youtube(f"ytsearch1:{q}")))
    # Alternate user uploads are disabled by default: they often return covers,
    # edits, or low-quality copies. Enable only as an explicit last-resort choice.
    if os.environ.get("ENABLE_ALTERNATE_SOURCES", "").strip().lower() in {"1", "true", "yes", "on"}:
        s.extend([Source("audius", _audius), Source("soundcloud", _soundcloud)])
        if os.environ.get("JAMENDO_CLIENT_ID"):
            s.append(Source("jamendo", _jamendo))
    if not s:
        raise RuntimeError("No music sources enabled")
    order = [x.strip() for x in os.environ.get("SOURCE_ORDER", "").split(",") if x.strip()]
    if order:
        by = {x.name: x for x in s}
        s = [by[n] for n in order if n in by] or s
    return s


SOURCES = _build()
_RESOLVER_POOL = ThreadPoolExecutor(max_workers=max(1, len(SOURCES)))


def _try_source(source: Source, query: str):
    try:
        info = source.fn(query)
        source.good()
        return info, None
    except NotFound as e:
        return None, e
    except Exception as e:
        source.bad()
        log(f"{source.name} failed (cooldown {int(source.dead_until - time.time())}s):",
            str(e)[:160])
        return None, e


# ───────────────────────── URLs ─────────────────────────
def _url_kind(url: str) -> str:
    host = urllib.parse.urlparse(url).netloc.lower()
    if "youtube.com" in host or "youtu.be" in host:
        return "youtube"
    if "soundcloud.com" in host:
        return "soundcloud"
    if "spotify.com" in host:
        return "spotify"
    return "direct"


def _title_hint(url: str) -> str | None:
    """Name of the song behind a link, so another source can search for it."""
    try:
        kind = _url_kind(url)
        if kind == "youtube":
            m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([\w-]{11})", url)
            if m:
                d = get_json("https://www.youtube.com/oembed?format=json&url="
                             + urllib.parse.quote(f"https://www.youtube.com/watch?v={m.group(1)}", safe=""))
                return d.get("title")
        elif kind == "spotify":
            with _open(url) as r:
                page = r.read(400_000).decode("utf-8", "replace")
            m = re.search(r"<title>(.*?)</title>", page, re.S)
            if m:
                t = re.sub(r"\s*\|\s*Spotify.*$", "", m.group(1).strip())
                t = re.sub(r"\s*-\s*(song|single|album)?\s*(and lyrics)?\s*by\s*", " ", t, flags=re.I)
                return t.strip() or None
    except Exception as e:
        log("title lookup failed:", str(e)[:100])
    return None


def _direct(url: str, kind: str) -> dict:
    if kind == "youtube":
        return _youtube(url)
    entries = _ydl_entries(_ydl_opts(), url)
    return _finish(_norm(entries[0], kind), allow_low_quality=True)


# ───────────────────────── main entry ─────────────────────────
def resolve(query: str, skip=()) -> dict:
    """Returns {title,url,page,duration,artist,headers,source}. `skip` = source names to avoid."""
    skip = set(skip)
    query = query.strip()
    t0 = time.time()
    errors: list[str] = []

    if URL_RE.match(query):
        kind = _url_kind(query)
        if kind not in skip and kind != "spotify":
            try:
                return _direct(query, kind)
            except Exception as e:
                errors.append(f"{kind}: {str(e)[:100]}")
                log("direct link failed:", str(e)[:160])
        hint = _title_hint(query)
        if not hint:
            raise Unavailable(errors or ["could not read that link"])
        log("link failed/unsupported, searching other sources for:", hint)
        query = hint

    query = _spotify_catalog_query(query)

    ordered = [s for s in SOURCES if s.name not in skip]
    healthy = [s for s in ordered if s.alive]
    cooling = [s for s in ordered if not s.alive]

    def run_group(group: list[Source], deadline: float = DEADLINE) -> dict | None:
        futures: dict[Future, Source] = {
            _RESOLVER_POOL.submit(_try_source, s, query): s for s in group
        }
        source_order = {s: i for i, s in enumerate(group)}
        while futures:
            remaining = deadline - (time.time() - t0)
            if remaining <= 0:
                errors.append("timeout")
                break
            done, _ = wait(futures, timeout=remaining, return_when=FIRST_COMPLETED)
            if not done:
                errors.append("timeout")
                break
            for future in sorted(done, key=lambda f: source_order[futures[f]]):
                source = futures.pop(future)
                info, error = future.result()
                if error is None:
                    log(f"'{query[:50]}' -> {source.name} "
                        f"({info.get('abr') or '?'} kbps, {info.get('asr') or '?'} Hz)")
                    for pending in futures:
                        pending.cancel()
                    return info
                if isinstance(error, NotFound):
                    errors.append(str(error))
                else:
                    errors.append(f"{source.name}: {str(error)[:100]}")
        for future in futures:
            future.cancel()
        return None

    youtube_tried = False

    def run_priority(group: list[Source], include_youtube: bool = True) -> dict | None:
        """Finish every YouTube proxy/candidate before starting alternate sources."""
        nonlocal youtube_tried
        if not YOUTUBE_FIRST:
            return run_group(group)
        youtube = [s for s in group if s.name == "youtube" and include_youtube]
        others = [s for s in group if s.name != "youtube"]
        if not youtube:
            return run_group(others)
        youtube_tried = True
        info = run_group(youtube, min(DEADLINE, t0 + YOUTUBE_FIRST_TIMEOUT))
        if info:
            return info
        return run_group(others) if others else None

    info = run_priority(healthy)
    if info:
        return info
    if time.time() - t0 <= DEADLINE:
        info = run_priority(cooling, include_youtube=not youtube_tried)
        if info:
            return info
    raise Unavailable(errors)
