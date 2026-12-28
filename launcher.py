#!/usr/bin/env python3
"""installed-layout launcher: boot the current version, or the
previous one if current fails its boot health check.

installers copy this to <install>/launcher.py; self-update swaps
current.txt and restarts through here, so a bad release boots
the last good version instead of wedging the instance.
"""

import os
import sys
from pathlib import Path

INSTALL_DIR = Path(__file__).resolve().parent


def main():
    sys.path.insert(0, str(INSTALL_DIR / "versions" /
                           _current()))
    # updater ships inside each version; import it from current,
    # falling back to previous if current cannot even import
    try:
        from fetch_service.updater import resolve_boot_dir
    except Exception:
        previous = _read("previous.txt")
        if not previous:
            raise
        sys.path[0] = str(INSTALL_DIR / "versions" / previous)
        from fetch_service.updater import resolve_boot_dir
    version, version_dir, fell_back = resolve_boot_dir(INSTALL_DIR)
    if fell_back:
        print(f"delegate-fetch: current failed health, "
              f"rolled back to {version}", file=sys.stderr)
    sys.path[0] = str(version_dir)
    os.environ.setdefault("FETCH_INSTALL_DIR", str(INSTALL_DIR))
    os.environ.setdefault("FETCH_DATA_DIR", str(INSTALL_DIR / "data"))
    # drop any fetch_service modules imported from another version
    for name in [n for n in sys.modules
                 if n == "fetch_service" or
                 n.startswith("fetch_service.")]:
        del sys.modules[name]
    from fetch_service.__main__ import main as service_main
    return service_main(sys.argv[1:] or ["serve"])


def _read(name):
    path = INSTALL_DIR / name
    return path.read_text().strip() if path.is_file() else ""


def _current():
    return _read("current.txt") or "0.1.0"


if __name__ == "__main__":
    sys.exit(main())
