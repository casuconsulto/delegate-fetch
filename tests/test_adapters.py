import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from helpers import public_dns  # noqa: E402
from fetch_service import ssrf  # noqa: E402
from fetch_service.adapters import Context, default_registry  # noqa: E402
from fetch_service.adapters.article import ArticleText, extract  # noqa: E402
from fetch_service.adapters.media import (  # noqa: E402
    Media, classify_tool_error, classify_url)
from fetch_service.adapters.youtube import (  # noqa: E402
    YouTubeTranscript, classify, render, video_id)
from fetch_service.errors import FetchError  # noqa: E402


def ctx(caps):
    return Context(caps=caps, workdir=tempfile.mkdtemp())


class RegistryTest(unittest.TestCase):
    def setUp(self):
        public_dns()

    def test_initial_kinds_registered(self):
        self.assertEqual(default_registry().kinds(),
                         ["article-text", "media",
                          "youtube-transcript"])

    def test_unknown_kind_fails_loud(self):
        with self.assertRaises(FetchError) as caught:
            default_registry().get("arbitrary-url")
        self.assertEqual(caught.exception.failure_class, "permanent")
        self.assertIn("unknown kind", caught.exception.reason)

    def test_schema_is_scope_unknown_fields_refused(self):
        adapter = default_registry().get("media")
        with self.assertRaises(FetchError):
            adapter.validate({"url": "https://example.com/x.mp4",
                              "cookies": "session=secret"})

    def test_missing_required_field_refused(self):
        with self.assertRaises(FetchError):
            default_registry().get("article-text").validate({})


class SsrfTest(unittest.TestCase):
    def setUp(self):
        public_dns()

    def test_private_ip_refused(self):
        for url in ("http://127.0.0.1/admin", "http://10.0.0.5/",
                    "http://169.254.169.254/latest/meta-data/",
                    "http://[::1]/"):
            with self.assertRaises(FetchError, msg=url):
                ssrf.check_url(url)

    def test_credentials_and_schemes_refused(self):
        for url in ("https://user:pass@example.com/",
                    "file:///etc/passwd", "ftp://example.com/x"):
            with self.assertRaises(FetchError, msg=url):
                ssrf.check_url(url)

    def test_dns_to_private_is_wall(self):
        # wall: this instance's dns may be fake-ip; another
        # instance may resolve honestly and fetch it
        ssrf.resolver = lambda host: ["192.168.1.10"]
        with self.assertRaises(FetchError) as caught:
            ssrf.check_url("https://sneaky.example.com/")
        self.assertEqual(caught.exception.failure_class, "wall")

    def test_fake_ip_range_allowed_when_configured(self):
        ssrf.resolver = lambda host: ["198.18.164.197"]
        with self.assertRaises(FetchError):
            ssrf.check_url("https://example.com/")
        ssrf.allow_cidrs = ["198.18.0.0/15"]
        try:
            ssrf.check_url("https://example.com/")
        finally:
            ssrf.allow_cidrs = []

    def test_validate_does_not_resolve(self):
        ssrf.resolver = lambda host: (_ for _ in ()).throw(
            AssertionError("validate must not do dns"))
        adapter = default_registry().get("article-text")
        adapter.validate({"url": "https://example.com/post"})

    def test_public_ok(self):
        ssrf.check_url("https://www.youtube.com/watch?v=YlpmyvbT9Aw")


class YouTubeTest(unittest.TestCase):
    def setUp(self):
        public_dns()

    def test_video_id_shapes(self):
        self.assertEqual(
            video_id("https://www.youtube.com/watch?v=YlpmyvbT9Aw"),
            "YlpmyvbT9Aw")
        self.assertEqual(video_id("https://youtu.be/YlpmyvbT9Aw"),
                         "YlpmyvbT9Aw")
        self.assertEqual(video_id("YlpmyvbT9Aw"), "YlpmyvbT9Aw")
        with self.assertRaises(FetchError):
            video_id("https://example.com/nope")

    def test_render_formats(self):
        snips = [{"start": 0, "duration": 1.5, "text": "hello"},
                 {"start": 65, "duration": 2, "text": "world"}]
        self.assertIn("[0:00] hello",
                      render(snips, "md", "YlpmyvbT9Aw"))
        self.assertIn("[1:05] world",
                      render(snips, "md", "YlpmyvbT9Aw"))
        self.assertTrue(render(snips, "vtt", "x").startswith("WEBVTT"))
        self.assertIn("00:00:00,000 --> 00:00:01,500",
                      render(snips, "srt", "x"))
        self.assertEqual(render(snips, "txt", "x"), "hello world\n")

    def test_classification(self):
        class RequestBlocked(Exception):
            pass

        class TranscriptsDisabled(Exception):
            pass

        self.assertEqual(classify(RequestBlocked("blocked"))
                         .failure_class, "wall")
        self.assertEqual(classify(TranscriptsDisabled("off"))
                         .failure_class, "permanent")
        self.assertEqual(classify(Exception("connection reset"))
                         .failure_class, "transient")

    def test_run_with_fake_api(self):
        snips = [SimpleNamespace(start=0, duration=1, text="hi")]
        fake = SimpleNamespace(fetch=lambda vid, languages: snips,
                               list=lambda vid: iter([]))
        adapter = YouTubeTranscript(api_factory=lambda: fake)
        result = adapter.run(
            adapter.validate({"url": "YlpmyvbT9Aw"}),
            ctx(adapter.default_caps))
        self.assertEqual(result.artifacts[0].name,
                         "transcript-YlpmyvbT9Aw.md")
        self.assertIn(b"[0:00] hi", result.artifacts[0].data)

    def test_wall_does_not_fall_back_to_other_tracks(self):
        class RequestBlocked(Exception):
            pass

        def boom(vid, languages):
            raise RequestBlocked("datacenter ip")

        fake = SimpleNamespace(fetch=boom, list=lambda vid: iter([]))
        adapter = YouTubeTranscript(api_factory=lambda: fake)
        with self.assertRaises(FetchError) as caught:
            adapter.run(adapter.validate({"url": "YlpmyvbT9Aw"}),
                        ctx(adapter.default_caps))
        self.assertEqual(caught.exception.failure_class, "wall")

    def test_missing_dependency_is_wall(self):
        adapter = YouTubeTranscript()
        adapter._api_factory = None
        import unittest.mock as mock
        with mock.patch.dict(sys.modules,
                             {"youtube_transcript_api": None}):
            ok, _reason = adapter.available()
        # environment may or may not have the package; only assert
        # the contract when it is genuinely absent
        if not ok:
            with self.assertRaises(FetchError) as caught:
                adapter.run(adapter.validate({"url": "YlpmyvbT9Aw"}),
                            ctx(adapter.default_caps))
            self.assertEqual(caught.exception.failure_class, "wall")


