import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from helpers import FakeAdapter, make_service, wait_terminal  # noqa: E402
from fetch_service.config import Peer  # noqa: E402
from fetch_service.errors import FetchError  # noqa: E402


class CoreTest(unittest.TestCase):
    def test_submit_subscribe_artifact_hash_audit(self):
        service, _ = make_service()
        view = service.submit("fake", {"url": "https://example.com/a"})
        final = wait_terminal(service, view["job_id"])
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["fetched_by"], "vm")
        meta = final["result"]["artifacts"][0]
        data = service.store.read_artifact(view["job_id"], meta["name"])
        self.assertEqual(hashlib.sha256(data).hexdigest(),
                         meta["sha256"])
        events = [row["event"] for row in service.store.audit_tail()]
        self.assertIn("submit", events)
        self.assertIn("complete", events)

    def test_unknown_kind_and_schema_fail_at_submit(self):
        service, _ = make_service()
        with self.assertRaises(FetchError):
            service.submit("nope", {})
        with self.assertRaises(FetchError):
            service.submit("fake", {"url": "https://x.example",
                                    "cookies": "no"})

    def test_permanent_fails_immediately(self):
        adapter = FakeAdapter(script=["permanent", "ok"])
        service, _ = make_service(adapter=adapter)
        view = service.submit("fake", {"url": "https://example.com/a"})
        final = wait_terminal(service, view["job_id"])
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["failure_class"], "permanent")
        self.assertEqual(adapter.runs, 1)

    def test_transient_consumes_attempts_to_cap(self):
        adapter = FakeAdapter(script=["transient"] * 10)
        service, _ = make_service(adapter=adapter, max_attempts=3)
        view = service.submit("fake", {"url": "https://example.com/a"})
        final = wait_terminal(service, view["job_id"])
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["failure_class"], "transient")
        self.assertEqual(final["attempts"], 3)
        self.assertEqual(adapter.runs, 3)

    def test_transient_then_success(self):
        adapter = FakeAdapter(script=["transient", "ok"])
        service, _ = make_service(adapter=adapter)
        view = service.submit("fake", {"url": "https://example.com/a"})
        final = wait_terminal(service, view["job_id"])
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["attempts"], 1)

    def test_wall_no_candidates_fails_wall_without_attempts(self):
        adapter = FakeAdapter(script=["wall"])
        service, _ = make_service(adapter=adapter)
        view = service.submit("fake", {"url": "https://example.com/a"})
        final = wait_terminal(service, view["job_id"])
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["failure_class"], "wall")
        self.assertEqual(final["attempts"], 0)
        self.assertEqual(final["excluded"], ["vm"])

    def test_visited_bounce_back_refused_and_hop_cap(self):
        service, _ = make_service(hop_cap=2)
        with self.assertRaises(FetchError):
            service.submit("fake", {"url": "https://example.com/a"},
                           visited=["lenovo", "vm"])
        with self.assertRaises(FetchError):
            service.submit("fake", {"url": "https://example.com/a"},
                           visited=["a", "b"])

    def test_idempotency_key_dedupes(self):
        adapter = FakeAdapter()
        service, _ = make_service(adapter=adapter)
        first = service.submit("fake", {"url": "https://example.com/a"},
                               idempotency_key="k1")
        second = service.submit("fake",
                                {"url": "https://example.com/a"},
                                idempotency_key="k1")
        self.assertEqual(first["job_id"], second["job_id"])
        wait_terminal(service, first["job_id"])
        self.assertEqual(adapter.runs, 1)

    def test_capabilities_advertise_version_and_kinds(self):
        service, _ = make_service()
        caps = service.capabilities()
        self.assertEqual(caps["service"], "delegate-fetch")
        self.assertTrue(caps["version"])
        delegate_shape = caps["capabilities"][0]
        self.assertEqual(delegate_shape["name"], "fetch")
        self.assertEqual(delegate_shape["version"], caps["version"])
        self.assertIn("fake", delegate_shape["attributes"]["kinds"])


