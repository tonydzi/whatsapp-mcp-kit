#!/usr/bin/env bash
# Install @sjawhar/whatsapp-mcp 2.4.0 into a private, pinned folder and apply this kit's
# patches. Safe to run again: patches that are already applied are skipped.
#
#   bash scripts/install.sh
#
# Server folder: $WHATSAPP_MCP_KIT_SERVER, default $HOME/.whatsapp-mcp-kit/server
# (a private npm prefix, so `npm update -g` never touches it).
# Needs node >= 18, npm, git and network (first run only). Exit non-zero on any failed step.
set -eu
unset GIT_DIR GIT_WORK_TREE

VERSION="2.4.0"
kit_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
server_dir="${WHATSAPP_MCP_KIT_SERVER:-$HOME/.whatsapp-mcp-kit/server}"
mkdir -p "$server_dir"
server_dir="$(cd "$server_dir" && pwd)"   # absolute, so the later `cd` cannot change its meaning
export WHATSAPP_MCP_KIT_SERVER="$server_dir"
pkg_dir="$server_dir/node_modules/@sjawhar/whatsapp-mcp"

if [ ! -f "$pkg_dir/package.json" ] || ! grep -q "\"version\": \"$VERSION\"" "$pkg_dir/package.json"; then
  npm install --prefix "$server_dir" "@sjawhar/whatsapp-mcp@$VERSION" --save-exact
fi

# Refuse to touch anything if a patch cannot apply (a half-patched tree is worse than none).
# A checker that cannot run (exit 2, e.g. no writable TMPDIR) is not "no conflict": stop too.
check_rc=0
check_out="$(bash "$kit_dir/scripts/check-patches.sh" 2>&1)" || check_rc=$?
if [ "$check_rc" -gt 1 ]; then
  printf '%s\n' "$check_out" >&2
  echo "the patch check could not run (exit $check_rc); nothing was changed." >&2
  exit 1
fi
if printf '%s\n' "$check_out" | grep -q '^CONFLICT'; then
  printf '%s\n' "$check_out" >&2
  echo "a patch conflicts with the installed files; nothing was changed. Delete $pkg_dir and run this script again to reinstall $VERSION." >&2
  exit 1
fi

# A relative TMPDIR would change meaning after the cd below, and the final
# check-patches.sh would then fail to create its temp dir (exit 2).
if [ -n "${TMPDIR:-}" ]; then
  mkdir -p "$TMPDIR"
  TMPDIR="$(cd "$TMPDIR" && pwd -P)"
  export TMPDIR
fi

cd "$pkg_dir"
# The package folder is not a git repo; make sure git does not pick up a parent one.
export GIT_CEILING_DIRECTORIES="$server_dir"

# Patch order matters: 0002 is cut against a tree that already has 0001.
for p in "$kit_dir"/patches/*.patch; do
  name="$(basename "$p")"
  if git apply --check --reverse "$p" 2>/dev/null; then
    echo "skip   $name (already applied)"
  else
    git apply --check "$p"   # on conflict this prints git's reason and, via set -e, stops
    git apply "$p"
    echo "apply  $name"
  fi
done

node --check dist/whatsapp.js
echo "QR_RAW lines:        $(grep -c QR_RAW dist/whatsapp.js)"
echo "isPlaceholder lines: $(grep -c isPlaceholder dist/whatsapp.js)"
grep -q QR_RAW dist/whatsapp.js
grep -q isPlaceholder dist/whatsapp.js

bash "$kit_dir/scripts/check-patches.sh"
echo "server entry: $pkg_dir/dist/index.js"
