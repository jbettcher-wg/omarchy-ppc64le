#!/bin/bash
# gandalf.sh <pkgdir>... -- bq post-package guard: no instructions above the
# lane's ISA floor. Gandalf guards the bridge: every package bq builds is
# checked here, and code above the floor shall not pass into the pool.
# (Formerly isa-guard.sh; that name stays as a symlink.)
#
# The baseline lane builds for POWER8 (ISA 2.07) and the POWER9 lane for ISA
# 3.0. The compiler flags alone do not keep code inside those floors: highway's
# PPC10 tier (libjxl ran a POWER10 `pla` on a POWER9), Rust
# #[target_feature] tiers (firefox's jxl_simd), a build's own -mcpu, or a
# toolchain default (gcc's libgcc.a) have all put higher-ISA code into a
# package that was built with the right CFLAGS. This guard decodes every ELF
# object in the package and fails the build when any instruction above the
# floor is not one of the proven-harmless forms below and is not covered by the
# package's entry in tools/isa-allow.tsv.
#
# Method: objdump -M <floor> prints an encoding the floor cannot decode as
# `.long`, and -M power10 decodes it. So "above the floor" means .long under
# the floor's dialect but an instruction under power10. Keys are
# section:address, because relocatable objects (.o in .a archives,
# -ffunction-sections, kernel modules) start every section at 0.
#
# Harmless forms:
#   * jump-table data that objdump decodes as quad-precision instructions. The
#     fields are all ones, so it always comes out as v31 or cr7 operands,
#     e.g. `xsiexpqp v31,v31,v27` or `xststdcqp cr7,v31,127`. Real qp code uses
#     ordinary registers and is NOT excused.
#   * scv: glibc's system-call path, taken only when the kernel advertises it.
#   * darn, up to 4 per file: libstdc++'s random_device, reached only after
#     __builtin_cpu_supports("darn").
#   * Go binaries: internal/bytealg indexbodyp9 (index_ppc64x.s), entered only
#     after Index/IndexString test internal/cpu.PPC64.HasPOWER9. Only its
#     mnemonics are excused -- lxvb16x, mfvsrld and, since Go 1.27, two mtvsrws
#     in the 4-byte-needle path -- up to the block's 24 per file.
#   * libgcc's float128 IFUNC objects: _divkc3-hw.o, _mulkc3-hw.o,
#     _powikf2-hw.o, float128-hw.o and float128-p10.o. Every C++ program that
#     does IEEE128 long double maths links copies of them (254 above POWER8,
#     float128-p10.o's few above POWER9), and libgcc's IFUNC resolvers select
#     them only on HWCAP2 (tools-local/gcc-baseline-gate.sh: the soft-float path
#     runs on POWER8). An instruction is excused only if it lies inside a
#     verbatim copy of one of those objects' .text, taken from the libgcc.a of
#     the lane's own toolchain: every word must match except the words the
#     object's relocations patch, and the copy must sit whole inside the one
#     executable section. A copy with one word changed is not excused, and
#     nothing outside the copies is. The libgcc.a files are
#     <sysroot>/usr/lib/gcc/powerpc64le-unknown-linux-gnu/*/libgcc.a for the
#     sysroot ($SYSROOT, as bq passes it, else $BUILDROOT/sysroot), its slot
#     layers (<sysroot>.slotN) and $BUILDROOT/cleanroot/base, which is where a
#     build's gcc comes from, plus the one in the package dirs being checked:
#     gcc's own split packages (libstdc++, libgfortran, ...) link the libgcc.a
#     that same build made. ISA_GUARD_LIBGCC=<a>:<b> names them instead. The
#     matching runs only for a file that still has instructions above the
#     floor after the other rules, quad-precision ones among them (each of
#     the five objects has some above either floor), and in a static archive
#     only for members named as one of the five.
#
# Floor: ISA_GUARD_FLOOR=power8|power9 overrides; otherwise it comes from the
# lane's CFLAGS (-mcpu=power8|power9), read from $MAKEPKG_CONF (bq passes the
# calling run's own config) or else $BUILDROOT/makepkg.conf.
# Exit 0 = clean, 1 = finding (bq quarantines the package).
set -uo pipefail

