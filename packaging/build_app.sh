#!/bin/bash
# build_app.sh — Build Auto Extractor.app with PyInstaller
# Run from project root: bash packaging/build_app.sh

set -e

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR"

echo "============================================"
echo "  Auto Extractor — Build .app"
echo "============================================"
echo ""

# ── Check 7zz ───────────────────────────────────────────────────────────────

SEVEN_Z="resources/bin/7zz"
if [ ! -f "$SEVEN_Z" ]; then
    echo "ERROR: $SEVEN_Z not found."
    echo "Please place a 7zz binary at resources/bin/7zz"
    echo "  brew install p7zip"
    echo "  cp /opt/homebrew/Cellar/p7zip/*/lib/p7zip/7z resources/bin/7zz"
    exit 1
fi

chmod +x "$SEVEN_Z"
echo "[OK] 7zz found and executable"

# ── Check PyInstaller ────────────────────────────────────────────────────────

if ! python3 -c "import PyInstaller" 2>/dev/null; then
    echo ""
    echo "PyInstaller not found. Installing..."
    pip3 install pyinstaller
fi

echo "[OK] PyInstaller available"

# ── Clean old builds ─────────────────────────────────────────────────────────

if [ -d "build" ]; then
    echo "Cleaning build/ ..."
    rm -rf build
fi
if [ -d "dist" ]; then
    echo "Cleaning dist/ ..."
    rm -rf dist
fi

# ── Build .app ───────────────────────────────────────────────────────────────

echo ""
echo "Building Auto Extractor.app..."
echo ""

python3 -m PyInstaller \
    --clean \
    --noconfirm \
    packaging/auto_extractor.spec

echo ""

# ── Verify output ────────────────────────────────────────────────────────────

APP="dist/Auto Extractor.app"
SEVEN_Z_BUNDLE=""
for _candidate in \
    "$APP/Contents/Resources/bin/7zz" \
    "$APP/Contents/Frameworks/Resources/bin/7zz"; do
    if [ -f "$_candidate" ]; then
        SEVEN_Z_BUNDLE="$_candidate"
        break
    fi
done

if [ ! -d "$APP" ]; then
    echo "ERROR: .app bundle not found at $APP"
    exit 1
fi
echo "[OK] $APP created"

if [ ! -f "$SEVEN_Z_BUNDLE" ]; then
    echo "ERROR: Bundled 7zz not found. Searched:"
    echo "  $APP/Contents/Resources/bin/7zz"
    echo "  $APP/Contents/Frameworks/Resources/bin/7zz"
    exit 1
fi
echo "[OK] Bundled 7zz present at: ${SEVEN_Z_BUNDLE#$PWD/}"

if [ ! -x "$SEVEN_Z_BUNDLE" ]; then
    chmod +x "$SEVEN_Z_BUNDLE"
fi
echo "[OK] Bundled 7zz is executable"

# ── Done ─────────────────────────────────────────────────────────────────────

echo ""
echo "============================================"
echo "  Build complete"
echo "============================================"
echo ""
echo "  App:  $PWD/dist/Auto Extractor.app"
echo ""
echo "  Test: open \"$PWD/dist/Auto Extractor.app\""
echo ""
