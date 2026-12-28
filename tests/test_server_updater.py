import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from helpers import FakeAdapter, make_service  # noqa: E402
from fetch_service.client import FetchClient  # noqa: E402
from fetch_service.errors import FetchError  # noqa: E402
from fetch_service.server import serve_in_thread, source_allowed  # noqa: E402
from fetch_service.updater import (  # noqa: E402
    Updater, parse_version, resolve_boot_dir)


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.service, config = make_service(
            adapter=FakeAdapter(), bind="127.0.0.1", port=0)
        self.server, _ = serve_in_thread(self.service, config)
        self.port = self.server.server_address[1]
        self.client = FetchClient(f"http://127.0.0.1:{self.port}")
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))

    def test_health_and_capabilities(self):
        self.assertTrue(self.client.health()["ok"])
        caps = self.client.capabilities()
        self.assertEqual(caps["instance"], "vm")
        self.assertIn("fake", [k["kind"] for k in caps["kinds"]])

    def test_submit_subscribe_artifact_round_trip(self):
        view, data = self.client.fetch_artifact(
            "fake", {"url": "https://example.com/a"})
        self.assertEqual(data, b"hello fetch")
        meta = view["result"]["artifacts"][0]
        self.assertEqual(hashlib.sha256(data).hexdigest(),
                         meta["sha256"])

    def test_unknown_kind_400(self):
        with self.assertRaises(FetchError) as caught:
            self.client.submit("arbitrary-url",
                               {"url": "https://example.com"})
        self.assertEqual(caught.exception.failure_class, "permanent")

    def test_allowlist(self):
        cidrs = ["127.0.0.0/8", "100.64.0.0/10",
                 "fd7a:115c:a1e0::/48"]
        self.assertTrue(source_allowed("127.0.0.1", cidrs))
        self.assertTrue(source_allowed("100.101.2.3", cidrs))
        self.assertTrue(source_allowed("fd7a:115c:a1e0::1", cidrs))
        self.assertFalse(source_allowed("203.0.113.9", cidrs))
        self.assertFalse(source_allowed("192.168.1.5", cidrs))

    def test_token_gate_when_configured(self):
        service, config = make_service(
            adapter=FakeAdapter(), bind="127.0.0.1", port=0,
            token="sekrit")
        server, _ = serve_in_thread(service, config)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        port = server.server_address[1]
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health")
        self.assertEqual(caught.exception.code, 401)
        client = FetchClient(f"http://127.0.0.1:{port}",
                             token="sekrit")
        self.assertTrue(client.health()["ok"])


def make_release_zip(version, healthy=True):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("fetch_service/__init__.py",
                         f'__version__ = "{version}"\n')
        archive.writestr(
            "fetch_service/__main__.py",
            "import sys\n"
            + (f"print('delegate-fetch {version}')\n" if healthy
               else "sys.exit(3)\n"))
    return buffer.getvalue()


