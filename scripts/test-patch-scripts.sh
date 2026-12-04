#!/usr/bin/env bash
# Offline regression test for scripts/install.sh and scripts/check-patches.sh. Needs bash and git only.
#
#   bash scripts/test-patch-scripts.sh
#
# Builds a fake 2.4.0 install whose dist/whatsapp.js holds just the lines the patches expect
# (rebuilt from the patch context), so no npm and no network are used.
#   1. install.sh must stop, and change nothing, when the checker cannot run (mktemp fails).
#   2. check-patches.sh must not report "applied" for an unpatched file when TMPDIR is relative
#      and sits inside a git checkout.
#   3. An inherited GIT_DIR pointing at another repo must not make an unpatched file look applied.
#   4. install.sh must still finish when TMPDIR is relative, because it resolves it before cd.
set -u
kit_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
root="$(mktemp -d)" || exit 2
root="$(cd "$root" && pwd -P)"
trap 'rm -rf "$root"' EXIT
fail=0
ok()  { echo "ok    $1"; }
bad() { echo "FAIL  $1"; fail=1; }

# Unpatched file: the context and removed lines of each patch ("-" and " " lines), 0002 first.
fake_install() {   # $1 = server dir
  local pkg="$1/node_modules/@sjawhar/whatsapp-mcp"
  mkdir -p "$pkg/dist"
  printf '{ "name": "@sjawhar/whatsapp-mcp", "version": "2.4.0" }\n' > "$pkg/package.json"
  : > "$pkg/dist/whatsapp.js"
  for p in "$kit_dir"/patches/0002-*.patch "$kit_dir"/patches/0001-*.patch; do
    sed -n -e '/^@@/,$ { /^@@/d; /^[ -]/ s/^.//p; }' "$p" >> "$pkg/dist/whatsapp.js"
    echo "// filler" >> "$pkg/dist/whatsapp.js"
  done
}
pkg_file() { echo "$1/node_modules/@sjawhar/whatsapp-mcp/dist/whatsapp.js"; }

# Case 1: 0002 conflicts and mktemp fails, so the checker exits 2. Nothing may be written.
s1="$root/s1"; fake_install "$s1"
f="$(pkg_file "$s1")"
sed -i 's/^    if (chat \&\& !chat.name) {$/    if (chat \&\& !chat.name \&\& drifted) {/' "$f"
before="$(cksum < "$f")"
mkdir -p "$root/shim"; printf '#!/bin/sh\nexit 1\n' > "$root/shim/mktemp"; chmod +x "$root/shim/mktemp"
out="$(PATH="$root/shim:$PATH" WHATSAPP_MCP_KIT_SERVER="$s1" bash "$kit_dir/scripts/install.sh" 2>&1)"; rc=$?
[ "$rc" -ne 0 ] && ok "1a install exits non-zero when the checker cannot run" || bad "1a install exited 0"
[ "$(cksum < "$f")" = "$before" ] && ok "1b install left the file unchanged" || bad "1b install wrote to the file ($out)"
grep -q QR_RAW "$f" && bad "1c QR_RAW present after refused install" || ok "1c no half-applied patch"

# Case 2: relative TMPDIR inside a git checkout, unpatched file. Must report MISSING, exit 1.
s2="$root/s2"; fake_install "$s2"
mkdir -p "$root/co/tmp"; git -C "$root/co" init -q
out="$(cd "$root/co" && TMPDIR=tmp WHATSAPP_MCP_KIT_SERVER="$s2" bash "$kit_dir/scripts/check-patches.sh" 2>/dev/null)"; rc=$?
[ "$rc" -eq 1 ] && ok "2a check exits 1 for an unpatched file" || bad "2a check exited $rc"
printf '%s\n' "$out" | grep -q '^applied' && bad "2b false 'applied' reported" || ok "2b no false 'applied'"
[ "$(printf '%s\n' "$out" | grep -c '^MISSING')" -eq 2 ] && ok "2c both patches MISSING" || bad "2c expected two MISSING lines: $out"


# Case 3: inherited GIT_DIR pointing at another repo, unpatched file. Must report MISSING, exit 1.
s3="$root/s3"; fake_install "$s3"
mkdir -p "$root/other"; git -C "$root/other" init -q
out="$(GIT_DIR="$root/other/.git" WHATSAPP_MCP_KIT_SERVER="$s3" bash "$kit_dir/scripts/check-patches.sh" 2>/dev/null)"; rc=$?
[ "$rc" -eq 1 ] && ok "3a check exits 1 when GIT_DIR points at another repo" || bad "3a check exited $rc"
printf '%s\n' "$out" | grep -q '^applied' && bad "3b false 'applied' with inherited GIT_DIR" || ok "3b no false 'applied' with inherited GIT_DIR"
[ "$(printf '%s\n' "$out" | grep -c '^MISSING')" -eq 2 ] && ok "3c both patches MISSING with inherited GIT_DIR" || bad "3c expected two MISSING lines: $out"

# Case 4: install with a relative TMPDIR, after the patches are already applied.
# Before the fix, the final check ran after `cd "$pkg_dir"` and exited 2.
s4="$root/s4"; fake_install "$s4"
pkg4="$(pkg_file "$s4")"
# Apply both patches onto the fake tree so install only has to re-check.
git_tmp="$root/gitapply"; mkdir -p "$git_tmp"
# The fake file is rebuilt from patch context; apply 0001 then 0002 in a ceilinged work copy.
work="$root/s4/node_modules/@sjawhar/whatsapp-mcp"
(
  cd "$work"
  unset GIT_DIR GIT_WORK_TREE
  export GIT_CEILING_DIRECTORIES="$root/s4"
  git apply "$kit_dir"/patches/0001-*.patch
  git apply "$kit_dir"/patches/0002-*.patch
)
# node --check must pass; shim it, since the fake file is only the patched snippets.
mkdir -p "$root/nodebin"
printf '#!/bin/sh\nexit 0\n' > "$root/nodebin/node"
chmod +x "$root/nodebin/node"
mkdir -p "$root/co4/tmp"
# Need QR_RAW and isPlaceholder in the file for the install script's greps.
grep -q QR_RAW "$pkg4" && grep -q isPlaceholder "$pkg4" || { echo "fake patched file missing markers"; exit 2; }
out="$(cd "$root/co4" && PATH="$root/nodebin:$PATH" TMPDIR=tmp WHATSAPP_MCP_KIT_SERVER="$s4" bash "$kit_dir/scripts/install.sh" 2>&1)"; rc=$?
[ "$rc" -eq 0 ] && ok "4a install exits 0 with relative TMPDIR after patches are applied" || bad "4a install exited $rc: $out"
printf '%s\n' "$out" | grep -q 'the patch check could not run' && bad "4b final check failed under relative TMPDIR: $out" || ok "4b final check ran under relative TMPDIR"

exit "$fail"
