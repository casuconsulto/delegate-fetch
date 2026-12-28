"""durable state: sqlite jobs + breakers, jsonl audit, artifact files.

jobs survive restarts (a queued/running job at boot is re-queued
by core, named in the audit). audit is append-only jsonl — one
line per submit/route/attempt/classification/complete — because
delegation with no approval needs a record, not a card.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path


class Store:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "artifacts").mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.data_dir / "fetch.sqlite3",
                                  check_same_thread=False)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS jobs "
            "(id TEXT PRIMARY KEY, status TEXT, idempotency_key TEXT, "
            "body TEXT, updated REAL)")
        self.db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS jobs_idem "
            "ON jobs(idempotency_key) WHERE idempotency_key IS NOT NULL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS breakers "
            "(key TEXT PRIMARY KEY, body TEXT)")
        self.db.commit()
        self._audit_path = self.data_dir / "audit.jsonl"

    # -- jobs ------------------------------------------------------------
    def put_job(self, job):
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO jobs VALUES (?,?,?,?,?)",
                (job["job_id"], job["status"],
                 job.get("idempotency_key"),
                 json.dumps(job, sort_keys=True), time.time()))
            self.db.commit()

    def get_job(self, job_id):
        with self.lock:
            row = self.db.execute(
                "SELECT body FROM jobs WHERE id=?",
                (job_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def get_by_idempotency(self, key):
        if not key:
            return None
        with self.lock:
            row = self.db.execute(
                "SELECT body FROM jobs WHERE idempotency_key=?",
                (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def list_jobs(self, statuses=None):
        with self.lock:
            rows = self.db.execute("SELECT body FROM jobs").fetchall()
        jobs = [json.loads(r[0]) for r in rows]
        if statuses:
            jobs = [j for j in jobs if j["status"] in statuses]
        return sorted(jobs, key=lambda j: j["created_at"])

    # -- breakers ----------------------------------------------------------
    def get_breaker(self, key):
        with self.lock:
            row = self.db.execute(
                "SELECT body FROM breakers WHERE key=?",
                (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def put_breaker(self, key, state):
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO breakers VALUES (?,?)",
                (key, json.dumps(state)))
            self.db.commit()

    def breaker_keys(self):
        with self.lock:
            rows = self.db.execute("SELECT key FROM breakers").fetchall()
        return [r[0] for r in rows]

    # -- artifacts -----------------------------------------------------------
    def artifact_dir(self, job_id) -> Path:
        path = self.data_dir / "artifacts" / job_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def save_artifacts(self, job_id, artifacts):
        """write files, return metadata with sha256 per artifact."""
        out = []
        directory = self.artifact_dir(job_id)
        for artifact in artifacts:
            name = os.path.basename(artifact.name) or "artifact.bin"
            path = directory / name
            path.write_bytes(artifact.data)
            out.append({
                "name": name, "bytes": len(artifact.data),
                "sha256": hashlib.sha256(artifact.data).hexdigest(),
                "content_type": artifact.content_type})
        return out

    def read_artifact(self, job_id, name):
        path = self.data_dir / "artifacts" / job_id / \
            os.path.basename(name)
        if not path.is_file():
            return None
        return path.read_bytes()

    # -- audit -----------------------------------------------------------------
    def audit(self, event, job_id=None, **detail):
        line = {"ts": time.time(), "event": event, "job_id": job_id,
                **detail}
        with self.lock:
            with open(self._audit_path, "a") as fh:
                fh.write(json.dumps(line, sort_keys=True) + "\n")
        return line

    def audit_tail(self, limit=100):
        if not self._audit_path.exists():
            return []
        lines = self._audit_path.read_text().splitlines()
        return [json.loads(line) for line in lines[-limit:]]
