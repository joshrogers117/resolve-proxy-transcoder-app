#!/usr/bin/env bash
set -euo pipefail

# Build, Developer ID sign (via Xcode cloud-managed signing or local cert),
# notarize, staple, package (DMG + Sparkle ZIP), Sparkle EdDSA-sign, update
# appcast.xml, and optionally publish a GitHub Release.
#
# Usage:
#   ./scripts/release.sh                     # Developer ID export + notarize + DMG + Sparkle ZIP + update appcast.xml
#   ./scripts/release.sh --publish           # Same + create GitHub Release via `gh`
#   ./scripts/release.sh --version 0.2.0 --build 2 --publish
#   ./scripts/release.sh --local             # Sign with Apple Development cert (no notarization / no appcast)
#   ./scripts/release.sh --local --install   # Also install to "/Applications/Proxy Transcoder.app"

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT_DIR="${ROOT_DIR}/ProxyTranscoder"
PROJECT_YML="${PROJECT_DIR}/project.yml"
XCODEPROJ="${PROJECT_DIR}/ProxyTranscoder.xcodeproj"
ENTITLEMENTS="${PROJECT_DIR}/ProxyTranscoder/ProxyTranscoder.entitlements"
SCHEME="ProxyTranscoder"
TEAM_ID="${TEAM_ID:-QZ3D4MK87J}"
APP_NAME="ProxyTranscoder.app"
DISPLAY_APP_NAME="Proxy Transcoder.app"
DIST_DIR="${ROOT_DIR}/dist"
DERIVED_DATA="${DIST_DIR}/DerivedData"
SPARKLE_ACCOUNT="${SPARKLE_ACCOUNT:-com.emotionstudios.ProxyTranscoder}"
NOTARY_PROFILE="${NOTARY_PROFILE:-ProxyTranscoder-notary}"
GITHUB_REPO="${GITHUB_REPO:-joshrogers117/resolve-proxy-transcoder-app}"
SIGN_IDENTITY="${SIGN_IDENTITY:-}"

LOCAL_MODE=false
INSTALL_APP=false
PUBLISH=false
NEW_VERSION=""
NEW_BUILD=""
NOTES_FILE=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --local)          LOCAL_MODE=true; shift ;;
        --install)        INSTALL_APP=true; shift ;;
        --publish)        PUBLISH=true; shift ;;
        --version)        NEW_VERSION="$2"; shift 2 ;;
        --build)          NEW_BUILD="$2"; shift 2 ;;
        --notes-file)     NOTES_FILE="$2"; shift 2 ;;
        --notary-profile) NOTARY_PROFILE="$2"; shift 2 ;;
        --identity)       SIGN_IDENTITY="$2"; shift 2 ;;
        -h|--help)
            sed -n '3,14p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

if [[ "${LOCAL_MODE}" == "true" && "${PUBLISH}" == "true" ]]; then
    echo "Error: --publish cannot be combined with --local (releases must be Developer ID signed & notarized)." >&2
    exit 1
fi

log() { printf "\n==> %s\n" "$*"; }

# 1. Optional version/build bump in project.yml
if [[ -n "${NEW_VERSION}" || -n "${NEW_BUILD}" ]]; then
    log "Updating version in project.yml"
    python3 - "${PROJECT_YML}" "${NEW_VERSION}" "${NEW_BUILD}" <<'PY'
import re, sys
from pathlib import Path

path = Path(sys.argv[1])
new_ver, new_build = sys.argv[2], sys.argv[3]
text = path.read_text(encoding="utf-8")
if new_ver:
    text, n = re.subn(r'(MARKETING_VERSION:\s*)"[^"]+"', rf'\g<1>"{new_ver}"', text, count=1)
    assert n == 1, "MARKETING_VERSION not found in project.yml"
if new_build:
    text, n = re.subn(r'(CURRENT_PROJECT_VERSION:\s*)\d+', rf'\g<1>{new_build}', text, count=1)
    assert n == 1, "CURRENT_PROJECT_VERSION not found in project.yml"
path.write_text(text, encoding="utf-8")
PY
fi

