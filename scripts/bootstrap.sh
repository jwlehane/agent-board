#!/usr/bin/env bash
# scripts/bootstrap.sh — Zero-git installer/updater using versioned GitHub Release tarballs.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/jwlehane/agent-board/main/scripts/bootstrap.sh | bash
#   bash scripts/bootstrap.sh [--version vX.Y.Z|latest] [--dir <path>] [--checksum <sha256>] [--dry-run] [-- <install.sh args>]
set -euo pipefail

REPO="${AGENT_BOARD_REPO:-jwlehane/agent-board}"
VERSION="latest"
INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/agent-board/app"
EXPECTED_SHA=""
DRY_RUN=0
PASS_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION="${2:?--version requires a tag or 'latest'}"; shift 2 ;;
    --dir) INSTALL_DIR="${2:?--dir requires a path}"; shift 2 ;;
    --checksum) EXPECTED_SHA="${2:?--checksum requires a SHA-256 hex string}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --) shift; PASS_ARGS=("$@"); break ;;
    -h|--help)
      echo "Usage: bootstrap.sh [--version vX.Y.Z|latest] [--dir <path>] [--checksum <sha256>] [--dry-run] [-- <install.sh args>]"
      exit 0
      ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

PYTHON_BIN="${PYTHON_BIN:-python3}"

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "agent-board bootstrap --dry-run"
  echo "  repo:    $REPO"
  echo "  version: $VERSION"
  echo "  dir:     $INSTALL_DIR"
  echo "  sha256:  ${EXPECTED_SHA:-(verify against release checksums.txt if published)}"
  exit 0
fi

command -v curl >/dev/null 2>&1 || { echo "Error: curl is required." >&2; exit 1; }
command -v tar >/dev/null 2>&1 || { echo "Error: tar is required." >&2; exit 1; }

if [[ "$VERSION" == "latest" ]]; then
  VERSION="$(curl -fsSL "https://api.github.com/repos/${REPO}/releases/latest" | "$PYTHON_BIN" -c 'import json,sys; print((json.load(sys.stdin).get("tag_name") or "").strip())')"
  if [[ -z "$VERSION" ]]; then
    echo "Error: could not resolve latest release tag for ${REPO}." >&2
    exit 1
  fi
fi

ASSET_NAME="agent-board-${VERSION}.tar.gz"
ASSET_URL="https://github.com/${REPO}/releases/download/${VERSION}/${ASSET_NAME}"
CHECKSUMS_URL="https://github.com/${REPO}/releases/download/${VERSION}/checksums.txt"
FALLBACK_URL="https://github.com/${REPO}/archive/refs/tags/${VERSION}.tar.gz"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
ARCHIVE="$TMP_DIR/release.tar.gz"

USED_ASSET=0
if curl -fsSL "$ASSET_URL" -o "$ARCHIVE" 2>/dev/null; then
  USED_ASSET=1
  echo "✓ Downloaded ${ASSET_NAME}"
else
  echo "→ Release asset not found; downloading source archive for ${VERSION}..."
  curl -fsSL "$FALLBACK_URL" -o "$ARCHIVE"
fi

if [[ -z "$EXPECTED_SHA" && "$USED_ASSET" -eq 1 ]]; then
  if curl -fsSL "$CHECKSUMS_URL" -o "$TMP_DIR/checksums.txt" 2>/dev/null; then
    EXPECTED_SHA="$(awk -v name="$ASSET_NAME" '$2==name || $2=="*"name {print $1; exit}' "$TMP_DIR/checksums.txt")"
  fi
fi

if [[ -n "$EXPECTED_SHA" ]]; then
  ACTUAL_SHA="$("$PYTHON_BIN" -c 'import hashlib,sys; h=hashlib.sha256()
with open(sys.argv[1],"rb") as f:
    for chunk in iter(lambda: f.read(65536), b""): h.update(chunk)
print(h.hexdigest())' "$ARCHIVE")"
  if [[ "${ACTUAL_SHA,,}" != "${EXPECTED_SHA,,}" ]]; then
    echo "Error: SHA-256 mismatch (expected ${EXPECTED_SHA}, got ${ACTUAL_SHA}). Aborting." >&2
    exit 1
  fi
  echo "✓ Verified SHA-256 checksum"
fi

EXTRACT_DIR="$TMP_DIR/extracted"
mkdir -p "$EXTRACT_DIR"
tar -xzf "$ARCHIVE" -C "$EXTRACT_DIR" --strip-components=1

PARENT_DIR="$(dirname "$INSTALL_DIR")"
mkdir -p "$PARENT_DIR"
STAGE_DIR="$PARENT_DIR/.agent-board-stage-$$"
OLD_DIR="$PARENT_DIR/.agent-board-old-$$"
rm -rf "$STAGE_DIR" "$OLD_DIR"
mv "$EXTRACT_DIR" "$STAGE_DIR"

IS_UPGRADE=0
if [[ -d "$INSTALL_DIR" ]]; then
  IS_UPGRADE=1
  mv "$INSTALL_DIR" "$OLD_DIR"
fi
mv "$STAGE_DIR" "$INSTALL_DIR"
rm -rf "$OLD_DIR"

echo "✓ Installed agent-board ${VERSION} to ${INSTALL_DIR}"
if [[ "$IS_UPGRADE" -eq 1 && "${#PASS_ARGS[@]}" -eq 0 ]]; then
  "$INSTALL_DIR/scripts/agent-board" migrate
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user list-units --type=service,timer --state=active --no-legend 'agent-board*' 2>/dev/null \
      | awk '{print $1}' | xargs -r systemctl --user restart || true
  fi
  "$INSTALL_DIR/scripts/agent-board" doctor
else
  bash "$INSTALL_DIR/install.sh" "${PASS_ARGS[@]}"
fi
