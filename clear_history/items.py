"""The things clear-history can clear. One class per store; the registry is ITEMS.

Each item's scan(cutoff) counts what clear(cutoff) would remove, so the same
scan run again afterwards is the check that the clear happened.
"""

import json
import os
import re
import sqlite3
import time
import xml.etree.ElementTree as ET

from .core import Item, Scan, atomic_write, in_range, remove_path, tree_size

CATEGORIES = [
    ("files", "Recently used files", "Lists of files you opened"),
    ("desktop", "Desktop", "Clipboard and saved notifications"),
    ("caches", "Previews and indexes", "Thumbnails, per-file metadata, search index"),
    ("trash", "Trash", "Files you deleted"),
    ("ai", "AI chat logs", "Conversations stored on this computer"),
    ("own", "Your own data", "Not traces: things you made or typed"),
]


def _mtime(path):
    try:
        return os.lstat(path).st_mtime
    except OSError:
        return None


# --------------------------------------------------------------- recent lists

class RecentList(Item):
    """An XBEL recent-files list, read and written with GLib.BookmarkFile -- the
    same code GTK uses, so no private parser decides what an entry is."""
    category = "files"
    procs = ()

    def path(self, env):
        raise NotImplementedError

    def blocker(self, env):
        hit = env.running(self.procs) if self.procs else []
        return f"Close {self.app_name} first" if hit else None

    def _load(self, env):
        from gi.repository import GLib
        p = self.path(env)
        if not os.path.exists(p):
            return None, []
        bf = GLib.BookmarkFile()
        bf.load_from_file(p)  # raises GLib.Error on a broken file
        return bf, bf.get_uris()

    def _raw_times(self, env):
        """{uri: newest of added/modified/visited | None} from the file's own attributes.
        GLib fills a missing date with the LOAD time, which would put an undated entry
        inside every range -- so dates are read from the XML, never from GLib."""
        from gi.repository import GLib
        out = {}
        root = ET.parse(self.path(env)).getroot()
        for bm in root.iter("bookmark"):
            best = None
            for attr in ("added", "modified", "visited"):
                v = bm.get(attr)
                dt = GLib.DateTime.new_from_iso8601(v, None) if v else None
                if dt is not None:
                    t = dt.to_unix()
                    if t > 0 and (best is None or t > best):
                        best = t
            out[bm.get("href")] = best
        return out

    @staticmethod
    def _appless(bf, uris):
        """Entries GLib would silently DROP on save (it skips items with no application)."""
        out = []
        for u in uris:
            try:
                if not bf.get_applications(u):
                    out.append(u)
            except Exception:
                out.append(u)
        return out

    def _matches(self, env, cutoff):
        bf, uris = self._load(env)
        if bf is None:
            return None, []
        times = self._raw_times(env)
        return bf, [u for u in uris if in_range(times.get(u), cutoff)]

    def scan(self, env, cutoff):
        try:
            _bf, hits = self._matches(env, cutoff)
        except Exception as e:
            return Scan(None, notes=[f"could not read {self.path(env)}: {e}"])
        return Scan(len(hits))

    def clear(self, env, cutoff):
        from gi.repository import GLib
        bf, hits = self._matches(env, cutoff)
        if bf is None:
            return 0
        if cutoff is None:
            bf = GLib.BookmarkFile()
        else:
            for u in hits:
                bf.remove_item(u)
            lost = self._appless(bf, bf.get_uris())
            if lost:
                raise RuntimeError(f"{len(lost)} entries outside the range have no application "
                                   "and GLib would drop them on save; nothing was changed")
        # g_file_set_contents: one atomic rename -- through a symlink to its target
        bf.to_file(os.path.realpath(self.path(env)))
        return len(hits)


class GnomeRecent(RecentList):
    key = "recent-files"
    title = "Recent files"
    subtitle = "Files → Recent, file dialogs, search"

    def path(self, env):
        return os.path.join(env.data_home, "recently-used.xbel")


class TextEditorRecent(RecentList):
    key = "text-editor-recent"
    title = "Text Editor recent files"
    subtitle = "Text Editor keeps its own list"
    procs = ("gnome-text-editor",)
    app_name = "Text Editor"

    def path(self, env):
        return os.path.join(env.data_home, "org.gnome.TextEditor", "recently-used.xbel")


class LibreOfficeRecent(Item):
    key = "libreoffice-recent"
    title = "LibreOffice recent documents"
    subtitle = "Start Center and File → Recent Documents"
    category = "files"
    supports_time = False
    MARK = "HistoryInfo['PickList']"
    NODE = re.compile(r"HistoryInfo\['PickList'\]/ItemList\"><node oor:name=\"([^\"]*)\"")

    def path(self, env):
        return os.path.join(env.config_home, "libreoffice/4/user/registrymodifications.xcu")

    def blocker(self, env):
        return "Close LibreOffice first" if env.running(("soffice.bin", "soffice", "oosplash")) else None

    def scan(self, env, cutoff):
        p = self.path(env)
        if not os.path.exists(p):
            return Scan(0)
        try:
            with open(p, encoding="utf-8") as f:
                text = f.read()
        except OSError as e:
            return Scan(None, notes=[str(e)])
        return Scan(len(set(self.NODE.findall(text))))

    def clear(self, env, cutoff):
        p = self.path(env)
        with open(p, encoding="utf-8") as f:
            lines = f.read().splitlines(keepends=True)
        kept = [l for l in lines if self.MARK not in l]
        out = "".join(kept)
        ET.fromstring(out.encode("utf-8"))  # never write a settings file that no longer parses
        n = self.scan(env, None).count or 0
        atomic_write(p, out.encode("utf-8"))
        return n


