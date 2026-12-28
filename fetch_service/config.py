"""instance config: config.json in the data dir, env overrides.

peers are other fetch instances (name + base url, tailnet urls in
practice). preference is an ordered list of instance names;
kind_preferences overrides it per kind — e.g. youtube-transcript
preferring the residential laptop over the vm. unlisted instances
rank after listed ones, self first among equals by default.

auth: tailscale presence is the auth. the server only answers
loopback + tailnet source addresses by default (allow_cidrs);
enrollment is installing on a tailnet machine and adding it to
peers. an optional shared token exists for defense in depth, it
is not the model.
"""

from __future__ import annotations

import json
import os
import socket
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PORT = 47835  # delegate agent 47833, master 47834, fetch 47835
DEFAULT_ALLOW_CIDRS = ["127.0.0.0/8", "::1/128",
                       "100.64.0.0/10",          # tailscale ipv4
                       "fd7a:115c:a1e0::/48"]    # tailscale ipv6


@dataclass
class Peer:
    name: str
    url: str


@dataclass
class Config:
    instance_name: str = ""
    bind: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    data_dir: str = ""
    peers: list = field(default_factory=list)          # list[Peer]
    preference: list = field(default_factory=list)     # instance names
    kind_preferences: dict = field(default_factory=dict)
    allow_cidrs: list = field(
        default_factory=lambda: list(DEFAULT_ALLOW_CIDRS))
    token: str = ""
    ssrf_allow_cidrs: list = field(default_factory=list)
    concurrency: int = 2
    rate_per_minute: int = 30
    max_attempts: int = 3
    hop_cap: int = 4
    job_timeout_secs: float = 900
    breaker_threshold: int = 3
    caps: dict = field(default_factory=dict)  # kind -> cap overrides
    update_repo: str = "casuconsulto/delegate-fetch"
    update_check_secs: float = 6 * 3600
    install_dir: str = ""

    def peer_by_name(self, name):
        for peer in self.peers:
            if peer.name == name:
                return peer
        return None


def _default_data_dir():
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return str(Path(base) / "delegate-fetch" / "data")
    return str(Path.home() / ".local" / "share" / "delegate-fetch")


def load_config(data_dir=None, config_path=None) -> Config:
    cfg = Config()
    cfg.instance_name = socket.gethostname().split(".")[0].lower()
    cfg.data_dir = data_dir or os.environ.get("FETCH_DATA_DIR") \
        or _default_data_dir()
    path = Path(config_path) if config_path else \
        Path(cfg.data_dir) / "config.json"
    if path.is_file():
        raw = json.loads(path.read_text())
        peers = [Peer(p["name"], p["url"].rstrip("/"))
                 for p in raw.pop("peers", [])]
        for key, value in raw.items():
            if hasattr(cfg, key):
                setattr(cfg, key, value)
        cfg.peers = peers
    # env overrides (installers + tests)
    env = os.environ
    if env.get("FETCH_INSTANCE"):
        cfg.instance_name = env["FETCH_INSTANCE"]
    if env.get("FETCH_BIND"):
        cfg.bind = env["FETCH_BIND"]
    if env.get("FETCH_PORT"):
        cfg.port = int(env["FETCH_PORT"])
    if env.get("FETCH_TOKEN"):
        cfg.token = env["FETCH_TOKEN"]
    if env.get("FETCH_PEERS"):
        cfg.peers = [Peer(p["name"], p["url"].rstrip("/"))
                     for p in json.loads(env["FETCH_PEERS"])]
    if env.get("FETCH_INSTALL_DIR"):
        cfg.install_dir = env["FETCH_INSTALL_DIR"]
    if env.get("FETCH_UPDATE_CHECK_SECS"):
        cfg.update_check_secs = float(env["FETCH_UPDATE_CHECK_SECS"])
    return cfg
