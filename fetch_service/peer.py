"""talking to peer fetch instances. stdlib http, sse subscribe.

forwarding a job subscribes to the peer's event stream and waits
for the terminal event — no polling loops anywhere in the system.
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request

from .errors import FetchError, permanent, transient, wall


class PeerClient:
    def __init__(self, peer, token="", timeout=10):
        self.peer = peer
        self.token = token
        self.timeout = timeout

    def _headers(self, extra=None):
        headers = {"content-type": "application/json"}
        if self.token:
            headers["authorization"] = f"Bearer {self.token}"
        if extra:
            headers.update(extra)
        return headers

    def _request(self, method, path, body=None, timeout=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.peer.url + path, data=data, method=method,
            headers=self._headers())
        try:
            with urllib.request.urlopen(
                    req, timeout=timeout or self.timeout) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:500]
            if exc.code in (400, 404, 422):
                raise permanent(
                    f"peer {self.peer.name} refused: {detail}")
            raise transient(
                f"peer {self.peer.name} http {exc.code}: {detail}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise transient(f"peer {self.peer.name} unreachable: {exc}")

    def capabilities(self):
        return self._request("GET", "/capabilities", timeout=3)

    def submit(self, envelope):
        return self._request("POST", "/jobs", envelope)

    def subscribe(self, job_id, timeout):
        """yield job views from the sse stream until terminal."""
        req = urllib.request.Request(
            f"{self.peer.url}/jobs/{job_id}/events",
            headers=self._headers({"accept": "text/event-stream"}))
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise transient(
                f"peer {self.peer.name} subscribe failed: {exc}")
        with resp:
            for raw in resp:
                line = raw.decode(errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                view = json.loads(line[5:].strip())
                yield view
                if view["status"] in ("done", "failed", "cancelled"):
                    return

    def download_artifact(self, job_id, artifact):
        req = urllib.request.Request(
            f"{self.peer.url}/jobs/{job_id}/artifacts/"
            f"{artifact['name']}", headers=self._headers())
        try:
            with urllib.request.urlopen(
                    req, timeout=120) as resp:
                data = resp.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise transient(
                f"peer {self.peer.name} artifact fetch: {exc}")
        digest = hashlib.sha256(data).hexdigest()
        if digest != artifact["sha256"]:
            raise transient(
                f"artifact {artifact['name']} sha256 mismatch from "
                f"peer {self.peer.name}")
        return data


def error_from_view(view) -> FetchError:
    cls = view.get("failure_class") or "transient"
    reason = view.get("error") or "peer job failed"
    return {"wall": wall, "permanent": permanent,
            "transient": transient}[cls](reason)
