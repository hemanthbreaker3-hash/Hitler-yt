#!/usr/bin/env bash
# Builds a signed Android TWA/WebAPK wrapper for this project's live website URL.
# Requires: Node.js + npm + Java JDK (Bubblewrap handles Android SDK/build-tools automatically).
# Output: ./releases/<slug>-release.apk
set -euo pipefail

SITE_URL="${1:-${WEBSITE_URL:-${BASE_URL:-}}}"
APP_NAME="${2:-${BRANDING:-Media App}}"
SLUG="$(echo "${APP_NAME}" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' | sed 's/^-//;s/-$//')"
PKG_SLUG="$(echo "${APP_NAME}" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"
OUT_DIR="$(pwd)/releases"
BUILD_DIR="$(pwd)/.apk-build"

if [[ -z "${SITE_URL}" ]]; then
  echo "Usage: bash scripts/build_apk.sh https://your-live-domain.com \"${APP_NAME}\"" >&2
  exit 1
fi

mkdir -p "${OUT_DIR}" "${BUILD_DIR}"

if command -v bubblewrap >/dev/null 2>&1; then
  BW="bubblewrap"
elif command -v npx >/dev/null 2>&1; then
  BW="npx --yes @bubblewrap/cli"
else
  echo "ERROR: Node.js / npx or bubblewrap CLI is required to build the APK." >&2
  exit 2
fi

cd "${BUILD_DIR}"
if [[ ! -f "twa-manifest.json" ]]; then
  echo "Initializing TWA project for ${SITE_URL}/manifest.json ..."
  ${BW} init --manifest="${SITE_URL%/}/manifest.json" \
    --directory="${BUILD_DIR}" \
    --name="${APP_NAME}" \
    --launcherName="${APP_NAME}" \
    --packageId="app.${PKG_SLUG:-media}.ott"
fi

echo "Building signed APK..."
${BW} build --skipPwaValidation

FOUND_APK="$(find "${BUILD_DIR}" -maxdepth 3 -name "*signed*.apk" -o -name "app-release*.apk" | head -n 1 || true)"
if [[ -z "${FOUND_APK}" ]]; then
  FOUND_APK="$(find "${BUILD_DIR}" -maxdepth 3 -name "*.apk" | head -n 1 || true)"
fi
if [[ -z "${FOUND_APK}" || ! -f "${FOUND_APK}" ]]; then
  echo "ERROR: APK build finished without producing an .apk file." >&2
  exit 3
fi

DEST="${OUT_DIR}/${SLUG:-app}-release.apk"
cp -f "${FOUND_APK}" "${DEST}"
echo "Built APK successfully: ${DEST}"
