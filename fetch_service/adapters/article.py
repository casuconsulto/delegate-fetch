"""article-text: a public article/post url -> readable text.

stdlib extraction only: fetch the page through the ssrf guard,
drop script/style/nav/header/footer/aside/form chrome, prefer
<article>/<main> when present, emit markdown-ish text with the
title and source. no cookies, no credentials; a login/bot wall
classifies as wall so another instance can try, a paywall that
serves no text classifies permanent with the reason named.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

from .. import httpfetch, ssrf
from ..errors import permanent, wall
from .base import Adapter, Artifact, Result

_SKIP = {"script", "style", "noscript", "nav", "header", "footer",
         "aside", "form", "svg", "button", "select", "textarea"}
_BLOCK = {"p", "div", "section", "article", "main", "li", "tr",
          "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre"}


class _Extractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self._skip_depth = 0
        self._article_depth = 0
        self._saw_article = False
        self.parts = []          # (in_article, text)
        self._heading = None

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag in _SKIP:
            self._skip_depth += 1
        if tag in ("article", "main"):
            self._article_depth += 1
            self._saw_article = True
        if tag in ("h1", "h2", "h3"):
            self._heading = tag
        if tag in _BLOCK:
            self.parts.append((self._article_depth > 0, "\n\n"))

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in _SKIP and self._skip_depth:
            self._skip_depth -= 1
        if tag in ("article", "main") and self._article_depth:
            self._article_depth -= 1
        if tag in ("h1", "h2", "h3"):
            self._heading = None
        if tag in _BLOCK:
            self.parts.append((self._article_depth > 0, "\n\n"))

    def handle_data(self, data):
        if self._in_title:
            self.title += data
            return
        if self._skip_depth:
            return
        text = data.strip()
        if not text:
            return
        if self._heading:
            level = {"h1": "#", "h2": "##", "h3": "###"}[self._heading]
            text = f"\n\n{level} {text}\n\n"
        self.parts.append((self._article_depth > 0, text + " "))

    def text(self):
        if self._saw_article:
            chosen = [t for in_art, t in self.parts if in_art]
            if sum(len(t.strip()) for t in chosen) >= 200:
                return self._clean("".join(chosen))
        return self._clean("".join(t for _a, t in self.parts))

    @staticmethod
    def _clean(text):
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        lines = [line.strip() for line in text.splitlines()]
        return "\n".join(lines).strip()


def extract(html_text: str):
    parser = _Extractor()
    parser.feed(html_text)
    return parser.title.strip(), parser.text()


class ArticleText(Adapter):
    kind = "article-text"
    version = "1"
    description = "public article/post page as readable text"
    schema = {
        "url": ("str", True, None),
        "max_bytes": ("int", False, None),
    }
    default_caps = {"max_bytes": 2 * 1024 * 1024,
                    "max_html_bytes": 8 * 1024 * 1024,
                    "timeout_secs": 30}

    def __init__(self, fetch_fn=None):
        self._fetch = fetch_fn or httpfetch.fetch

    def source_key(self, payload):
        return ssrf.host_of(payload.get("url", "")) or self.kind

    def validate_values(self, payload):
        parsed = ssrf.check_url(payload["url"], resolve=False)
        payload["url"] = parsed.geturl()
        return payload

    def run(self, payload, ctx):
        url = payload["url"]
        final_url, ctype, data = self._fetch(
            url, max_bytes=ctx.cap("max_html_bytes"),
            timeout=ctx.cap("timeout_secs"),
            accept="text/html,application/xhtml+xml,text/plain")
        if ctype and not any(t in ctype for t in
                             ("html", "text/plain", "xml")):
            raise permanent(f"not an article page: {ctype}")
        html_text = data.decode("utf-8", errors="replace")
        title, text = extract(html_text)
        if len(text) < 80:
            low = html_text.lower()
            if any(w in low for w in ("captcha", "are you a robot",
                                      "verify you are human",
                                      "enable javascript")):
                raise wall(f"{ssrf.host_of(url)} served a bot check "
                           "to this instance")
            raise permanent(
                "no readable article text there (login/paywall, "
                "most likely) — public content only")
        head = f"# {title}\n\n" if title else ""
        body = f"{head}{text}\n\nsource: {final_url}\n"
        encoded = body.encode()
        cap = ctx.cap("max_bytes", payload.get("max_bytes"))
        if len(encoded) > cap:
            raise permanent("article text over the byte cap — refused")
        slug = re.sub(r"[^a-z0-9]+", "-",
                      (title or ssrf.host_of(url)).lower()).strip("-")
        return Result(
            artifacts=[Artifact(f"{slug[:60] or 'article'}.md",
                                encoded, "text/markdown")],
            metadata={"title": title, "source_url": final_url,
                      "chars": len(text)})
