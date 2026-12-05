#!/usr/bin/env bash
set -euo pipefail

MPV_VERSION="${1:-v0.41.0}"
# B1: peeled commit for MPV_VERSION, same provenance and rule as build-linux.sh.
MPV_COMMIT="41f6a645068483470267271e1d09966ca3b9f413"
verify_git_head() {
  local src_dir="$1"
  local expected="$2"
  local head
  head="$(git -C "${src_dir}" rev-parse HEAD)"
  if [ "${head}" != "${expected}" ]; then
    echo "ERROR: ${src_dir} HEAD ${head} != pinned ${expected} for its tag (tag may have moved)" >&2
    exit 1
  fi
}
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
PATCH_FILE="${ROOT_DIR}/patches/mpv-pcm-tap.patch"
TARGET_DIR="${2:-${ROOT_DIR}/build/libmpv/darwin}"
WORK_DIR="/tmp/mpv-build-macos-$$"

echo "=== Building Patched libmpv for macOS (${MPV_VERSION}) ==="
echo "Work dir: ${WORK_DIR}"
echo "Target dir: ${TARGET_DIR}"

mkdir -p "${TARGET_DIR}"
TARGET_DIR="$(cd "${TARGET_DIR}" && pwd)"
mkdir -p "${WORK_DIR}"

cleanup() {
    rm -rf "${WORK_DIR}"
}
trap cleanup EXIT

echo "Cloning mpv repository..."
git clone --depth 1 --branch "${MPV_VERSION}" https://github.com/mpv-player/mpv.git "${WORK_DIR}/mpv-src"
verify_git_head "${WORK_DIR}/mpv-src" "${MPV_COMMIT}"

cd "${WORK_DIR}/mpv-src"

echo "Applying PCM tap patch..."
# A5: see build-linux.sh — print the first attempt's failure before
# falling back to CRLF conversion, instead of swallowing it.
if git apply --ignore-whitespace --ignore-space-change "${PATCH_FILE}" > "${WORK_DIR}/patch.log" 2>&1; then
    echo "Patch applied cleanly."
else
    echo "First patch attempt failed (log follows); retrying with CRLF conversion..."
    cat "${WORK_DIR}/patch.log"
    tr -d '\r' < "${PATCH_FILE}" | git apply --ignore-whitespace --ignore-space-change -
fi

echo "Configuring build with Meson..."
# Disable non-audio / unused mpv features to speed up macOS builds and shrink
# the bundled dylib closure. Keep cocoa/gl untouched because mpv v0.41.0 links
# dangling ra_is_gl references when gl=disabled.
meson setup build \
    --buildtype=release \
    -Ddefault_library=shared \
    -Dlibmpv=true \
    -Dcplayer=false \
    -Dcoreaudio=enabled \
    -Daudiounit=disabled \
    -Dmacos-media-player=disabled \
    -Dmacos-touchbar=disabled \
    -Dlua=disabled \
    -Djavascript=disabled \
    -Duchardet=disabled \
    -Dlibavdevice=disabled \
    -Dvulkan=disabled \
    -Dvaapi=disabled \
    -Dvdpau=disabled \
    -Dshaderc=disabled \
    -Dspirv-cross=disabled \
    -Dsdl2-video=disabled \
    -Dsdl2-audio=disabled \
    -Djack=disabled \
    -Doss-audio=disabled \
    -Dsndio=disabled \
    -Dlibbluray=disabled \
    -Ddvdnav=disabled \
    -Dcdda=disabled \
    -Ddvbin=disabled \
    -Drubberband=disabled \
    -Dvapoursynth=disabled \
    -Dzimg=disabled \
    -Dcaca=disabled \
    -Dsixel=disabled \
    -Djpeg=disabled \
    -Dlibarchive=disabled \
    -Dlcms2=disabled \
    -Dmanpage-build=disabled \
    -Dhtml-build=disabled \
    -Dpdf-build=disabled \
    -Dc_args='-Wno-deprecated-declarations -DGL_SILENCE_DEPRECATION'

echo "Compiling libmpv with Ninja..."
ninja -C build

echo "Copying compiled libraries to ${TARGET_DIR}..."
mkdir -p "${TARGET_DIR}"
for f in build/libmpv*.dylib*; do
    if [ -f "$f" ] || [ -L "$f" ]; then
        cp -P "$f" "${TARGET_DIR}/"
    fi
done

echo "=== Bundling macOS libmpv transitive dependencies via bundle-macos-deps.py ==="
python3 "${ROOT_DIR}/scripts/bundle-macos-deps.py" --libmpv-only "${TARGET_DIR}"

LIBMPV_FILE="$(find "${TARGET_DIR}" -maxdepth 1 -name 'libmpv*.dylib' ! -type l | head -n 1 || true)"
if [ -z "${LIBMPV_FILE}" ] || [ ! -f "${LIBMPV_FILE}" ]; then
    echo "ERROR: libmpv dylib not found in ${TARGET_DIR}" >&2
    exit 1
fi

if command -v nm >/dev/null 2>&1; then
    NM_SYMS="$(nm -gU "${LIBMPV_FILE}" 2>/dev/null || true)"
    if grep -q "mpv_set_pcm_callback$" <<< "${NM_SYMS}"; then
        echo "  [OK] Verified symbol: mpv_set_pcm_callback"
    else
        echo "ERROR: Required symbol 'mpv_set_pcm_callback' missing from ${LIBMPV_FILE}!" >&2
        exit 1
    fi
fi

if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import ctypes, os, sys; lib = ctypes.CDLL(sys.argv[1], mode=getattr(os, "RTLD_NOW", 2) | getattr(os, "RTLD_LOCAL", 0)); getattr(lib, "mpv_set_pcm_callback")' "${LIBMPV_FILE}"
    echo "  [OK] Verified dlopen(RTLD_NOW | RTLD_LOCAL) and mpv_set_pcm_callback lookup"
fi

echo "=== Patched libmpv successfully generated for macOS ==="
ls -la "${TARGET_DIR}/"
