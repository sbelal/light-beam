#!/usr/bin/env sh
# Standalone zero-Python installer for light-beam (Linux x64 & macOS Apple Silicon).
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/sbelal/light-beam/main/scripts/install.sh | sh
# Optional environment variables:
#   LIGHT_BEAM_VERSION      Release tag (e.g. v0.2.0) or "latest" (default: latest)
#   LIGHT_BEAM_INSTALL_DIR  Target directory (default: $HOME/.local/bin)
#   LIGHT_BEAM_REPO         GitHub owner/repo (default: sbelal/light-beam)

set -eu

REPO="${LIGHT_BEAM_REPO:-sbelal/light-beam}"
VERSION="${LIGHT_BEAM_VERSION:-latest}"
INSTALL_DIR="${LIGHT_BEAM_INSTALL_DIR:-$HOME/.local/bin}"

OS="$(uname -s)"
ARCH="$(uname -m)"

case "$OS" in
    Linux)
        case "$ARCH" in
            x86_64|amd64)
                ASSET_NAME="light-beam-linux-x64"
                ;;
            *)
                echo "Unsupported Linux architecture: $ARCH" >&2
                echo "Build from source with Python 3.10+: pip install -e '.[desktop]'" >&2
                exit 1
                ;;
        esac
        ;;
    Darwin)
        case "$ARCH" in
            arm64|aarch64)
                ASSET_NAME="light-beam-macos-arm64"
                ;;
            *)
                echo "Unsupported macOS architecture: $ARCH" >&2
                echo "Build from source with Python 3.10+: pip install -e '.[desktop]'" >&2
                exit 1
                ;;
        esac
        ;;
    *)
        echo "Unsupported operating system: $OS" >&2
        echo "On Windows PowerShell, run:" >&2
        echo "  irm https://raw.githubusercontent.com/$REPO/main/scripts/install.ps1 | iex" >&2
        exit 1
        ;;
esac

if [ "$VERSION" = "latest" ]; then
    BASE_URL="https://github.com/$REPO/releases/latest/download"
else
    case "$VERSION" in
        v*) TAG="$VERSION" ;;
        *)  TAG="v$VERSION" ;;
    esac
    BASE_URL="https://github.com/$REPO/releases/download/$TAG"
fi

BINARY_URL="$BASE_URL/$ASSET_NAME"
CHECKSUM_URL="$BASE_URL/SHA256SUMS.txt"

TMP_DIR="$(mktemp -d)"
cleanup() {
    rm -rf "$TMP_DIR"
}
trap cleanup EXIT INT TERM

echo "Downloading $BINARY_URL ..."
if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$BINARY_URL" -o "$TMP_DIR/$ASSET_NAME"
    curl -fsSL "$CHECKSUM_URL" -o "$TMP_DIR/SHA256SUMS.txt" 2>/dev/null || true
elif command -v wget >/dev/null 2>&1; then
    wget -qO "$TMP_DIR/$ASSET_NAME" "$BINARY_URL"
    wget -qO "$TMP_DIR/SHA256SUMS.txt" "$CHECKSUM_URL" 2>/dev/null || true
else
    echo "Error: curl or wget is required to download light-beam." >&2
    exit 1
fi

if [ -s "$TMP_DIR/SHA256SUMS.txt" ]; then
    EXPECTED_HASH="$(awk -v asset="$ASSET_NAME" '$2 == asset { print $1; exit }' "$TMP_DIR/SHA256SUMS.txt")"
    if [ -n "$EXPECTED_HASH" ]; then
        if command -v sha256sum >/dev/null 2>&1; then
            ACTUAL_HASH="$(sha256sum "$TMP_DIR/$ASSET_NAME" | awk '{print $1}')"
        elif command -v shasum >/dev/null 2>&1; then
            ACTUAL_HASH="$(shasum -a 256 "$TMP_DIR/$ASSET_NAME" | awk '{print $1}')"
        else
            ACTUAL_HASH=""
        fi

        if [ -n "$ACTUAL_HASH" ]; then
            if [ "$ACTUAL_HASH" != "$EXPECTED_HASH" ]; then
                echo "SHA-256 verification failed! Expected $EXPECTED_HASH, got $ACTUAL_HASH." >&2
                exit 1
            fi
            echo "SHA-256 checksum verified: $ACTUAL_HASH"
        fi
    fi
fi

mkdir -p "$INSTALL_DIR"
TARGET_PATH="$INSTALL_DIR/light-beam"
mv "$TMP_DIR/$ASSET_NAME" "$TARGET_PATH"
chmod 755 "$TARGET_PATH"

echo "Installed light-beam to: $TARGET_PATH"

case ":$PATH:" in
    *":$INSTALL_DIR:"*) ;;
    *)
        echo ""
        echo "Note: $INSTALL_DIR is not currently in your PATH."
        echo "Add it to your shell profile (~/.bashrc, ~/.zshrc, etc.):"
        echo "  export PATH=\"$INSTALL_DIR:\$PATH\""
        ;;
esac

echo ""
echo "light-beam is ready (no Python required):"
echo "  Desktop App : $TARGET_PATH app   (or run '$TARGET_PATH' with no arguments)"
echo "  CLI Help    : $TARGET_PATH --help"
if [ "$OS" = "Darwin" ]; then
    echo "  macOS note  : If Gatekeeper warns on first launch, run: xattr -d com.apple.quarantine \"$TARGET_PATH\""
fi
