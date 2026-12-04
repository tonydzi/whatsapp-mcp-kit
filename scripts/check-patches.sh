#!/usr/bin/env bash
# Read-only check: are this kit's patches present in the private server install?
#
#   bash scripts/check-patches.sh
#
# One line per patch: "applied", "MISSING" (not applied, would apply cleanly) or
# "CONFLICT" (neither; the file differs from what the patch expects).
# Exit 0 only if every patch is applied. Fix with: bash scripts/install.sh
# Nothing in the install is modified; checks run on a temporary copy of the patched files.
set -u
unset GIT_DIR GIT_WORK_TREE

kit_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
server_dir="${WHATSAPP_MCP_KIT_SERVER:-$HOME/.whatsapp-mcp-kit/server}"
[ -d "$server_dir" ] && server_dir="$(cd "$server_dir" && pwd)"
pkg_dir="$server_dir/node_modules/@sjawhar/whatsapp-mcp"

[ -d "$pkg_dir" ] || { echo "no server install at $pkg_dir; run: bash scripts/install.sh" >&2; exit 2; }

tmp="$(mktemp -d)" || exit 2
trap 'rm -rf "$tmp"' EXIT
tmp="$(cd "$tmp" && pwd -P)" || exit 2   # absolute: a relative TMPDIR makes the ceiling below useless
export GIT_CEILING_DIRECTORIES="$tmp"   # work happens in $tmp/w, so git never looks above $tmp

# Copy only the files the patches touch.
for p in "$kit_dir"/patches/*.patch; do
  sed -n 's|^+++ b/||p' "$p"
done | sort -u | while read -r f; do
  [ -f "$pkg_dir/$f" ] || continue
  mkdir -p "$tmp/w/$(dirname "$f")" && cp "$pkg_dir/$f" "$tmp/w/$f"
done

mkdir -p "$tmp/w" && cd "$tmp/w" || exit 2
bad=0
for p in "$kit_dir"/patches/*.patch; do
  name="$(basename "$p")"
  if git apply --check --reverse "$p" 2>/dev/null; then
    echo "applied   $name"
  elif git apply --check "$p" 2>/dev/null; then
    echo "MISSING   $name"
    git apply "$p"   # on the copy only, so later patches (cut on top of this one) are judged fairly
    bad=1
  else
    echo "CONFLICT  $name"
    bad=1
  fi
done

[ "$bad" -eq 0 ] || echo "patches not in place; run: bash scripts/install.sh" >&2
exit "$bad"
