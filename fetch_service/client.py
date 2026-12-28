"""consumer client: submit, subscribe, verify. no polling.

    from fetch_service.client import FetchClient
    client = FetchClient("http://lenovo.tailnet:47835")
    view = client.fetch("youtube-transcript", {"url": ...})
    # view["result"]["artifacts"] with sha256; bytes via artifact()
"""

from __future__ import annotations

import hashlib
import json
import urllib.request

from .errors import transient
from .peer import PeerClient, error_from_view


class _Peer:
    def __init__(self, url):
        self.name = url
        self.url = url.rstrip("/")


class FetchClient:
    def __init__(self, base_url, token=""):
        self._peer = PeerClient(_Peer(base_url), token=token)

    def health(self):
        return self._peer._request("GET", "/health")

    def capabilities(self):
        return self._peer.capabilities()

    def submit(self, kind, payload, **envelope):
        return self._peer.submit(
            {"kind": kind, "payload": payload, **envelope})

    def subscribe(self, job_id, timeout=900):
        yield from self._peer.subscribe(job_id, timeout=timeout)

    def fetch(self, kind, payload, timeout=900, **envelope):
        """submit + subscribe to terminal; raise classified error."""
        view = self.submit(kind, payload, **envelope)
        final = None
        for update in self.subscribe(view["job_id"], timeout=timeout):
            if update is not None:
                final = update
        if final is None:
            raise transient("event stream ended before completion")
        if final["status"] != "done":
            raise error_from_view(final)
        return final

    def artifact(self, job_id, meta) -> bytes:
        """download one artifact, sha256 verified."""
        return self._peer.download_artifact(job_id, meta)

    def fetch_artifact(self, kind, payload, timeout=900):
        """-> (job view, primary artifact bytes, verified)."""
        view = self.fetch(kind, payload, timeout=timeout)
        meta = view["result"]["artifacts"][0]
        return view, self.artifact(view["job_id"], meta)
