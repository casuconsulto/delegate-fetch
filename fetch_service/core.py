"""fetch core: jobs, routing, caps, audit, subscribe.

core knows jobs/caps/audit/result and nothing about sources.
routing: capability + wall-state filter the candidate instances,
preference order prioritizes the survivors. delegates can
delegate, but never the same job back to a visited instance —
the envelope carries the visited chain, and a hop cap bounds it.

failure handling is the pond taxonomy: wall re-delegates without
consuming attempts (+ breaker + per-job exclusion), permanent
fails immediately with the reason, transient consumes attempts
to the cap. adapters classify; core routes on the class.
"""

from __future__ import annotations

import queue
import tempfile
import threading
import time
import uuid

from . import PROTOCOL_VERSION, __version__
from .adapters import Context, default_registry
from .breaker import Breaker
from .errors import FetchError, permanent, transient, wall
from . import ssrf
from .peer import PeerClient, error_from_view
from .store import Store

TERMINAL = ("done", "failed", "cancelled")


class RateLimiter:
    """worker-side rate cap: adapter starts per minute."""

    def __init__(self, per_minute, clock=time.time, sleep=time.sleep):
        self.interval = 60.0 / per_minute if per_minute else 0
        self.clock = clock
        self.sleep = sleep
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self):
        if not self.interval:
            return
        with self.lock:
            now = self.clock()
            start = max(now, self.next_at)
            self.next_at = start + self.interval
        delay = start - self.clock()
        if delay > 0:
            self.sleep(delay)


