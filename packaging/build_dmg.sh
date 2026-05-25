#!/bin/bash
# build_dmg.sh — Create Auto Extractor.dmg
# Run from project root: bash packaging/build_dmg.sh
# Requires: build_app.sh completed successfully

set -e

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR"

APP="dist/Auto Extractor.app"
DMG="dist/Auto Extractor.dmg"

echo "============================================"
echo "  Auto Extractor — Build DMG"
echo "============================================"
echo ""

# ── Check .app exists ────────────────────────────────────────────────────────

if [ ! -d "$APP" ]; then
    echo "ERROR: $APP not found."
    echo "Run packaging/build_app.sh first."
    exit 1
fi
echo "[OK] $APP exists"

# ── Clean old DMG ────────────────────────────────────────────────────────────

if [ -f "$DMG" ]; then
    echo "Removing old DMG..."
    rm -f "$DMG"
fi

# ── Create DMG ───────────────────────────────────────────────────────────────

echo ""
echo "Creating DMG..."

if command -v create-dmg &>/dev/null; then
    # ── create-dmg (preferred) ───────────────────────────────────────────────
    echo "Using create-dmg..."

    create-dmg \
        --volname "Auto Extractor" \
        --window-pos 200 120 \
        --window-size 480 360 \
        --icon-size 100 \
        --icon "Auto Extractor.app" 140 170 \
        --hide-extension "Auto Extractor.app" \
        --app-drop-link 340 170 \
        "$DMG" \
        "$APP"

else
    # ── hdiutil fallback ─────────────────────────────────────────────────────
    echo "Using hdiutil (install create-dmg for better results: brew install create-dmg)"
    echo ""

    # Create a temporary staging directory
    STAGING="$(mktemp -d)"
    cp -R "$APP" "$STAGING/"
    ln -s /Applications "$STAGING/Applications"

    hdiutil create -volname "Auto Extractor" \
        -srcfolder "$STAGING" \
        -ov -format UDZO \
        "$DMG" >/dev/null 2>&1

    rm -rf "$STAGING"
fi

# ── Done ─────────────────────────────────────────────────────────────────────

echo ""
echo "============================================"
echo "  DMG created"
echo "============================================"
echo ""
echo "  DMG:  $PWD/$DMG"
echo ""
echo "  To install:"
echo "    1. open \"$PWD/$DMG\""
echo "    2. Drag Auto Extractor.app to Applications"
echo "    3. Right-click → Open (first launch, unsigned app)"
echo ""