class CodeEditorsRecent(Item):
    key = "code-editors-recent"
    title = "VS Code / Cursor recent folders"
    subtitle = "File → Open Recent"
    category = "files"
    supports_time = False
    EDITORS = ("Code", "Code - OSS", "VSCodium", "Cursor")
    PROCS = ("code", "code-oss", "codium", "vscodium", "cursor", "Cursor")
    KEY = "history.recentlyOpenedPathsList"

    def dbs(self, env):
        out = []
        for name in self.EDITORS:
            p = os.path.join(env.config_home, name, "User/globalStorage/state.vscdb")
            if os.path.exists(p):
                out.append((name, p))
            # the editor keeps a copy beside it, holding the same list
            if os.path.exists(p + ".backup"):
                out.append((f"{name} backup", p + ".backup"))
        return out

    def blocker(self, env):
        busy = set(env.running(self.PROCS))
        for name, p in self.dbs(env):
            if env.holders(p):
                busy.add(name)
        return f"Close {', '.join(sorted(busy))} first" if busy else None

    def _count(self, p):
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute("SELECT value FROM ItemTable WHERE key=?", (self.KEY,)).fetchone()
        finally:
            con.close()
        if not row:
            return 0
        return len(json.loads(row[0]).get("entries", []))

    def scan(self, env, cutoff):
        total, notes = 0, []
        for name, p in self.dbs(env):
            try:
                n = self._count(p)
            except Exception as e:
                return Scan(None, notes=[f"{name}: {e}"])
            if n:
                notes.append(f"{name}: {n}")
            total += n
        return Scan(total, notes=notes)

    def clear(self, env, cutoff):
        removed = 0
        for _name, p in self.dbs(env):
            n = self._count(p)
            if not n:
                continue
            con = sqlite3.connect(p, timeout=5)
            try:
                con.execute("DELETE FROM ItemTable WHERE key=?", (self.KEY,))
                con.commit()
            finally:
                con.close()
            removed += n
        return removed


class VlcRecent(Item):
    key = "vlc-recent"
    title = "VLC recent media"
    subtitle = "Media → Open Recent Media"
    category = "files"
    supports_time = False

    def path(self, env):
        return os.path.join(env.config_home, "vlc/vlc-qt-interface.conf")

    def blocker(self, env):
        return "Close VLC first" if env.running(("vlc",)) else None

    def _section(self, lines):
        """Indexes of the list=/times= lines inside [RecentsMRL]."""
        inside, idx = False, []
        for i, line in enumerate(lines):
            s = line.strip()
            if s.startswith("[") and s.endswith("]"):
                inside = s == "[RecentsMRL]"
                continue
            if inside and (s.startswith("list=") or s.startswith("times=")):
                idx.append(i)
        return idx

    def scan(self, env, cutoff):
        p = self.path(env)
        if not os.path.exists(p):
            return Scan(0)
        try:
            with open(p, encoding="utf-8", errors="surrogateescape") as f:
                lines = f.readlines()
        except OSError as e:
            return Scan(None, notes=[str(e)])
        n = 0
        for i in self._section(lines):
            s = lines[i].strip()
            if s.startswith("list="):
                value = s[len("list="):]
                if value and value != "@Invalid()":
                    n = value.count("://") or 1
        return Scan(n)

    def clear(self, env, cutoff):
        p = self.path(env)
        n = self.scan(env, None).count or 0
        with open(p, encoding="utf-8", errors="surrogateescape") as f:
            lines = f.readlines()
        drop = set(self._section(lines))
        out = "".join(l for i, l in enumerate(lines) if i not in drop)
        atomic_write(p, out.encode("utf-8", errors="surrogateescape"))
        return n


# ------------------------------------------------------------------- desktop

