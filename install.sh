#!/usr/bin/env bash
# Install the braid command-line tool. When run as a file, use the dist/
# directory next to the script. In pipe mode or without local artifacts,
# download the six wheels for the current version from the GitHub Release.
set -euo pipefail

UV_INSTALL_URL="https://astral.sh/uv/install.sh"
PACKAGE_NAME="braid-coding-agent"
PYTHON_VERSION="3.12"
DEFAULT_REPO_SLUG="kleeper914/braid"
WHEEL_PACKAGES=(braid_ai braid_agent braid_coding_agent braid_durable braid_mcp braid_tui)

WORK_DIR=""
TAG=""

fail() {
  echo "$1" >&2
  exit 1
}

cleanup() {
  if [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
    rm -rf "$WORK_DIR"
  fi
}

trap cleanup EXIT

detect_platform() {
  command -v uname >/dev/null 2>&1 || fail "uname was not found; cannot detect the operating system."
  OS_NAME="$(uname -s)"
  case "$OS_NAME" in
    Darwin|Linux) ;;
    *) fail "Unsupported operating system: ${OS_NAME}. Use install.ps1 on Windows." ;;
  esac

  ARCH_NAME="$(uname -m)"
  case "$ARCH_NAME" in
    x86_64|amd64|arm64|aarch64) ;;
    *) fail "Unsupported processor architecture: ${ARCH_NAME}." ;;
  esac

  command -v curl >/dev/null 2>&1 || fail "curl was not found. Install curl and retry."
  command -v mktemp >/dev/null 2>&1 || fail "mktemp was not found; cannot create a temporary directory."
}

find_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  if [ -x "$HOME/.local/bin/uv" ]; then
    echo "$HOME/.local/bin/uv"
    return 0
  fi
  if [ -x "$HOME/.cargo/bin/uv" ]; then
    echo "$HOME/.cargo/bin/uv"
    return 0
  fi
  return 1
}

ensure_uv() {
  if UV="$(find_uv)"; then
    return 0
  fi
  echo "uv was not found. Installing it into the user directory..."
  curl -LsSf "$UV_INSTALL_URL" | sh
  PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
  export PATH
  UV="$(find_uv)" || fail "uv is still missing after installation. Check the output from $UV_INSTALL_URL."
}

normalize_version() {
  REQUESTED_VERSION="${BRAID_VERSION:-}"
  REQUESTED_VERSION="${REQUESTED_VERSION#v}"
  if [ -n "${BRAID_VERSION:-}" ] && [ -z "$REQUESTED_VERSION" ]; then
    fail "BRAID_VERSION must not be empty."
  fi
  if [ -n "$REQUESTED_VERSION" ]; then
    case "$REQUESTED_VERSION" in
      *[!0-9A-Za-z.+_-]*)
        fail "BRAID_VERSION contains invalid characters: $REQUESTED_VERSION"
        ;;
    esac
  fi
}

resolve_tag() {
  if [ -n "$REQUESTED_VERSION" ]; then
    TAG="v${REQUESTED_VERSION}"
    return 0
  fi

  local latest_url effective
  latest_url="https://github.com/${REPO_SLUG}/releases/latest"
  effective="$(curl -fsSL -o /dev/null -w '%{url_effective}' "$latest_url")" \
    || fail "Could not resolve the latest GitHub Release: $latest_url"
  case "$effective" in
    */releases/tag/v*) TAG="${effective##*/releases/tag/}" ;;
    *) fail "Could not resolve a release tag from ${effective}. Set BRAID_VERSION to choose a version." ;;
  esac
  TAG="${TAG%%\?*}"
  case "$TAG" in
    v[0-9A-Za-z]*) ;;
    *) fail "Unsupported release tag format: $TAG" ;;
  esac
  case "$TAG" in
    *[!0-9A-Za-z.+_-]*) fail "Release tag contains invalid characters: $TAG" ;;
  esac
}

prepare_release() {
  WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/braid-install.XXXXXX")" \
    || fail "Could not create a temporary directory."
  local base_url="https://github.com/${REPO_SLUG}/releases/download/${TAG}"
  echo "Resolving GitHub Release: $TAG"

  curl -fsSL --retry 3 -o "$WORK_DIR/SHA256SUMS" "$base_url/SHA256SUMS" \
    || fail "Failed to download SHA256SUMS: ${base_url}/SHA256SUMS"

  local package name
  for package in "${WHEEL_PACKAGES[@]}"; do
    name="$(awk -v prefix="${package}-" '$2 ~ "^" prefix ".*[.]whl$" {print $2; exit}' "$WORK_DIR/SHA256SUMS")"
    [ -n "$name" ] || fail "SHA256SUMS does not contain a wheel for ${package}."
    case "$name" in
      */*|..) fail "Invalid filename in SHA256SUMS: $name" ;;
    esac
    curl -fsSL --retry 3 -o "$WORK_DIR/$name" "$base_url/$name" \
      || fail "Failed to download ${name}."
  done

  DIST_DIR="$WORK_DIR"
}

sha256_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
    return 0
  fi
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
    return 0
  fi
  return 1
}

verify_checksums() {
  local sums="$DIST_DIR/SHA256SUMS"
  if [ ! -f "$sums" ]; then
    return 0
  fi

  local file actual expected name count=0
  for file in "$DIST_DIR"/*.whl "$DIST_DIR"/*.tar.gz; do
    [ -e "$file" ] || continue
    name="$(basename "$file")"
    expected="$(awk -v target="$name" '$2 == target {print $1; exit}' "$sums")"
    [ -n "$expected" ] || fail "SHA256SUMS is missing a checksum for $name."
    actual="$(sha256_file "$file")" || fail "Neither sha256sum nor shasum is available; cannot verify installation artifacts."
    [ "$actual" = "$expected" ] || fail "Checksum mismatch for $name. Download the release again or rebuild the local artifacts."
    count=$((count + 1))
  done

  [ "$count" -gt 0 ] || fail "No wheels or source archives were found to verify in $DIST_DIR."
}

if [ "${BASH_VERSION:-}" = "" ]; then
  fail "Run this installer with bash."
fi

detect_platform

PIPE_MODE=0
SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
else
  PIPE_MODE=1
fi

REPO_SLUG="${BRAID_REPO:-$DEFAULT_REPO_SLUG}"
case "$REPO_SLUG" in
  */*) ;;
  *) fail "BRAID_REPO must use the owner/repo format: $REPO_SLUG" ;;
