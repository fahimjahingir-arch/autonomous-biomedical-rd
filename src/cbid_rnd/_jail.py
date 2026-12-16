"""Jail launcher for model-written analysis scripts (runs INSIDE fresh user/mount/net/pid/ipc/uts namespaces).

Started by sandbox.run_sandboxed as:
    unshare --user --map-root-user --net --mount --pid --ipc --uts --fork --kill-child python3 -I -S _jail.py SPEC
It builds a minimal root filesystem on a tmpfs, pivots into it, detaches the host root, applies resource limits,
drops every capability and execs the scientific interpreter. Any failure exits 125 before the script runs
(fail closed). Visible inside the jail: /usr (read-only), the scientific venv at /venv (read-only), /work (the fresh run
directory, read-write), a small /tmp, /dev/{null,zero,random,urandom} and /proc of the jail's own pid namespace.
Not visible: /home, /mnt (Windows drives), /etc, /root, /run, /sys, the repository, credentials. No network
interfaces other than a down loopback.
Stdlib only; never imports the cbid_rnd package (it runs before any of it would be trusted)."""

import ctypes
import json
import os
import resource
import sys

MS_RDONLY, MS_NOSUID, MS_NODEV, MS_NOEXEC = 1, 2, 4, 8
MS_REMOUNT, MS_BIND, MS_REC, MS_PRIVATE = 32, 4096, 16384, 1 << 18
MS_NOATIME, MS_NODIRATIME, MS_RELATIME = 1024, 2048, 1 << 21
# statvfs flag -> mount flag. Inside a user namespace the kernel locks the flags a mount inherited from the host; a
# bind remount that omits one of them fails with EPERM, so they are carried over. This only ever adds restrictions.
_INHERITED = (
    (os.ST_RDONLY, MS_RDONLY),
    (os.ST_NOSUID, MS_NOSUID),
    (os.ST_NODEV, MS_NODEV),
    (os.ST_NOEXEC, MS_NOEXEC),
    (os.ST_NOATIME, MS_NOATIME),
    (os.ST_NODIRATIME, MS_NODIRATIME),
    (os.ST_RELATIME, MS_RELATIME),
)
MNT_DETACH = 2
SYS_PIVOT_ROOT = {"x86_64": 155, "aarch64": 41}.get(os.uname().machine)
libc = ctypes.CDLL(None, use_errno=True)


def die(msg: str) -> None:
    sys.stderr.write(f"JAIL_SETUP_FAILED: {msg}\n")
    sys.stderr.flush()
    os._exit(125)


def mount(src, tgt, fstype, flags, data=None) -> None:
    enc = lambda x: x.encode() if x is not None else None
    if libc.mount(enc(src), enc(tgt), enc(fstype), ctypes.c_ulong(flags), enc(data)) != 0:
        die(f"mount {src} -> {tgt}: {os.strerror(ctypes.get_errno())}")


def bind(src: str, tgt: str, ro: bool) -> None:
    if os.path.isdir(src):
        os.makedirs(tgt, exist_ok=True)
    else:
        open(tgt, "a").close()
    mount(src, tgt, None, MS_BIND | MS_REC)
    st = os.statvfs(tgt).f_flag
    inherited = 0
    for st_flag, ms_flag in _INHERITED:
        if st & st_flag:
            inherited |= ms_flag
    flags = MS_REMOUNT | MS_BIND | MS_NOSUID | inherited | (MS_RDONLY if ro else 0)
    if libc.mount(None, tgt.encode(), None, ctypes.c_ulong(flags | MS_NODEV), None) != 0:
        mount(None, tgt, None, flags)  # some bind sources do not allow adding nodev; ro/nosuid are still enforced


def main() -> None:
    spec = json.loads(sys.argv[1])
    new = spec["jail_root"]
    mount(None, "/", None, MS_REC | MS_PRIVATE)
    mount("tmpfs", new, "tmpfs", MS_NOSUID | MS_NODEV, "size=16m,mode=755")
    bind("/usr", new + "/usr", ro=True)
    for name, target in (("bin", "usr/bin"), ("lib", "usr/lib"), ("lib64", "usr/lib64"), ("sbin", "usr/sbin")):
        if os.path.exists("/" + target):
            os.symlink(target, f"{new}/{name}")
    bind(spec["venv"], new + "/venv", ro=True)  # mounted at /venv: no host path (e.g. /home/...) appears in the jail
    bind(spec["work"], new + "/work", ro=False)
    os.makedirs(new + "/tmp")  # noqa: S108 - a private tmpfs inside the jail's mount namespace
    mount("tmpfs", new + "/tmp", "tmpfs", MS_NOSUID | MS_NODEV, f"size={int(spec['tmp_mb'])}m,mode=1777")  # noqa: S108
    os.makedirs(new + "/dev")
    mount("tmpfs", new + "/dev", "tmpfs", MS_NOSUID | MS_NOEXEC, "size=64k,mode=755")
    for dev in ("null", "zero", "random", "urandom"):
        bind("/dev/" + dev, f"{new}/dev/{dev}", ro=False)
    os.makedirs(new + "/proc")
    mount("proc", new + "/proc", "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC)
    os.makedirs(new + "/.oldroot")
    if SYS_PIVOT_ROOT is None:
        die("unsupported architecture for pivot_root")
    os.chdir(new)
    if libc.syscall(SYS_PIVOT_ROOT, b".", b".oldroot") != 0:
        die(f"pivot_root: {os.strerror(ctypes.get_errno())}")
    os.chdir("/")
    if libc.umount2(b"/.oldroot", MNT_DETACH) != 0:
        die(f"detach host root: {os.strerror(ctypes.get_errno())}")
    os.rmdir("/.oldroot")
    mount(None, "/", None, MS_REMOUNT | MS_RDONLY | MS_NOSUID | MS_NODEV)
    lim = spec["limits"]
    for res, val in (
        (resource.RLIMIT_AS, lim["memory_bytes"]),
        (resource.RLIMIT_CPU, lim["cpu_s"]),
        (resource.RLIMIT_FSIZE, lim["file_bytes"]),
        (resource.RLIMIT_NOFILE, lim["open_files"]),
        (resource.RLIMIT_NPROC, lim["processes"]),
        (resource.RLIMIT_CORE, 0),
    ):
        resource.setrlimit(res, (val, val))
    os.chdir("/work")
    argv = [
        "/usr/bin/setpriv",
        "--no-new-privs",
        "--bounding-set=-all",
        "--inh-caps=-all",
        "--",
        "/venv/bin/" + spec["python_name"],
        "-I",
        spec["script"],
    ]
    pid = os.fork()  # this process stays as the jail's pid 1 and reports how the script ended
    if pid == 0:
        try:
            os.execve(argv[0], argv, spec["env"])
        finally:
            os._exit(126)
    _, st = os.waitpid(pid, 0)
    if os.WIFSIGNALED(st):
        sys.stderr.write(f"JAIL_CHILD_SIGNAL: {os.WTERMSIG(st)}\n")
        sys.stderr.flush()
        os._exit(128 + os.WTERMSIG(st))
    os._exit(os.WEXITSTATUS(st))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException as e:
        die(f"{type(e).__name__}: {e}")