here=$(cd "$(dirname "$0")" && pwd)
allow=${ISA_GUARD_ALLOW:-$here/isa-allow.tsv}
OBJDUMP=${OBJDUMP:-objdump}
command -v powerpc64le-unknown-linux-gnu-objdump >/dev/null 2>&1 &&
  OBJDUMP=${OBJDUMP_OVERRIDE:-powerpc64le-unknown-linux-gnu-objdump}

floor=${ISA_GUARD_FLOOR:-}
conf=${MAKEPKG_CONF:-${BUILDROOT:+$BUILDROOT/makepkg.conf}}
if [ -z "$floor" ] && [ -n "$conf" ] && [ -r "$conf" ]; then
  cflags=$(bash -c 'source "$1" >/dev/null 2>&1
                    for f in "$1".d/*.conf; do [ -r "$f" ] && source "$f" >/dev/null 2>&1; done
                    printf "%s" "$CFLAGS"' _ "$conf")
  case " $cflags " in
    *" -mcpu=power8 "*) floor=power8 ;;
    *" -mcpu=power9 "*) floor=power9 ;;
  esac
fi
case $floor in
  power8|power9) ;;
  *) echo "gandalf: cannot tell the lane's ISA floor (set ISA_GUARD_FLOOR)"; exit 1 ;;
esac
echo "gandalf: guarding the bridge ($floor floor)"

benign_re='^(xs[a-z]+qpo? (v31,v[0-9]+(,v[0-9]+)?|cr7,v[0-9]+,[0-9]+)|scv( |$))'

work=$(mktemp -d "${TMPDIR:-/var/tmp}/gandalf.XXXXXX")
trap 'chmod -R u+w "$work" 2>/dev/null; rm -rf "$work"' EXIT

# Print "<section:address> <mnemonic> <operands>" for every instruction above
# the floor in $1.
above() {
  "$OBJDUMP" -d --no-show-raw-insn -M "$floor" "$1" 2>/dev/null |
    awk '/^Disassembly of section/{s=$4} $2==".long"{print s":"$1}' > "$work/lo"
  [ -s "$work/lo" ] || return 0
  "$OBJDUMP" -d --no-show-raw-insn -M power10 "$1" 2>/dev/null |
    awk '/^Disassembly of section/{s=$4} {print s":"$1, $2, $3}' > "$work/hi"
  awk 'NR==FNR{a[$1]=1; next} ($1 in a) && $2!=".long"{print $1, $2, $3}' "$work/lo" "$work/hi"
}

is_elf() { [[ $(od -An -tx1 -N4 "$1" 2>/dev/null) == " 7f 45 4c 46" ]]; }

# The float128 matcher. "refs <out> <libgcc.a>..." keeps the five objects'
# .text and relocated words; "match <refs> <elf> <keys> <summary>" prints the
# keys that lie inside a verbatim copy of one of them.
f128_py() {
  python3 -I - "$@" <<'PY'
import mmap, os, pickle, struct, sys

NAMES = ("_divkc3-hw.o", "_mulkc3-hw.o", "_powikf2-hw.o", "float128-hw.o",
         "float128-p10.o")
SHT_RELA, SHT_NOBITS, SHT_REL, SHF_EXECINSTR = 4, 8, 9, 4
# Relocations whose field reaches into the next word: 64-bit data and the
# prefixed (34-bit) forms.
WIDE = {38, 43, 44, 45, 46, 51, 68, 73, 78, 117} | set(range(128, 152))
REL24, PCREL_OPT, NOP = 10, 123, b"\x00\x00\x00\x60"


def sections(b):
    if len(b) < 64 or b[:4] != b"\x7fELF" or b[4] != 2 or b[5] != 1:
        return None
    shoff, = struct.unpack_from("<Q", b, 0x28)
    shentsize, shnum, shstrndx = struct.unpack_from("<HHH", b, 0x3a)
    if not shoff or shentsize < 64 or shoff + 64 > len(b):
        return None
    if shnum == 0:
        shnum = struct.unpack_from("<Q", b, shoff + 0x20)[0]
    if shstrndx == 0xffff:
        shstrndx = struct.unpack_from("<I", b, shoff + 0x28)[0]
    if shoff + shnum * shentsize > len(b) or shstrndx >= shnum:
        return None
    secs = [list(struct.unpack_from("<IIQQQQII", b, shoff + i * shentsize))
            for i in range(shnum)]
    so = secs[shstrndx][4]
    for s in secs:
        e = b.find(b"\0", so + s[0])
        s[0] = bytes(b[so + s[0]:e]).decode("latin-1") if e >= 0 else ""
    return secs


def members(path):
    with open(path, "rb") as fh:
        d = fh.read()
    if not d.startswith(b"!<arch>\n"):
        return
    p, names = 8, b""
    while p + 60 <= len(d):
        h = d[p:p + 60]
        size = int(h[48:58])
        body = d[p + 60:p + 60 + size]
        name = h[:16].rstrip().decode("latin-1")
        if name == "//":
            names = body
        elif name not in ("/", "/SYM64/"):
            if name[:1] == "/" and name[1:].isdigit():
                i = int(name[1:])
                name = names[i:names.find(b"\n", i)].decode("latin-1")
            yield name.rstrip("/"), body
        p += 60 + size + (size & 1)


def ref(obj):
    secs = sections(obj)
    if not secs:
        return None
    ti = [i for i, s in enumerate(secs) if s[0] == ".text" and s[1] != SHT_NOBITS]
    if len(ti) != 1:
        return None
    ti = ti[0]
    text = bytes(obj[secs[ti][4]:secs[ti][4] + secs[ti][5]])
    if not text or len(text) % 4:
        return None
    mask = set()
    for s in secs:
        if s[1] not in (SHT_RELA, SHT_REL) or s[7] != ti:
            continue
        ent = 24 if s[1] == SHT_RELA else 16
        for j in range(s[5] // ent):
            off, info = struct.unpack_from("<QQ", obj, s[4] + ent * j)
            add = struct.unpack_from("<q", obj, s[4] + ent * j + 16)[0] if ent == 24 else 0
            typ, w = info & 0xffffffff, off & ~3
            mask.add(w)
            if typ in WIDE:
                mask.add(w + 4)
            if typ == PCREL_OPT:
                mask.add((off + add) & ~3)
            if typ == REL24 and text[w + 4:w + 8] == NOP:
                mask.add(w + 4)          # the TOC-restore slot the linker may fill
    mask = sorted(w for w in mask if 0 <= w < len(text))
    runs, a = [], None
    for w in range(0, len(text), 4):
        if w in mask:
            if a is not None:
                runs.append((a, w))
            a = None
        elif a is None:
            a = w
    if a is not None:
        runs.append((a, len(text)))
    return text, mask, runs


def build(out, archives):
    refs, seen, src = [], set(), {}
    for a in archives:
        try:
            for name, body in members(a):
                if name not in NAMES:
                    continue
                r = ref(body)
                if r is None:
                    continue
                key = (name, r[0], tuple(r[1]))
                src.setdefault(a, set()).add(name)
                if key not in seen:
                    seen.add(key)
                    refs.append((name,) + r)
        except (OSError, ValueError, struct.error):
            continue
    # One index over every object: unmasked word -> (ref, offset), and for the
    # relocated words, primary opcode -> (ref, offset).
    words, ops = {}, {}
    for ri, (name, text, mask, runs) in enumerate(refs):
        ms = set(mask)
        for w in range(0, len(text), 4):
            if w in ms:
                ops.setdefault(text[w + 3] >> 2, []).append((ri, w))
            else:
                words.setdefault(text[w:w + 4], []).append((ri, w))
    with open(out, "wb") as fh:
        pickle.dump((refs, words, ops), fh)
    have = sorted({r[0] for r in refs})
    print("%d object(s) [%s] from %s" % (len(refs), " ".join(have),
          " ".join(sorted(src)) or "nothing"))
    return 0 if refs else 1


def match(refsf, path, keysf, summf):
    with open(refsf, "rb") as fh:
        refs, words, ops = pickle.load(fh)
    keys = [l.split()[0] for l in open(keysf) if l.strip()]
    fh = open(path, "rb")
    if os.fstat(fh.fileno()).st_size == 0:
        return 0
    b = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    secs = sections(b) or []
    exe = {}
    for s in secs:
        if s[1] != SHT_NOBITS and s[2] & SHF_EXECINSTR and s[5]:
            exe.setdefault(s[0], []).append(s)
    flagged = []
    for k in keys:
        sec, addr = k[:-1].rsplit(":", 1)
        sec, addr = sec[:-1], int(addr, 16)
        for s in exe.get(sec, ()):
            if s[3] <= addr < s[3] + s[5]:
                flagged.append((s[4] + addr - s[3], k, s[4], s[4] + s[5]))
                break
    flagged.sort()
    copies, out, used = [], [], {}
    for off, k, lo, hi in flagged:
        hit = next((c for c in copies if c[0] <= off < c[1]), None)
        if hit is None:
            w = bytes(b[off:off + 4])
            for ri, p in words.get(w, []) + ops.get(w[3] >> 2, []):
                name, text, mask, runs = refs[ri]
                base = off - p
                if base < lo or base + len(text) > hi:
                    continue
                if all(b[base + x:base + y] == text[x:y] for x, y in runs):
                    hit = (base, base + len(text), name)
                    copies.append(hit)
                    break
        if hit:
            out.append(k)
            used[hit[2]] = used.get(hit[2], 0) + 1
    sys.stdout.write("".join(k + "\n" for k in out))
    with open(summf, "w") as fh:
        fh.write(" ".join("%s %d" % (n, used[n]) for n in sorted(used)))
    return 0


if sys.argv[1] == "refs":
    sys.exit(build(sys.argv[2], sys.argv[3:]))
sys.exit(match(*sys.argv[2:6]))
PY
}

# Build the float128 references once, on first need. Succeeds if there are any.
f128_refs() {
  [ -e "$work/f128.refs" ] && return 0
  [ -e "$work/f128.none" ] && return 1
  local libs=() d a sr=${SYSROOT:-${BUILDROOT:+$BUILDROOT/sysroot}}
  if [ -n "${ISA_GUARD_LIBGCC:-}" ]; then
    IFS=: read -r -a libs <<< "$ISA_GUARD_LIBGCC"
  else
    for d in ${sr:+"$sr" "$sr".slot*} ${BUILDROOT:+"$BUILDROOT/cleanroot/base"} "${pkgdirs[@]}"; do
      for a in "$d"/usr/lib/gcc/powerpc64le-unknown-linux-gnu/*/libgcc.a; do
        [ -f "$a" ] && libs+=("$a")
      done
    done
  fi
  if [ "${#libs[@]}" -gt 0 ] &&
     f128_py refs "$work/f128.refs" "${libs[@]}" > "$work/f128.src" 2>&1; then
    return 0
  fi
  [ "${#libs[@]}" -gt 0 ] || echo "no libgcc.a (SYSROOT/BUILDROOT unset?)" > "$work/f128.src"
  rm -f "$work/f128.refs"; : > "$work/f128.none"
  return 1
}