esac
case "$REPO_SLUG" in
  *[!A-Za-z0-9._/-]*) fail "BRAID_REPO contains invalid characters: $REPO_SLUG" ;;
esac

ensure_uv
normalize_version

DIST_DIR=""
if [ "$PIPE_MODE" -eq 1 ]; then
  if [ "$#" -gt 0 ]; then
    echo "Pipe mode ignores arguments and installs from the GitHub Release."
  fi
  resolve_tag
  prepare_release
else
  if [ "$#" -gt 1 ]; then
    fail "Usage: $0 [dist-directory]"
  fi
  if [ "$#" -eq 1 ] && [ ! -d "$1" ]; then
    fail "Artifact directory does not exist: $1"
  fi
  DIST_DIR="${1:-$SCRIPT_DIR/dist}"
  if [ ! -d "$DIST_DIR" ]; then
    resolve_tag
    prepare_release
  fi
fi

"$UV" python install "$PYTHON_VERSION" \
  || fail "Failed to install Python ${PYTHON_VERSION}."

ARGS=(tool install --reinstall --force --python "$PYTHON_VERSION")
verify_checksums

ROOT_WHEELS=("$DIST_DIR"/braid_coding_agent-*.whl)
if [ "${#ROOT_WHEELS[@]}" -ne 1 ] || [ ! -f "${ROOT_WHEELS[0]}" ]; then
  fail "$DIST_DIR does not contain exactly one braid_coding_agent wheel."
fi

OTHER_WHEELS=(
  "$DIST_DIR"/braid_ai-*.whl
  "$DIST_DIR"/braid_agent-*.whl
  "$DIST_DIR"/braid_durable-*.whl
  "$DIST_DIR"/braid_mcp-*.whl
  "$DIST_DIR"/braid_tui-*.whl
)
for wheel in "${OTHER_WHEELS[@]}"; do
  [ -f "$wheel" ] || fail "Incomplete installation artifacts; missing ${wheel}."
  ARGS+=(--with "$wheel")
done
ARGS+=("${ROOT_WHEELS[0]}")

if [ -z "$TAG" ]; then
  echo "Installing from local artifacts: $DIST_DIR"
else
  echo "Installing from GitHub Release ${TAG}: $DIST_DIR"
fi

if ! "$UV" "${ARGS[@]}"; then
  fail "Installation failed. Check network access, package index configuration, and GitHub Release assets. When pinning a version, verify that BRAID_VERSION matches a published tag."
fi

BIN_DIR="$("$UV" tool dir --bin 2>/dev/null || true)"
if [ -z "$BIN_DIR" ]; then
  BIN_DIR="$HOME/.local/bin"
fi

ISOLATED_INSTALL=0
if [ -n "${UV_TOOL_BIN_DIR:-}" ] || [ -n "${UV_TOOL_DIR:-}" ]; then
  ISOLATED_INSTALL=1
  echo "Isolated install: skipping shell configuration and first-run setup. Entry point: $BIN_DIR/braid"
elif ! "$UV" tool update-shell >/dev/null 2>&1; then
  echo "Could not configure PATH automatically. Add $BIN_DIR to PATH and open a new terminal." >&2
fi

[ -x "$BIN_DIR/braid" ] || fail "Installation finished, but $BIN_DIR/braid is missing. Run uv tool list to inspect the installation."

echo ""
echo "Installation complete:"
PATH="$BIN_DIR:$PATH" "$BIN_DIR/braid" --version
if [ "$ISOLATED_INSTALL" -eq 0 ]; then
  echo ""
  "$BIN_DIR/braid" setup
fi

FOUND="$(command -v braid 2>/dev/null || true)"
if [ -n "$FOUND" ] && [ "$FOUND" != "$BIN_DIR/braid" ]; then
  echo ""
  echo "Warning: braid on PATH resolves to ${FOUND}; the newly installed entry point is $BIN_DIR/braid."
  echo "         The older installation may shadow the new version. Reorder PATH or run braid doctor."
elif [ -z "$FOUND" ]; then
  echo ""
  echo "The current terminal has not refreshed PATH. Open a new terminal or run:"
  echo "  export PATH=\"$BIN_DIR:\$PATH\""
fi

echo ""
echo "Next steps:"
echo "  braid auth login    Configure model credentials"
echo "  braid doctor        Check the installation, configuration, and sandbox"
echo "  braid               Start the interactive terminal"
echo ""
echo "Uninstall: uv tool uninstall $PACKAGE_NAME"
