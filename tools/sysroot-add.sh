#!/bin/bash
# Extract packages we have built ourselves into the local sysroot, so dependent
# builds find their headers, pkg-config files, cmake configs and libraries
# without needing root.
set -uo pipefail
WORK=${BQ_WORK:-/home/jbettcher/omarchy-work}
SYSROOT=${SYSROOT:-$WORK/sysroot}
# BQ_REPO lets a side build keep its own package pool; see tools/bq.py.
REPO=${BQ_REPO:-/home/jbettcher/Development/omarchy-ppc64le/repo}
mkdir -p "$SYSROOT"

here=$(dirname "$(readlink -f "$0")")

rc=0
staged=()
for name in "$@"; do
  f=$(ls -t "$REPO"/${name}-[0-9]*.pkg.tar.zst 2>/dev/null | grep -v -- '-debug-' | head -1)
  if [ -z "$f" ]; then echo "sysroot-add: no built package for $name"; rc=1; continue; fi
  # Staging a newer version over an older one must drop what the older one
  # installed, as pacman would: extracting over it left both behind, so
  # flit_core-3.12.0.dist-info sat beside 4.2.0 and every build asking for
  # flit_core>=4 failed. .bq-staged/<pkgname>.{pkg,files} record what was
  # staged. The identical package file already staged is skipped outright:
  # bq rehydrates the whole pool (~1800 packages) at the start of every run,
  # and listing plus re-extracting all of them overran its 900 s timeout.
  pn=$(bsdtar -xOqf "$f" .PKGINFO 2>/dev/null | sed -n 's/^pkgname = //p')
  st="$SYSROOT/.bq-staged"
  if [ -n "$pn" ] && [ -f "$st/$pn.files" ] && [ "$(cat "$st/$pn.pkg" 2>/dev/null)" = "${f##*/}" ]; then
    staged+=("$f")
    continue
  fi
  list=$(bsdtar -tf "$f" 2>/dev/null | grep -vE '^\.(PKGINFO|BUILDINFO|MTREE|INSTALL)$')
  if [ -n "$pn" ] && [ -f "$st/$pn.files" ]; then
    # files the previous version had and this one does not
    comm -23 <(grep -v '/$' "$st/$pn.files" | sort -u) <(printf '%s\n' "$list" | grep -v '/$' | sort -u) \
      | sed "s|^|$SYSROOT/|" | xargs -r -d '\n' rm -f --
  else
    # Staged before these records existed: remove other versions' Python
    # metadata and the files their RECORD lists. Anything shared with the new
    # version comes straight back with the extraction below.
    while IFS= read -r di; do
      [ -n "$di" ] || continue
      d=${di%/}; dname=${d##*/}; nv=${dname%.dist-info}; proj=${nv%-*}; sp=${d%/*}
      for old in "$SYSROOT/$sp/$proj"-*.dist-info; do
        [ -d "$old" ] && [ "${old##*/}" != "$dname" ] || continue
        if [ -f "$old/RECORD" ]; then
          cut -d, -f1 "$old/RECORD" | grep -vE '^$|^/|\.\.' | sed "s|^|$SYSROOT/$sp/|" | xargs -r -d '\n' rm -f --
        fi
        rm -rf -- "$old"
        echo "sysroot -= ${old##*/} (superseded by $dname)"
      done
    done < <(printf '%s\n' "$list" | grep -oE '^usr/lib/python3[^/]*/site-packages/[^/]+\.dist-info/' | sort -u)
  fi
  tar -I zstd -xf "$f" -C "$SYSROOT" \
    --exclude=.PKGINFO --exclude=.BUILDINFO --exclude=.MTREE --exclude=.INSTALL 2>/dev/null
  if [ -n "$pn" ]; then
    mkdir -p "$st"
    printf '%s\n' "$list" > "$st/$pn.files"
    printf '%s\n' "${f##*/}" > "$st/$pn.pkg"
  fi
  echo "sysroot += $(basename "$f")"
  staged+=("$f")
done

# The overlay merges directories, so a package staged over an older installed
# copy of itself still shows every host file the new version dropped (repo go
# 1.27.1 over host go 1.26.5 leaked 165 stale files into /usr/lib/go and broke
# every Go build). Mark the directories the package owns exclusively as
# overlay-opaque so the stale files stay hidden. SYSROOT_LOWER names the
# sysroot layers under this one (bq -j slots), which an opaque mark would hide
# too. See tools/sysroot-opaque.py and docs/build-queue.md.
if [ ${#staged[@]} -gt 0 ]; then
  lower=()
  IFS=: read -ra _lowers <<< "${SYSROOT_LOWER:-}"
  for l in "${_lowers[@]}"; do [ -n "$l" ] && lower+=(--lower "$l"); done
  python3 "$here/sysroot-opaque.py" --sysroot "$SYSROOT" "${lower[@]}" "${staged[@]}"
fi

# pkg-config files carry absolute /usr paths; repoint them into the sysroot.
"$here/sysroot-fixup.sh" "$SYSROOT"
exit $rc