class Clipboard(Item):
    """wl-copy --clear empties it; wl-paste, a separate client, is the check.
    Probed on GNOME Shell 51.2: before, `wl-paste -l` lists types (exit 0); after a
    clear it prints "Nothing is copied" (exit 1) -- for both selections."""
    key = "clipboard"
    title = "Clipboard"
    subtitle = "What you copied last, and the middle-click selection"
    category = "desktop"
    supports_time = False
    SELECTIONS = ((), ("--primary",))

    def blocker(self, env):
        if not env.run or not os.environ.get("WAYLAND_DISPLAY"):
            return "Needs the Wayland session"
        return None

    def _filled(self, env):
        """How many of the two selections hold something; None if wl-paste cannot answer."""
        n = 0
        for sel in self.SELECTIONS:
            try:
                r = env.run(["wl-paste", *sel, "--list-types"], capture_output=True, text=True,
                            timeout=5, check=False)
            except (OSError, Exception):
                return None
            if r.returncode == 0 and r.stdout.strip():
                n += 1
            elif "Nothing is copied" not in (r.stderr or ""):
                return None
        return n

    def scan(self, env, cutoff):
        if self.blocker(env):
            return Scan(None)
        n = self._filled(env)
        return Scan(n, notes=["current contents"] if n else [])

    def clear(self, env, cutoff):
        n = self._filled(env) or 0
        for sel in self.SELECTIONS:
            env.run(["wl-copy", *sel, "--clear"], check=True, timeout=5)
        return n


class Notifications(Item):
    """GNOME Shell keeps app notifications in memory and saves them to disk on every
    change (js/ui/notificationDaemon.js, _saveNotifications). Deleting the file would be
    undone at the next notification, so each one is removed through the shell's own
    org.gtk.Notifications.RemoveNotification, and the shell rewrites the file itself."""
    key = "notifications"
    title = "Saved notifications"
    subtitle = "Notifications kept in the list, e.g. message previews"
    category = "desktop"

    def path(self, env):
        return os.path.join(env.data_home, "gnome-shell", "notifications")

    def entries(self, env):
        """[(app_id, notification_id, timestamp|None)], or raise."""
        from gi.repository import GLib
        p = self.path(env)
        if not os.path.exists(p):
            return []
        with open(p, "rb") as f:
            data = f.read()
        if not data:
            return []
        v = GLib.Variant.new_from_bytes(GLib.VariantType("a(sa(sv))"), GLib.Bytes(data), False)
        if not v.is_normal_form():
            raise ValueError("not a notification list")
        out = []
        for app_id, notes in v.unpack():
            for nid, packed in notes:
                ts = packed.get("timestamp") if isinstance(packed, dict) else None
                out.append((app_id, nid, ts if isinstance(ts, int) else None))
        return out

    def blocker(self, env):
        return None if env.notifications else "Needs the GNOME session"

    def scan(self, env, cutoff):
        try:
            return Scan(sum(1 for *_x, ts in self.entries(env) if in_range(ts, cutoff)))
        except Exception as e:
            return Scan(None, notes=[f"could not read: {e}"])

    def clear(self, env, cutoff):
        hits = [(a, n) for a, n, ts in self.entries(env) if in_range(ts, cutoff)]
        for app_id, nid in hits:
            env.notifications.remove(app_id, nid)
        # the shell writes the file from its main loop after each removal
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            s = self.scan(env, cutoff)
            if s.count == 0:
                break
            time.sleep(0.1)
        return len(hits)


# ------------------------------------------------------------ previews/index

class Thumbnails(Item):
    key = "thumbnails"
    title = "Thumbnails"
    subtitle = "Previews of images and videos you looked at, kept after the file is gone"
    category = "caches"

    def files(self, env):
        root = os.path.join(env.cache_home, "thumbnails")
        out = []
        if not os.path.isdir(root):
            return out
        for dirpath, _dirs, names in os.walk(root):
            for n in names:
                if n.endswith(".png"):
                    out.append(os.path.join(dirpath, n))
        return out

    def _hits(self, env, cutoff):
        return [p for p in self.files(env) if in_range(_mtime(p), cutoff)]

    def scan(self, env, cutoff):
        hits = self._hits(env, cutoff)
        return Scan(len(hits), sum(os.lstat(p).st_size for p in hits if os.path.lexists(p)))

    def clear(self, env, cutoff):
        hits = self._hits(env, cutoff)
        for p in hits:
            os.unlink(p)
        return len(hits)


class FileMetadata(Item):
    """gvfsd-metadata's database: per-file notes such as a document's last page or a
    folder's view settings. The daemon is D-Bus activated; the files are removed first
    and the daemon stopped after, so a write cannot land in a fresh copy of the old data."""
    key = "file-metadata"
    title = "Per-file metadata"
    subtitle = "Last page read, folder view settings, emblems"
    category = "caches"
    supports_time = False

    def path(self, env):
        return os.path.join(env.data_home, "gvfs-metadata")

    def files(self, env):
        d = self.path(env)
        try:
            return [os.path.join(d, n) for n in os.listdir(d)]
        except FileNotFoundError:
            return []

    def blocker(self, env):
        return None if env.signal_process else "Needs the GNOME session"

    def scan(self, env, cutoff):
        try:
            fs = self.files(env)
        except OSError as e:
            return Scan(None, notes=[str(e)])
        return Scan(len(fs), sum(tree_size(p) for p in fs))

    def clear(self, env, cutoff):
        fs = self.files(env)
        for p in fs:
            remove_path(p)
        for pid in env.pids_named("gvfsd-metadata"):
            env.signal_process(pid)
        return len(fs)


