"""self-update from github releases, local-agent guardrails.

hash-verified artifact, staged swap, boot health check, rollback
on failure, downgrade refused unless rollback. updating what is
deployed is edit, commit, push, release; instances converge
themselves. version is advertised in /capabilities so a peer that
has not converged yet is visible, not silent.

install layout (installers create it, updater maintains it):

    <install>/
      launcher.py        reads current.txt, health-checks, runs
      current.txt        active version, e.g. 0.1.0
      previous.txt       rollback target
      versions/<ver>/    unpacked release (fetch_service/, ...)
      data/              config, sqlite, artifacts, audit (kept)
      venv/              python env with adapter deps (kept)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

from . import __version__
from .errors import permanent, transient

ASSET_RE = re.compile(r"^delegate-fetch-(\d+\.\d+\.\d+)\.zip$")


def parse_version(text):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", (text or "").strip())
    if not match:
        raise permanent(f"bad version: {text}")
    return tuple(int(p) for p in match.groups())


def version_str(parts):
    return ".".join(str(p) for p in parts)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_unzip(zip_path, dest: Path):
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.namelist():
            target = (dest / member).resolve()
            if not str(target).startswith(str(dest.resolve())):
                raise permanent(f"zip entry escapes install: {member}")
        archive.extractall(dest)


class Updater:
    def __init__(self, install_dir, repo="casuconsulto/delegate-fetch",
                 opener=None, health_check=None, python=None):
        self.install_dir = Path(install_dir)
        self.repo = repo
        self.opener = opener or self._urlopen
        self.health_check = health_check or self._default_health
        self.python = python or sys.executable

    @staticmethod
    def _urlopen(url):
        req = urllib.request.Request(url, headers={
            "user-agent": "delegate-fetch-updater",
            "accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()

    # -- layout ---------------------------------------------------------
    def current_version(self):
        pointer = self.install_dir / "current.txt"
        if pointer.is_file():
            return pointer.read_text().strip()
        return __version__

    def _write_pointer(self, name, version):
        tmp = self.install_dir / f"{name}.tmp"
        tmp.write_text(version + "\n")
        os.replace(tmp, self.install_dir / name)

    def version_dir(self, version):
        return self.install_dir / "versions" / version

    def _default_health(self, version_dir: Path) -> bool:
        """boot health: the staged code imports and reports itself."""
        env = dict(os.environ, PYTHONPATH=str(version_dir))
        try:
            proc = subprocess.run(
                [self.python, "-m", "fetch_service", "--version"],
                capture_output=True, text=True, timeout=30, env=env,
                cwd=str(version_dir))
        except (OSError, subprocess.TimeoutExpired):
            return False
        return proc.returncode == 0 and \
            proc.stdout.strip().startswith("delegate-fetch ")

    # -- release discovery ------------------------------------------------
    def latest_release(self):
        raw = self.opener(
            f"https://api.github.com/repos/{self.repo}/releases/latest")
        release = json.loads(raw.decode())
        tag = release.get("tag_name", "")
        version = version_str(parse_version(tag))
        assets = {a["name"]: a["browser_download_url"]
                  for a in release.get("assets", [])}
        zip_name = f"delegate-fetch-{version}.zip"
        if zip_name not in assets:
            raise transient(f"release {tag} has no {zip_name} asset")
        return {"version": version, "tag": tag,
                "zip_url": assets[zip_name],
                "sha256_url": assets.get(zip_name + ".sha256")}

    # -- update -------------------------------------------------------------
    def check(self):
        latest = self.latest_release()
        current = self.current_version()
        return {"current": current, "latest": latest["version"],
                "update_available":
                    parse_version(latest["version"]) >
                    parse_version(current)}

    def update(self, *, allow_downgrade=False):
        latest = self.latest_release()
        current = self.current_version()
        new, old = parse_version(latest["version"]), \
            parse_version(current)
        if new == old:
            return {"status": "current", "version": current}
        if new < old and not allow_downgrade:
            raise permanent(
                f"downgrade refused: {current} -> {latest['version']} "
                "(rollback is the only way back)")
        return self.install_release(
            latest["version"], self.opener(latest["zip_url"]),
            expected_sha256=self._expected_hash(latest))

    def _expected_hash(self, latest):
        if not latest.get("sha256_url"):
            raise permanent("release has no .sha256 asset — refused")
        text = self.opener(latest["sha256_url"]).decode()
        match = re.search(r"[0-9a-f]{64}", text)
        if not match:
            raise permanent("release .sha256 asset unreadable — refused")
        return match.group(0)

    def install_release(self, version, zip_bytes, *, expected_sha256):
        """verify, stage, health-check, swap. rollback on failure."""
        digest = sha256_bytes(zip_bytes)
        if digest != expected_sha256:
            raise permanent(
                f"artifact hash mismatch: got {digest}, "
                f"release says {expected_sha256} — refused")
        current = self.current_version()
        versions = self.install_dir / "versions"
        versions.mkdir(parents=True, exist_ok=True)
        staging = versions / f"{version}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        zip_path = versions / f"delegate-fetch-{version}.zip"
        zip_path.write_bytes(zip_bytes)
        try:
            safe_unzip(zip_path, staging)
        finally:
            zip_path.unlink(missing_ok=True)
        if not self.health_check(staging):
            shutil.rmtree(staging, ignore_errors=True)
            raise transient(
                f"staged {version} failed boot health — "
                f"staying on {current}")
        dest = self.version_dir(version)
        if dest.exists():
            shutil.rmtree(dest)
        os.replace(staging, dest)
        self._write_pointer("previous.txt", current)
        self._write_pointer("current.txt", version)
        return {"status": "updated", "from": current, "to": version,
                "sha256": digest, "restart_required": True}

    def rollback(self):
        """the one sanctioned downgrade: back to previous.txt."""
        pointer = self.install_dir / "previous.txt"
        if not pointer.is_file():
            raise permanent("no previous version recorded")
        previous = pointer.read_text().strip()
        if not self.version_dir(previous).is_dir():
            raise permanent(f"previous version {previous} not on disk")
        if not self.health_check(self.version_dir(previous)):
            raise transient(
                f"previous version {previous} fails health — "
                "not rolling back into a broken boot")
        current = self.current_version()
        self._write_pointer("previous.txt", current)
        self._write_pointer("current.txt", previous)
        return {"status": "rolled_back", "from": current,
                "to": previous, "restart_required": True}


def resolve_boot_dir(install_dir, health_check=None):
    """launcher logic: current version if healthy, else previous.

    returns (version, dir, fell_back). a bad release that somehow
    swapped in still boots the last good one.
    """
    updater = Updater(install_dir, health_check=health_check)
    current = updater.current_version()
    current_dir = updater.version_dir(current)
    if current_dir.is_dir() and updater.health_check(current_dir):
        return current, current_dir, False
    pointer = Path(install_dir) / "previous.txt"
    if pointer.is_file():
        previous = pointer.read_text().strip()
        previous_dir = updater.version_dir(previous)
        if previous_dir.is_dir() and \
                updater.health_check(previous_dir):
            updater._write_pointer("previous.txt", current)
            updater._write_pointer("current.txt", previous)
            return previous, previous_dir, True
    return current, current_dir, False
