# Sourced by sysroot-add.sh, stage-deps.sh and verify.sh; needs $REPO.
#
# pool_file NAME prints the newest package file of exactly NAME in $REPO.
#
# A file is <name>-<pkgver>-<pkgrel>-<arch>.pkg.tar.zst, and none of the last
# three holds a hyphen, so exactly two hyphens are left once the name is off.
# A bare NAME-[0-9]* also matches a sibling whose name goes on with a digit.
# gnome-desktop staged the newer gnome-desktop-4 and never itself, so evince
# 48.5 linked the host's libgnome-desktop-3.so.20 while gnome-desktop 51 ships
# .so.21 (2026-12-01).
pool_file() {
  local f rest
  while IFS= read -r f; do
    rest=${f##*/}; rest=${rest#"$1"-}; rest=${rest%.pkg.tar.zst}
    [ "${rest//[!-]/}" = "--" ] || continue
    printf '%s\n' "$f"
    return 0
  done < <(ls -t "$REPO/$1"-[0-9]*.pkg.tar.zst 2>/dev/null | grep -v -- '-debug-')
  return 1
}
