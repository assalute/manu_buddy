#!/usr/bin/env bash
# Build portable Windows 64-bit (--onedir .zip) Manu Desktop Buddy inside an
# ephemeral rootless Podman + Wine container (deleted automatically on exit).
#
# Usage:
#   ./packaging/windows/build_windows.sh [--remove-image] [--image <ref>]
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../.." && pwd)"
DIST_DIR="${REPO_ROOT}/dist"

IMAGE="docker.io/tobix/pywine:latest"
REMOVE_IMAGE=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --remove-image)
            REMOVE_IMAGE=1
            shift
            ;;
        --image)
            IMAGE="$2"
            shift 2
            ;;
        -h|--help)
            sed -n '2,6p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

VERSION="$(python3 -c "import tomllib, pathlib; print(tomllib.loads(pathlib.Path('${REPO_ROOT}/pyproject.toml').read_text())['project']['version'])")"
ZIP_NAME="manu-buddy-${VERSION}-win64-portable.zip"
ZIP_PATH="${DIST_DIR}/${ZIP_NAME}"

mkdir -p "${DIST_DIR}"

if [[ ! -f "${REPO_ROOT}/packaging/icons/manu-buddy.ico" ]]; then
    echo "==> Generating Windows .ico icon"
    python3 "${REPO_ROOT}/packaging/generate_icons.py"
fi

echo "==> Building Windows portable .zip (${ZIP_NAME}) in ephemeral rootless Podman (${IMAGE})"
podman run --rm \
    --security-opt label=disable \
    -v "${REPO_ROOT}:/work:ro" \
    -v "${DIST_DIR}:/out:rw" \
    -e WINEDEBUG=-all \
    -e VERSION="${VERSION}" \
    -e ZIP_NAME="${ZIP_NAME}" \
    "${IMAGE}" \
    bash -ceu '
        echo "==> Wine Python version:"
        wine python --version

        echo "==> Installing Pillow & PyInstaller into Wine Python"
        wine python -m pip install --no-cache-dir --quiet --upgrade pip
        wine python -m pip install --no-cache-dir --quiet pillow pyinstaller

        echo "==> Freezing manu-buddy.exe (--onedir --windowed)"
        wine python -m PyInstaller \
            --noconfirm \
            --clean \
            --distpath /tmp/pyi-dist \
            --workpath /tmp/pyi-build \
            /work/packaging/windows/manu-buddy.spec

        BUNDLE_DIR="/tmp/pyi-dist/manu-buddy"
        test -f "${BUNDLE_DIR}/manu-buddy.exe"
        test -f "${BUNDLE_DIR}/_internal/assets/sprites/manifest.json"
        test -f "${BUNDLE_DIR}/_internal/icons/manu-buddy.ico"

        echo "==> Smoke-testing frozen manu-buddy.exe under Wine (--init-config)"
        rm -f /tmp/smoke_config.toml
        wine "${BUNDLE_DIR}/manu-buddy.exe" --init-config --config "Z:\\tmp\\smoke_config.toml"
        test -s /tmp/smoke_config.toml
        grep -q "sprite_scale" /tmp/smoke_config.toml
        echo "Smoke test passed: manu-buddy.exe generated valid config.toml"

        cp /work/LICENSE "${BUNDLE_DIR}/LICENSE.txt"
        cat > "${BUNDLE_DIR}/README.txt" << "EOF"
Manu Desktop Buddy (Windows 11 Portable)
========================================

Quick Start:
  Double-click manu-buddy.exe to launch Manu!
  - Left-click Manu to pet him (3 rapid clicks makes him grumpy).
  - Drag and drop Manu anywhere on screen.
  - Right-click Manu (or the system tray icon) to Snooze or Quit.
  - Manu stays visible over F11 fullscreen web browsers and automatically
    hides during fullscreen Direct3D/Steam/Epic/Xbox/Riot games.

Configuration (optional):
  Run in Command Prompt / PowerShell from this folder:
    manu-buddy.exe --init-config --config config.toml
  When a config.toml file exists next to manu-buddy.exe, portable mode uses it
  automatically. Otherwise %APPDATA%\manu-buddy\config.toml is used.

Start with Windows (optional):
  manu-buddy.exe --install-autostart
  manu-buddy.exe --uninstall-autostart
EOF

        echo "==> Packaging /out/${ZIP_NAME}"
        python3 - "${BUNDLE_DIR}" "/out/${ZIP_NAME}" << "PYEOF"
import os
import sys
import zipfile
from pathlib import Path

bundle_dir = Path(sys.argv[1])
zip_path = Path(sys.argv[2])
if zip_path.exists():
    zip_path.unlink()

with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
    for root, _dirs, files in os.walk(bundle_dir):
        for fname in sorted(files):
            full = Path(root) / fname
            arcname = Path("manu-buddy") / full.relative_to(bundle_dir)
            zf.write(full, arcname.as_posix())
print(f"Wrote {zip_path} ({zip_path.stat().st_size / (1024 * 1024):.1f} MiB)")
PYEOF
    '

echo ""
echo "==> Build complete! Windows portable archive:"
ls -lh "${ZIP_PATH}"

if [[ "${REMOVE_IMAGE}" -eq 1 ]]; then
    echo "==> Removing container image ${IMAGE} to reclaim disk space"
    podman rmi -f "${IMAGE}" >/dev/null 2>&1 || true
fi
