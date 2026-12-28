#!/usr/bin/env python3
"""build the release artifact: dist/delegate-fetch-<ver>.zip + .sha256.

the zip is the install/self-update unit: fetch_service/, launcher,
installers, readme, requirements. deterministic file order and
timestamps so the hash is reproducible from the same tree.
"""

import hashlib
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from fetch_service import __version__  # noqa: E402

INCLUDE = ["fetch_service", "launcher.py", "install", "README.md",
           "requirements.txt", "pyproject.toml", "docs"]


def main():
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    name = f"delegate-fetch-{__version__}.zip"
    zip_path = dist / name
    files = []
    for entry in INCLUDE:
        path = ROOT / entry
        if path.is_dir():
            files += [p for p in sorted(path.rglob("*"))
                      if p.is_file() and "__pycache__" not in p.parts
                      and p.suffix != ".pyc"]
        elif path.is_file():
            files.append(path)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            info = zipfile.ZipInfo(
                str(path.relative_to(ROOT)),
                date_time=(2026, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, path.read_bytes())
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    (dist / f"{name}.sha256").write_text(f"{digest}  {name}\n")
    print(f"{zip_path} sha256={digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
