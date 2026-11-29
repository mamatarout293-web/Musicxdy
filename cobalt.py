"""Keyless YouTube search plus Cobalt audio resolution.

yt-dlp is used only for flat metadata search (no player request, no cookies,
no stream URLs). Cobalt is the only component that resolves playable audio.
"""
from __future__ import annotations

import asyncio
import os
import re
import urllib.parse
from typing import Any

import aiohttp
from yt_dlp import YoutubeDL

COBALT_API_URL = os.getenv("COBALT_API_URL", "http://cobalt.railway.internal:9000/").strip()
if not COBALT_API_URL.endswith("/"):
    COBALT_API_URL += "/"

VIDEO_ID_RE = re.compile(
    r"(?:v=|youtu\.be/|shorts/|embed/|live/)([\w-]{11})", re.I
)
_SEARCH_PREFIX = re.compile(r"^ytsearch\d*:", re.I)


class CobaltError(RuntimeError):
    pass


def video_id(url: str) -> str | None:
    """Extract a YouTube video id from a watch/short/embed/live URL."""
    if not url:
        return None
    match = VIDEO_ID_RE.search(url)
    return match.group(1) if match else None


def _flat_opts() -> dict:
    return {
        "extract_flat": True,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 10,
        "retries": 1,
    }


def _flat_search(query: str) -> dict:
    """Blocking flat search; called through asyncio.to_thread."""
    target = query.strip()
    if not _SEARCH_PREFIX.match(target):
        target = f"ytsearch1:{target}"
    else:
        target = _SEARCH_PREFIX.sub("ytsearch1:", target)
    with YoutubeDL(_flat_opts()) as ydl:
        info = ydl.extract_info(target, download=False)
    entries = [entry for entry in (info.get("entries") or [info]) if entry]
    if not entries:
        raise CobaltError("youtube search returned no results")
    entry = entries[0]
    vid = entry.get("id") or video_id(entry.get("url") or entry.get("webpage_url") or "")
    if not vid:
        raise CobaltError("youtube search returned no video id")
    return {
        "id": vid,
        "title": entry.get("title") or "Unknown",
        "duration": int(entry.get("duration") or 0),
        "channel": entry.get("channel") or entry.get("uploader") or "",
        "page": entry.get("webpage_url") or f"https://www.youtube.com/watch?v={vid}",
        "thumbnails": entry.get("thumbnails") or [],
    }


def _direct_info(url: str) -> dict:
    """Flat metadata for a direct URL; no player request and no stream URL."""
    with YoutubeDL(_flat_opts()) as ydl:
        info = ydl.extract_info(url, download=False)
    entries = [entry for entry in (info.get("entries") or [info]) if entry]
    if not entries:
        raise CobaltError("youtube link returned no video")
    entry = entries[0]
    vid = entry.get("id") or video_id(url)
    if not vid:
        raise CobaltError("youtube link has no video id")
    return {
        "id": vid,
        "title": entry.get("title") or "Unknown",
        "duration": int(entry.get("duration") or 0),
        "channel": entry.get("channel") or entry.get("uploader") or "",
        "page": url,
        "thumbnails": entry.get("thumbnails") or [],
    }


async def search_top(query: str) -> dict:
    """Flat ytsearch1 lookup; yt-dlp runs in a worker thread."""
    if video_id(query):
        return await asyncio.to_thread(_direct_info, query)
    return await asyncio.to_thread(_flat_search, query)


def _pick_url(data: Any) -> str | None:
    if isinstance(data, str) and data.strip():
        return data.strip()
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("url"), str) and data["url"].strip():
        return data["url"].strip()
    if data.get("status") == "picker":
        for item in data.get("picker") or []:
            found = _pick_url(item)
            if found:
                return found
    if data.get("status") == "local-processing":
        for item in data.get("tunnel") or []:
            found = _pick_url(item)
            if found:
                return found
    for key in ("audio", "stream", "tunnel"):
        found = _pick_url(data.get(key))
        if found:
            return found
    return None


async def _post_cobalt(video: str) -> str:
    payload = {
        "url": f"https://www.youtube.com/watch?v={video}",
        "downloadMode": "audio",
        "audioFormat": "best",
    }
    timeout = aiohttp.ClientTimeout(total=25)
    last: Exception | None = None
    for attempt in range(3):
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    COBALT_API_URL,
                    json=payload,
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                ) as response:
                    body = await response.json(content_type=None)
                    if response.status == 429 or response.status >= 500:
                        last = CobaltError(f"cobalt HTTP {response.status}: {str(body)[:160]}")
                        if attempt < 2:
                            await asyncio.sleep(1)
                            continue
                        raise last
                    if response.status >= 400:
                        raise CobaltError(f"cobalt HTTP {response.status}: {str(body)[:160]}")
                    if isinstance(body, dict) and body.get("status") == "error":
                        raise CobaltError(f"cobalt error: {body.get('error') or body}")
                    found = _pick_url(body)
                    if found:
                        return urllib.parse.urljoin(COBALT_API_URL, found)
                    raise CobaltError(f"cobalt returned no audio URL: {str(body)[:160]}")
        except CobaltError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as error:
            last = error
            if attempt < 2:
                await asyncio.sleep(1)
                continue
            raise CobaltError(f"cobalt network error: {error}") from error
    raise CobaltError(f"cobalt failed: {last}")


async def resolve(query: str) -> dict:
    found = await search_top(query)
    url = await _post_cobalt(found["id"])
    return {
        "title": found["title"],
        "url": url,
        "page": found["page"],
        "duration": found["duration"],
        "artist": found.get("channel") or "",
        "headers": {},
        "source": "youtube",
        "thumbnails": found.get("thumbnails") or [],
        "official": False,
    }
