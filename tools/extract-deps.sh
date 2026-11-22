#!/bin/bash
# Extract dep arrays from a PKGBUILD without building.
f="$1"
(
  set +e
  export CARCH=powerpc64le CHOST=powerpc64le-unknown-linux-gnu
  srcdir=/tmp/x pkgdir=/tmp/y startdir=/tmp
  source "$f" >/dev/null 2>&1
  printf "PKGBASE\t%s\n" "${pkgbase:-${pkgname[0]}}"
  printf "PKGNAMES\t%s\n" "${pkgname[*]}"
  printf "PKGVER\t%s\n" "$pkgver"
  printf "ARCH\t%s\n" "${arch[*]}"
  # The _powerpc64le arrays too: makepkg adds them for this CARCH, and
  # without them no recipe's arch-specific deps were ever staged. Those
  # builds only worked when the base sysroot or the host happened to have
  # the package (openucx: patchelf, which neither had).
  for d in "${depends[@]}" "${depends_powerpc64le[@]}"; do printf "DEP\t%s\n" "$d"; done
  for d in "${makedepends[@]}" "${makedepends_powerpc64le[@]}"; do printf "MAKEDEP\t%s\n" "$d"; done
  for d in "${checkdepends[@]}" "${checkdepends_powerpc64le[@]}"; do printf "CHECKDEP\t%s\n" "$d"; done
) 2>/dev/null
