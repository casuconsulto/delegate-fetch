"""guarded http fetch on stdlib urllib.

every hop (initial + each redirect) passes the ssrf guard, reads
are byte-capped, and http statuses classify into the shared
taxonomy: 401/403/407/429 are walls (another instance may pass),
404/410/other 4xx are permanent, 5xx and network errors transient.
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request

from . import ssrf
from .errors import permanent, transient, wall

USER_AGENT = "Mozilla/5.0 (compatible; delegate-fetch/0.1; +https://casuconsulto.click)"
WALL_STATUSES = (401, 403, 407, 429)


def classify_status(status: int, url: str):
    host = ssrf.host_of(url)
    if status in WALL_STATUSES:
        return wall(f"{host} answered http {status} — wall for this instance")
    if status >= 500:
        return transient(f"{host} answered http {status}")
    return permanent(f"{host} answered http {status}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(url: str, *, max_bytes: int, timeout: float = 30,
          accept: str = "*/*", opener=None):
    """-> (final_url, content_type, bytes). raises FetchError."""
    current = url
    for _hop in range(6):
        ssrf.check_url(current)
        req = urllib.request.Request(current, headers={
            "user-agent": USER_AGENT, "accept": accept})
        open_fn = opener or urllib.request.build_opener(
            _NoRedirect).open
        try:
            resp = open_fn(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                location = exc.headers.get("location", "")
                current = urllib.parse.urljoin(current, location)
                continue
            raise classify_status(exc.code, current)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise transient(f"fetch failed: {exc}")
        with resp:
            status = getattr(resp, "status", 200)
            if status in (301, 302, 303, 307, 308):
                location = resp.headers.get("location", "")
                current = urllib.parse.urljoin(current, location)
                continue
            if status != 200:
                raise classify_status(status, current)
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise permanent(
                    f"response over the {max_bytes} byte cap — refused")
            ctype = resp.headers.get("content-type", "")
            return current, ctype, data
    raise permanent("too many redirects")


def fetch_to_file(url: str, path, *, max_bytes: int,
                  timeout: float = 120, opener=None) -> int:
    """stream a direct-media url to path under the byte cap."""
    current = url
    for _hop in range(6):
        ssrf.check_url(current)
        req = urllib.request.Request(current, headers={
            "user-agent": USER_AGENT})
        open_fn = opener or urllib.request.build_opener(
            _NoRedirect).open
        try:
            resp = open_fn(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                current = urllib.parse.urljoin(
                    current, exc.headers.get("location", ""))
                continue
            raise classify_status(exc.code, current)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise transient(f"fetch failed: {exc}")
        with resp:
            status = getattr(resp, "status", 200)
            if status in (301, 302, 303, 307, 308):
                current = urllib.parse.urljoin(
                    current, resp.headers.get("location", ""))
                continue
            if status != 200:
                raise classify_status(status, current)
            size = 0
            with open(path, "wb") as fh:
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        raise permanent(
                            "that file is over the download cap — refused")
                    fh.write(chunk)
            return size
    raise permanent("too many redirects")