# 2. Regenerate Xcode project from project.yml
if command -v xcodegen >/dev/null 2>&1; then
    log "Generating Xcode project with xcodegen"
    (cd "${PROJECT_DIR}" && xcodegen generate)
fi

VERSION="$(python3 -c 'import re, sys; m = re.search(r"MARKETING_VERSION:\s*\"([^\"]+)\"", open(sys.argv[1]).read()); print(m.group(1))' "${PROJECT_YML}")"
BUILD="$(python3 -c 'import re, sys; m = re.search(r"CURRENT_PROJECT_VERSION:\s*(\d+)", open(sys.argv[1]).read()); print(m.group(1))' "${PROJECT_YML}")"
log "Building Proxy Transcoder v${VERSION} (${BUILD})"

# 3. Archive universal Release build
rm -rf "${DIST_DIR}/ProxyTranscoder.xcarchive" "${DIST_DIR}/export" "${DIST_DIR}/${APP_NAME}"
mkdir -p "${DIST_DIR}"

ARCHIVE_PATH="${DIST_DIR}/ProxyTranscoder.xcarchive"
xcodebuild \
    -project "${XCODEPROJ}" \
    -scheme "${SCHEME}" \
    -configuration Release \
    -derivedDataPath "${DERIVED_DATA}" \
    -archivePath "${ARCHIVE_PATH}" \
    CODE_SIGN_STYLE=Automatic \
    CODE_SIGN_IDENTITY="Apple Development" \
    DEVELOPMENT_TEAM="${TEAM_ID}" \
    ENABLE_HARDENED_RUNTIME=YES \
    CODE_SIGN_INJECT_BASE_ENTITLEMENTS=NO \
    OTHER_CODE_SIGN_FLAGS="--timestamp" \
    archive

APP_PATH="${DIST_DIR}/${APP_NAME}"

