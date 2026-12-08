"""Framework: time ranges, the environment every item reads, scan/clear/verify.

Every item answers three ways, never two: a count it read, 0, or None for
"could not read". A clear is reported only after the store is read again --
the re-read is the verdict, never the fact that the deleting call returned.
"""

import os
import tempfile
import time
from dataclasses import dataclass, field

RANGES = [
    ("hour", "Last hour", 3600),
    ("day", "Last 24 hours", 24 * 3600),
    ("week", "Last 7 days", 7 * 24 * 3600),
    ("month", "Last 4 weeks", 28 * 24 * 3600),
    ("all", "All time", None),
]
RANGE_KEYS = [r[0] for r in RANGES]


def cutoff_for(range_key, now):
    """Epoch seconds: things last active at or after this are cleared. None = all time."""
    for key, _label, seconds in RANGES:
        if key == range_key:
            return None if seconds is None else now - seconds
    raise ValueError(f"unknown range {range_key!r}; one of {', '.join(RANGE_KEYS)}")


def in_range(ts, cutoff):
    """An entry is cleared when its time is known and inside the range, or when the range is all time.
    An entry with no readable time is cleared only with all time -- never guessed into a range."""
    if cutoff is None:
        return True
    return ts is not None and ts >= cutoff


@dataclass
class Scan:
    count: int | None          # None = the store could not be read
    size: int | None = None    # bytes, where it means something
    notes: list = field(default_factory=list)


@dataclass
class Outcome:
    key: str
    status: str                # cleared | remaining | unverified | blocked | error | nothing
    removed: int = 0
    remaining: int | None = None
    message: str = ""


class Env:
    """Everything an item touches, injectable so tests never reach the real home."""

    def __init__(self, home=None, data_home=None, cache_home=None, config_home=None,
                 pictures=None, uid=None, mounts=None, proc="/proc", now=None,
                 run=None, notifications=None, signal_process=None):
        self.home = home or os.path.expanduser("~")
        env = os.environ
        self.data_home = data_home or env.get("XDG_DATA_HOME") or os.path.join(self.home, ".local/share")
        self.cache_home = cache_home or env.get("XDG_CACHE_HOME") or os.path.join(self.home, ".cache")
        self.config_home = config_home or env.get("XDG_CONFIG_HOME") or os.path.join(self.home, ".config")
        self._pictures = pictures
        self.uid = os.getuid() if uid is None else uid
        self._mounts = mounts
        self.proc = proc
        self.now = now or time.time
        self.run = run                      # subprocess.run-shaped; None = item refuses
        self.notifications = notifications  # object with remove(app_id, notification_id)
        self.signal_process = signal_process  # callable(pid) that terminates it

    @property
    def pictures(self):
        if self._pictures:
            return self._pictures
        try:
            from gi.repository import GLib
            d = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES)
            if d:
                return d
        except Exception:
            pass
        return os.path.join(self.home, "Pictures")

    def mounts(self):
        """Local-disk mount points (where a per-drive trash can live). Network and FUSE
        mounts are left out: probing them can hang, and gvfs/rclone keep no .Trash-uid."""
        if self._mounts is not None:
            return list(self._mounts)
        local = {"ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs", "vfat", "exfat",
                 "ntfs", "ntfs3", "fuseblk", "jfs", "reiserfs", "bcachefs"}
        out = []
        try:
            with open(os.path.join(self.proc, "self/mounts")) as f:
                for line in f:
                    parts = line.split()
                    if len(parts) < 3 or parts[2] not in local:
                        continue
                    mnt = parts[1].replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")
                    out.append(mnt)
        except OSError:
            pass
        return out

    def processes(self):
        """(pid, comm, argv0-basename) for every process this user can read."""
        out = []
        try:
            names = os.listdir(self.proc)
        except OSError:
            return out
        for pid in names:
            if not pid.isdigit():
                continue
            base = os.path.join(self.proc, pid)
            try:
                with open(os.path.join(base, "comm")) as f:
                    comm = f.read().strip()
            except OSError:
                continue
            argv0 = ""
            try:
                with open(os.path.join(base, "cmdline"), "rb") as f:
                    argv0 = os.path.basename(f.read().split(b"\0", 1)[0].decode(errors="replace"))
            except OSError:
                pass
            out.append((int(pid), comm, argv0))
        return out

    def running(self, names):
        """Names of NAMES that match a running process by comm (kernel truncates to 15) or argv[0]."""
        want = set(names)
        short = {n[:15]: n for n in names}
        hits = set()
        for _pid, comm, argv0 in self.processes():
            if comm in short:
                hits.add(short[comm])
            if argv0 in want:
                hits.add(argv0)
        return sorted(hits)

    def pids_named(self, comm):
        """This user's processes named COMM -- never another user's (pid 1 is 'systemd' too)."""
        out = []
        for pid, c, _a in self.processes():
            if c != comm[:15]:
                continue
            try:
                if os.stat(os.path.join(self.proc, str(pid))).st_uid == self.uid:
                    out.append(pid)
            except OSError:
                continue
        return out

    def holders(self, path):
        """PIDs holding PATH open (own processes only; others' fds are unreadable)."""
        target = os.path.realpath(path)
        out = []
        try:
            names = os.listdir(self.proc)
        except OSError:
            return out
        for pid in names:
            if not pid.isdigit():
                continue
            fd_dir = os.path.join(self.proc, pid, "fd")
            try:
                fds = os.listdir(fd_dir)
            except OSError:
                continue
            for fd in fds:
                try:
                    if os.readlink(os.path.join(fd_dir, fd)) == target:
                        out.append(int(pid))
                        break
                except OSError:
                    continue
        return out


