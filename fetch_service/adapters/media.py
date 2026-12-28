"""media: mu /dl generalized into a delegable kind.

url + format auto|video|audio|image|text. yt-dlp for video/audio,
gallery-dl for images/carousels, yt-dlp metadata + og-tag scrape
for post text, guarded direct fetch for direct-media urls.
public content only, no cookies, no credentials, ever. ssrf guard
on every url and redirect hop. size/file/time caps are worker
caps: a payload may ask for less, never more.

what changed from casu-dl: no discord attachment fitting (no
recompression to 24 MiB — that is a consumer concern, mu can fit
what it receives), errors classify into wall/permanent/transient,
and results are artifacts core hashes, not base64 in a reply.
"""

from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
import urllib.parse

from .. import httpfetch, ssrf
from ..errors import FetchError, permanent, transient, wall
from .base import Adapter, Artifact, Result

FORMATS = ("auto", "video", "audio", "image", "text")

PLATFORMS = {
    "facebook": ("facebook.com", "fb.watch", "fb.com"),
    "instagram": ("instagram.com", "instagr.am"),
    "youtube": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    "tiktok": ("tiktok.com",),
    "twitter": ("twitter.com", "x.com", "t.co"),
    "reddit": ("reddit.com", "redd.it"),
    "vimeo": ("vimeo.com",),
    "soundcloud": ("soundcloud.com",),
    "twitch": ("twitch.tv",),
    "threads": ("threads.net", "threads.com"),
    "pinterest": ("pinterest.com", "pin.it"),
    "tumblr": ("tumblr.com",),
    "bsky": ("bsky.app",),
}
MEDIA_EXTS = {
    ".mp4": "video", ".webm": "video", ".mov": "video",
    ".mkv": "video", ".m4v": "video",
    ".jpg": "image", ".jpeg": "image", ".png": "image",
    ".gif": "image", ".webp": "image",
    ".mp3": "audio", ".ogg": "audio", ".wav": "audio",
    ".m4a": "audio", ".flac": "audio", ".opus": "audio",
}
CONTENT_TYPES = {
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".mkv": "video/x-matroska", ".m4v": "video/x-m4v",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp",
    ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".wav": "audio/wav",
    ".m4a": "audio/mp4", ".flac": "audio/flac", ".opus": "audio/opus",
    ".md": "text/markdown",
}


def _host_matches(host, suffix):
    return host == suffix or host.endswith("." + suffix)


def classify_url(url):
    """-> {platform, kind, url, host}; ssrf guard runs first."""
    parsed = ssrf.check_url(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path.lower()
    ext = os.path.splitext(path)[1]
    for platform, suffixes in PLATFORMS.items():
        if any(_host_matches(host, s) for s in suffixes):
            return {"platform": platform,
                    "kind": _platform_kind(platform, path),
                    "url": url, "host": host}
    if ext in MEDIA_EXTS:
        return {"platform": "direct", "kind": MEDIA_EXTS[ext],
                "url": url, "host": host}
    # omnibox, as in casu-dl: any public site is fair game, yt-dlp
    # knows ~1800 extractors; the ssrf guard is the boundary.
    return {"platform": host.removeprefix("www.").split(".")[0],
            "kind": "page", "url": url, "host": host}


def _platform_kind(platform, path):
    if "/stories/" in path or "/story" in path:
        return "story"
    if "/reel" in path or "/shorts/" in path:
        return "reel"
    if platform in ("youtube", "vimeo", "twitch", "tiktok"):
        return "video"
    if platform == "soundcloud":
        return "audio"
    if any(p in path for p in ("/p/", "/posts/", "/photo",
                               "/status/", "/comments/")):
        return "post"
    return "page"


def slugify(text, fallback="media", limit=60):
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:limit].strip("-") or fallback


