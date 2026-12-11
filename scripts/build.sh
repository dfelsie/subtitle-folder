#!/bin/bash
set -euo pipefail
root="$(cd -- "$(dirname -- "$0")/.." && pwd)"
mode="${1:-worker}"
if [[ $# -gt 1 || ( "$mode" != worker && "$mode" != app ) ]]; then
    echo 'Usage: scripts/build.sh [worker|app]' >&2
    exit 2
fi

if [[ "$mode" == app ]]; then
    : "${SUBTITLE_SIGNING_IDENTITY:?Set SUBTITLE_SIGNING_IDENTITY to your macOS code-signing identity.}"
fi

package=(--package-path "$root/worker" -c release)
if [[ -n "${SUBTITLE_SWIFT_SCRATCH:-}" ]]; then
    package+=(--scratch-path "$SUBTITLE_SWIFT_SCRATCH")
fi
xcrun swift build "${package[@]}" --product FluidSubtitleWorker
bin_dir="$(xcrun swift build "${package[@]}" --show-bin-path)"
install -m 755 "$bin_dir/FluidSubtitleWorker" "$root/runner/fluid-subtitle-worker"

if [[ "$mode" == worker ]]; then
    exit 0
fi

dist="${SUBTITLE_DIST_DIR:-$root/dist}"
mkdir -p -- "$dist"
stage="$(mktemp -d "$dist/.build.XXXXXXXX")"
trap 'rm -rf -- "$stage"' EXIT
app="$stage/Subtitle Folder.app"
resources="$app/Contents/Resources/runner"
mkdir -p -- "$app/Contents/MacOS" "$resources"
install -m 644 "$root/app/Info.plist" "$app/Contents/Info.plist"
install -m 644 "$root/runner/"*.py "$resources/"
install -m 755 "$root/runner/subtitle-folder" "$resources/"
# Nested executable code belongs under MacOS so codesign treats it as code.
install -m 755 "$root/runner/fluid-subtitle-worker" "$app/Contents/MacOS/"
ln -s ../../MacOS/fluid-subtitle-worker "$resources/fluid-subtitle-worker"

xcrun swiftc -swift-version 5 -O -target arm64-apple-macos15.0 \
    "$root/app/Batch.swift" "$root/app/main.swift" -o "$app/Contents/MacOS/SubtitleFolder"
codesign --force --sign "$SUBTITLE_SIGNING_IDENTITY" --timestamp=none "$app/Contents/MacOS/fluid-subtitle-worker"
codesign --force --sign "$SUBTITLE_SIGNING_IDENTITY" --timestamp=none "$app"
codesign --verify --deep --strict "$app"
if [[ -e "$dist/Subtitle Folder.app" ]]; then
    mv -- "$dist/Subtitle Folder.app" "$stage/previous.app"
fi
if ! mv -- "$app" "$dist/Subtitle Folder.app"; then
    if [[ -e "$stage/previous.app" ]]; then
        mv -- "$stage/previous.app" "$dist/Subtitle Folder.app"
    fi
    exit 1
fi
printf '%s\n' "$dist/Subtitle Folder.app"