class UpdaterTest(unittest.TestCase):
    def setUp(self):
        self.install = Path(tempfile.mkdtemp(prefix="fetch-install-"))
        (self.install / "versions" / "0.1.0").mkdir(parents=True)
        (self.install / "current.txt").write_text("0.1.0\n")

    def _updater(self, releases):
        """releases: {version: (zip_bytes, sha256)} fake github."""
        latest = max(releases, key=parse_version)

        def opener(url):
            if url.endswith("/releases/latest"):
                assets = []
                for version, (_data, _digest) in releases.items():
                    assets.append({
                        "name": f"delegate-fetch-{version}.zip",
                        "browser_download_url":
                            f"https://example.test/{version}.zip"})
                    assets.append({
                        "name": f"delegate-fetch-{version}.zip.sha256",
                        "browser_download_url":
                            f"https://example.test/{version}.sha256"})
                return json.dumps({
                    "tag_name": f"v{latest}",
                    "assets": assets}).encode()
            for version, (data, digest) in releases.items():
                if url.endswith(f"{version}.zip"):
                    return data
                if url.endswith(f"{version}.sha256"):
                    return f"{digest}  delegate-fetch-{version}.zip\n" \
                        .encode()
            raise AssertionError(url)

        return Updater(self.install, opener=opener)

    def _release(self, version, healthy=True):
        data = make_release_zip(version, healthy)
        return data, hashlib.sha256(data).hexdigest()

    def test_update_stages_swaps_and_records_previous(self):
        updater = self._updater({"0.2.0": self._release("0.2.0")})
        result = updater.update()
        self.assertEqual(result["status"], "updated")
        self.assertEqual(updater.current_version(), "0.2.0")
        self.assertEqual(
            (self.install / "previous.txt").read_text().strip(),
            "0.1.0")
        self.assertTrue(
            (self.install / "versions" / "0.2.0").is_dir())

    def test_hash_mismatch_refused(self):
        data, _digest = self._release("0.2.0")
        updater = self._updater({"0.2.0": (data, "0" * 64)})
        with self.assertRaises(FetchError):
            updater.update()
        self.assertEqual(updater.current_version(), "0.1.0")

    def test_unhealthy_staged_release_rolls_back(self):
        updater = self._updater(
            {"0.2.0": self._release("0.2.0", healthy=False)})
        with self.assertRaises(FetchError):
            updater.update()
        self.assertEqual(updater.current_version(), "0.1.0")
        self.assertFalse(
            (self.install / "versions" / "0.2.0").exists())

    def test_downgrade_refused_rollback_allowed(self):
        (self.install / "current.txt").write_text("0.2.0\n")
        (self.install / "versions" / "0.2.0").mkdir(parents=True)
        updater = self._updater({"0.1.0": self._release("0.1.0")})
        with self.assertRaises(FetchError) as caught:
            updater.update()
        self.assertIn("downgrade refused", caught.exception.reason)
        # rollback: previous on disk + healthy
        old = self.install / "versions" / "0.1.0"
        (old / "fetch_service").mkdir(exist_ok=True)
        (old / "fetch_service" / "__init__.py").write_text("")
        (old / "fetch_service" / "__main__.py").write_text(
            "print('delegate-fetch 0.1.0')\n")
        (self.install / "previous.txt").write_text("0.1.0\n")
        result = updater.rollback()
        self.assertEqual(result["to"], "0.1.0")
        self.assertEqual(updater.current_version(), "0.1.0")

    def test_boot_falls_back_to_previous_when_current_broken(self):
        for version, healthy in (("0.1.0", True), ("0.2.0", False)):
            directory = self.install / "versions" / version
            (directory / "fetch_service").mkdir(parents=True,
                                                exist_ok=True)
            (directory / "fetch_service" / "__init__.py").write_text("")
            (directory / "fetch_service" / "__main__.py").write_text(
                "print('delegate-fetch x')\n" if healthy
                else "import sys; sys.exit(3)\n")
        (self.install / "current.txt").write_text("0.2.0\n")
        (self.install / "previous.txt").write_text("0.1.0\n")
        version, _dir, fell_back = resolve_boot_dir(self.install)
        self.assertTrue(fell_back)
        self.assertEqual(version, "0.1.0")
        self.assertEqual(
            (self.install / "current.txt").read_text().strip(),
            "0.1.0")

    def test_zip_slip_refused(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("../evil.txt", "nope")
        data = buffer.getvalue()
        updater = self._updater(
            {"0.2.0": (data, hashlib.sha256(data).hexdigest())})
        with self.assertRaises(FetchError):
            updater.update()
        self.assertFalse((self.install / "evil.txt").exists())
        self.assertFalse(
            (self.install.parent / "evil.txt").exists())


class DelegateWiringTest(unittest.TestCase):
    def test_register_with_fake_master(self):
        from fetch_service.delegate_wiring import (
            capability_advertisement, register_with_master)
        service, _ = make_service(adapter=FakeAdapter())
        registered = {}

        class FakeMaster:
            def register_local_handler(self, capability, fn):
                registered[capability] = fn

        register_with_master(FakeMaster(), service)
        self.assertIn("fetch", registered)
        self.assertEqual(capability_advertisement(service)["name"],
                         "fetch")

        class Ctx:
            payload = {"kind": "fake",
                       "payload": {"url": "https://example.com/a"}}

            def progress(self, stage, fraction=None):
                pass

            def cancelled(self):
                return False

        reply, paths = registered["fetch"](Ctx())
        self.assertEqual(reply["status"], "complete")
        self.assertEqual(len(paths), 1)
        self.assertTrue(os.path.isfile(paths[0]))

    def test_peers_from_master(self):
        from fetch_service.delegate_wiring import peers_from_master

        class FakeMaster:
            def query_delegates(self, criteria):
                assert criteria == {"capability": "fetch"}
                return [{
                    "name": "lenovo",
                    "effective_capability_details": [{
                        "name": "fetch", "version": "0.1.0",
                        "attributes": {
                            "fetch_url": "http://100.1.2.3:47835"}}]}]

        peers = peers_from_master(FakeMaster())
        self.assertEqual(peers[0].name, "lenovo")
        self.assertEqual(peers[0].url, "http://100.1.2.3:47835")

    def test_real_delegate_master_if_available(self):
        delegate_path = os.path.expanduser(
            "~/workspace/delegate/python")
        if not os.path.isdir(delegate_path):
            self.skipTest("delegate repo not beside this checkout")
        sys.path.insert(0, delegate_path)
        try:
            import delegate_master
        except ImportError:
            self.skipTest("delegate_master not importable")
        from fetch_service.delegate_wiring import register_with_master
        service, _ = make_service(adapter=FakeAdapter())
        with tempfile.TemporaryDirectory() as tmp:
            master = delegate_master.Master(tmp)
            register_with_master(master, service)
            caps = delegate_master.normalize_capabilities(
                service.capabilities()["capabilities"])
            self.assertEqual(caps[0]["name"], "fetch")


if __name__ == "__main__":
    unittest.main()