def post_markdown(info, url):
    title = info.get("title") or info.get("description", "")[:80] or "post"
    lines = [f"# {title}", ""]
    body = (info.get("description") or "").strip()
    if body and body != title:
        lines += [body, ""]
    meta = []
    for label, key in (("author", "uploader"),
                       ("author id", "uploader_id"),
                       ("posted", "upload_date"),
                       ("platform", "extractor"), ("id", "id"),
                       ("likes", "like_count"), ("views", "view_count"),
                       ("comments", "comment_count")):
        value = info.get(key)
        if value not in (None, ""):
            meta.append(f"- {label}: {value}")
    meta.append(f"- source: {url}")
    lines += ["## metadata", ""] + meta + [""]
    comments = info.get("comments") or []
    if comments:
        lines += [f"## comments ({len(comments)})", ""]
        for comment in comments[:200]:
            author = comment.get("author") or "?"
            text = (comment.get("text") or "").strip()
            likes = comment.get("like_count")
            suffix = f" ({likes} likes)" if likes else ""
            lines.append(f"- **{author}**{suffix}: {text}")
        lines.append("")
    return "\n".join(lines)


def classify_tool_error(stderr, platform):
    """yt-dlp/gallery-dl stderr -> shared taxonomy."""
    tail = [line for line in (stderr or "").splitlines() if line.strip()]
    msg = tail[-1] if tail else "download failed"
    msg = re.sub(r"^ERROR:\s*", "", msg).strip()
    low = msg.lower()
    if any(w in low for w in ("private video", "private account",
                              "this post is private", "age-restricted",
                              "age restricted", "removed",
                              "no longer available",
                              "account has been terminated",
                              "copyright")):
        return permanent(f"{platform}: {msg[:300]}")
    if any(w in low for w in ("sign in to confirm", "not a bot",
                              "http error 403", "http error 429",
                              "too many requests", "blocked",
                              "login required", "requires login",
                              "log in", "cookies", "captcha",
                              "rate-limit", "rate limit")):
        # a login/bot wall on this instance may not wall a
        # residential instance; public content only either way
        return wall(f"{platform} is walling this instance: {msg[:240]}")
    if any(w in low for w in ("timed out", "timeout", "connection",
                              "temporarily", "http error 5",
                              "network", "eof occurred")):
        return transient(f"{platform}: {msg[:300]}")
    if any(w in low for w in ("unsupported url", "no video formats",
                              "no media", "not found", "http error 404")):
        return permanent(f"{platform}: {msg[:300]}")
    return transient(f"{platform}: {msg[:300]}")