def atomic_write(path, data: bytes):
    """Replace PATH with DATA in one rename, keeping its permissions. A symlinked PATH
    is written THROUGH: the link's target is the store, the link stays a link."""
    path = os.path.realpath(path)
    d = os.path.dirname(path) or "."
    try:
        mode = os.stat(path).st_mode & 0o7777
    except FileNotFoundError:
        mode = 0o600
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".clear-history.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def tree_size(path):
    """Bytes under PATH without following symlinks."""
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    total = st.st_size
    if os.path.isdir(path) and not os.path.islink(path):
        try:
            with os.scandir(path) as it:
                for e in it:
                    total += tree_size(e.path)
        except OSError:
            pass
    return total


def remove_path(path):
    """Delete a file, symlink or directory tree, never following a symlink."""
    import shutil
    import stat

    def writable_retry(func, p, _exc):
        # a read-only directory (a Go module cache, an extracted archive) blocks
        # unlinking its entries: make the PARENT writable -- never following a link --
        # and try once more; a second failure propagates
        parent = os.path.dirname(p)
        st = os.lstat(parent)
        if not stat.S_ISLNK(st.st_mode):
            os.chmod(parent, st.st_mode | stat.S_IRWXU)
        if os.path.isdir(p) and not os.path.islink(p):
            os.chmod(p, os.lstat(p).st_mode | stat.S_IRWXU)
            shutil.rmtree(p, onexc=writable_retry)
        else:
            func(p)

    if os.path.isdir(path) and not os.path.islink(path):
        st = os.lstat(path)
        os.chmod(path, st.st_mode | stat.S_IRWXU)
        shutil.rmtree(path, onexc=writable_retry)
    else:
        os.unlink(path)


class Item:
    key = ""
    title = ""
    subtitle = ""
    default_on = True
    optional = False        # "also clears your own data" group
    supports_time = True

    def blocker(self, env):
        """A reason this item cannot be cleared right now, or None."""
        return None

    def scan(self, env, cutoff) -> Scan:
        raise NotImplementedError

    def clear(self, env, cutoff) -> int:
        """Remove what scan(cutoff) counted; return how many were removed."""
        raise NotImplementedError

    def verify(self, env, cutoff) -> Scan:
        """Re-read the store after a clear. Default: scan again; 0 left is the pass."""
        return self.scan(env, cutoff)


def safe_scan(item, env, cutoff):
    """scan() that never raises: a store that breaks the reader is could-not-read."""
    try:
        return item.scan(env, cutoff)
    except Exception as e:
        return Scan(None, notes=[f"could not read: {type(e).__name__}: {e}"])


def run_item(item, env, cutoff):
    """Clear one item and grade it by re-reading the store. Never raises: every
    failure, at any step, is an Outcome the caller can show."""
    if cutoff is not None and not item.supports_time:
        return Outcome(item.key, "blocked", message="clears only with All time")
    try:
        reason = item.blocker(env)
    except Exception as e:
        return Outcome(item.key, "error", message=f"{type(e).__name__}: {e}")
    if reason:
        return Outcome(item.key, "blocked", message=reason)
    before = safe_scan(item, env, cutoff)
    if before.count is None:
        return Outcome(item.key, "error", message="could not read it, so nothing was cleared")
    if before.count == 0:
        return Outcome(item.key, "nothing", message="nothing to clear")
    error = None
    try:
        removed = item.clear(env, cutoff)
    except Exception as e:  # report, never pass silently -- and still re-read below
        removed, error = 0, f"{type(e).__name__}: {e}"
    try:
        after = item.verify(env, cutoff)
    except Exception as e:
        after = Scan(None, notes=[f"{type(e).__name__}: {e}"])
    if after.count is not None:
        removed = max(before.count - after.count, 0)   # what the re-read shows went, not what was attempted
    if error:
        left = "" if after.count is None else f"; {after.count} still there"
        return Outcome(item.key, "error", removed=removed, remaining=after.count, message=error + left)
    if after.count is None:
        return Outcome(item.key, "unverified", removed=removed,
                       message="cleared, but could not read it back to check")
    if after.count > 0:
        return Outcome(item.key, "remaining", removed=removed, remaining=after.count,
                       message=f"{after.count} still there after clearing")
    return Outcome(item.key, "cleared", removed=removed, remaining=0,
                   message="; ".join(after.notes))


def human_size(n):
    if n is None:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