# Count after the per-file excuses, for "<key> <mnemonic> <operands>" lines in
# no harmless form: up to 4 darn, and in a Go binary up to 24 of bytealg's.
tally() {
  awk -v go="$2" '
    $2 == "darn" {d++; next}
    go && ($2 == "lxvb16x" || $2 == "mfvsrld" || $2 == "mtvsrws") {g++}
    {n++}
    END {if (d > 4) n += d - 4; if (g > 24) g = 24; print n - g + 0}' "$1"
}

# Non-harmless count for one ELF file ($2 names it in the report; $3 is the
# member name when it comes from a static archive).
scan_elf() {
  local f=$1 label=$2 member=${3:-} total go=0 ex
  above "$f" > "$work/ins"
  [ -s "$work/ins" ] || { echo 0; return; }
  cut -d' ' -f2- "$work/ins" >> "$work/all"
  awk -v re="$benign_re" '{s=$0; sub(/^[^ ]* /, "", s); if (s !~ re) print}' \
    "$work/ins" > "$work/nb"
  "$OBJDUMP" -h "$f" 2>/dev/null | grep -q '\.go\.buildinfo' && go=1
  total=$(tally "$work/nb" "$go")
  # Every one of the five objects carries quad-precision instructions above
  # either floor, so a file whose remainder has none holds no copy of them.
  # In a static archive only the five objects themselves can be one (libm.a's
  # own float128 variants would otherwise cost a match each).
  if [ "$total" -gt 0 ] && awk '$2 ~ /qp/ {q=1; exit} END {exit !q}' "$work/nb" &&
     case " $member " in
       "  "|*" _divkc3-hw.o "*|*" _mulkc3-hw.o "*|*" _powikf2-hw.o "*|*" float128-hw.o "*|*" float128-p10.o "*) true ;;
       *) false ;;
     esac &&
     f128_refs &&
     f128_py match "$work/f128.refs" "$f" "$work/nb" "$work/f128.sum" > "$work/exk" &&
     [ -s "$work/exk" ]; then
    ex=$(wc -l < "$work/exk")
    awk 'NR==FNR{x[$1]=1; next} !($1 in x)' "$work/exk" "$work/nb" > "$work/nb2"
    mv "$work/nb2" "$work/nb"
    total=$(tally "$work/nb" "$go")
    echo "$ex $label ($(cat "$work/f128.sum"))" >> "$work/excused"
  fi
  cut -d' ' -f2- "$work/nb" | grep -vE '^darn( |$)' >> "$work/bad"
  echo "$total"
}