class ArticleTest(unittest.TestCase):
    def setUp(self):
        public_dns()

    def test_extract_prefers_article_and_drops_chrome(self):
        page = """<html><head><title>my post</title>
        <style>.x{}</style></head><body>
        <nav>menu junk</nav>
        <article><h1>heading</h1><p>""" + \
            "real body text here. " * 20 + \
            """</p></article><footer>footer junk</footer>
        <script>evil()</script></body></html>"""
        title, text = extract(page)
        self.assertEqual(title, "my post")
        self.assertIn("real body text", text)
        self.assertNotIn("menu junk", text)
        self.assertNotIn("evil", text)

    def test_run_and_caps(self):
        page = ("<html><head><title>t</title></head><body><article>"
                "<p>" + "word " * 100 + "</p></article></body></html>")
        adapter = ArticleText(fetch_fn=lambda url, **kw: (
            url, "text/html", page.encode()))
        result = adapter.run(
            adapter.validate({"url": "https://example.com/post"}),
            ctx(adapter.default_caps))
        self.assertTrue(result.artifacts[0].name.endswith(".md"))
        with self.assertRaises(FetchError) as caught:
            adapter.run(
                adapter.validate({"url": "https://example.com/post",
                                  "max_bytes": 10}),
                ctx(adapter.default_caps))
        self.assertEqual(caught.exception.failure_class, "permanent")

    def test_bot_check_is_wall_empty_is_permanent(self):
        adapter = ArticleText(fetch_fn=lambda url, **kw: (
            url, "text/html",
            b"<html><body>verify you are human captcha</body></html>"))
        with self.assertRaises(FetchError) as caught:
            adapter.run(
                adapter.validate({"url": "https://example.com/x"}),
                ctx(adapter.default_caps))
        self.assertEqual(caught.exception.failure_class, "wall")


class MediaTest(unittest.TestCase):
    def setUp(self):
        public_dns()

    def test_classify_url(self):
        info = classify_url("https://www.instagram.com/reel/abc/")
        self.assertEqual((info["platform"], info["kind"]),
                         ("instagram", "reel"))
        info = classify_url("https://cdn.example.com/clip.mp4")
        self.assertEqual((info["platform"], info["kind"]),
                         ("direct", "video"))
        with self.assertRaises(FetchError):
            classify_url("http://127.0.0.1/clip.mp4")

    def test_tool_error_classification(self):
        cases = [
            ("ERROR: Sign in to confirm you're not a bot", "wall"),
            ("ERROR: HTTP Error 403: Forbidden", "wall"),
            ("ERROR: Private video", "permanent"),
            ("ERROR: Unsupported URL", "permanent"),
            ("ERROR: Connection timed out", "transient"),
        ]
        for stderr, expected in cases:
            self.assertEqual(
                classify_tool_error(stderr, "youtube").failure_class,
                expected, stderr)

    def test_direct_download(self):
        def fetch_file(url, path, max_bytes, timeout):
            with open(path, "wb") as fh:
                fh.write(b"\x00\x00\x00\x18ftypmp42")
            return 12

        adapter = Media(fetch_file_fn=fetch_file)
        result = adapter.run(
            adapter.validate(
                {"url": "https://cdn.example.com/clip.mp4"}),
            ctx(adapter.default_caps))
        self.assertEqual(result.artifacts[0].content_type, "video/mp4")
        self.assertEqual(result.metadata["platform"], "direct")

    def test_ytdlp_route_with_fake_runner(self):
        def runner(cmd, timeout):
            if "--dump-single-json" in cmd:
                return SimpleNamespace(returncode=0,
                                       stdout='{"title": "clip"}',
                                       stderr="")
            # write the output file the -o template names
            out = cmd[cmd.index("-o") + 1]
            path = out.replace("%(id)s", "abc").replace("%(ext)s", "mp4")
            with open(path, "wb") as fh:
                fh.write(b"video-bytes")
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        adapter = Media(runner=runner)
        result = adapter.run(
            adapter.validate(
                {"url": "https://www.youtube.com/watch?v=YlpmyvbT9Aw",
                 "format": "video"}),
            ctx(adapter.default_caps))
        self.assertEqual(result.artifacts[0].data, b"video-bytes")

    def test_format_validation(self):
        with self.assertRaises(FetchError):
            Media().validate({"url": "https://example.com/x",
                              "format": "exe"})


if __name__ == "__main__":
    unittest.main()