class SearchIndex(Item):
    """LocalSearch's index of file names and file contents. It is rebuilt from your files
    afterwards, so the check is that the database was gone before the indexer restarted."""
    key = "search-index"
    title = "Search index"
    subtitle = "File names and contents indexed for search; rebuilds itself (slow, heavy)"
    category = "caches"
    supports_time = False
    default_on = False
    UNIT = "localsearch-3.service"

    def db(self, env):
        return os.path.join(env.cache_home, "tracker3", "files", "meta.db")

    def blocker(self, env):
        return None if env.run else "Needs the GNOME session"

    def scan(self, env, cutoff):
        p = self.db(env)
        if not os.path.exists(p):
            return Scan(0)
        return Scan(1, tree_size(os.path.dirname(p)))

    def clear(self, env, cutoff):
        env.run(["systemctl", "--user", "stop", self.UNIT], check=False, timeout=60)
        try:
            r = env.run(["localsearch", "reset", "--filesystem"], input="y\n", text=True,
                        capture_output=True, check=False, timeout=120)
            self._gone = not os.path.exists(self.db(env))
            if r.returncode != 0 and not self._gone:
                raise RuntimeError(f"localsearch reset failed: {r.stderr.strip()}")
        finally:
            env.run(["systemctl", "--user", "start", self.UNIT], check=False, timeout=60)
        return 1

    def verify(self, env, cutoff):
        return Scan(0 if getattr(self, "_gone", False) else 1,
                    notes=["rebuilding in the background"])


# --------------------------------------------------------------------- trash

class Trash(Item):
    """The freedesktop trash: your home trash and each local drive's .Trash-UID.
    Read per the spec (info/*.trashinfo + files/), so the time range is the deletion date."""
    key = "trash"
    title = "Trash"
    subtitle = "Home trash and every local drive's trash"
    category = "trash"

    @staticmethod
    def _own_real_dir(path, uid, sticky=False):
        """A real directory (not a symlink) owned by UID -- or, for a drive's shared
        .Trash, a real directory with the sticky bit, as the trash spec requires."""
        import stat
        try:
            st = os.lstat(path)
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode):
            return False
        return bool(st.st_mode & stat.S_ISVTX) if sticky else st.st_uid == uid

    def dirs(self, env):
        """Trash dirs that are safe to empty. On a drive, anyone who can write its root
        could plant a .Trash-UID symlink pointing anywhere, so every level is lstat'ed:
        no symlinks, owned by this user (the shared .Trash: sticky), and files/ + info/
        real directories too. The home trash is this user's own and may be a link."""
        cands = []
        home_td = os.path.join(env.data_home, "Trash")
        if os.path.isdir(home_td):
            cands.append(home_td)
        for mnt in env.mounts():
            per_user = os.path.join(mnt, f".Trash-{env.uid}")
            if self._own_real_dir(per_user, env.uid):
                cands.append(per_user)
            shared = os.path.join(mnt, ".Trash")
            if self._own_real_dir(shared, env.uid, sticky=True):
                sub = os.path.join(shared, str(env.uid))
                if self._own_real_dir(sub, env.uid):
                    cands.append(sub)
        seen, out = set(), []
        for c in cands:
            parts = [os.path.join(c, "files"), os.path.join(c, "info")]
            if any(os.path.islink(p) for p in parts):
                continue
            if not any(os.path.isdir(p) for p in parts):
                continue
            r = os.path.realpath(c)
            if r not in seen:
                seen.add(r)
                out.append(c)
        return out

    @staticmethod
    def _deleted_at(info_path):
        try:
            with open(info_path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("DeletionDate="):
                        s = line.split("=", 1)[1].strip()
                        return time.mktime(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))
        except (OSError, ValueError):
            return None
        return None

    def entries(self, env):
        """[(file_path|None, info_path|None, deleted_at|None)] across all trash dirs."""
        out = []
        for td in self.dirs(env):
            files_d, info_d = os.path.join(td, "files"), os.path.join(td, "info")
            names = set()
            try:
                infos = os.listdir(info_d)
            except OSError:
                infos = []
            for n in infos:
                if not n.endswith(".trashinfo"):
                    continue
                name = n[: -len(".trashinfo")]
                if name in ("", ".", ".."):
                    continue   # '...trashinfo' would name files/.. -- never an entry
                names.add(name)
                f = os.path.join(files_d, name)
                out.append((f if os.path.lexists(f) else None, os.path.join(info_d, n),
                            self._deleted_at(os.path.join(info_d, n))))
            try:
                orphans = [n for n in os.listdir(files_d) if n not in names]
            except OSError:
                orphans = []
            for n in orphans:
                out.append((os.path.join(files_d, n), None, None))
        return out

    def _hits(self, env, cutoff):
        return [e for e in self.entries(env) if in_range(e[2], cutoff)]

    def scan(self, env, cutoff):
        hits = self._hits(env, cutoff)
        return Scan(len(hits), sum(tree_size(f) for f, _i, _t in hits if f))

    def clear(self, env, cutoff):
        """Each entry: the file first, its .trashinfo only once the file is gone, so a
        failure never leaves an entry without its record. One failure does not stop
        the rest; all failures are raised together at the end."""
        from urllib.parse import unquote
        hits = self._hits(env, cutoff)
        errors, removed = [], 0
        gone_names = {}   # trash dir -> names removed (for directorysizes)
        for f, info, _t in hits:
            try:
                if f and os.path.lexists(f):
                    remove_path(f)
                if info and os.path.lexists(info):
                    os.unlink(info)
                removed += 1
                base = f or info
                td = os.path.dirname(os.path.dirname(base))
                name = os.path.basename(f) if f else os.path.basename(info)[: -len(".trashinfo")]
                gone_names.setdefault(td, set()).add(name)
            except OSError as e:
                errors.append(f"{os.path.basename(f or info)}: {e.strerror or e}")
        if cutoff is not None:
            # directorysizes caches each trashed folder's size under its name
            for td, names in gone_names.items():
                ds = os.path.join(td, "directorysizes")
                if not os.path.isfile(ds) or os.path.islink(ds):
                    continue
                with open(ds, "rb") as fh:
                    lines = fh.read().splitlines(keepends=True)
                kept = [l for l in lines
                        if unquote(l.rstrip(b"\n").rsplit(b" ", 1)[-1].decode("utf-8", "replace")) not in names]
                if len(kept) != len(lines):
                    atomic_write(ds, b"".join(kept))
        if errors:
            raise OSError(f"{len(errors)} could not be removed: " + "; ".join(errors[:3]))
        if cutoff is None:
            for td in self.dirs(env):
                for extra in ("expunged", "directorysizes"):
                    p = os.path.join(td, extra)
                    if os.path.isdir(p) and not os.path.islink(p):
                        for n in os.listdir(p):
                            remove_path(os.path.join(p, n))
                    elif os.path.lexists(p):
                        os.unlink(p)
        return removed