if [[ "${LOCAL_MODE}" == "true" ]]; then
    # Local development signing mode (no Developer ID / notarization)
    if [[ -z "${SIGN_IDENTITY}" ]]; then
        SIGN_IDENTITY="$(security find-identity -v -p codesigning | sed -n 's/.*"\(Apple Development: [^"]*\)".*/\1/p' | head -n 1)"
        if [[ -z "${SIGN_IDENTITY}" ]]; then
            echo "Error: No 'Apple Development' signing identity found in Keychain." >&2
            exit 1
        fi
    fi
    cp -R "${ARCHIVE_PATH}/Products/Applications/${APP_NAME}" "${APP_PATH}"
    PY_RES="${APP_PATH}/Contents/Resources/PythonBridge"
    if [[ -d "${PY_RES}" ]]; then
        find "${PY_RES}" -name "__pycache__" -type d -exec rm -rf {} +
        find "${PY_RES}" \( -name "*.pyc" -o -name "*.pyo" -o -name ".DS_Store" \) -delete
    fi
    log "Signing Sparkle nested binaries and app bundle with ${SIGN_IDENTITY}"
    SIGN_ARGS=(--force --options runtime --timestamp --sign "${SIGN_IDENTITY}")
    SPARKLE_VER="${APP_PATH}/Contents/Frameworks/Sparkle.framework/Versions/B"
    if [[ -d "${SPARKLE_VER}" ]]; then
        for xpc in "${SPARKLE_VER}"/XPCServices/*.xpc; do
            [[ -d "${xpc}" ]] && codesign "${SIGN_ARGS[@]}" "${xpc}"
        done
        [[ -f "${SPARKLE_VER}/Autoupdate" ]] && codesign "${SIGN_ARGS[@]}" "${SPARKLE_VER}/Autoupdate"
        [[ -d "${SPARKLE_VER}/Updater.app" ]] && codesign "${SIGN_ARGS[@]}" "${SPARKLE_VER}/Updater.app"
        codesign "${SIGN_ARGS[@]}" "${APP_PATH}/Contents/Frameworks/Sparkle.framework"
    fi
    codesign "${SIGN_ARGS[@]}" --entitlements "${ENTITLEMENTS}" "${APP_PATH}"
    codesign --verify --deep --strict --verbose=2 "${APP_PATH}"
    log "Local signed build ready: ${APP_PATH}"
    if [[ "${INSTALL_APP}" == "true" ]]; then
        log "Installing to /Applications/${DISPLAY_APP_NAME}"
        rm -rf "/Applications/${DISPLAY_APP_NAME}"
        cp -R "${APP_PATH}" "/Applications/${DISPLAY_APP_NAME}"
        log "Installed! Launch with: open \"/Applications/${DISPLAY_APP_NAME}\""
    fi
    exit 0
fi

# 4. Export with Developer ID Application (supports Xcode cloud-managed signing AND local certs)
log "Exporting Developer ID signed app (including Sparkle nested binaries)"
EXPORT_PLIST="${DIST_DIR}/ExportOptions.plist"
cat > "${EXPORT_PLIST}" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>method</key>
  <string>developer-id</string>
  <key>teamID</key>
  <string>${TEAM_ID}</string>
  <key>signingStyle</key>
  <string>automatic</string>
</dict>
</plist>
PLIST

xcodebuild -exportArchive \
    -archivePath "${ARCHIVE_PATH}" \
    -exportPath "${DIST_DIR}/export" \
    -exportOptionsPlist "${EXPORT_PLIST}" \
    -allowProvisioningUpdates

cp -R "${DIST_DIR}/export/${APP_NAME}" "${APP_PATH}"

log "Verifying Developer ID code signature"
codesign --verify --deep --strict --verbose=2 "${APP_PATH}"
codesign -dv --verbose=2 "${APP_PATH}" 2>&1 | grep -E "Authority=|TeamIdentifier=|Flags=|Timestamp=" || true

# 5. Notarize & staple the .app bundle
log "Submitting ${APP_NAME} to Apple Notary Service (profile: ${NOTARY_PROFILE})"
NOTARY_ZIP="${DIST_DIR}/ProxyTranscoder-${VERSION}-notary.zip"
rm -f "${NOTARY_ZIP}"
ditto -c -k --sequesterRsrc --keepParent "${APP_PATH}" "${NOTARY_ZIP}"

xcrun notarytool submit "${NOTARY_ZIP}" --keychain-profile "${NOTARY_PROFILE}" --wait
rm -f "${NOTARY_ZIP}"

log "Stapling notarization ticket to ${APP_NAME}"
xcrun stapler staple "${APP_PATH}"
xcrun stapler validate "${APP_PATH}"
spctl --assess --type execute --verbose=4 "${APP_PATH}"

# 6. Build Sparkle ZIP (from stapled .app) and user-facing DMG (notarized + stapled)
SPARKLE_ZIP="${DIST_DIR}/ProxyTranscoder-${VERSION}.zip"
rm -f "${SPARKLE_ZIP}"
log "Creating Sparkle update archive: ${SPARKLE_ZIP}"
ditto -c -k --sequesterRsrc --keepParent "${APP_PATH}" "${SPARKLE_ZIP}"

DMG_PATH="${DIST_DIR}/ProxyTranscoder-${VERSION}.dmg"
DMG_STAGE="${DIST_DIR}/dmg-stage"
rm -rf "${DMG_STAGE}" "${DMG_PATH}"
mkdir -p "${DMG_STAGE}"
cp -R "${APP_PATH}" "${DMG_STAGE}/${DISPLAY_APP_NAME}"
ln -s /Applications "${DMG_STAGE}/Applications"

log "Creating DMG: ${DMG_PATH}"
hdiutil create \
    -volname "Proxy Transcoder ${VERSION}" \
    -srcfolder "${DMG_STAGE}" \
    -ov -format UDZO \
    "${DMG_PATH}"
rm -rf "${DMG_STAGE}"

# Sign DMG if a local Developer ID Application identity is available in Keychain
LOCAL_DEVID="$(security find-identity -v -p codesigning | sed -n 's/.*"\(Developer ID Application: [^"]*\)".*/\1/p' | head -n 1 || true)"
if [[ -n "${LOCAL_DEVID}" ]]; then
    codesign --force --timestamp --sign "${LOCAL_DEVID}" "${DMG_PATH}"
fi

log "Notarizing and stapling DMG"
xcrun notarytool submit "${DMG_PATH}" --keychain-profile "${NOTARY_PROFILE}" --wait
xcrun stapler staple "${DMG_PATH}"
xcrun stapler validate "${DMG_PATH}"

# 7. Sign Sparkle ZIP with EdDSA key from Keychain & update appcast.xml
SIGN_UPDATE="$(find "${DERIVED_DATA}" "${HOME}/Library/Developer/Xcode/DerivedData" -path "*artifacts/sparkle/Sparkle/bin/sign_update" -print -quit 2>/dev/null || true)"
if [[ -z "${SIGN_UPDATE}" || ! -x "${SIGN_UPDATE}" ]]; then
    echo "Error: Sparkle's sign_update tool not found in DerivedData." >&2
    exit 1
fi

log "Signing update archive with Sparkle EdDSA key (account: ${SPARKLE_ACCOUNT})"
ED_SIG="$("${SIGN_UPDATE}" --account "${SPARKLE_ACCOUNT}" -p "${SPARKLE_ZIP}")"
"${SIGN_UPDATE}" --account "${SPARKLE_ACCOUNT}" --verify "${SPARKLE_ZIP}" "${ED_SIG}"
ZIP_LENGTH="$(stat -f%z "${SPARKLE_ZIP}")"

DOWNLOAD_URL="https://github.com/${GITHUB_REPO}/releases/download/v${VERSION}/ProxyTranscoder-${VERSION}.zip"
RELEASE_NOTES_URL="https://github.com/${GITHUB_REPO}/releases/tag/v${VERSION}"

log "Updating ${ROOT_DIR}/appcast.xml"
python3 "${ROOT_DIR}/scripts/update_appcast.py" \
    --appcast "${ROOT_DIR}/appcast.xml" \
    --short-version "${VERSION}" \
    --build-version "${BUILD}" \
    --url "${DOWNLOAD_URL}" \
    --ed-signature "${ED_SIG}" \
    --length "${ZIP_LENGTH}" \
    --min-system-version "14.0" \
    --release-notes-url "${RELEASE_NOTES_URL}"

if [[ "${INSTALL_APP}" == "true" ]]; then
    log "Installing notarized app to /Applications/${DISPLAY_APP_NAME}"
    rm -rf "/Applications/${DISPLAY_APP_NAME}"
    cp -R "${APP_PATH}" "/Applications/${DISPLAY_APP_NAME}"
fi

# 8. Optional GitHub Release publish
if [[ "${PUBLISH}" == "true" ]]; then
    log "Publishing GitHub Release v${VERSION}"
    GH_ARGS=(release create "v${VERSION}" "${DMG_PATH}" "${SPARKLE_ZIP}" --title "Proxy Transcoder ${VERSION}")
    if [[ -n "${NOTES_FILE}" ]]; then
        GH_ARGS+=(--notes-file "${NOTES_FILE}")
    else
        GH_ARGS+=(--generate-notes)
    fi
    gh "${GH_ARGS[@]}"
    cat <<EOF

Release v${VERSION} published!
Next step: commit and push appcast.xml to main so Sparkle clients see the update:
  git add appcast.xml ProxyTranscoder/project.yml ProxyTranscoder/ProxyTranscoder/Info.plist
  git commit -m "Release v${VERSION}"
  git push origin main
EOF
else
    cat <<EOF

Done! Artifacts in ${DIST_DIR}:
  - ${APP_PATH} (signed, notarized, stapled)
  - ${DMG_PATH} (notarized, stapled — for manual install)
  - ${SPARKLE_ZIP} (Sparkle EdDSA signed — for auto-updates)
  - ${ROOT_DIR}/appcast.xml (updated)

To publish to GitHub Releases:
  gh release create "v${VERSION}" "${DMG_PATH}" "${SPARKLE_ZIP}" --title "Proxy Transcoder ${VERSION}" --generate-notes
  git add appcast.xml && git commit -m "Update appcast for v${VERSION}" && git push origin main
EOF
fi