status=0
f128_said=
pkgdirs=("$@")
for pkgdir in "$@"; do
  [ -d "$pkgdir" ] || continue
  pkg=$(basename "$pkgdir")
  : > "$work/bad"; : > "$work/all"; : > "$work/files"; : > "$work/excused"
  n=0
  while IFS= read -r -d '' f; do
    rel=${f#"$pkgdir"/}
    if is_elf "$f"; then
      c=$(scan_elf "$f" "$rel")
      [ "$c" -gt 0 ] && echo "$c $rel" >> "$work/files"
      n=$((n + c))
    elif [[ $f == *.a ]]; then
      rm -rf "$work/ar"; mkdir "$work/ar"
      (cd "$work/ar" && ar x "$f" 2>/dev/null)
      ac=0
      for o in "$work"/ar/*; do
        [ -f "$o" ] && is_elf "$o" || continue
        c=$(scan_elf "$o" "$rel(${o##*/})" "${o##*/}"); ac=$((ac + c))
      done
      [ "$ac" -gt 0 ] && echo "$ac $rel" >> "$work/files"
      n=$((n + ac))
    fi
  done < <(find "$pkgdir" -type f -size +64c -print0)

  if [ -z "$f128_said" ] && [ -s "$work/f128.src" ]; then
    echo "gandalf: libgcc float128 rule: $(head -1 "$work/f128.src")"
    f128_said=1
  fi
  if [ -s "$work/excused" ]; then
    echo "gandalf: $pkg: excused as verbatim libgcc float128 IFUNC objects:"
    sed 's/^/    /' "$work/excused"
  fi

  allowed=$(awk -F'\t' -v p="$pkg" -v l="$floor" \
    '$1==p && ($2==l || $2=="*") {print $3; exit}' "$allow" 2>/dev/null)
  allowed=${allowed:-0}

  if [ "$n" -le "$allowed" ]; then
    if [ "$n" -gt 0 ]; then
      echo "gandalf: ok $pkg ($floor floor): $n allowed by isa-allow.tsv (max $allowed); it may pass"
    else
      echo "gandalf: clean $pkg ($floor floor); it may pass"
    fi
    continue
  fi

  status=1
  echo "gandalf: FAIL $pkg ($floor floor): $n instruction(s) above the floor, allowance $allowed. You shall not pass."
  echo "  by file:"
  sort -rn "$work/files" | head -10 | sed 's/^/    /'
  echo "  by mnemonic:"
  awk '{print $1}' "$work/bad" | sort | uniq -c | sort -rn | head -10 | sed 's/^/    /'
  src="$(dirname "$(dirname "$pkgdir")")/src"
  if [ -d "$src" ]; then
    hints=$(grep -rIlE -e '-mcpu=power(9|10)|power(9|10)-vector|-mpower(9|10)' \
              -e 'pragma GCC target|__attribute__\(\(target\(' \
              -e 'target_feature\(enable *= *"power(9|10)' \
              -e 'HWY_PPC10|HWY_TARGET_STR_PPC' \
              "$src" 2>/dev/null | head -8)
    if [ -n "$hints" ]; then
      echo "  likely sources (pattern grep):"
      printf '%s\n' "$hints" | sed "s|^$src/|    |"
    fi
  fi
done
exit "$status"