# ----------------------------------------------------------------- AI chats

class ClaudeCode(Item):
    """Claude Code sessions: the transcript, its per-session folder and its file-edit
    backups. A session still running (sessions/<pid>.json with a live pid) is never touched."""
    key = "claude-code"
    title = "Claude Code conversations"
    subtitle = "Transcripts and edit backups; deleted sessions can no longer be resumed"
    category = "ai"
    default_on = False

    def root(self, env):
        return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(env.home, ".claude")

    def live_sessions(self, env):
        d = os.path.join(self.root(env), "sessions")
        live = set()
        try:
            names = os.listdir(d)
        except OSError:
            return live
        for n in names:
            if not n.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, n)) as f:
                    rec = json.load(f)
                pid, sid = int(rec["pid"]), rec["sessionId"]
            except Exception:   # a malformed record protects nothing but breaks nothing
                continue
            if os.path.exists(os.path.join(env.proc, str(pid))):
                live.add(sid)
        return live

    def sessions(self, env):
        """{session_id: [paths]} for every session found on disk."""
        root = self.root(env)
        out = {}
        projects = os.path.join(root, "projects")
        try:
            projs = os.listdir(projects)
        except OSError:
            projs = []
        for proj in projs:
            pd = os.path.join(projects, proj)
            try:
                names = os.listdir(pd)
            except OSError:
                continue
            for n in names:
                sid = n[:-6] if n.endswith(".jsonl") else n
                if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", sid):
                    continue
                out.setdefault(sid, []).append(os.path.join(pd, n))
        # per-session folders elsewhere: edit backups, the session's shell environment
        for sub in ("file-history", "session-env"):
            d = os.path.join(root, sub)
            try:
                for n in os.listdir(d):
                    if self.SID.fullmatch(n):
                        out.setdefault(n, []).append(os.path.join(d, n))
            except OSError:
                pass
        # todos/<sid>-agent-<sid>.json
        d = os.path.join(root, "todos")
        try:
            for n in os.listdir(d):
                m = self.SID.match(n)
                if m and n.endswith(".json"):
                    out.setdefault(m.group(0), []).append(os.path.join(d, n))
        except OSError:
            pass
        return out

    SID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
    RECENT = 300   # seconds: a transcript written this recently is treated as running

    def _hits(self, env, cutoff):
        """Sessions to delete, and how many were kept as running. Running = named by a
        live sessions/<pid>.json, OR its transcript written in the last 5 minutes -- a
        second guard for a session whose pid record does not name its current
        transcript (after /clear, or a `claude -p` run), which is unverified."""
        live = self.live_sessions(env)
        now = env.now()
        hits, kept = [], 0
        for sid, paths in self.sessions(env).items():
            times = [t for t in (_mtime(p) for p in paths) if t is not None]
            transcripts = [_mtime(p) for p in paths if p.endswith(".jsonl")]
            if sid in live or any(t is not None and now - t < self.RECENT for t in transcripts):
                kept += 1
                continue
            if in_range(max(times, default=None), cutoff):
                hits.append((sid, paths))
        return hits, kept

    def scan(self, env, cutoff):
        hits, kept = self._hits(env, cutoff)
        notes = [f"{kept} running session(s) kept"] if kept else []
        return Scan(len(hits), sum(tree_size(p) for _s, ps in hits for p in ps), notes)

    def clear(self, env, cutoff):
        hits, _ = self._hits(env, cutoff)
        errors = []
        touched = set()
        for _sid, paths in hits:
            for p in paths:
                try:
                    if os.path.lexists(p):
                        remove_path(p)
                    touched.add(os.path.dirname(p))
                except OSError as e:
                    errors.append(f"{p}: {e.strerror or e}")
        # a project folder emptied by this clear is removed too: its name is the path
        projects = os.path.join(self.root(env), "projects")
        for d in touched:
            if os.path.dirname(d) == projects:
                try:
                    os.rmdir(d)   # only succeeds when empty
                except OSError:
                    pass
        if errors:
            raise OSError(f"{len(errors)} could not be removed: " + "; ".join(errors[:3]))
        return len(hits)