class BreakerTest(unittest.TestCase):
    def test_wall_trips_breaker_and_excludes_source(self):
        adapter = FakeAdapter(script=["wall", "wall", "wall", "ok"])
        service, _ = make_service(adapter=adapter,
                                  breaker_threshold=3)
        for _ in range(3):
            view = service.submit(
                "fake", {"url": "https://walled.example.com/a"})
            final = wait_terminal(service, view["job_id"])
            self.assertEqual(final["failure_class"], "wall")
        view = service.breaker.view("vm", "walled.example.com")
        self.assertEqual(view["state"], "walled")
        self.assertEqual(view["streak"], 3)
        # next job: breaker filters the only candidate out entirely
        view = service.submit(
            "fake", {"url": "https://walled.example.com/a"})
        final = wait_terminal(service, view["job_id"])
        self.assertEqual(final["failure_class"], "wall")
        self.assertEqual(adapter.runs, 3)  # never ran the 4th time
        # a different source is unaffected
        view = service.submit(
            "fake", {"url": "https://fine.example.com/a"})
        self.assertEqual(wait_terminal(service, view["job_id"])
                         ["status"], "done")

    def test_success_resets_breaker(self):
        adapter = FakeAdapter(script=["wall", "ok"])
        service, _ = make_service(adapter=adapter)
        view = service.submit("fake",
                              {"url": "https://example.com/a"})
        wait_terminal(service, view["job_id"])
        self.assertEqual(
            service.breaker.view("vm", "example.com")["streak"], 1)
        view = service.submit("fake",
                              {"url": "https://example.com/a"})
        wait_terminal(service, view["job_id"])
        self.assertEqual(
            service.breaker.view("vm", "example.com")["state"],
            "healthy")


class RoutingTest(unittest.TestCase):
    """two real services over loopback http, peer client real."""

    def _pair(self, vm_adapter, lenovo_adapter, **vm_config):
        from fetch_service.server import serve_in_thread
        lenovo, lenovo_cfg = make_service(
            adapter=lenovo_adapter, instance_name="lenovo",
            bind="127.0.0.1", port=0)
        lenovo_cfg.port = 0
        server, _ = serve_in_thread(lenovo, lenovo_cfg)
        port = server.server_address[1]
        vm, _ = make_service(
            adapter=vm_adapter, instance_name="vm",
            peers=[Peer("lenovo", f"http://127.0.0.1:{port}")],
            **vm_config)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        return vm, lenovo

    def test_wall_redelegates_without_consuming_attempt(self):
        vm, lenovo = self._pair(FakeAdapter(script=["wall"]),
                                FakeAdapter(script=["ok"]))
        view = vm.submit("fake", {"url": "https://example.com/a"})
        final = wait_terminal(vm, view["job_id"])
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["attempts"], 0)
        self.assertEqual(final["fetched_by"], "lenovo")
        self.assertEqual(final["result"]["visited"], ["vm", "lenovo"])
        self.assertEqual(final["excluded"], ["vm"])
        meta = final["result"]["artifacts"][0]
        data = vm.store.read_artifact(view["job_id"], meta["name"])
        self.assertEqual(data, b"hello fetch")

    def test_preference_order_picks_peer_first(self):
        vm_adapter = FakeAdapter(script=["ok"])
        vm, lenovo = self._pair(
            vm_adapter, FakeAdapter(script=["ok"]),
            kind_preferences={"fake": ["lenovo", "vm"]})
        view = vm.submit("fake", {"url": "https://example.com/a"})
        final = wait_terminal(vm, view["job_id"])
        self.assertEqual(final["fetched_by"], "lenovo")
        self.assertEqual(vm_adapter.runs, 0)

    def test_permanent_from_peer_does_not_retry_locally(self):
        vm_adapter = FakeAdapter(script=["ok"])
        vm, lenovo = self._pair(
            vm_adapter, FakeAdapter(script=["permanent"]),
            kind_preferences={"fake": ["lenovo", "vm"]})
        view = vm.submit("fake", {"url": "https://example.com/a"})
        final = wait_terminal(vm, view["job_id"])
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["failure_class"], "permanent")
        self.assertEqual(vm_adapter.runs, 0)

    def test_transitive_never_back_to_source(self):
        # vm walls, lenovo walls too: job must fail wall, and the
        # lenovo-side job must not bounce back to vm (visited)
        vm, lenovo = self._pair(FakeAdapter(script=["wall"]),
                                FakeAdapter(script=["wall"]))
        view = vm.submit("fake", {"url": "https://example.com/a"})
        final = wait_terminal(vm, view["job_id"])
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["failure_class"], "wall")
        lenovo_jobs = lenovo.store.list_jobs()
        self.assertEqual(len(lenovo_jobs), 1)
        self.assertEqual(lenovo_jobs[0]["visited"], ["vm"])
        self.assertEqual(lenovo_jobs[0]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