class FetchService:
    def __init__(self, config, registry=None, peer_client_factory=None,
                 clock=time.time):
        self.config = config
        ssrf.allow_cidrs = list(config.ssrf_allow_cidrs)
        self.registry = registry or default_registry()
        self.store = Store(config.data_dir)
        self.breaker = Breaker(
            self.store, threshold=config.breaker_threshold, clock=clock)
        self.clock = clock
        self.peer_client_factory = peer_client_factory or (
            lambda peer: PeerClient(peer, token=config.token))
        self._semaphore = threading.Semaphore(config.concurrency)
        self._rate = RateLimiter(config.rate_per_minute)
        self._subscribers = {}       # job_id -> [queue.Queue]
        self._sub_lock = threading.Lock()
        self._peer_caps_cache = {}   # name -> (expires, capabilities)
        self._caps_lock = threading.Lock()
        self._threads = []

    # -- capability advertisement -------------------------------------
    def capabilities(self) -> dict:
        """delegate-shaped advertisement: name/version/attributes,
        version rides here so peers can see who is behind."""
        kinds = self.registry.capabilities()
        return {
            "service": "delegate-fetch",
            "version": __version__,
            "protocol_version": PROTOCOL_VERSION,
            "instance": self.config.instance_name,
            "kinds": kinds,
            # delegate library capability shape (delegate_master
            # normalize_capabilities accepts this verbatim)
            "capabilities": [{
                "name": "fetch", "version": __version__,
                "attributes": {
                    "kinds": [k["kind"] for k in kinds
                              if k["available"]],
                    "instance": self.config.instance_name}}],
            "peers": [p.name for p in self.config.peers],
            "breakers": self.breaker.all_views(),
        }

    def health(self) -> dict:
        return {"ok": True, "service": "delegate-fetch",
                "version": __version__,
                "instance": self.config.instance_name,
                "kinds": self.registry.kinds()}

    # -- submit / subscribe ---------------------------------------------
    def submit(self, kind, payload, *, visited=None, origin=None,
               idempotency_key=None, parent_job_id=None) -> dict:
        adapter = self.registry.get(kind)          # unknown: loud
        normalized = adapter.validate(payload)     # schema is scope
        visited = list(visited or [])
        if self.config.instance_name in visited:
            raise permanent(
                f"visited chain already includes "
                f"{self.config.instance_name} — refusing bounce-back")
        if len(visited) >= self.config.hop_cap:
            raise permanent(
                f"hop cap {self.config.hop_cap} reached "
                f"(visited: {', '.join(visited)})")
        existing = self.store.get_by_idempotency(idempotency_key)
        if existing:
            return self.job_view(existing)
        now = self.clock()
        job = {
            "job_id": "fetch_" + uuid.uuid4().hex[:16],
            "kind": kind, "payload": normalized,
            "status": "queued", "attempts": 0,
            "max_attempts": self.config.max_attempts,
            "visited": visited, "origin": origin or
            self.config.instance_name,
            "parent_job_id": parent_job_id,
            "idempotency_key": idempotency_key,
            "source": adapter.source_key(normalized),
            "excluded": [], "fetched_by": None,
            "result": None, "error": None, "failure_class": None,
            "created_at": now, "updated_at": now,
        }
        self.store.put_job(job)
        self.store.audit("submit", job["job_id"], kind=kind,
                         source=job["source"], visited=visited,
                         origin=job["origin"])
        self._publish(job)
        thread = threading.Thread(target=self._execute_guarded,
                                  args=(job["job_id"],), daemon=True)
        thread.start()
        self._threads.append(thread)
        return self.job_view(job)

    def get_job(self, job_id):
        job = self.store.get_job(job_id)
        return self.job_view(job) if job else None

    def cancel(self, job_id):
        job = self.store.get_job(job_id)
        if not job:
            return None
        if job["status"] not in TERMINAL:
            job["status"] = "cancelled"
            self._save(job)
            self.store.audit("cancel", job_id)
        return self.job_view(job)

    def subscribe(self, job_id, timeout=None):
        """yield job views until terminal. queue-backed, no polling."""
        job = self.store.get_job(job_id)
        if not job:
            raise permanent(f"no such job: {job_id}")
        q = queue.Queue()
        with self._sub_lock:
            self._subscribers.setdefault(job_id, []).append(q)
        try:
            current = self.store.get_job(job_id)
            yield self.job_view(current)
            if current["status"] in TERMINAL:
                return
            deadline = (self.clock() + timeout) if timeout else None
            while True:
                wait = 15.0
                if deadline:
                    wait = max(0.1, min(wait, deadline - self.clock()))
                try:
                    view = q.get(timeout=wait)
                except queue.Empty:
                    if deadline and self.clock() >= deadline:
                        raise transient("subscribe timed out")
                    yield None  # heartbeat for sse layer
                    continue
                yield view
                if view["status"] in TERMINAL:
                    return
        finally:
            with self._sub_lock:
                subs = self._subscribers.get(job_id, [])
                if q in subs:
                    subs.remove(q)

    def _publish(self, job):
        view = self.job_view(job)
        with self._sub_lock:
            for q in self._subscribers.get(job["job_id"], []):
                q.put(view)

    def _save(self, job):
        job["updated_at"] = self.clock()
        self.store.put_job(job)
        self._publish(job)

    def job_view(self, job) -> dict:
        return {k: job.get(k) for k in (
            "job_id", "kind", "payload", "status", "attempts",
            "max_attempts", "visited", "origin", "parent_job_id",
            "source", "excluded", "fetched_by", "result", "error",
            "failure_class", "created_at", "updated_at")}

    def resume_unfinished(self):
        """boot: re-queue jobs that were mid-flight at shutdown."""
        for job in self.store.list_jobs(
                statuses=("queued", "running", "delegated")):
            job["status"] = "queued"
            self._save(job)
            self.store.audit("resume", job["job_id"])
            thread = threading.Thread(
                target=self._execute_guarded,
                args=(job["job_id"],), daemon=True)
            thread.start()
            self._threads.append(thread)

    # -- routing -----------------------------------------------------------
    def _peer_capabilities(self, peer):
        now = self.clock()
        with self._caps_lock:
            cached = self._peer_caps_cache.get(peer.name)
            if cached and cached[0] > now:
                return cached[1]
        try:
            caps = self.peer_client_factory(peer).capabilities()
        except FetchError:
            caps = None
        with self._caps_lock:
            self._peer_caps_cache[peer.name] = (now + 30, caps)
        return caps

    def _candidates(self, job):
        """capability + wall-state filter, then preference order.

        returns ordered instance names; 'self' is this instance's
        name. visited/excluded/breaker-open instances are filtered
        out, with the reason kept for the audit trail.
        """
        kind, source = job["kind"], job["source"]
        names = [self.config.instance_name] + \
            [p.name for p in self.config.peers]
        preference = self.config.kind_preferences.get(
            kind, self.config.preference)
        rank = {name: i for i, name in enumerate(preference)}
        ordered = sorted(names, key=lambda n: (
            rank.get(n, len(preference)), names.index(n)))
        survivors, filtered = [], {}
        for name in ordered:
            if name in job["visited"]:
                filtered[name] = "visited"
                continue
            if name in job["excluded"]:
                filtered[name] = "excluded (walled this job)"
                continue
            if name == self.config.instance_name:
                ok, reason = self.registry.get(kind).available()
                if not ok:
                    filtered[name] = f"kind unavailable: {reason}"
                    continue
            else:
                peer = self.config.peer_by_name(name)
                caps = self._peer_capabilities(peer)
                if not caps:
                    filtered[name] = "unreachable"
                    continue
                kinds = {k["kind"]: k for k in caps.get("kinds", [])}
                if kind not in kinds:
                    filtered[name] = "kind not registered"
                    continue
                if not kinds[kind].get("available", True):
                    filtered[name] = "kind unavailable: " + str(
                        kinds[kind].get("unavailable_reason"))
                    continue
            if not self.breaker.allows(name, source):
                filtered[name] = "breaker open (walled)"
                continue
            survivors.append(name)
        return survivors, filtered

    # -- execution ---------------------------------------------------------
    def _execute_guarded(self, job_id):
        with self._semaphore:
            try:
                self._execute(job_id)
            except Exception as exc:  # never leave a job hanging
                job = self.store.get_job(job_id)
                if job and job["status"] not in TERMINAL:
                    job["status"] = "failed"
                    job["failure_class"] = "transient"
                    job["error"] = f"internal error: {exc}"[:1000]
                    self._save(job)
                    self.store.audit("internal_error", job_id,
                                     error=str(exc)[:500])

    def _execute(self, job_id):
        deadline = self.clock() + self.config.job_timeout_secs
        while True:
            job = self.store.get_job(job_id)
            if job["status"] in TERMINAL:
                return
            if self.clock() > deadline:
                self._fail(job, transient("job deadline exceeded"))
                return
            candidates, filtered = self._candidates(job)
            self.store.audit("route", job_id, candidates=candidates,
                             filtered=filtered,
                             attempts=job["attempts"])
            if not candidates:
                self._fail(job, wall(
                    "no candidate instance can fetch this now "
                    f"(filtered: {filtered or 'none configured'})"))
                return
            # try candidates in preference order; wall moves to the
            # next candidate without consuming an attempt
            outcome = None
            for name in candidates:
                job = self.store.get_job(job_id)
                if job["status"] in TERMINAL:
                    return
                self.breaker.claim_probe(name, job["source"])
                try:
                    if name == self.config.instance_name:
                        outcome = self._run_local(job)
                    else:
                        outcome = self._run_peer(job, name)
                except FetchError as exc:
                    outcome = exc
                if outcome is None:      # completed inside
                    return
                job = self.store.get_job(job_id)
                self.store.audit("classified", job_id, instance=name,
                                 failure_class=outcome.failure_class,
                                 error=outcome.reason)
                if outcome.failure_class == "wall":
                    self.breaker.record_wall(name, job["source"])
                    if name not in job["excluded"]:
                        job["excluded"].append(name)
                    job["status"] = "queued"
                    self._save(job)
                    continue             # next candidate, free
                if outcome.failure_class == "permanent":
                    self.breaker.record_other(name, job["source"])
                    self._fail(job, outcome)
                    return
                # transient: consumes an attempt
                self.breaker.record_other(name, job["source"])
                job["attempts"] += 1
                job["status"] = "queued"
                self._save(job)
                break                    # re-route for next attempt
            else:
                # every candidate walled
                job = self.store.get_job(job_id)
                self._fail(job, wall(
                    "every candidate instance is walled for "
                    f"{job['source']} (excluded: "
                    f"{', '.join(job['excluded'])})"))
                return
            job = self.store.get_job(job_id)
            if job["attempts"] >= job["max_attempts"]:
                self._fail(job, outcome)
                return
            # transient retry: loop re-routes

    def _run_local(self, job):
        adapter = self.registry.get(job["kind"])
        caps = dict(adapter.default_caps)
        caps.update(self.config.caps.get(job["kind"], {}))
        job["status"] = "running"
        job["fetched_by"] = self.config.instance_name
        self._save(job)
        self._rate.wait()
        with tempfile.TemporaryDirectory(
                prefix="delegate-fetch-") as workdir:
            ctx = Context(
                caps=caps, workdir=workdir,
                progress=lambda stage, frac=None: self.store.audit(
                    "progress", job["job_id"], stage=stage),
                cancelled=lambda: (
                    self.store.get_job(job["job_id"]) or {}
                ).get("status") == "cancelled")
            result = adapter.run(job["payload"], ctx)
        job = self.store.get_job(job["job_id"])
        if job["status"] == "cancelled":
            self.store.audit("discarded_cancelled", job["job_id"])
            return None
        artifacts = self.store.save_artifacts(
            job["job_id"], result.artifacts)
        self.breaker.record_success(self.config.instance_name,
                                    job["source"])
        job["status"] = "done"
        job["result"] = {"artifacts": artifacts,
                         "metadata": result.metadata,
                         "fetched_by": self.config.instance_name,
                         "visited": job["visited"] +
                         [self.config.instance_name]}
        job["error"] = None
        job["failure_class"] = None
        self.store.audit("complete", job["job_id"],
                         fetched_by=self.config.instance_name,
                         artifacts=[a["name"] for a in artifacts])
        self._save(job)
        return None

    def _run_peer(self, job, peer_name):
        peer = self.config.peer_by_name(peer_name)
        client = self.peer_client_factory(peer)
        job["status"] = "delegated"
        job["fetched_by"] = peer_name
        self._save(job)
        envelope = {
            "kind": job["kind"], "payload": job["payload"],
            "visited": job["visited"] + [self.config.instance_name],
            "origin": job["origin"],
            "parent_job_id": job["job_id"],
        }
        self.store.audit("delegate", job["job_id"], to=peer_name,
                         visited=envelope["visited"])
        remote = client.submit(envelope)
        final = None
        for view in client.subscribe(
                remote["job_id"],
                timeout=self.config.job_timeout_secs):
            if view is None:
                continue
            final = view
        if final is None:
            raise transient(f"peer {peer_name} stream ended early")
        if final["status"] == "cancelled":
            raise transient(f"peer {peer_name} job cancelled")
        if final["status"] == "failed":
            raise error_from_view(final)
        # done: pull artifacts down, verify sha256 in the client
        from .adapters import Artifact
        artifacts = []
        for meta in final["result"]["artifacts"]:
            data = client.download_artifact(remote["job_id"], meta)
            artifacts.append(Artifact(meta["name"], data,
                                      meta["content_type"]))
        job = self.store.get_job(job["job_id"])
        if job["status"] == "cancelled":
            return None
        saved = self.store.save_artifacts(job["job_id"], artifacts)
        self.breaker.record_success(peer_name, job["source"])
        job["status"] = "done"
        job["result"] = {
            "artifacts": saved,
            "metadata": final["result"].get("metadata", {}),
            "fetched_by": final["result"].get("fetched_by", peer_name),
            "visited": final["result"].get("visited", [])}
        job["error"] = None
        job["failure_class"] = None
        self.store.audit("complete", job["job_id"],
                         fetched_by=job["result"]["fetched_by"],
                         via=peer_name,
                         artifacts=[a["name"] for a in saved])
        self._save(job)
        return None

    def _fail(self, job, exc: FetchError):
        job["status"] = "failed"
        job["failure_class"] = exc.failure_class
        job["error"] = exc.reason
        self.store.audit("failed", job["job_id"],
                         failure_class=exc.failure_class,
                         error=exc.reason, attempts=job["attempts"])
        self._save(job)