class ClaudeCodePrompts(Item):
    """Claude Code's prompt history (up-arrow recall) and its pasted-text cache."""
    key = "claude-code-prompts"
    title = "Claude Code prompt history"
    subtitle = "Up-arrow history of what you typed, and pasted text"
    category = "ai"
    default_on = False

    def root(self, env):
        return ClaudeCode.root(self, env)

    def _history(self, env):
        p = os.path.join(self.root(env), "history.jsonl")
        if not os.path.exists(p):
            return p, []
        with open(p, "rb") as f:
            return p, f.read().splitlines(keepends=True)

    @staticmethod
    def _ts(line):
        try:
            rec = json.loads(line)
        except ValueError:
            return None
        t = rec.get("timestamp") if isinstance(rec, dict) else None
        return t / 1000 if isinstance(t, (int, float)) and not isinstance(t, bool) else None

    def _pastes(self, env, cutoff):
        d = os.path.join(self.root(env), "paste-cache")
        try:
            return [os.path.join(d, n) for n in os.listdir(d)
                    if in_range(_mtime(os.path.join(d, n)), cutoff)]
        except OSError:
            return []

    def scan(self, env, cutoff):
        try:
            _p, lines = self._history(env)
        except OSError as e:
            return Scan(None, notes=[str(e)])
        n = sum(1 for l in lines if l.strip() and in_range(self._ts(l), cutoff))
        pastes = self._pastes(env, cutoff)
        return Scan(n + len(pastes), sum(tree_size(p) for p in pastes),
                    [f"{n} prompts, {len(pastes)} pasted texts"])

    def clear(self, env, cutoff):
        p, lines = self._history(env)
        hits = [l for l in lines if l.strip() and in_range(self._ts(l), cutoff)]
        if hits:
            kept = [l for l in lines if not (l.strip() and in_range(self._ts(l), cutoff))]
            # running sessions append to this file: lines that arrived since the read
            # are carried over (filtered the same way) instead of being lost
            old = b"".join(lines)
            with open(p, "rb") as f:
                now = f.read()
            if now.startswith(old) and len(now) > len(old):
                tail = now[len(old):].splitlines(keepends=True)
                kept += [l for l in tail if not (l.strip() and in_range(self._ts(l), cutoff))]
            atomic_write(p, b"".join(kept))
        pastes = self._pastes(env, cutoff)
        for f in pastes:
            remove_path(f)
        return len(hits) + len(pastes)


