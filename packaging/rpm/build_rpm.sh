#!/usr/bin/env bash
# Build Fedora noarch RPM and SRPM for Manu Desktop Buddy.
#
# Defaults to an ephemeral rootless Podman container (fedora:44) with --rm so
# no build dependencies are installed on the host and containers are deleted
# automatically when done. Pass --native to use host rpmbuild instead.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
FEDORA_IMAGE="${FEDORA_IMAGE:-registry.fedoraproject.org/fedora:44}"
MODE="podman"
SMOKE_INSTALL=0
REMOVE_IMAGE=0

usage() {
    cat <<'EOF'
Usage: packaging/rpm/build_rpm.sh [options]

Options:
  --podman          Build in an ephemeral rootless Fedora Podman container (default)
  --native          Build directly on the host using installed rpmbuild
  --smoke-install   Also verify clean `dnf install` of the built RPM inside the ephemeral container
  --remove-image    Remove the pulled Fedora base image after building to reclaim all container disk space
  -h, --help        Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --podman)        MODE="podman" ;;
        --native)        MODE="native" ;;
        --smoke-install) SMOKE_INSTALL=1 ;;
        --remove-image)  REMOVE_IMAGE=1 ;;
        -h|--help)       usage; exit 0 ;;
        *)               echo "Unknown option: $1" >&2; usage; exit 2 ;;
    esac
    shift
done

VERSION="$(python3 -c '
import tomllib, pathlib
data = tomllib.loads(pathlib.Path("'"${REPO_ROOT}/pyproject.toml"'").read_text("utf-8"))
print(data["project"]["version"])
')"

TOPDIR="${REPO_ROOT}/build/rpmbuild"
DISTDIR="${REPO_ROOT}/dist"
TARBALL="${TOPDIR}/SOURCES/manu-buddy-${VERSION}.tar.gz"
SPEC_SRC="${REPO_ROOT}/packaging/rpm/manu-buddy.spec"
SPEC_DST="${TOPDIR}/SPECS/manu-buddy.spec"

rm -rf "${TOPDIR}"
mkdir -p "${TOPDIR}"/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS} "${DISTDIR}"

echo "==> Packaging source tarball manu-buddy-${VERSION}.tar.gz (runtime code + sliced sprites only)"
tar -czf "${TARBALL}" \
    -C "${REPO_ROOT}" \
    --transform="s,^\.,manu-buddy-${VERSION}," \
    --exclude="./.git" \
    --exclude="./build" \
    --exclude="./dist" \
    --exclude="./generated_sprite_templates" \
    --exclude="./ref_photos" \
    --exclude="./assets/previews" \
    --exclude="./docs" \
    --exclude="./tools" \
    --exclude="./tests" \
    --exclude="*/__pycache__" \
    --exclude="*.py[cod]" \
    .

cp "${SPEC_SRC}" "${SPEC_DST}"

if [[ "${MODE}" == "native" ]]; then
    if ! command -v rpmbuild >/dev/null 2>&1; then
        echo "Error: rpmbuild not found. Install with 'sudo dnf install -y rpm-build' or run without --native to use rootless Podman." >&2
        exit 1
    fi
    echo "==> Building RPM natively with rpmbuild"
    rpmbuild -ba \
        --define "_topdir ${TOPDIR}" \
        --define "pkg_version ${VERSION}" \
        "${SPEC_DST}"
else
    if ! command -v podman >/dev/null 2>&1; then
        echo "Error: podman not found. Install podman or pass --native with rpmbuild." >&2
        exit 1
    fi
    echo "==> Building RPM in ephemeral rootless Podman container (${FEDORA_IMAGE})"
    CONTAINER_CMD="set -euo pipefail
dnf -y install --setopt=install_weak_deps=False \
    rpm-build python3-devel python3-pip python3-setuptools python3-wheel \
    desktop-file-utils appstream
rpmbuild -ba \
    --define '_topdir /work/build/rpmbuild' \
    --define 'pkg_version ${VERSION}' \
    /work/build/rpmbuild/SPECS/manu-buddy.spec"

    if [[ "${SMOKE_INSTALL}" -eq 1 ]]; then
        CONTAINER_CMD="${CONTAINER_CMD}
echo '==> Clean-room dnf install verification inside ephemeral container'
dnf -y install /work/build/rpmbuild/RPMS/noarch/manu-buddy-${VERSION}-*.noarch.rpm
cd /tmp
manu-buddy --help >/dev/null
python3 -c 'from pathlib import Path; from manu_buddy.app import find_manifest_path; p = find_manifest_path(); assert p == Path(\"/usr/share/manu-buddy/sprites/manifest.json\"), p; print(\"Verified installed manifest:\", p)'"
    fi

    cleanup_podman() {
        if [[ "${REMOVE_IMAGE}" -eq 1 ]]; then
            echo "==> Removing base image ${FEDORA_IMAGE} to reclaim disk space"
            podman rmi -f "${FEDORA_IMAGE}" >/dev/null 2>&1 || true
        fi
    }
    trap cleanup_podman EXIT

    # --rm guarantees container deletion on both success and failure
    podman run --rm \
        -v "${REPO_ROOT}:/work:Z" \
        -w /work \
        "${FEDORA_IMAGE}" \
        bash -c "${CONTAINER_CMD}"
fi

rm -f "${DISTDIR}"/manu-buddy-*.rpm
cp "${TOPDIR}"/RPMS/noarch/manu-buddy-*.noarch.rpm "${DISTDIR}/"
cp "${TOPDIR}"/SRPMS/manu-buddy-*.src.rpm "${DISTDIR}/"

echo ""
echo "==> Build complete! Artifacts in ${DISTDIR}:"
ls -lh "${DISTDIR}"/manu-buddy-*.rpm
echo ""
echo "Install on Fedora with:"
echo "  sudo dnf install ./dist/$(basename "${DISTDIR}"/manu-buddy-*.noarch.rpm)"
