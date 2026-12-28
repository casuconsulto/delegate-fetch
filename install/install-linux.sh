#!/bin/sh
# delegate-fetch installer (linux). downloads the latest release,
# verifies its sha256, installs into ~/.local/share/delegate-fetch
# (or /opt/delegate-fetch with --system), creates a venv with the
# adapter dependencies, writes config, and starts a systemd unit.
#
#   sh install-linux.sh [--system] [--no-deps] [--artifact ZIP]
#                       [--bind ADDR] [--instance NAME]
#
# --artifact installs from a local release zip instead of github
# (its .sha256 sibling is verified when present). bind the tailnet
# address so peers can reach this instance; the service only
# answers loopback + tailnet sources either way.
set -eu

REPO="casuconsulto/delegate-fetch"
SYSTEM=0
NO_DEPS=0
ARTIFACT=""
BIND="127.0.0.1"
INSTANCE="$(hostname | cut -d. -f1 | tr '[:upper:]' '[:lower:]')"

while [ $# -gt 0 ]; do
  case "$1" in
    --system) SYSTEM=1 ;;
    --no-deps) NO_DEPS=1 ;;
    --artifact) ARTIFACT="$2"; shift ;;
    --bind) BIND="$2"; shift ;;
    --instance) INSTANCE="$2"; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ "$SYSTEM" = 1 ]; then
  INSTALL_DIR="/opt/delegate-fetch"
  UNIT_DIR="/etc/systemd/system"
  SYSTEMCTL="systemctl"
else
  INSTALL_DIR="$HOME/.local/share/delegate-fetch"
  UNIT_DIR="$HOME/.config/systemd/user"
  SYSTEMCTL="systemctl --user"
fi

command -v python3 >/dev/null || { echo "python3 required" >&2; exit 1; }
mkdir -p "$INSTALL_DIR/versions" "$INSTALL_DIR/data" "$UNIT_DIR"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

if [ -n "$ARTIFACT" ]; then
  ZIP="$ARTIFACT"
  VERSION="$(basename "$ZIP" | sed -n 's/.*-\([0-9.]*\)\.zip/\1/p')"
  if [ -f "$ZIP.sha256" ]; then
    (cd "$(dirname "$ZIP")" && sha256sum -c "$(basename "$ZIP").sha256")
  fi
else
  command -v curl >/dev/null || { echo "curl required" >&2; exit 1; }
  RELEASE_JSON="$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest")"
  VERSION="$(printf '%s' "$RELEASE_JSON" | sed -n 's/.*"tag_name": *"v\([0-9.]*\)".*/\1/p' | head -1)"
  ZIP_URL="https://github.com/$REPO/releases/download/v$VERSION/delegate-fetch-$VERSION.zip"
  curl -fsSL -o "$WORK/release.zip" "$ZIP_URL"
  curl -fsSL -o "$WORK/release.zip.sha256" "$ZIP_URL.sha256"
  (cd "$WORK" && sed "s|delegate-fetch-$VERSION.zip|release.zip|" release.zip.sha256 | sha256sum -c -)
  ZIP="$WORK/release.zip"
fi
[ -n "$VERSION" ] || { echo "could not determine version" >&2; exit 1; }

DEST="$INSTALL_DIR/versions/$VERSION"
rm -rf "$DEST.staging"
mkdir -p "$DEST.staging"
python3 -m zipfile -e "$ZIP" "$DEST.staging"
rm -rf "$DEST"
mv "$DEST.staging" "$DEST"
cp "$DEST/launcher.py" "$INSTALL_DIR/launcher.py"
if [ -f "$INSTALL_DIR/current.txt" ]; then
  cp "$INSTALL_DIR/current.txt" "$INSTALL_DIR/previous.txt"
fi
printf '%s\n' "$VERSION" > "$INSTALL_DIR/current.txt"

if [ ! -x "$INSTALL_DIR/venv/bin/python" ]; then
  python3 -m venv "$INSTALL_DIR/venv"
fi
if [ "$NO_DEPS" = 0 ]; then
  "$INSTALL_DIR/venv/bin/pip" install -q --upgrade pip
  "$INSTALL_DIR/venv/bin/pip" install -q -r "$DEST/requirements.txt"
fi

if [ ! -f "$INSTALL_DIR/data/config.json" ]; then
  cat > "$INSTALL_DIR/data/config.json" <<EOF
{
  "instance_name": "$INSTANCE",
  "bind": "$BIND",
  "port": 47835,
  "install_dir": "$INSTALL_DIR",
  "peers": [],
  "preference": [],
  "kind_preferences": {}
}
EOF
fi

cat > "$UNIT_DIR/delegate-fetch.service" <<EOF
[Unit]
Description=delegate-fetch service
After=network-online.target

[Service]
ExecStart=$INSTALL_DIR/venv/bin/python $INSTALL_DIR/launcher.py serve
Environment=FETCH_INSTALL_DIR=$INSTALL_DIR
Environment=FETCH_DATA_DIR=$INSTALL_DIR/data
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
EOF

$SYSTEMCTL daemon-reload
$SYSTEMCTL enable delegate-fetch.service >/dev/null 2>&1 || true
$SYSTEMCTL restart delegate-fetch.service

sleep 2
if command -v curl >/dev/null; then
  curl -fsS "http://127.0.0.1:47835/health" && echo || \
    echo "health check did not answer yet; check: $SYSTEMCTL status delegate-fetch" >&2
fi
echo "delegate-fetch $VERSION installed at $INSTALL_DIR (instance $INSTANCE, bind $BIND)"
echo "add peers in $INSTALL_DIR/data/config.json, then: $SYSTEMCTL restart delegate-fetch"