class Codex(Item):
    """OpenAI Codex CLI. A conversation is a THREAD: its rollout file under sessions/,
    its row in state_*.sqlite `threads`, and rows keyed by thread id in every other
    Codex database (thread_history: items/turns; memories; goals; queue; logs) plus
    its line in session_index.jsonl. The thread-keyed tables are found from each
    database's own schema (any column named thread_id or *_thread_id), so a table a
    newer Codex adds is covered without a release here. Prompt history
    (history.jsonl) goes by its own `ts`."""
    key = "codex"
    title = "Codex conversations"
    subtitle = "Conversations, their indexes and logs, and prompt history of the Codex CLI"
    category = "ai"
    default_on = False
    UUID = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")

    def root(self, env):
        return os.environ.get("CODEX_HOME") or os.path.join(env.home, ".codex")

    def blocker(self, env):
        return "Close Codex first" if env.running(("codex",)) else None

    def dbs(self, env):
        r = self.root(env)
        try:
            return sorted(os.path.join(r, n) for n in os.listdir(r) if n.endswith(".sqlite"))
        except OSError:
            return []

    @staticmethod
    def _thread_columns(con):
        """{table: [columns holding a thread id]} read from the schema."""
        out = {}
        for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            cols = [r[1] for r in con.execute(f'PRAGMA table_info("{t}")')]
            # thread_id anywhere; parent_/child_thread_id only in thread tables -- a
            # bookkeeping column like rollout_migration_state.last_checked_thread_id
            # names a thread without belonging to it
            hit = [c for c in cols if c == "thread_id"
                   or (c.endswith("_thread_id") and t.startswith("thread"))]
            if t == "threads" and "id" in cols and "rollout_path" in cols:
                hit.append("id")
            if hit:
                out[t] = hit
        return out

    def threads(self, env):
        """{thread_id: [last_activity|None, rollout_path|None]} from every source:
        rollout files, the threads table, and thread-keyed rows left anywhere else --
        so rows a clear failed to remove show up in the re-read."""
        th = {}

        def bump(tid, ts, path=None):
            e = th.setdefault(tid, [None, None])
            if ts is not None and (e[0] is None or ts > e[0]):
                e[0] = ts
            if path:
                e[1] = path

        sessions = os.path.join(self.root(env), "sessions")
        for dirpath, _dirs, names in os.walk(sessions):
            for n in names:
                m = self.UUID.search(n)
                if m:
                    p = os.path.join(dirpath, n)
                    bump(m.group(1), _mtime(p), p)
        for db in self.dbs(env):
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            try:
                for table, cols in self._thread_columns(con).items():
                    tcols = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
                    if table == "threads" and "updated_at" in tcols:
                        for tid, upd, rp in con.execute('SELECT id, updated_at, rollout_path FROM threads'):
                            bump(tid, upd, rp if rp and os.path.lexists(rp) else None)
                        continue
                    when = next((c for c in ("updated_at_ms", "created_at_ms") if c in tcols), None)
                    for col in cols:
                        if when:
                            q = f'SELECT "{col}", MAX("{when}") / 1000.0 FROM "{table}" WHERE "{col}" IS NOT NULL GROUP BY "{col}"'
                        else:
                            q = f'SELECT DISTINCT "{col}", NULL FROM "{table}" WHERE "{col}" IS NOT NULL'
                        for tid, ts in con.execute(q):
                            bump(tid, ts)
            finally:
                con.close()
        return th

    def _history(self, env):
        p = os.path.join(self.root(env), "history.jsonl")
        if not os.path.exists(p):
            return p, []
        with open(p, "rb") as f:
            return p, f.read().splitlines(keepends=True)

    @staticmethod
    def _ts(line):
        try:
            rec = json.loads(line)
        except ValueError:
            return None
        t = rec.get("ts") if isinstance(rec, dict) else None
        return float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else None

    def _hits(self, env, cutoff):
        return {tid: e for tid, e in self.threads(env).items() if in_range(e[0], cutoff)}

    def scan(self, env, cutoff):
        try:
            hits = self._hits(env, cutoff)
            _p, lines = self._history(env)
        except (OSError, sqlite3.Error) as e:
            return Scan(None, notes=[str(e)])
        n = sum(1 for l in lines if l.strip() and in_range(self._ts(l), cutoff))
        size = sum(tree_size(e[1]) for e in hits.values() if e[1])
        return Scan(len(hits) + n, size, [f"{len(hits)} conversations, {n} prompts"])

    def clear(self, env, cutoff):
        hits = self._hits(env, cutoff)
        ids = list(hits)
        for _ts, path in hits.values():
            if path and os.path.lexists(path):
                os.unlink(path)
        for db in self.dbs(env):
            con = sqlite3.connect(db, timeout=5)
            try:
                with con:
                    for table, cols in self._thread_columns(con).items():
                        for col in cols:
                            for i in range(0, len(ids), 500):
                                chunk = ids[i:i + 500]
                                marks = ",".join("?" * len(chunk))
                                con.execute(f'DELETE FROM "{table}" WHERE "{col}" IN ({marks})', chunk)
            finally:
                con.close()
        idx = os.path.join(self.root(env), "session_index.jsonl")
        if os.path.exists(idx):
            with open(idx, "rb") as f:
                lines = f.read().splitlines(keepends=True)
            gone = set(ids)

            def keep(line):
                try:
                    return json.loads(line).get("id") not in gone
                except ValueError:
                    return True
            kept = [l for l in lines if keep(l)]
            if len(kept) != len(lines):
                atomic_write(idx, b"".join(kept))
        p, lines = self._history(env)
        hit = [bool(l.strip()) and in_range(self._ts(l), cutoff) for l in lines]
        if any(hit):
            atomic_write(p, b"".join(l for h, l in zip(hit, lines) if not h))
        return len(ids) + sum(hit)


# ------------------------------------------------------------- your own data

