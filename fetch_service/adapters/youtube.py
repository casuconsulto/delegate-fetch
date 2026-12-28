"""youtube-transcript: url or id in, transcript artifact out.

rendering carried over from transcript-dl. no cookies, ever —
cookie auth gets accounts banned per upstream docs. youtube
blocks datacenter ips, which is exactly the wall class: this
instance is walled, another instance on a residential connection
is not, so the job re-delegates instead of sitting owed.
"""

from __future__ import annotations

import json
import re

from ..errors import permanent, transient, wall
from .base import Adapter, Artifact, Result

FORMATS = ("md", "txt", "srt", "vtt", "json")
_ID_RE = re.compile(
    r"(?:v=|youtu\.be/|shorts/|live/|embed/)([A-Za-z0-9_-]{11})")


def video_id(value: str) -> str:
    match = _ID_RE.search(value or "")
    if match:
        return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", value or ""):
        return value
    raise permanent(f"can't find a youtube video id in: {value}")


def _stamp(sec, comma=False):
    ms = int(round((sec - int(sec)) * 1000))
    sec = int(sec)
    return (f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:"
            f"{sec % 60:02d}{',' if comma else '.'}{ms:03d}")


def render(snips, fmt, vid):
    """snips: objects/dicts with start, duration, text."""
    rows = [(s["start"] if isinstance(s, dict) else s.start,
             s["duration"] if isinstance(s, dict) else s.duration,
             s["text"] if isinstance(s, dict) else s.text)
            for s in snips]
    if fmt == "json":
        return json.dumps(
            [{"start": a, "duration": b, "text": c}
             for a, b, c in rows], indent=1)
    if fmt == "srt":
        return "\n\n".join(
            f"{i + 1}\n{_stamp(a, True)} --> {_stamp(a + b, True)}\n{c}"
            for i, (a, b, c) in enumerate(rows)) + "\n"
    if fmt == "vtt":
        return "WEBVTT\n\n" + "\n\n".join(
            f"{_stamp(a)} --> {_stamp(a + b)}\n{c}"
            for a, b, c in rows) + "\n"
    if fmt == "md":
        head = f"# transcript — https://www.youtube.com/watch?v={vid}\n\n"
        return head + "\n".join(
            f"[{int(a) // 60}:{int(a) % 60:02d}] {c}"
            for a, _b, c in rows) + "\n"
    return " ".join(c.replace("\n", " ") for _a, _b, c in rows) + "\n"


def classify(exc: Exception):
    """youtube-transcript-api errors -> shared taxonomy."""
    name = type(exc).__name__
    text = str(exc).lower()
    if name in ("RequestBlocked", "IpBlocked") or any(
            w in text for w in ("blocked", "too many requests",
                                "429", "sign in to confirm")):
        return wall(f"youtube is walling this instance: {exc}")
    if name in ("TranscriptsDisabled", "NoTranscriptFound",
                "VideoUnavailable", "VideoUnplayable",
                "InvalidVideoId", "AgeRestricted",
                "NotTranslatable", "TranslationLanguageNotAvailable"):
        return permanent(f"youtube: {exc}")
    if any(w in text for w in ("timed out", "timeout", "connection",
                               "temporarily", "503", "502")):
        return transient(f"youtube: {exc}")
    return transient(f"youtube: {exc}")


class YouTubeTranscript(Adapter):
    kind = "youtube-transcript"
    version = "1"
    description = "youtube captions as md/txt/srt/vtt/json text"
    schema = {
        "url": ("str", True, None),
        "format": ("str", False, "md"),
        "lang": ("str", False, "en"),
    }
    default_caps = {"max_bytes": 5 * 1024 * 1024, "timeout_secs": 60}

    def __init__(self, api_factory=None):
        self._api_factory = api_factory

    def _api(self):
        if self._api_factory is not None:
            return self._api_factory()
        from youtube_transcript_api import YouTubeTranscriptApi
        return YouTubeTranscriptApi()

    def available(self):
        if self._api_factory is not None:
            return True, ""
        try:
            import youtube_transcript_api  # noqa: F401
        except ImportError:
            return False, "youtube-transcript-api not installed"
        return True, ""

    def source_key(self, payload):
        return "youtube.com"

    def validate_values(self, payload):
        if payload["format"] not in FORMATS:
            raise permanent(
                f"format must be one of: {', '.join(FORMATS)}")
        video_id(payload["url"])  # shape check, no network
        return payload

    def run(self, payload, ctx):
        vid = video_id(payload["url"])
        ok, reason = self.available()
        if not ok:
            raise wall(reason)
        api = self._api()
        try:
            try:
                snips = api.fetch(vid, languages=[payload["lang"]])
            except Exception as first:
                # fall back to any available track, like transcript-dl;
                # a wall on the first try is still a wall
                if classify(first).failure_class == "wall":
                    raise
                listing = api.list(vid)
                track = next(iter(listing), None)
                if track is None:
                    raise permanent(
                        "no captions available for this video")
                snips = track.fetch()
        except Exception as exc:
            from ..errors import FetchError
            if isinstance(exc, FetchError):
                raise
            raise classify(exc)
        snips = list(snips)
        text = render(snips, payload["format"], vid)
        data = text.encode()
        if len(data) > ctx.cap("max_bytes"):
            raise permanent("transcript over the byte cap — refused")
        ext = payload["format"]
        ctype = {"md": "text/markdown", "txt": "text/plain",
                 "srt": "application/x-subrip", "vtt": "text/vtt",
                 "json": "application/json"}[ext]
        return Result(
            artifacts=[Artifact(f"transcript-{vid}.{ext}", data, ctype)],
            metadata={"video_id": vid, "lines": len(snips),
                      "format": ext, "lang": payload["lang"],
                      "source_url":
                          f"https://www.youtube.com/watch?v={vid}"})
