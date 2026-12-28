"""entry point.

    python -m fetch_service serve          run the service
    python -m fetch_service --version
    python -m fetch_service check-update   compare with latest release
    python -m fetch_service update         self-update (staged swap)
    python -m fetch_service rollback
    python -m fetch_service submit <kind> '<json payload>' [--url BASE]
    python -m fetch_service capabilities [--url BASE]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time

from . import __version__
from .client import FetchClient
from .config import load_config
from .core import FetchService
from .errors import FetchError
from .server import serve
from .updater import Updater


def _updater(config):
    if not config.install_dir:
        raise SystemExit(
            "no install dir known (FETCH_INSTALL_DIR / config "
            "install_dir) — self-update needs the installed layout")
    return Updater(config.install_dir, repo=config.update_repo)


def _restart():
    """after a swap: re-exec through the launcher where possible."""
    install_dir = os.environ.get("FETCH_INSTALL_DIR", "")
    launcher = os.path.join(install_dir, "launcher.py")
    if os.name == "posix" and install_dir and os.path.isfile(launcher):
        os.execv(sys.executable,
                 [sys.executable, launcher, "serve"])
    # windows / supervised: exit code tells the supervisor to restart
    os._exit(75)


def _update_loop(config, service):
    """instances converge themselves: periodic release check."""
    updater = Updater(config.install_dir, repo=config.update_repo)
    while True:
        time.sleep(config.update_check_secs)
        try:
            result = updater.update()
            service.store.audit("update_check", None, **result)
            if result.get("restart_required"):
                _restart()
        except Exception as exc:  # a failed check never kills fetch
            service.store.audit("update_check_failed", None,
                                error=str(exc)[:300])


def main(argv=None):
    parser = argparse.ArgumentParser(prog="delegate-fetch")
    parser.add_argument("--version", action="store_true")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve")
    sub.add_parser("check-update")
    sub.add_parser("update")
    sub.add_parser("rollback")
    submit = sub.add_parser("submit")
    submit.add_argument("kind")
    submit.add_argument("payload")
    submit.add_argument("--url", default="http://127.0.0.1:47835")
    submit.add_argument("--out", help="write primary artifact here")
    caps = sub.add_parser("capabilities")
    caps.add_argument("--url", default="http://127.0.0.1:47835")
    args = parser.parse_args(argv)

    if args.version or not args.command:
        print(f"delegate-fetch {__version__}")
        return 0

    if args.command in ("submit", "capabilities"):
        client = FetchClient(args.url,
                             token=os.environ.get("FETCH_TOKEN", ""))
        if args.command == "capabilities":
            print(json.dumps(client.capabilities(), indent=2))
            return 0
        try:
            view, data = client.fetch_artifact(
                args.kind, json.loads(args.payload))
        except FetchError as exc:
            print(json.dumps(exc.view(), indent=2), file=sys.stderr)
            return 1
        print(json.dumps(view, indent=2))
        if args.out:
            with open(args.out, "wb") as fh:
                fh.write(data)
            print(f"artifact -> {args.out} ({len(data)} bytes)",
                  file=sys.stderr)
        return 0

    config = load_config()
    if args.command == "check-update":
        print(json.dumps(_updater(config).check(), indent=2))
        return 0
    if args.command == "update":
        print(json.dumps(_updater(config).update(), indent=2))
        return 0
    if args.command == "rollback":
        print(json.dumps(_updater(config).rollback(), indent=2))
        return 0
    if args.command == "serve":
        service = FetchService(config)

        def on_update():
            result = _updater(config).update()
            service.store.audit("update", None, **result)
            if result.get("restart_required"):
                threading.Timer(0.5, _restart).start()
            return result

        if config.install_dir and config.update_check_secs > 0:
            threading.Thread(target=_update_loop,
                             args=(config, service),
                             daemon=True).start()
        serve(service, config,
              on_update=on_update if config.install_dir else None)
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