class ShellHistory(Item):
    """fish, zsh and bash history. Time ranges use each entry's own timestamp; a file
    written without timestamps (bash's default) is cleared only with All time."""
    key = "shell-history"
    title = "Shell history"
    subtitle = "Commands typed in fish, zsh and bash; open terminals may write theirs back"
    category = "own"
    default_on = False
    optional = True

    ZSH = re.compile(rb"^: (\d+):\d+;")
    BASH_TS = re.compile(rb"^#(\d{9,})$")
    FISH_CMD = re.compile(rb"^- cmd: ")
    FISH_WHEN = re.compile(rb"^  when: (\d+)")

    def files(self, env):
        cands = [("fish", os.path.join(env.data_home, "fish", "fish_history")),
                 ("zsh", os.path.join(env.home, ".zsh_history")),
                 ("zsh", os.path.join(env.home, ".histfile")),
                 ("bash", os.path.join(env.home, ".bash_history"))]
        return [(k, p) for k, p in cands if os.path.isfile(p)]

    def parse(self, kind, data):
        """(timestamped, [(ts|None, bytes)]) -- entries rejoin to the original bytes."""
        lines = data.splitlines(keepends=True)
        entries = []
        if kind == "fish":
            for l in lines:
                if self.FISH_CMD.match(l) or not entries:
                    entries.append([None, l])
                else:
                    entries[-1][1] += l
                    m = self.FISH_WHEN.match(l)
                    if m:
                        entries[-1][0] = int(m.group(1))
            return True, [tuple(e) for e in entries]
        if kind == "zsh":
            stamped = any(self.ZSH.match(l) for l in lines)
            if not stamped:
                return False, [(None, l) for l in lines]
            for l in lines:
                m = self.ZSH.match(l)
                if m or not entries:
                    entries.append([int(m.group(1)) if m else None, l])
                else:
                    entries[-1][1] += l
            return True, [tuple(e) for e in entries]
        # bash: "#<epoch>" precedes its command when HISTTIMEFORMAT was set
        stamped = any(self.BASH_TS.match(l.rstrip(b"\n")) for l in lines)
        if not stamped:
            return False, [(None, l) for l in lines]
        # every line up to the next "#<epoch>" belongs to that entry: with lithist a
        # command spans several lines, and leaving its tail behind keeps the secret
        pending = None
        for l in lines:
            m = self.BASH_TS.match(l.rstrip(b"\n"))
            if m:
                pending = [int(m.group(1)), l]
                entries.append(pending)
            elif pending is not None:
                pending[1] += l
            else:
                entries.append([None, l])
        return True, [tuple(e) for e in entries]

    def _plan(self, env, cutoff):
        """[(kind, path, kept_bytes, removed_count)] plus notes."""
        plans, notes = [], []
        for kind, p in self.files(env):
            with open(p, "rb") as f:
                data = f.read()
            stamped, entries = self.parse(kind, data)
            if cutoff is None:
                n = sum(1 for _t, b in entries if b.strip())
                plans.append((kind, p, b"", n))
                continue
            if not stamped:
                notes.append(f"{kind}: no timestamps, cleared only with All time")
                continue
            hit = [in_range(t, cutoff) for t, _b in entries]
            n = sum(1 for h, (_t, b) in zip(hit, entries) if h and b.strip())
            kept = b"".join(b for h, (_t, b) in zip(hit, entries) if not h)
            plans.append((kind, p, kept, n))
        return plans, notes

    def scan(self, env, cutoff):
        try:
            plans, notes = self._plan(env, cutoff)
        except OSError as e:
            return Scan(None, notes=[str(e)])
        notes = [f"{k}: {n}" for k, _p, _b, n in plans if n] + notes
        return Scan(sum(n for *_x, n in plans), notes=notes)

    def clear(self, env, cutoff):
        plans, _ = self._plan(env, cutoff)
        removed = 0
        for _k, p, kept, n in plans:
            if n:
                atomic_write(p, kept)
                removed += n
        return removed


class Screenshots(Item):
    key = "screenshots"
    title = "Screenshots"
    subtitle = "Pictures/Screenshots; deleted permanently, not moved to Trash"
    category = "own"
    default_on = False
    optional = True

    def path(self, env):
        name = "Screenshots"
        try:
            import gettext
            name = gettext.dgettext("gnome-shell", "Screenshots") or name
        except Exception:
            pass
        return os.path.join(env.pictures, name)

    def _hits(self, env, cutoff):
        d = self.path(env)
        try:
            names = os.listdir(d)
        except FileNotFoundError:
            return []
        out = []
        for n in names:
            p = os.path.join(d, n)
            if os.path.isfile(p) and not os.path.islink(p) and in_range(_mtime(p), cutoff):
                out.append(p)
        return out

    def scan(self, env, cutoff):
        try:
            hits = self._hits(env, cutoff)
        except OSError as e:
            return Scan(None, notes=[str(e)])
        return Scan(len(hits), sum(os.lstat(p).st_size for p in hits))

    def clear(self, env, cutoff):
        hits = self._hits(env, cutoff)
        for p in hits:
            os.unlink(p)
        return len(hits)


ITEMS = [
    GnomeRecent(), TextEditorRecent(), LibreOfficeRecent(), CodeEditorsRecent(), VlcRecent(),
    Clipboard(), Notifications(),
    Thumbnails(), FileMetadata(), SearchIndex(),
    Trash(),
    ClaudeCode(), ClaudeCodePrompts(), Codex(),
    ShellHistory(), Screenshots(),
]
BY_KEY = {i.key: i for i in ITEMS}
