#!/usr/bin/env python3
"""Self-test for bq's package-level concurrency.

These are the invariants that make `bq build -j N` safe, checked without
building anything.  A build-level proof (same queue, serial vs parallel,
identical unpacked trees) is a separate exercise; this catches the scheduler
and slot-partitioning bugs that a build would only expose intermittently.

Every check here is negatable: run with --break <name> to introduce the exact
fault it exists to catch and confirm the check fails.  A check nobody has ever
seen fail is not evidence.

    tools/bq-selftest.py
    tools/bq-selftest.py --break ordering
    tools/bq-selftest.py --break budget
    tools/bq-selftest.py --break affinity
"""

import os
import sys
import time
import random
import shutil
import tarfile
import argparse
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bq  # noqa: E402


FAILURES = []


def check(name, cond, detail=""):
    print("  %-46s %s%s" % (name, "ok" if cond else "FAIL",
                            "  " + detail if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


class FakeArgs:
    def __init__(self, jobs, budget=0, make_jobs=0, affinity=True):
        self.jobs = jobs
        self.job_budget = budget
        self.make_jobs = make_jobs
        self.cpu_affinity = affinity
        self.min_free = 0.0
        self.min_mem = 0.0
        self.stop_on_fail = False


# ==========================================================================
# 1. schedule_blockers: the graph the scheduler actually waits on
# ==========================================================================

def test_blockers(broken):
    print("schedule_blockers")
    order = ["a", "b", "c", "d"]
    # d needs c and a; c needs a; b needs nothing.  Plus one forward edge
    # (a -> d), which is what a cut cycle leaves behind.
    deps = {"a": {"d"}, "b": set(), "c": {"a"}, "d": {"a", "c"}}
    bl = bq.schedule_blockers(order, deps, order)

    check("backward edges kept", bl["d"] == {"a", "c"}, repr(bl["d"]))
    check("independent package has no blockers", bl["b"] == set(), repr(bl["b"]))
    # The forward edge a->d is the cut of a cycle.  Honouring it would deadlock;
    # the serial run does not honour it either, because it builds a before d.
    check("forward edge (cut cycle) dropped", bl["a"] == set(), repr(bl["a"]))

    # Anything not in todo is already built and sitting in repo/.
    bl2 = bq.schedule_blockers(order, deps, ["c", "d"])
    check("blockers outside todo dropped", bl2["c"] == set(), repr(bl2["c"]))
    check("blockers inside todo kept", bl2["d"] == {"c"}, repr(bl2["d"]))

    # Acyclic by construction: a subset of a total order cannot cycle.
    seen, stack = set(), []

    def visit(n):
        if n in stack:
            return False
        if n in seen:
            return True
        stack.append(n)
        okk = all(visit(m) for m in bl.get(n, ()))
        stack.pop()
        seen.add(n)
        return okk
    check("blocker graph is acyclic", all(visit(n) for n in bl))


# ==========================================================================
# 2. the dispatch loop honours those blockers under real threads
# ==========================================================================

def test_ordering(broken):
    print("run_parallel ordering")
    # A queue with a spine (a -> c -> f) and independent packages around it.
    order = ["a", "b", "c", "d", "e", "f", "g", "h"]
    deps = {"a": set(), "b": set(), "c": {"a"}, "d": set(), "e": {"b"},
            "f": {"c", "e"}, "g": set(), "h": {"f"}}
    todo = list(order)

    running = set()
    finished = set()
    violations = []
    lock = threading.Lock()
    overlap = [0]

    def run_one(t, slot):
        with lock:
            # The invariant: nothing this package depends on may still be
            # unfinished when it starts.
            for d in deps[t]:
                if d not in finished:
                    violations.append("%s started before %s finished" % (t, d))
            running.add(t)
            overlap[0] = max(overlap[0], len(running))
        time.sleep(random.uniform(0.01, 0.05))
        with lock:
            running.discard(t)
            finished.add(t)
        return {"status": "ok", "seconds": 0.0}

    args = FakeArgs(jobs=4)
    if broken:
        # The fault this check exists to catch: dispatch on order position only,
        # ignoring the dependency edges.
        deps_used = {}
    else:
        deps_used = deps
    slots = [FakeSlot(i) for i in range(4)]
    counters = {"stop": False}
    bq.run_parallel(todo, order, deps_used, slots, bq.CpuPool(args), args,
                    run_one, counters)

    check("every package built", finished == set(order),
          "missing " + repr(set(order) - finished))
    check("no dependent started before its dependency finished",
          not violations, "; ".join(violations[:3]))
    # If nothing ever overlapped the scheduler is correct but useless.
    check("packages actually overlapped", overlap[0] > 1,
          "max concurrency %d" % overlap[0])


class FakeSlot:
    def __init__(self, i):
        self.idx = i
        self.make_jobs = 4
        self.cpus = None

    def label(self):
        return "slot%d" % self.idx


# ==========================================================================
# 3. MAKEFLAGS is divided, not duplicated
# ==========================================================================

def test_budget(broken, tmp):
    print("job budget")
    try:
        avail = len(os.sched_getaffinity(0))
    except AttributeError:
        avail = os.cpu_count() or 1

    for n in (1, 2, 4, 7):
        args = FakeArgs(jobs=n)
        pool = bq.CpuPool(args)
        got = []
        for _ in range(n):
            cpus = pool.take(n - len(got))
            if broken:
                # The fault: every job takes the whole budget, so N jobs run at
                # N x the machine's worth of compilers.
                cpus = list(pool.all)
            got.append(pool.jobs_for(cpus))
        total = sum(got)
        check("jobs=%d: total -j (%d) within budget (%d)" % (n, total, avail),
              total <= avail + 2 * n,   # slack for the max(2,...) floor
              "jobs %s" % got)

    # ...and it has to be a knob, not a constant.
    p = bq.CpuPool(FakeArgs(jobs=4, make_jobs=9))
    check("--make-jobs overrides the split",
          [p.jobs_for(p.take(4)) for _ in range(4)] == [9, 9, 9, 9])
    p = bq.CpuPool(FakeArgs(jobs=4, budget=40))
    check("--job-budget divides",
          [p.jobs_for(p.take(4 - i)) for i in range(4)] == [10, 10, 10, 10])


# ==========================================================================
# 4. CPU allocation: disjoint, covering, and returned when a job ends
# ==========================================================================

def test_affinity(broken, tmp):
    print("cpu pool")
    try:
        avail = sorted(os.sched_getaffinity(0))
    except AttributeError:
        avail = list(range(os.cpu_count() or 1))

    pool = bq.CpuPool(FakeArgs(jobs=4))
    got = [pool.take(4 - i) for i in range(4)]
    if broken:
        # The fault: every job gets every CPU, so ninja, cargo and GCC's LTO
        # partitioner -- which size themselves from sched_getaffinity(), not
        # MAKEFLAGS -- each take the whole box regardless of the -j split.
        got = [list(avail) for _ in got]

    seen = [c for g in got for c in g]
    check("cpu sets are disjoint", len(seen) == len(set(seen)),
          "%d assignments, %d distinct" % (len(seen), len(set(seen))))
    check("cpu sets cover the machine", set(seen) == set(avail),
          "%d of %d" % (len(set(seen)), len(avail)))

    # The point of allocating at dispatch instead of partitioning up front: the
    # last package standing must get the machine, not a quarter of it.
    pool = bq.CpuPool(FakeArgs(jobs=4))
    a, b, c = pool.take(4), pool.take(3), pool.take(2)
    for x in (a, b, c):
        pool.give(x)
    last = pool.take(1)
    check("the last package standing gets every cpu",
          sorted(last) == avail, "%d of %d" % (len(last), len(avail)))
    check("...and the -j that goes with it",
          pool.jobs_for(last) == len(avail), str(pool.jobs_for(last)))

    check("--no-cpu-affinity leaves jobs unpinned",
          bq.CpuPool(FakeArgs(4, affinity=False)).take(4) is None)
    check("serial runs are never pinned",
          bq.CpuPool(FakeArgs(1)).take(1) is None)

    check("cpuspec compresses ranges",
          bq.cpuspec([0, 1, 2, 3, 7, 9, 10]) == "0-3,7,9-10",
          bq.cpuspec([0, 1, 2, 3, 7, 9, 10]))


# ==========================================================================
# 5. slot isolation: serial keeps one sysroot, parallel gets a layer each
# ==========================================================================

def test_slots(broken, tmp):
    print("sysroot layering")
    base = os.path.join(tmp, "sysroot")
    os.makedirs(base, exist_ok=True)

    s1 = bq.make_slots(FakeArgs(1), base)[0]
    check("serial gets exactly one slot", len(bq.make_slots(FakeArgs(1), base)) == 1)
    check("serial uses the base sysroot unchanged",
          s1.layers == [base] and s1.layer == base, repr(s1.layers))

    slots = bq.make_slots(FakeArgs(3), base)
    check("each parallel slot writes only its own layer",
          len({s.layer for s in slots}) == 3
          and all(s.layer != base for s in slots),
          repr([s.layer for s in slots]))
    check("every slot reads the shared base underneath",
          all(s.layers[0] == base and s.layers[-1] == s.layer for s in slots))
    check("slots do not share a makepkg.conf",
          len({s.conf for s in slots}) == 3)

    # bwrap stacking order: live /usr at the bottom, base next, slot on top.
    # Getting this backwards silently shadows a staged package with the system
    # copy, which is the opposite of the point of a sysroot.
    for lay in slots[0].layers:
        os.makedirs(os.path.join(lay, "usr"), exist_ok=True)
    pre = bq.bwrap_prefix(slots[0].layers)
    srcs = [pre[i + 1] for i, a in enumerate(pre) if a == "--overlay-src"]
    check("overlay order is /usr, base, slot",
          srcs == ["/usr", os.path.join(base, "usr"),
                   os.path.join(slots[0].layer, "usr")], repr(srcs))


# ==========================================================================
# 6. the private /tmp
# ==========================================================================

def test_tmp(broken, tmp):
    print("private /tmp")
    import subprocess
    import types
    # Not the self-test's own directory, which is under /tmp: a build whose
    # buildroot is there must fall back to TMPDIR (checked below).
    br = tempfile.mkdtemp(prefix="bq-selftest-", dir="/var/tmp")
    saved = bq.BUILDROOT
    bq.BUILDROOT = br
    args = types.SimpleNamespace(pkgdest=None, sysroot=os.path.join(br, "sysroot"),
                                 ccache_dir=None)
    old = {k: os.environ.get(k) for k in ("TMPDIR", "TMP")}
    os.environ["TMPDIR"] = os.environ["TMP"] = os.path.join(br, "tmp")
    try:
        d1, d2 = bq.new_private_tmp("a", args), bq.new_private_tmp("a", args)
        check("each build gets its own directory", d1 and d2 and d1 != d2,
              "%r %r" % (d1, d2))
        check("it is on the buildroot's disk, not in /tmp",
              bool(d1) and d1.startswith(br + "/"), repr(d1))
        os.makedirs(args.sysroot, exist_ok=True)
        pre = bq.bwrap_prefix(args.sysroot, None if broken else d1)
        env = bq.build_env(args.sysroot, True, True)
        check("no variable names the host's path",
              not [k for k in ("TMPDIR", "TMP", "TEMP", "TEMPDIR") if k in env])
        out = subprocess.run(pre + ["sh", "-c",
                                    "f=$(mktemp) && echo \"$f\" && echo hi > \"$f\""],
                             capture_output=True, text=True, env=env)
        name = out.stdout.strip()
        check("the build sees /tmp", name.startswith("/tmp/"),
              out.stdout + out.stderr)
        check("and writes land in its own directory",
              os.path.isfile(os.path.join(d1, os.path.basename(name or "x"))),
              out.stderr)
        if name.startswith("/tmp/") and os.path.isfile(name):
            os.unlink(name)         # only when --break put it in the host's /tmp
        check("without one, TMPDIR is still the buildroot's",
              bq.build_env(args.sysroot, True)["TMPDIR"] == os.path.join(br, "tmp"))
        bq.BUILDROOT = tmp
        check("a buildroot under /tmp is not hidden by it",
              bq.new_private_tmp("a", args) is None)
    finally:
        bq.BUILDROOT = saved
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        shutil.rmtree(br, ignore_errors=True)


def test_locale(broken, tmp):
    """ccache hashes LC_CTYPE and LC_MESSAGES even when LC_ALL is set, so a
    build's locale variables must not depend on how bq was started."""
    print("locale")
    names = ("LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "LC_TIME")
    old = {k: os.environ.get(k) for k in names}

    def locale_of(**caller):
        for k in names:
            os.environ.pop(k, None)
        os.environ.update(caller)
        e = bq.build_env(os.path.join(tmp, "sysroot"), True)
        if broken:              # what build_env() used to do
            e.update({k: v for k, v in caller.items()
                      if k not in ("LANG", "LC_ALL")})
        return {k: v for k, v in e.items()
                if k.startswith(("LANG", "LC_"))}

    try:
        desktop = locale_of(LANG="en_US.UTF-8")
        coerced = locale_of(LC_CTYPE="C.UTF-8")        # Python, PEP 538
        mixed = locale_of(LANG="de_DE.UTF-8", LANGUAGE="de", LC_TIME="de_DE.UTF-8",
                          LC_MESSAGES="de_DE.UTF-8")
        check("a build started without a locale gets the same one",
              desktop == coerced, "%r %r" % (desktop, coerced))
        check("and so does one with other locale variables set",
              desktop == mixed, "%r %r" % (desktop, mixed))
        check("which is C.UTF-8 and nothing else",
              desktop == {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}, repr(desktop))
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


# ==========================================================================
# 7. prune_unowned: leftovers go, everything a package owns stays
# ==========================================================================

def test_prune(broken, tmp):
    print("leftover files")
    root = os.path.join(tmp, "prune")
    st = os.path.join(root, ".bq-staged")
    os.makedirs(st)

    def put(rel):
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").close()

    def rec(name, *lines):
        with open(os.path.join(st, name + ".files"), "w") as fh:
            fh.write("".join(l + "\n" for l in lines))
        with open(os.path.join(st, name + ".pkg"), "w") as fh:
            fh.write(name + "-1-1-any.pkg.tar.zst\n")

    unit = "usr/lib/system\\x2dcryptsetup.slice"           # one backslash
    accent = "usr/share/caf\u00e9"
    keep = ["usr/bin/a", unit, accent, "usr/lib/liba.so", "usr/share/shared",
            "var/lib/texmf/fmt", "usr/bin/gcc-4.1"]
    gone = ["usr/include/old/ctype.h", "usr/include/old/deep/er/x.h",
            "opt/old/file", "etc/old.conf", "usr/share/was-c", "usr/share/emptied/x"]
    for f in keep + gone:
        put(f)
    os.symlink("lib", os.path.join(root, "usr/lib64"))
    os.symlink("nowhere", os.path.join(root, "usr/lib/dangling.so"))
    os.makedirs(os.path.join(root, "usr/share/empty-owned"))
    put("usr/share/empty-owned/leftover")
    rec("a", "usr/", "usr/bin/", "usr/bin/a", "usr/lib64", "usr/share/empty-owned/",
        unit.replace("\\", "\\\\"), "usr/share/caf\\303\\251",
        "usr/share/shared", "usr/lib64/liba.so")
    rec("gcc-4.1", "usr/bin/gcc-4.1")
    rec("c", "usr/share/was-c", "usr/share/shared")       # left the pool
    names = {"a", "gcc-4.1"} | ({"c"} if broken else set())
    files, recs = bq.prune_unowned(root, names)

    def there(rel):
        return os.path.lexists(os.path.join(root, rel))

    check("leftovers are removed", not [f for f in gone if there(f)],
          repr([f for f in gone if there(f)]))
    check("a dangling leftover link is removed", not there("usr/lib/dangling.so"))
    check("every owned file stays, escaped names and links included",
          not [f for f in keep + ["usr/lib64"] if not there(f)],
          repr([f for f in keep + ["usr/lib64"] if not there(f)]))
    check("emptied directories go, nested ones too",
          not there("usr/include/old") and not there("usr/share/emptied"))
    check("a directory a package lists stays", there("usr/share/empty-owned")
          and not there("usr/share/empty-owned/leftover"))
    check("records of packages that left the pool go",
          recs == 1 and not os.path.exists(os.path.join(st, "c.files"))
          and os.path.exists(os.path.join(st, "gcc-4.1.files")),
          "%d %r" % (recs, sorted(os.listdir(st))))
    check("a second run finds nothing", bq.prune_unowned(root, names) == (0, 0))
    check("no records means nothing is touched",
          bq.prune_unowned(os.path.join(tmp, "nothing"), {"a"}) == (0, 0))


# ==========================================================================
# 8. clean roots: the database pacman reads, and the pool it must not touch
# ==========================================================================

def test_cleanroot(broken, tmp):
    print("clean roots")
    import subprocess
    import cleanroot
    pool = os.path.join(tmp, "pool")
    os.makedirs(pool)

    def pkg(name, ver, date="1", extra=""):
        d = tempfile.mkdtemp(dir=tmp)
        with open(os.path.join(d, ".PKGINFO"), "w") as fh:
            fh.write("pkgname = %s\npkgbase = %s\npkgver = %s\npkgdesc = t\n"
                     "builddate = %s\nsize = 1\narch = any\n%s"
                     % (name, name, ver, date, extra))
        f = os.path.join(pool, "%s-%s-any.pkg.tar.zst" % (name, ver))
        subprocess.run(["bsdtar", "--zstd", "-cf", f, "-C", d, ".PKGINFO"],
                       check=True)
        return f

    pkg("foo", "1.9-1")
    new = pkg("foo", "1.10-1", extra="depend = bar>=2\nprovides = libfoo.so=1-64\n")
    pkg("foo-4", "1:51.0-1")        # the sibling a NAME-[0-9]* glob would take
    pkg("bar", "2-1")
    cr = cleanroot.CleanRoots(os.path.join(tmp, "cr"), [("bq-test", pool)])
    cr._write_conf()
    cr.refresh()
    db = os.path.join(tmp, "dbpath")
    os.makedirs(os.path.join(db, "sync"))
    os.makedirs(os.path.join(db, "local"))
    shutil.copy(os.path.join(cr.sync, "bq-test.db"), os.path.join(db, "sync"))
    for n, _ in cleanroot.ARCHPOWER:    # empty: pacman wants every database
        tarfile.open(os.path.join(db, "sync", n + ".db"), "w").close()

    def pacman(*a):
        return subprocess.run(["pacman", "--config", cr.conf, "--root", tmp,
                               "--dbpath", db] + list(a), capture_output=True,
                              text=True, env={**os.environ, "LC_ALL": "C"}).stdout

    have = sorted(pacman("-Sl", "bq-test").split("\n"))[1:]
    check("pacman reads the database and gets the newest of each name",
          have == ["bq-test bar 2-1", "bq-test foo 1.10-1",
                   "bq-test foo-4 1:51.0-1"], repr(have))
    need = sorted(pacman("-Sp", "--print-format", "%n", "libfoo.so").split())
    check("it resolves provides and versioned depends", need == ["bar", "foo"],
          repr(need))
    farm = cr._farm("bq-test")
    if broken:                      # give pacman the pool itself as its cache
        farm = pool
    links = [f for f in os.listdir(farm) if f.startswith("foo-1.10")]
    os.unlink(os.path.join(farm, links[0]))   # what --noconfirm does on a bad sum
    check("deleting a cached package leaves the pool's file alone",
          os.path.exists(new))
    if not broken:
        cr.refresh()
        check("the link comes back", os.path.exists(os.path.join(farm, links[0])))
        check("the pool is never a cache directory",
              ("CacheDir = %s/" % pool) not in open(cr.conf).read())

        # The same version rebuilt: pacman alone would keep the old copy.
        d = os.path.join(tmp, "root/var/lib/pacman/local/foo-1.10-1")
        os.makedirs(d)
        with open(os.path.join(d, "desc"), "w") as fh:
            fh.write("%NAME%\nfoo\n\n%VERSION%\n1.10-1\n\n%BUILDDATE%\n1\n")
        root = os.path.join(tmp, "root")
        check("an unchanged package is not reinstalled", cr._rebuilt(root) == [])
        pkg("foo", "1.10-1", date="2")
        cr.refresh()
        check("a same-version rebuild is reinstalled", cr._rebuilt(root) == ["foo"])
        try:
            cr._remove(os.path.join(tmp, "elsewhere"))
            refused = False
        except cleanroot.Error:
            refused = True
        check("only its own roots can be removed", refused)

    omarchy = os.path.join(tmp, "om")
    check("the POWER9 lane also sees the baseline pool",
          [n for n, _ in cleanroot.lane_pools(os.path.join(omarchy, "repo"),
                                              omarchy)]
          == ["bq-power9", "bq-baseline"])
    check("the baseline lane does not see the POWER9 pool",
          [p for _, p in cleanroot.lane_pools(
              os.path.join(omarchy, "repo-ppc64le"), omarchy)]
          == [os.path.join(omarchy, "repo-ppc64le")])
    env = cleanroot.Root.env({"LD_PRELOAD": "x", "DISPLAY": ":0", "PATH": "/x",
                              "JAVA_HOME": "/j", "_power8": "1", "HOME": "/h"})
    check("the host's session and tools stay out, recipe switches stay in",
          not {"LD_PRELOAD", "DISPLAY", "JAVA_HOME"} & set(env)
          and env["PATH"].split(":")[-1] == "/usr/bin"
          and env["_power8"] == "1" and env["HOME"] == "/h", repr(env))


def test_makepkg_conf(broken, tmp):
    print("compiler flags in a clean root")
    d = os.path.join(tmp, "etc")
    os.makedirs(os.path.join(d, "makepkg.conf.d"))
    with open(os.path.join(d, "makepkg.conf"), "w") as fh:
        fh.write('CFLAGS="-mcpu=power9"\n')
    with open(os.path.join(d, "makepkg.conf.d", "rust.conf"), "w") as fh:
        fh.write('RUSTFLAGS="-C target-cpu=pwr9"\n')
    saved, sroot = bq.SYSTEM_MAKEPKG_CONF, bq.BUILDROOT
    bq.SYSTEM_MAKEPKG_CONF = os.path.join(d, "makepkg.conf")
    bq.BUILDROOT = os.path.join(tmp, "br")
    try:
        if not broken:
            bq.visible_makepkg_conf()
        conf = bq.SYSTEM_MAKEPKG_CONF
        check("the settings move to where a clean root can read them",
              conf.startswith(bq.BUILDROOT + "/"), conf)
        check("the drop-ins move too",
              os.path.isfile(conf + ".d/rust.conf")
              and conf != os.path.join(d, "makepkg.conf"))
        with open(conf) as fh:
            check("and the flags are the same", "-mcpu=power9" in fh.read())
    finally:
        bq.SYSTEM_MAKEPKG_CONF, bq.BUILDROOT = saved, sroot


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--break", dest="brk", default="",
                    help="introduce the fault a check exists to catch, and "
                         "confirm the check fails: ordering|budget|affinity|"
                         "tmp|locale|prune|cleanroot|makepkgconf")
    a = ap.parse_args()

    tmp = tempfile.mkdtemp(prefix="bq-selftest-")
    bq.BUILDROOT = tmp          # admission control statvfs()es this
    random.seed(1)

    test_blockers(a.brk == "blockers")
    test_ordering(a.brk == "ordering")
    test_budget(a.brk == "budget", tmp)
    test_affinity(a.brk == "affinity", tmp)
    test_slots(a.brk == "slots", tmp)
    test_tmp(a.brk == "tmp", tmp)
    test_locale(a.brk == "locale", tmp)
    test_prune(a.brk == "prune", tmp)
    test_cleanroot(a.brk == "cleanroot", tmp)
    test_makepkg_conf(a.brk == "makepkgconf", tmp)

    print()
    if FAILURES:
        print("FAILED: " + ", ".join(FAILURES))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
