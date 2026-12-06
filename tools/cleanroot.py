#!/usr/bin/env python3
"""cleanroot.py -- a clean root for each build, like Arch's build chroots.

bq's shared sysroot stacks almost every package in the pool over this machine's
own /usr, and runs none of their install scripts. So a build sees far more than
its recipe asks for. xorg-server linked libbsd, and ghostscript linked
Tesseract, because this workstation has them installed; Arch's builds have
neither. Limiting the pool packages would not have helped: the host's /usr is
the bottom layer of every build.

Here a build gets a root that pacman installed. It holds base-devel, the
recipe's depends, makedepends and checkdepends, and whatever those need, and
pacman has run their install scripts and hooks. Nothing of the host's /usr,
/etc or /opt is visible. No real root access is needed:

  base    a btrfs subvolume with base-devel, installed by pacman in a user
          namespace (as `pacstrap -N` does), and updated at the start of a run
  root    a snapshot of base for one build, with that recipe's dependencies
          installed on top. It is deleted when the build ends.

What pacman installs from, in order: the lane's own pool, for the POWER9 lane
the baseline pool too (its users have both), then Arch POWER. The pools'
databases are made here from the package files, so packages that are built but
not published yet, held ones included, are what a build gets.

The pools are protected from pacman. With --noconfirm it deletes a cached
package whose checksum is wrong. It never gets a pool as its cache, only a
directory of symlinks to the newest file of each package. The pools are also
mounted read-only while it runs, and the databases made here hold no checksums
that could go stale. Arch POWER's packages are checked against the sha256 in
its database, which comes over https; their signatures are not checked, the
same as sysroot-fetch.sh.
"""

import fcntl
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

ARCH = "powerpc64le"
ARCHPOWER = (("base-any", "https://repo.archlinuxpower.org/base/any"),
             ("base", "https://repo.archlinuxpower.org/base/" + ARCH))
# base-devel is what Arch's chroots start from. makepkg needs ccache inside the
# root when bq turns it on; nothing else is added.
BASE_PACKAGES = ("base-devel", "ccache")
PKG_RE = re.compile(r"(.+)-([^-]+-[^-]+)-([^-]+)\.pkg\.tar\.(zst|xz)$")
# .PKGINFO key -> sync database field
FIELDS = (("pkgname", "NAME"), ("pkgbase", "BASE"), ("pkgver", "VERSION"),
          ("pkgdesc", "DESC"), ("group", "GROUPS"), ("size", "ISIZE"),
          ("url", "URL"), ("license", "LICENSE"), ("arch", "ARCH"),
          ("builddate", "BUILDDATE"), ("packager", "PACKAGER"),
          ("replaces", "REPLACES"), ("conflict", "CONFLICTS"),
          ("provides", "PROVIDES"), ("depend", "DEPENDS"),
          ("optdepend", "OPTDEPENDS"))
BUILD_USER = "builduser"


class Error(Exception):
    """A root could not be made. `missing` names dependencies nothing
    supplies; it is empty when pacman failed for another reason."""

    def __init__(self, msg, missing=()):
        super().__init__(msg)
        self.missing = list(missing)


def _run(cmd, log=None, **kw):
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, errors="replace",
                       **kw)
    if log:
        with open(log, "a") as fh:
            fh.write("$ %s\n%s(exit %d)\n" % (" ".join(cmd), r.stdout, r.returncode))
    return r


def _pkginfo(path):
    r = subprocess.run(["bsdtar", "-xOqf", path, ".PKGINFO"],
                       capture_output=True, text=True, errors="replace")
    out = {}
    for line in r.stdout.splitlines():
        k, sep, v = line.partition(" = ")
        if sep and not k.startswith("#"):
            out.setdefault(k.strip(), []).append(v)
    if r.returncode or "pkgname" not in out or "pkgver" not in out:
        raise Error("cannot read .PKGINFO from " + path)
    return out


