"""http surface. tailscale presence is the auth: by default only
loopback + tailnet source addresses are answered at all. bind the
tailnet interface (or 0.0.0.0 behind the allowlist) so peers can
reach it; never expose it publicly.

routes:
  GET  /health
  GET  /capabilities            kinds, caps, version, breakers
  POST /jobs                    {kind, payload, visited?, origin?,
                                 idempotency_key?, parent_job_id?}
  GET  /jobs/{id}
  GET  /jobs/{id}/events        sse subscribe until terminal
  GET  /jobs/{id}/artifact      primary artifact bytes
  GET  /jobs/{id}/artifacts/{name}
  POST /jobs/{id}/cancel
  GET  /audit?limit=            recent audit lines
  POST /admin/update            self-update from releases, restart
"""

from __future__ import annotations

import ipaddress
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .errors import FetchError


def source_allowed(address, cidrs) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    for cidr in cidrs:
        try:
            if ip in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    return False


def make_server(service, config, on_update=None):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        # -- helpers ---------------------------------------------------
        def _send(self, status, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else \
                json.dumps(body).encode()
            self.send_response(status)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _gate(self) -> bool:
            if not source_allowed(self.client_address[0],
                                  config.allow_cidrs):
                self._send(403, {"error": "source not on loopback/"
                                          "tailnet allowlist"})
                return False
            if config.token:
                auth = self.headers.get("authorization", "")
                if auth != f"Bearer {config.token}":
                    self._send(401, {"error": "bad token"})
                    return False
            return True

        def _body(self):
            length = int(self.headers.get("content-length") or 0)
            if length > 1024 * 1024:
                raise FetchError("permanent", "request body too large")
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode() or "{}")

        # -- routes ------------------------------------------------------
        def do_GET(self):
            if not self._gate():
                return
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            try:
                if path == "/health":
                    return self._send(200, service.health())
                if path == "/capabilities":
                    return self._send(200, service.capabilities())
                if path == "/audit":
                    limit = int(parse_qs(parsed.query).get(
                        "limit", ["100"])[0])
                    return self._send(
                        200, {"audit": service.store.audit_tail(limit)})
                match = re.fullmatch(r"/jobs/([\w-]+)", path)
                if match:
                    view = service.get_job(match.group(1))
                    if not view:
                        return self._send(404, {"error": "no such job"})
                    return self._send(200, view)
                match = re.fullmatch(r"/jobs/([\w-]+)/events", path)
                if match:
                    return self._events(match.group(1))
                match = re.fullmatch(
                    r"/jobs/([\w-]+)/artifacts?(/([^/]+))?", path)
                if match:
                    return self._artifact(match.group(1),
                                          match.group(3))
                return self._send(404, {"error": f"no route: {path}"})
            except FetchError as exc:
                return self._send(400, exc.view())
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            if not self._gate():
                return
            path = urlparse(self.path).path.rstrip("/") or "/"
            try:
                if path == "/jobs":
                    body = self._body()
                    view = service.submit(
                        body.get("kind", ""), body.get("payload") or {},
                        visited=body.get("visited"),
                        origin=body.get("origin"),
                        idempotency_key=body.get("idempotency_key"),
                        parent_job_id=body.get("parent_job_id"))
                    return self._send(202, view)
                match = re.fullmatch(r"/jobs/([\w-]+)/cancel", path)
                if match:
                    view = service.cancel(match.group(1))
                    if not view:
                        return self._send(404, {"error": "no such job"})
                    return self._send(200, view)
                if path == "/admin/update":
                    if on_update is None:
                        return self._send(501, {
                            "error": "self-update not configured "
                                     "(no install dir)"})
                    result = on_update()
                    return self._send(200, result)
                return self._send(404, {"error": f"no route: {path}"})
            except FetchError as exc:
                return self._send(400, exc.view())
            except (ValueError, json.JSONDecodeError) as exc:
                return self._send(400, {"error": f"bad request: {exc}"})

        def _events(self, job_id):
            if not service.get_job(job_id):
                return self._send(404, {"error": "no such job"})
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("cache-control", "no-cache")
            self.end_headers()
            for view in service.subscribe(job_id):
                if view is None:
                    self.wfile.write(b": heartbeat\n\n")
                else:
                    data = json.dumps(view).encode()
                    self.wfile.write(b"data: " + data + b"\n\n")
                self.wfile.flush()

        def _artifact(self, job_id, name):
            view = service.get_job(job_id)
            if not view:
                return self._send(404, {"error": "no such job"})
            artifacts = (view.get("result") or {}).get("artifacts") or []
            if not artifacts:
                return self._send(404, {"error": "job has no artifacts"})
            meta = next((a for a in artifacts if a["name"] == name),
                        artifacts[0] if name is None else None)
            if meta is None:
                return self._send(404, {"error": "no such artifact"})
            data = service.store.read_artifact(job_id, meta["name"])
            if data is None:
                return self._send(404, {"error": "artifact missing"})
            self.send_response(200)
            self.send_header("content-type", meta["content_type"])
            self.send_header("content-length", str(len(data)))
            self.send_header("x-artifact-sha256", meta["sha256"])
            self.send_header(
                "content-disposition",
                f'attachment; filename="{meta["name"]}"')
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer((config.bind, config.port), Handler)
    server.daemon_threads = True
    return server


def serve(service, config, on_update=None):
    server = make_server(service, config, on_update=on_update)
    service.resume_unfinished()
    print(f"delegate-fetch {service.health()['version']} "
          f"instance={config.instance_name} "
          f"listening {config.bind}:{config.port} "
          f"kinds={','.join(service.registry.kinds())}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def serve_in_thread(service, config, on_update=None):
    server = make_server(service, config, on_update=on_update)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread
