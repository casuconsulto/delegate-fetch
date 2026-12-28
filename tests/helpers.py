"""shared test fakes. no network anywhere in the suite."""

import tempfile

from fetch_service import ssrf
from fetch_service.adapters import Adapter, Artifact, Registry, Result
from fetch_service.config import Config
from fetch_service.core import FetchService
from fetch_service.errors import FetchError


def public_dns():
    """every host resolves public unless a test overrides."""
    ssrf.resolver = lambda host: ["93.184.216.34"]


class FakeAdapter(Adapter):
    kind = "fake"
    version = "1"
    description = "test kind"
    schema = {"url": ("str", True, None),
              "fail": ("str", False, None)}
    default_caps = {"max_bytes": 1024, "timeout_secs": 5}

    def __init__(self, script=None):
        # script: list of outcomes consumed per run: "ok" or class
        self.script = list(script or [])
        self.runs = 0

    def source_key(self, payload):
        return ssrf.host_of(payload.get("url", "")) or "fake"

    def run(self, payload, ctx):
        self.runs += 1
        outcome = self.script.pop(0) if self.script else \
            (payload.get("fail") or "ok")
        if outcome != "ok":
            raise FetchError(outcome, f"fake {outcome}")
        return Result(
            artifacts=[Artifact("out.txt", b"hello fetch",
                                "text/plain")],
            metadata={"url": payload["url"]})


def make_service(tmp=None, adapter=None, peers=None, **config_kw):
    public_dns()
    tmp = tmp or tempfile.mkdtemp(prefix="fetch-test-")
    config = Config(instance_name=config_kw.pop("instance_name", "vm"),
                    data_dir=tmp, peers=peers or [],
                    rate_per_minute=0, **config_kw)
    registry = Registry()
    registry.register(adapter or FakeAdapter())
    return FetchService(config, registry=registry), config


def wait_terminal(service, job_id, timeout=10):
    final = None
    for view in service.subscribe(job_id, timeout=timeout):
        if view is not None:
            final = view
    return final