class Media(Adapter):
    kind = "media"
    version = "1"
    description = "public media download: url + format auto|video|audio|image|text"
    schema = {
        "url": ("str", True, None),
        "format": ("str", False, "auto"),
        "max_bytes": ("int", False, None),
    }
    default_caps = {"max_bytes": 300 * 1024 * 1024,   # casu-dl source cap
                    "max_files": 10,
                    "timeout_secs": 300}

    def __init__(self, runner=None, fetch_fn=None, fetch_file_fn=None):
        # runner(cmd, timeout) -> CompletedProcess-like; injectable
        self._runner = runner
        self._fetch = fetch_fn or httpfetch.fetch
        self._fetch_file = fetch_file_fn or httpfetch.fetch_to_file

    # -- tools ---------------------------------------------------------
    def _tool_available(self, module):
        import importlib.util
        return importlib.util.find_spec(module) is not None

    def available(self):
        if self._runner is not None:
            return True, ""
        missing = [m for m in ("yt_dlp", "gallery_dl")
                   if not self._tool_available(m)]
        if len(missing) == 2:
            return False, "yt-dlp and gallery-dl not installed"
        return True, ""

    def source_key(self, payload):
        return ssrf.host_of(payload.get("url", "")) or self.kind

    def validate_values(self, payload):
        if payload["format"] not in FORMATS:
            raise permanent(f"format must be one of: {', '.join(FORMATS)}")
        ssrf.check_url(payload["url"], resolve=False)
        return payload

    def _run_tool(self, cmd, timeout):
        if self._runner is not None:
            return self._runner(cmd, timeout)
        try:
            return subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            raise transient("download timed out — too big or too slow")
        except FileNotFoundError:
            raise wall(f"{cmd[0]} isn't installed on this instance")

    def _ytdlp_base(self, max_bytes):
        return [sys.executable, "-m", "yt_dlp", "--no-playlist",
                "--no-warnings", "--restrict-filenames",
                "--max-filesize", str(max_bytes),
                "--socket-timeout", "30", "--retries", "2",
                "--extractor-args",
                "youtube:player_client=tv,web_safari,android"]

    def _workdir_files(self, workdir):
        out = []
        for root, _dirs, names in os.walk(workdir):
            for name in sorted(names):
                path = os.path.join(root, name)
                if os.path.getsize(path) > 0 and not name.endswith(
                        (".part", ".ytdl", ".json")):
                    out.append(path)
        return out

    def _download_ytdlp(self, url, workdir, audio, caps):
        if self._runner is None and not self._tool_available("yt_dlp"):
            raise wall("yt-dlp not installed on this instance")
        fmt = ("bestaudio[ext=m4a]/bestaudio" if audio else
               "bestvideo[height<=1080]+bestaudio/"
               "best[height<=1080]/best")
        cmd = self._ytdlp_base(caps["max_bytes"]) + [
            "-f", fmt, "--merge-output-format", "mp4",
            "-o", os.path.join(workdir, "%(id)s.%(ext)s"), url]
        if audio:
            cmd[3:3] = ["-x", "--audio-format", "mp3"]
        proc = self._run_tool(cmd, caps["timeout_secs"])
        files = self._workdir_files(workdir)
        if proc.returncode != 0 or not files:
            raise classify_tool_error(proc.stderr, "the platform")
        return files

    def _download_gallery(self, url, workdir, caps):
        if self._runner is None and not self._tool_available("gallery_dl"):
            raise wall("gallery-dl not installed on this instance")
        cmd = [sys.executable, "-m", "gallery_dl", "--no-mtime",
               "--range", f"1-{caps['max_files']}", "-D", workdir,
               "-f", "{id|filename}.{extension}", url]
        proc = self._run_tool(cmd, caps["timeout_secs"])
        files = self._workdir_files(workdir)
        if not files:
            raise classify_tool_error(proc.stderr, "the platform")
        return files

    def _metadata(self, url, caps, comments=False):
        cmd = self._ytdlp_base(caps["max_bytes"]) + [
            "--dump-single-json", "--skip-download"]
        if comments:
            cmd += ["--write-comments", "--extractor-args",
                    "youtube:max_comments=100,all,all,all"]
        cmd.append(url)
        proc = self._run_tool(cmd, min(90, caps["timeout_secs"]))
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            raise classify_tool_error(proc.stderr, "the platform")
        try:
            return json.loads(proc.stdout)
        except ValueError:
            raise transient("platform returned unreadable metadata")

    def _scrape_post(self, url, caps):
        _final, _ctype, data = self._fetch(
            url, max_bytes=2 * 1024 * 1024, timeout=30)
        page = data.decode("utf-8", errors="replace")
        info = {"extractor": ssrf.host_of(url)}
        for prop, key in (("og:title", "title"),
                          ("og:description", "description")):
            match = re.search(
                rf'<meta[^>]+property="{prop}"[^>]+content="([^"]*)"',
                page) or re.search(
                rf'<meta[^>]+content="([^"]*)"[^>]+property="{prop}"',
                page)
            if match:
                info[key] = html.unescape(match.group(1))
        if not info.get("description") and not info.get("title"):
            raise wall("no readable post text there — login wall "
                       "for this instance, most likely")
        return info

    def _post_text(self, url, platform, caps):
        try:
            meta = self._metadata(url, caps, comments=True)
        except FetchError:
            meta = self._scrape_post(url, caps)
        text = post_markdown(meta, url)
        title = meta.get("title") or meta.get("id") or "post"
        name = f"{slugify(f'{platform}-{title}')}.md"
        return Result(
            artifacts=[Artifact(name, text.encode(), "text/markdown")],
            metadata={"platform": platform, "title": title,
                      "source_url": url, "format": "text"})

    def _package(self, platform, title, paths, url, caps):
        if len(paths) > caps["max_files"]:
            paths = paths[:caps["max_files"]]
        artifacts = []
        total = 0
        for index, path in enumerate(paths):
            size = os.path.getsize(path)
            total += size
            if total > caps["max_bytes"]:
                raise permanent(
                    "download over the byte cap — refused")
            ext = os.path.splitext(path)[1].lower() or ".bin"
            stem = slugify(f"{platform}-{title}" if title else platform)
            if len(paths) > 1:
                stem = f"{stem}-{index + 1}"
            with open(path, "rb") as fh:
                artifacts.append(Artifact(
                    f"{stem}{ext}", fh.read(),
                    CONTENT_TYPES.get(ext, "application/octet-stream")))
        if not artifacts:
            raise transient("download produced no files")
        return Result(
            artifacts=artifacts,
            metadata={"platform": platform, "title": title,
                      "source_url": url, "files": len(artifacts),
                      "bytes": total})

    # -- main ------------------------------------------------------------
    def run(self, payload, ctx):
        url, fmt = payload["url"], payload["format"]
        caps = {"max_bytes": ctx.cap("max_bytes",
                                     payload.get("max_bytes")),
                "max_files": ctx.cap("max_files"),
                "timeout_secs": ctx.cap("timeout_secs")}
        info = classify_url(url)
        platform, kind = info["platform"], info["kind"]
        workdir = ctx.workdir
        if fmt == "text" or (fmt == "auto" and kind == "post"
                             and platform in ("facebook", "threads",
                                              "bsky", "tumblr")):
            return self._post_text(url, platform, caps)
        if platform == "direct":
            ext = os.path.splitext(
                urllib.parse.urlparse(url).path)[1] or ".bin"
            path = os.path.join(workdir, f"direct{ext}")
            self._fetch_file(url, path, max_bytes=caps["max_bytes"],
                             timeout=caps["timeout_secs"])
            title = os.path.splitext(os.path.basename(
                urllib.parse.urlparse(url).path))[0]
            return self._package(platform, title, [path], url, caps)
        order = (["gallery", "ytdlp"]
                 if kind in ("post", "image") and platform in
                 ("instagram", "facebook", "twitter", "pinterest",
                  "tumblr", "bsky")
                 else ["ytdlp", "gallery"])
        if fmt in ("audio", "video"):
            order = ["ytdlp"]
        if fmt == "image":
            order = ["gallery", "ytdlp"]
        errors = []
        for route in order:
            try:
                if route == "ytdlp":
                    paths = self._download_ytdlp(
                        url, workdir,
                        audio=(fmt == "audio"
                               or (fmt == "auto" and kind == "audio")),
                        caps=caps)
                else:
                    paths = self._download_gallery(url, workdir, caps)
                title = ""
                try:
                    title = self._metadata(url, caps).get("title") or ""
                except FetchError:
                    pass
                return self._package(platform, title, paths, url, caps)
            except FetchError as exc:
                errors.append(exc)
                for path in self._workdir_files(workdir):
                    os.unlink(path)
        if fmt == "auto":
            try:
                return self._post_text(url, platform, caps)
            except FetchError as exc:
                errors.append(exc)
        # wall beats transient beats permanent when routes disagree:
        # another instance may pass a wall; nothing fixes permanent
        # only when every route agrees it is permanent.
        for cls in ("wall", "transient", "permanent"):
            for exc in errors:
                if exc.failure_class == cls:
                    raise exc
        raise transient("download failed")