class CleanRoots:
    """One lane's clean roots, under <buildroot>/cleanroot."""

    def __init__(self, buildroot, pools):
        """`pools` is [(repo name, directory), ...], highest priority first."""
        self.top = os.path.join(os.path.realpath(buildroot), "cleanroot")
        self.pools = [(n, os.path.realpath(d)) for n, d in pools]
        self.sync = os.path.join(self.top, "sync")
        self.cache = os.path.join(self.top, "pkgcache")
        self.roots = os.path.join(self.top, "roots")
        self.base = os.path.join(self.top, "base")
        self.conf = os.path.join(self.top, "pacman.conf")
        self.lock = threading.RLock()
        for d in (self.sync, self.cache, self.roots):
            os.makedirs(d, exist_ok=True)

    # -- databases -------------------------------------------------------

    def _farm(self, name):
        return os.path.join(self.top, "farm", name)

    def _newest(self, d, cache):
        """{pkgname: filename}: the newest version of each package in `d`."""
        vers = cache.setdefault("vercmp", {})

        def newer(a, b):
            k = a + " " + b
            if k not in vers:
                vers[k] = int(subprocess.check_output(["vercmp", a, b]))
            return vers[k] > 0

        best = {}
        for f in sorted(os.listdir(d)):
            m = PKG_RE.match(f)
            if not m or "-debug-" in f:
                continue
            n, v = m[1], m[2]
            if n not in best or newer(v, best[n][0]):
                best[n] = (v, f)
        return {n: f for n, (_v, f) in best.items()}

    def refresh(self):
        """Write each pool's database and link farm from its package files.
        Cheap when little has changed: .PKGINFO contents are cached."""
        with self.lock, open(os.path.join(self.top, ".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            for name, d in self.pools:
                cpath = os.path.join(self.top, name + ".cache.json")
                try:
                    with open(cpath) as fh:
                        cache = json.load(fh)
                except (OSError, ValueError):
                    cache = {}
                info = cache.setdefault("pkginfo", {})
                newest = self._newest(d, cache)

                def entry(f):
                    s = os.stat(os.path.join(d, f))
                    key = [s.st_size, s.st_mtime_ns]
                    if f not in info or info[f][0] != key:
                        return f, [key, _pkginfo(os.path.join(d, f))]
                    return f, info[f]

                with ThreadPoolExecutor(16) as ex:
                    cur = dict(ex.map(entry, newest.values()))
                cache["pkginfo"] = cur
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w") as t:
                    for f, (key, pi) in sorted(cur.items()):
                        desc = "%%FILENAME%%\n%s\n\n%%CSIZE%%\n%d\n\n" % (f, key[0])
                        for k, field in FIELDS:
                            if pi.get(k):
                                desc += "%%%s%%\n%s\n\n" % (field, "\n".join(pi[k]))
                        data = desc.encode("utf-8", "replace")
                        ti = tarfile.TarInfo("%s-%s/desc" % (pi["pkgname"][0],
                                                             pi["pkgver"][0]))
                        ti.size = len(data)
                        t.addfile(ti, io.BytesIO(data))
                self._replace(os.path.join(self.sync, name + ".db"), buf.getvalue())
                self._replace(cpath, json.dumps(cache).encode())
                farm = self._farm(name)
                os.makedirs(farm, exist_ok=True)
                for f in os.listdir(farm):
                    if f not in cur:
                        os.unlink(os.path.join(farm, f))
                for f in cur:
                    p = os.path.join(farm, f)
                    if not os.path.lexists(p):
                        os.symlink(os.path.join(d, f), p)

    @staticmethod
    def _replace(path, data):
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)

    def _fetch_archpower(self):
        for name, url in ARCHPOWER:
            dst = os.path.join(self.sync, name + ".db")
            tmp = dst + ".part"
            r = _run(["curl", "-fsSL", "--retry", "3", "--max-time", "300",
                      "-o", tmp, "%s/%s.db" % (url, name)])
            if r.returncode == 0 and os.path.getsize(tmp) > 1000:
                os.replace(tmp, dst)
            elif not os.path.exists(dst):
                raise Error("cannot fetch Arch POWER's %s database: %s"
                            % (name, r.stdout.strip()))

    def _write_conf(self):
        lines = ["# written by tools/cleanroot.py", "[options]",
                 "Architecture = " + ARCH, "ParallelDownloads = 5",
                 "DisableSandbox", "NoProgressBar",
                 # Arch POWER's server can stall for longer than pacman's 10 s.
                 "DisableDownloadTimeout",
                 "SigLevel = Never", "LocalFileSigLevel = Never",
                 # First: the only one pacman writes to or downloads into.
                 "CacheDir = %s/" % self.cache]
        lines += ["CacheDir = %s/" % self._farm(n) for n, _d in self.pools]
        for n, _d in self.pools:
            lines += ["", "[%s]" % n, "Server = file://" + self._farm(n)]
        for n, url in ARCHPOWER:
            lines += ["", "[%s]" % n, "Server = " + url]
        self._replace(self.conf, ("\n".join(lines) + "\n").encode())

    # -- pacman in a user namespace ----------------------------------------

    # $1 is the root, $2 the number of pool directories, then those
    # directories, then pacman's arguments. The mounts are the ones pacstrap -N
    # makes; they, and everything running in the pid namespace, end with it.
    _NS = r'''
set -e
root=$1; n=$2; shift 2
while [ "$n" -gt 0 ]; do
  mount --bind "$1" "$1"; mount -o remount,bind,ro "$1"
  shift; n=$((n-1))
done
mkdir -p "$root"/{dev,proc,sys,run,tmp,var/lib/pacman/sync}
mount --bind "$root" "$root"
mount -t proc proc "$root/proc" -o nosuid,noexec,nodev
mount --rbind /sys "$root/sys"
mount -t tmpfs dev "$root/dev" -o mode=0755,nosuid
for d in full null random tty urandom zero; do
  : > "$root/dev/$d"; mount --bind "/dev/$d" "$root/dev/$d"
done
ln -s /proc/self/fd "$root/dev/fd"
ln -s /proc/self/fd/0 "$root/dev/stdin"
ln -s /proc/self/fd/1 "$root/dev/stdout"
ln -s /proc/self/fd/2 "$root/dev/stderr"
mkdir "$root/dev/shm"
mount -t tmpfs run "$root/run" -o nosuid,nodev,mode=0755
mount -t tmpfs tmp "$root/tmp" -o mode=1777,nosuid,nodev
exec env -i PATH=/usr/bin LANG=C.UTF-8 TZ=UTC HOME=/root "$@"
'''

    def _ns(self, root, cmd, log=None):
        dirs = [d for _n, d in self.pools]
        return _run(["unshare", "--fork", "--pid", "--kill-child", "--mount",
                     "--map-auto", "--map-root-user", "--setuid", "0",
                     "--setgid", "0", "bash", "-c", self._NS, "cleanroot",
                     root, str(len(dirs))] + dirs + cmd, log)

    def _pacman(self, root, args, log=None):
        """Run pacman on `root`. A failed download is tried twice more. It
        happens before pacman changes anything, so that is safe. Any other
        failure is not retried."""
        for wait in (5, 20, None):
            r = self._ns(root, ["pacman", "--config", self.conf, "--root", root,
                                "--dbpath", os.path.join(root, "var/lib/pacman"),
                                "--logfile",
                                os.path.join(root, "var/log/pacman.log"),
                                "--noconfirm"] + list(args), log)
            if (r.returncode == 0 or wait is None
                    or "failed to commit transaction (download library error)"
                    not in r.stdout):
                return r
            time.sleep(wait)

    def _download(self, root, args, log=None):
        """Fetch what `pacman -S<args>` on `root` would install into the shared
        cache, one root at a time. Roots made at once (bq -jN --clean-root)
        otherwise download the same package together, and the second rename
        of <pkg>.part fails because the first already moved it: "could not
        rename .../pkgcache/ruby-debug-3.4.10-1-powerpc64le.pkg.tar.zst.part
        ... (No such file or directory)", all three WebKit 2.54.4 roots at -j3,
        2026-12-06. The installs that follow only read the cache, so they
        still run in parallel."""
        with self.lock, open(os.path.join(self.cache, ".download.lock"),
                             "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            return self._pacman(root, args[:1] + ["-w"] + args[1:], log)

    def _put_dbs(self, root):
        dst = os.path.join(root, "var/lib/pacman/sync")
        os.makedirs(dst, exist_ok=True)
        for n in [n for n, _ in self.pools] + [n for n, _ in ARCHPOWER]:
            shutil.copyfile(os.path.join(self.sync, n + ".db"),
                            os.path.join(dst, n + ".db"))

    def _rebuilt(self, root):
        """Installed packages whose pool file was rebuilt at the same version,
        which pacman would otherwise leave alone."""
        avail = {}
        for n, _d in self.pools:
            with open(os.path.join(self.top, n + ".cache.json")) as fh:
                for _key, pi in json.load(fh)["pkginfo"].values():
                    avail.setdefault(pi["pkgname"][0],
                                     (pi["pkgver"][0], pi["builddate"][0]))
        out = []
        local = os.path.join(root, "var/lib/pacman/local")
        for d in os.listdir(local):
            try:
                with open(os.path.join(local, d, "desc"), errors="replace") as fh:
                    L = fh.read().split("\n")
            except OSError:
                continue
            g = lambda k: L[L.index(k) + 1] if k in L else ""
            n, v, b = g("%NAME%"), g("%VERSION%"), g("%BUILDDATE%")
            if n in avail and avail[n][0] == v and avail[n][1] != b:
                out.append(n)
        return sorted(out)

    # -- the base and the per-build roots ----------------------------------

    def prepare(self, log):
        """Refresh the databases and the base root. Once, before any build."""
        self._write_conf()
        self._fetch_archpower()
        self.refresh()
        stamp = os.path.join(self.top, "base.ok")
        if not os.path.exists(stamp):
            if os.path.isdir(self.base):
                self._remove(self.base)
            r = _run(["btrfs", "subvolume", "create", self.base], log)
            if r.returncode:
                raise Error("cannot create %s: %s" % (self.base, r.stdout.strip()))
        self._put_dbs(self.base)
        r = self._pacman(self.base, ["-Su", "--needed"] + list(BASE_PACKAGES), log)
        again = self._rebuilt(self.base) if r.returncode == 0 else []
        if again:
            r = self._pacman(self.base, ["-S"] + again, log)
        if r.returncode:
            raise Error("pacman could not install or update the base root; see "
                        + str(log))
        self._locales(log)
        open(stamp, "w").close()

    # The locales Arch's chroots have: devtools' mkarchroot writes these two to
    # /etc/locale.gen and runs locale-gen (LANG stays C.UTF-8, as here). Some
    # builds need a real locale: gimp's gen-languages fails with "setlocale()
    # failed ... install at least en_US.UTF-8".
    LOCALES = "en_US.UTF-8 UTF-8\nde_DE.UTF-8 UTF-8\n"

    def _locales(self, log):
        """Generate LOCALES in the base. Every run, since a glibc update
        replaces the locale archive."""
        self._replace(os.path.join(self.base, "etc/locale.gen"), self.LOCALES.encode())
        r = self._ns(self.base, ["chroot", self.base, "/usr/bin/locale-gen"], log)
        if r.returncode:
            raise Error("locale-gen failed in the base root; see " + str(log))

    def make(self, pkgbase, deps, log, optional=()):
        """A new root with `deps` installed. Returns (Root, names left out).

        A name nothing supplies is left out if it is in `optional` and raises
        Error otherwise. Names keep their version constraints, so pacman picks
        the provider Arch's build would have (java-environment=17).
        """
        self.refresh()
        path = tempfile.mkdtemp(prefix=pkgbase + ".", dir=self.roots)
        os.rmdir(path)              # btrfs makes it
        r = _run(["btrfs", "subvolume", "snapshot", self.base, path], log)
        if r.returncode:
            raise Error("cannot snapshot %s: %s" % (self.base, r.stdout.strip()))
        root = Root(self, path)
        try:
            self._put_dbs(path)
            want, left = list(dict.fromkeys(deps)), []
            while want:
                r = _run(["pacman", "--config", self.conf, "--root", path,
                          "--dbpath", os.path.join(path, "var/lib/pacman"),
                          "-Sp", "--print-format", "%n"] + want)
                gone = re.findall(r"^error: target not found: (\S+)$", r.stdout, re.M)
                if r.returncode == 0 or not gone:
                    break
                left += gone
                want = [w for w in want if w not in gone]
            hard = [g for g in left
                    if re.split(r"[<>=]", g, maxsplit=1)[0] not in optional]
            if hard:
                raise Error("nothing supplies: " + " ".join(hard), hard)
            again = self._rebuilt(path)
            if again:
                r = self._download(path, ["-S"] + again, log)
                if r.returncode == 0:
                    r = self._pacman(path, ["-S"] + again, log)
                if r.returncode:
                    raise Error("pacman could not reinstall rebuilt packages")
            r = self._download(path, ["-Su", "--needed"] + want, log)
            if r.returncode == 0:
                r = self._pacman(path, ["-Su", "--needed", "--asdeps"] + want,
                                 log)
            if r.returncode:
                why = re.findall(r"^(?:error: .*|:: .*(?:conflict|requires).*)$",
                                 r.stdout, re.M)
                raise Error("pacman could not install the dependencies: "
                            + "; ".join(why[:4]))
            root.finish()
        except BaseException:
            root.remove()
            raise
        return root, left

    def _remove(self, path):
        """Delete one root. Package files can belong to ids only the user
        namespace maps, so that is where it happens; then the empty subvolume
        goes, which an ordinary user may remove."""
        if os.path.dirname(path) not in (self.roots, self.top):
            raise Error("refusing to remove " + path)
        _run(["unshare", "--map-auto", "--map-root-user", "--setuid", "0",
              "--setgid", "0", "find", path, "-xdev", "-mindepth", "1",
              "-delete"])
        try:
            os.rmdir(path)
        except OSError as e:
            sys.stderr.write("cleanroot: cannot remove %s: %s\n" % (path, e))


class Root:
    """One build's root."""

    def __init__(self, owner, path):
        self.owner, self.path = owner, path

    def _put(self, rel, data):
        p = os.path.join(self.path, rel)
        if os.path.islink(p) or os.path.exists(p):
            os.unlink(p)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(data)

    def finish(self):
        """What a build needs from outside: a user, DNS and mount points."""
        uid, gid = os.getuid(), os.getgid()
        for rel, line, key in (
                ("etc/passwd", "%s:x:%d:%d::%s:/bin/bash\n"
                 % (BUILD_USER, uid, gid, os.path.expanduser("~")), uid),
                ("etc/group", "%s:x:%d:\n" % (BUILD_USER, gid), gid)):
            p = os.path.join(self.path, rel)
            with open(p) as fh:
                old = fh.read()
            if not any(l.split(":")[2:3] == [str(key)] for l in old.splitlines()):
                self._put(rel, old + line)
        try:
            with open("/etc/resolv.conf") as fh:
                self._put("etc/resolv.conf", fh.read())
        except OSError:
            pass
        for d in ("home", "mnt", "var/tmp", "tmp", "run", "proc", "sys", "dev"):
            os.makedirs(os.path.join(self.path, d), exist_ok=True)

    def prefix(self, tmp=None):
        """The bwrap command that runs something inside the root. The root is
        read-only. /home, /mnt and /var/tmp are the host's: the recipes, the
        sources, the build tree and the compiler cache live there."""
        cmd = ["bwrap", "--ro-bind", self.path, "/",
               "--dev-bind", "/dev", "/dev", "--bind", "/proc", "/proc",
               "--ro-bind", "/sys", "/sys", "--tmpfs", "/run",
               "--bind", tmp or "/tmp", "/tmp"]
        for d in ("/var/tmp", "/home", "/mnt"):
            if os.path.isdir(d):
                cmd += ["--bind", d, d]
        return cmd

    @staticmethod
    def command(cmd):
        """`cmd` with /etc/profile read first, as Arch's login shell does: Java,
        perl, CUDA and ROCm add themselves to PATH there. The user's own shell
        files are not read."""
        return ["bash", "--noprofile", "--norc", "-c",
                '. /etc/profile; exec "$@"', "cleanroot"] + list(cmd)

    @staticmethod
    def env(e):
        """`e` without what points at the host's tools, session or sysroot."""
        out = {k: v for k, v in e.items()
               if k not in ("PKG_CONFIG_PATH", "CMAKE_PREFIX_PATH", "DISPLAY",
                            "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR",
                            "XDG_DATA_DIRS", "XDG_CONFIG_DIRS", "JAVA_HOME",
                            "GOROOT", "GOBIN", "PYTHONPATH", "PYTHONHOME",
                            "PERL5LIB", "NODE_PATH", "LD_LIBRARY_PATH",
                            "LD_PRELOAD", "SSH_AUTH_SOCK", "BASH_ENV", "ENV")}
        out.update(PATH="/usr/local/sbin:/usr/local/bin:/usr/bin",
                   USER=BUILD_USER, LOGNAME=BUILD_USER, SHELL="/bin/bash")
        return out

    def installed(self):
        """Sorted 'name version' lines: what the build could see."""
        r = _run(["pacman", "--config", self.owner.conf, "--root", self.path,
                  "--dbpath", os.path.join(self.path, "var/lib/pacman"), "-Q"])
        return sorted(r.stdout.split("\n"))[1:] if r.returncode == 0 else []

    def remove(self):
        self.owner._remove(self.path)


def lane_pools(repo, omarchy):
    """The pools a lane's builds install from, highest priority first."""
    main = os.path.join(omarchy, "repo")
    low = os.path.join(omarchy, "repo-ppc64le")
    if os.path.realpath(repo) == os.path.realpath(main):
        return [("bq-power9", main), ("bq-baseline", low)]
    return [("bq-pool", repo)]


if __name__ == "__main__":
    # cleanroot.py <buildroot> <repo> <dep>... : make a root, report, remove it.
    if len(sys.argv) < 3:
        sys.exit("usage: cleanroot.py <buildroot> <repo> [dep...]")
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cr = CleanRoots(sys.argv[1], lane_pools(sys.argv[2], here))
    lg = os.path.join(cr.top, "manual.log")
    t0 = time.time()
    cr.prepare(lg)
    print("base ready in %.0f s" % (time.time() - t0))
    t0 = time.time()
    rt, left_out = cr.make("manual", sys.argv[3:], lg)
    try:
        q = rt.installed()
        print("root ready in %.0f s: %d packages, left out: %s"
              % (time.time() - t0, len(q), left_out or "none"))
        sys.stdout.flush()
        subprocess.run(rt.prefix() + rt.command(
            ["bash", "-c", "id; gcc --version | head -1; ls /usr/lib | wc -l; "
                           "touch /usr/x 2>&1"]), env=rt.env(dict(os.environ)))
    finally:
        t0 = time.time()
        rt.remove()
        print("removed in %.0f s" % (time.time() - t0))
