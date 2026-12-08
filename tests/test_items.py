"""Every item against a fixture home: a pair per verdict (in range removed, out of range
kept; a clear that did nothing must grade 'remaining', never 'cleared').

Run: python3 -m unittest discover -s tests -v
The real home is never touched: HOME and every XDG/CLAUDE/CODEX variable point into a
temp dir for the whole run, and every Env path is explicit.
"""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gi.repository import GLib  # noqa: E402

from clear_history.core import Env, cutoff_for, run_item  # noqa: E402
from clear_history import items as I  # noqa: E402

NOW = 1_800_000_000.0
OLD = NOW - 40 * 86400       # outside every range but "all"
NEW = NOW - 600              # inside "last hour"
UID = os.getuid()            # real: trash checks ownership, a build user is not 1000


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.home = os.path.join(t, "home")
        self.proc = os.path.join(t, "proc")
        self.mnt = os.path.join(t, "mnt")
        for d in (self.home, self.proc, self.mnt):
            os.makedirs(d)
        self.envpatch = mock.patch.dict(os.environ, {
            "HOME": self.home, "XDG_DATA_HOME": os.path.join(self.home, ".local/share"),
            "XDG_CACHE_HOME": os.path.join(self.home, ".cache"),
            "XDG_CONFIG_HOME": os.path.join(self.home, ".config")})
        self.envpatch.start()
        for var in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            os.environ.pop(var, None)
        self.killed = []
        self.env = Env(home=self.home, pictures=os.path.join(self.home, "Pictures"),
                       uid=UID, mounts=[self.mnt], proc=self.proc, now=lambda: NOW,
                       signal_process=self.killed.append)

    def tearDown(self):
        self.envpatch.stop()
        self.tmp.cleanup()

    def p(self, *parts):
        return os.path.join(self.home, *parts)

    def write(self, path, data, mtime=None):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb" if isinstance(data, bytes) else "w") as f:
            f.write(data)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def process(self, pid, comm, argv0=None):
        d = os.path.join(self.proc, str(pid))
        os.makedirs(os.path.join(d, "fd"), exist_ok=True)
        self.write(os.path.join(d, "comm"), comm + "\n")
        self.write(os.path.join(d, "cmdline"), (argv0 or comm).encode() + b"\0")

    def hour(self):
        return cutoff_for("hour", NOW)


class RecentFiles(Fixture):
    def make(self, path):
        bf = GLib.BookmarkFile()
        for uri, ts in (("file:///old.txt", OLD), ("file:///new.txt", NEW)):
            dt = GLib.DateTime.new_from_unix_utc(int(ts))
            bf.add_application(uri, "test", "true %u")  # GLib drops app-less items on save
            bf.set_added_date_time(uri, dt)
            bf.set_modified_date_time(uri, dt)
            bf.set_visited_date_time(uri, dt)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        bf.to_file(path)

    def uris(self, path):
        bf = GLib.BookmarkFile()
        bf.load_from_file(path)
        return sorted(bf.get_uris())

    def test_hour_removes_new_keeps_old(self):
        path = self.p(".local/share/recently-used.xbel")
        self.make(path)
        item = I.GnomeRecent()
        self.assertEqual(item.scan(self.env, self.hour()).count, 1)
        o = run_item(item, self.env, self.hour())
        self.assertEqual((o.status, o.removed), ("cleared", 1))
        self.assertEqual(self.uris(path), ["file:///old.txt"])

    def test_all_time_empties(self):
        path = self.p(".local/share/recently-used.xbel")
        self.make(path)
        o = run_item(I.GnomeRecent(), self.env, None)
        self.assertEqual((o.status, o.removed), ("cleared", 2))
        self.assertEqual(self.uris(path), [])

    def test_broken_file_is_not_wiped(self):
        path = self.write(self.p(".local/share/recently-used.xbel"), "<xbel><bookmark")
        o = run_item(I.GnomeRecent(), self.env, None)
        self.assertEqual(o.status, "error")
        with open(path) as f:
            self.assertEqual(f.read(), "<xbel><bookmark")

    def test_text_editor_blocked_while_running(self):
        self.make(self.p(".local/share/org.gnome.TextEditor/recently-used.xbel"))
        self.process(4242, "gnome-text-edit", "gnome-text-editor")
        self.assertEqual(run_item(I.TextEditorRecent(), self.env, None).status, "blocked")
        os.remove(os.path.join(self.proc, "4242", "comm"))
        os.remove(os.path.join(self.proc, "4242", "cmdline"))
        self.assertEqual(run_item(I.TextEditorRecent(), self.env, None).status, "cleared")


class Notifications(Fixture):
    def make(self, entries):
        apps = {}
        for app, nid, ts in entries:
            d = {"title": GLib.Variant("s", nid)}
            if ts is not None:
                d["timestamp"] = GLib.Variant("x", int(ts))
            apps.setdefault(app, []).append((nid, GLib.Variant("a{sv}", d)))
        v = GLib.Variant("a(sa(sv))", list(apps.items()))
        self.write(self.p(".local/share/gnome-shell/notifications"), v.get_data_as_bytes().get_data())

    class Shell:
        """Behaves like GNOME Shell: removing one rewrites the file without it."""
        def __init__(self, test, works=True):
            self.test, self.works, self.calls = test, works, []

        def remove(self, app, nid):
            self.calls.append((app, nid))
            if not self.works:
                return
            left = [e for e in I.Notifications().entries(self.test.env) if e[:2] != (app, nid)]
            self.test.make(left)

    def test_hour_removes_only_recent(self):
        self.make([("a.App", "old", OLD), ("a.App", "new", NEW), ("b.App", "nots", None)])
        self.env.notifications = self.Shell(self)
        o = run_item(I.Notifications(), self.env, self.hour())
        self.assertEqual((o.status, o.removed), ("cleared", 1))
        self.assertEqual(self.env.notifications.calls, [("a.App", "new")])
        left = sorted(n for _a, n, _t in I.Notifications().entries(self.env))
        self.assertEqual(left, ["nots", "old"])  # no timestamp: only "all time" takes it

    def test_shell_that_ignores_removal_grades_remaining(self):
        self.make([("a.App", "new", NEW)])
        self.env.notifications = self.Shell(self, works=False)
        o = run_item(I.Notifications(), self.env, None)
        self.assertEqual((o.status, o.remaining), ("remaining", 1))

    def test_truncated_file_is_could_not_read(self):
        self.make([("a.App", "new", NEW)])
        p = self.p(".local/share/gnome-shell/notifications")
        with open(p, "rb") as f:
            data = f.read()
        self.write(p, data[: len(data) // 2])
        self.env.notifications = self.Shell(self)
        self.assertEqual(run_item(I.Notifications(), self.env, None).status, "error")
        self.assertEqual(self.env.notifications.calls, [])


class Thumbnails(Fixture):
    def test_pair(self):
        old = self.write(self.p(".cache/thumbnails/large/a.png"), b"x", OLD)
        new = self.write(self.p(".cache/thumbnails/normal/b.png"), b"y", NEW)
        fail = self.write(self.p(".cache/thumbnails/fail/gnome-thumbnail-factory/c.png"), b"z", NEW)
        o = run_item(I.Thumbnails(), self.env, self.hour())
        self.assertEqual((o.status, o.removed), ("cleared", 2))
        self.assertTrue(os.path.exists(old))
        self.assertFalse(os.path.exists(new) or os.path.exists(fail))


class Trash(Fixture):
    def entry(self, td, name, when, is_dir=False):
        f = os.path.join(td, "files", name)
        if is_dir:
            os.makedirs(os.path.join(f, "sub"))
            self.write(os.path.join(f, "sub", "x"), "x")
        else:
            self.write(f, "data")
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(when))
        self.write(os.path.join(td, "info", name + ".trashinfo"),
                   f"[Trash Info]\nPath=/x/{name}\nDeletionDate={stamp}\n")
        return f

    def test_pair_across_home_and_drive(self):
        home_td = self.p(".local/share/Trash")
        drive_td = os.path.join(self.mnt, f".Trash-{UID}")
        old = self.entry(home_td, "old.txt", OLD)
        new = self.entry(home_td, "new", NEW, is_dir=True)
        dnew = self.entry(drive_td, "d.txt", NEW)
        orphan = self.write(os.path.join(drive_td, "files", "orphan"), "o")
        self.write(os.path.join(self.mnt, f".Trash-{UID + 1}", "info", "z.trashinfo"), "other user")
        o = run_item(I.Trash(), self.env, self.hour())
        self.assertEqual((o.status, o.removed), ("cleared", 2))
        self.assertTrue(os.path.exists(old) and os.path.exists(orphan))
        self.assertFalse(os.path.exists(new) or os.path.exists(dnew))
        self.assertFalse(os.path.exists(os.path.join(home_td, "info", "new.trashinfo")))
        o = run_item(I.Trash(), self.env, None)
        self.assertEqual((o.status, o.removed), ("cleared", 2))
        self.assertTrue(os.path.exists(os.path.join(self.mnt, f".Trash-{UID + 1}", "info", "z.trashinfo")))

    def test_planted_drive_trash_symlinks_are_refused(self):
        victim = os.path.join(self.tmp.name, "victim")
        self.write(os.path.join(victim, "files", "precious"), "keep")
        self.write(os.path.join(victim, "info", "precious.trashinfo"),
                   "[Trash Info]\nDeletionDate=2020-01-01T00:00:00\n")
        os.symlink(victim, os.path.join(self.mnt, f".Trash-{UID}"))      # per-user dir is a link
        shared = os.path.join(self.mnt, ".Trash")
        os.makedirs(shared)
        os.chmod(shared, 0o1777)
        os.symlink(victim, os.path.join(shared, str(UID)))                 # .Trash/UID is a link
        mnt2 = os.path.join(self.tmp.name, "mnt2")
        os.makedirs(mnt2)
        os.symlink(victim, os.path.join(mnt2, ".Trash"))                   # .Trash itself is a link
        self.env._mounts = [self.mnt, mnt2]
        self.assertEqual(I.Trash().dirs(self.env), [])
        self.assertEqual(run_item(I.Trash(), self.env, None).status, "nothing")
        self.assertTrue(os.path.exists(os.path.join(victim, "files", "precious")))

    def test_shared_trash_needs_sticky_bit(self):
        shared = os.path.join(self.mnt, ".Trash")
        self.entry(os.path.join(shared, str(UID)), "x", NEW)
        os.chmod(shared, 0o777)
        self.assertEqual(I.Trash().dirs(self.env), [])
        os.chmod(shared, 0o1777)
        self.assertEqual(I.Trash().dirs(self.env), [os.path.join(shared, str(UID))])

    def test_symlink_in_trash_does_not_follow(self):
        outside = self.write(os.path.join(self.tmp.name, "keep", "precious"), "keep")
        td = self.p(".local/share/Trash")
        os.makedirs(os.path.join(td, "files"))
        os.symlink(os.path.dirname(outside), os.path.join(td, "files", "link"))
        self.write(os.path.join(td, "info", "link.trashinfo"), "[Trash Info]\nDeletionDate=2020-01-01T00:00:00\n")
        self.assertEqual(run_item(I.Trash(), self.env, None).status, "cleared")
        self.assertTrue(os.path.exists(outside))


class ShellHistory(Fixture):
    def test_fish_zsh_by_timestamp_bash_without_skipped(self):
        fish = self.write(self.p(".local/share/fish/fish_history"),
                          f"- cmd: old\n  when: {int(OLD)}\n- cmd: new\n  when: {int(NEW)}\n  paths:\n    - /x\n")
        zsh = self.write(self.p(".zsh_history"),
                         f": {int(OLD)}:0;old\n: {int(NEW)}:0;new \\\nline2\n".encode())
        bash = self.write(self.p(".bash_history"), "ls\ncd /\n")
        o = run_item(I.ShellHistory(), self.env, self.hour())
        self.assertEqual((o.status, o.removed), ("cleared", 2))
        self.assertIn("bash: no timestamps", o.message)
        with open(fish) as f:
            self.assertEqual(f.read(), f"- cmd: old\n  when: {int(OLD)}\n")
        with open(zsh) as f:
            self.assertEqual(f.read(), f": {int(OLD)}:0;old\n")
        with open(bash) as f:
            self.assertEqual(f.read(), "ls\ncd /\n")
        o = run_item(I.ShellHistory(), self.env, None)
        self.assertEqual((o.status, o.removed), ("cleared", 4))
        for p in (fish, zsh, bash):
            self.assertEqual(os.path.getsize(p), 0)

    def test_symlinked_history_is_cleared_through_the_link(self):
        target = self.write(os.path.join(self.tmp.name, "dotfiles", "zsh_history"),
                            f": {int(NEW)}:0;secret\n".encode())
        link = self.p(".zsh_history")
        os.symlink(target, link)
        o = run_item(I.ShellHistory(), self.env, self.hour())
        self.assertEqual((o.status, o.removed), ("cleared", 1))
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.path.getsize(target), 0)

    def test_bash_with_timestamps(self):
        bash = self.write(self.p(".bash_history"), f"#{int(OLD)}\nold\n#{int(NEW)}\nnew\n")
        o = run_item(I.ShellHistory(), self.env, self.hour())
        self.assertEqual(o.removed, 1)
        with open(bash) as f:
            self.assertEqual(f.read(), f"#{int(OLD)}\nold\n")


class LibreOffice(Fixture):
    XCU = ('<?xml version="1.0" encoding="UTF-8"?>\n<oor:items xmlns:oor="http://openoffice.org/2001/registry">\n'
           '<item oor:path="/a"><prop oor:name="Keep"><value>1</value></prop></item>\n'
           '<item oor:path="/org.openoffice.Office.Histories/Histories/org.openoffice.Office.Histories:'
           'HistoryInfo[\'PickList\']/ItemList"><node oor:name="file:///doc.odt" oor:op="replace"></node></item>\n'
           '<item oor:path="/org.openoffice.Office.Histories/Histories/org.openoffice.Office.Histories:'
           'HistoryInfo[\'PickList\']/OrderList"><node oor:name="0" oor:op="replace"></node></item>\n'
           '</oor:items>\n')

    def test_removes_picklist_keeps_settings(self):
        p = self.write(self.p(".config/libreoffice/4/user/registrymodifications.xcu"), self.XCU)
        self.process(77, "soffice.bin")
        self.assertEqual(run_item(I.LibreOfficeRecent(), self.env, None).status, "blocked")
        os.remove(os.path.join(self.proc, "77", "comm"))
        os.remove(os.path.join(self.proc, "77", "cmdline"))
        o = run_item(I.LibreOfficeRecent(), self.env, None)
        self.assertEqual((o.status, o.removed), ("cleared", 1))
        with open(p) as f:
            text = f.read()
        self.assertIn('oor:name="Keep"', text)
        self.assertNotIn("PickList", text)

    def test_never_writes_unparseable(self):
        bad = self.XCU.replace("</oor:items>\n", "")
        p = self.write(self.p(".config/libreoffice/4/user/registrymodifications.xcu"), bad)
        self.assertEqual(run_item(I.LibreOfficeRecent(), self.env, None).status, "error")
        with open(p) as f:
            self.assertEqual(f.read(), bad)


class CodeEditors(Fixture):
    def test_clears_recent_keeps_other_state(self):
        p = self.p(".config/Cursor/User/globalStorage/state.vscdb")
        os.makedirs(os.path.dirname(p))
        con = sqlite3.connect(p)
        con.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
        con.execute("INSERT INTO ItemTable VALUES (?,?)", (I.CodeEditorsRecent.KEY,
                    json.dumps({"entries": [{"folderUri": "file:///a"}, {"fileUri": "file:///b"}]})))
        con.execute("INSERT INTO ItemTable VALUES ('other', 'keep')")
        con.commit()
        con.close()
        o = run_item(I.CodeEditorsRecent(), self.env, None)
        self.assertEqual((o.status, o.removed), ("cleared", 2))
        con = sqlite3.connect(p)
        self.assertEqual(con.execute("SELECT key FROM ItemTable").fetchall(), [("other",)])
        con.close()
        self.process(9, "cursor")
        self.assertEqual(run_item(I.CodeEditorsRecent(), self.env, None).status, "blocked")


class Vlc(Fixture):
    def test_clears_recents_section_only(self):
        p = self.write(self.p(".config/vlc/vlc-qt-interface.conf"),
                       "[General]\nlist=keep\n[RecentsMRL]\nlist=file:///a.mp4, file:///b.mp4\ntimes=0, 0\n[Other]\nx=1\n")
        o = run_item(I.VlcRecent(), self.env, None)
        self.assertEqual((o.status, o.removed), ("cleared", 2))
        with open(p) as f:
            self.assertEqual(f.read(), "[General]\nlist=keep\n[RecentsMRL]\n[Other]\nx=1\n")


class Clipboard(Fixture):
    class WlClipboard:
        def __init__(self, works=True):
            self.filled = {False: True, True: True}  # primary? -> has content
            self.works = works

        def __call__(self, argv, **kw):
            primary = "--primary" in argv
            if argv[0] == "wl-copy":
                if self.works:
                    self.filled[primary] = False
                return mock.Mock(returncode=0, stdout="", stderr="")
            if self.filled[primary]:
                return mock.Mock(returncode=0, stdout="text/plain\n", stderr="")
            return mock.Mock(returncode=1, stdout="", stderr="Nothing is copied\n")

    def test_pair(self):
        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}):
            self.env.run = self.WlClipboard()
            o = run_item(I.Clipboard(), self.env, None)
            self.assertEqual((o.status, o.removed), ("cleared", 2))
            self.env.run = self.WlClipboard(works=False)
            self.assertEqual(run_item(I.Clipboard(), self.env, None).status, "remaining")

    def test_unknown_wl_paste_answer_is_could_not_read(self):
        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}):
            self.env.run = lambda *a, **k: mock.Mock(returncode=1, stdout="", stderr="Failed to connect")
            self.assertEqual(run_item(I.Clipboard(), self.env, None).status, "error")


class FileMetadata(Fixture):
    def test_removes_then_stops_daemon(self):
        self.write(self.p(".local/share/gvfs-metadata/home"), b"db")
        self.write(self.p(".local/share/gvfs-metadata/home-1.log"), b"log")
        self.process(555, "gvfsd-metadata")
        self.process(556, "gvfsd-metadata-x")
        self.env.uid = UID + 1                       # another user's daemon: never signalled
        self.assertEqual(self.env.pids_named("gvfsd-metadata"), [])
        self.env.uid = UID
        o = run_item(I.FileMetadata(), self.env, None)
        self.assertEqual((o.status, o.removed), ("cleared", 2))
        self.assertEqual(self.killed, [555])


class SearchIndex(Fixture):
    def runner(self, deletes):
        calls = []
        db = self.p(".cache/tracker3/files/meta.db")

        def run(argv, **kw):
            calls.append(argv)
            if argv[:2] == ["localsearch", "reset"] and deletes:
                os.remove(db)
            return mock.Mock(returncode=0, stderr="")
        return run, calls

    def test_pair(self):
        self.write(self.p(".cache/tracker3/files/meta.db"), b"db")
        self.env.run, calls = self.runner(deletes=True)
        o = run_item(I.SearchIndex(), self.env, None)
        self.assertEqual(o.status, "cleared")
        self.assertEqual(calls[-1][:3], ["systemctl", "--user", "start"])  # indexer restarted
        self.write(self.p(".cache/tracker3/files/meta.db"), b"db")
        self.env.run, _ = self.runner(deletes=False)
        self.assertEqual(run_item(I.SearchIndex(), self.env, None).status, "remaining")


class ClaudeCode(Fixture):
    def session(self, sid, ts):
        proj = self.p(".claude/projects/-home-x")
        self.write(os.path.join(proj, sid + ".jsonl"), "{}\n", ts)
        self.write(os.path.join(proj, sid, "subagents", "a.jsonl"), "{}\n")
        os.utime(os.path.join(proj, sid), (ts, ts))
        self.write(self.p(".claude/file-history", sid, "backup"), "b")
        os.utime(self.p(".claude/file-history", sid), (ts, ts))

    def test_pair_and_live_session_kept(self):
        old, new, live = ("11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222",
                          "33333333-3333-3333-3333-333333333333")
        self.session(old, OLD)
        self.session(new, NEW)
        self.session(live, NEW)
        self.write(self.p(".claude/sessions/4321.json"), json.dumps({"pid": 4321, "sessionId": live}))
        self.process(4321, "claude")
        o = run_item(I.ClaudeCode(), self.env, self.hour())
        self.assertEqual((o.status, o.removed), ("cleared", 1))
        self.assertIn("1 running session(s) kept", o.message)
        proj = self.p(".claude/projects/-home-x")
        self.assertTrue(os.path.exists(os.path.join(proj, old + ".jsonl")))
        self.assertFalse(os.path.exists(os.path.join(proj, new + ".jsonl")))
        self.assertFalse(os.path.exists(os.path.join(proj, new)))
        self.assertFalse(os.path.exists(self.p(".claude/file-history", new)))
        self.assertTrue(os.path.exists(os.path.join(proj, live + ".jsonl")))
        # the session ends: no longer protected
        os.remove(os.path.join(self.proc, "4321", "comm"))
        os.rmdir(os.path.join(self.proc, "4321", "fd"))
        os.remove(os.path.join(self.proc, "4321", "cmdline"))
        os.rmdir(os.path.join(self.proc, "4321"))
        self.assertEqual(run_item(I.ClaudeCode(), self.env, None).removed, 2)

    def test_prompt_history(self):
        h = self.write(self.p(".claude/history.jsonl"),
                       json.dumps({"display": "old", "timestamp": int(OLD * 1000)}) + "\n"
                       + json.dumps({"display": "new", "timestamp": int(NEW * 1000)}) + "\n")
        self.write(self.p(".claude/paste-cache/x.txt"), "p", NEW)
        o = run_item(I.ClaudeCodePrompts(), self.env, self.hour())
        self.assertEqual((o.status, o.removed), ("cleared", 2))
        with open(h) as f:
            self.assertEqual([json.loads(l)["display"] for l in f], ["old"])


class Codex(Fixture):
    A = "aaaaaaaa-0000-0000-0000-000000000001"   # old thread
    B = "bbbbbbbb-0000-0000-0000-000000000002"   # new thread
    C = "cccccccc-0000-0000-0000-000000000003"   # only left in thread_history (no rollout, no threads row)

    def build(self):
        old = self.write(self.p(f".codex/sessions/2026/01/01/rollout-2026-01-01T00-00-00-{self.A}.jsonl"), "{}", OLD)
        new = self.write(self.p(f".codex/sessions/2026/12/08/rollout-2026-12-08T00-00-00-{self.B}.jsonl"), "{}", NEW)
        st = sqlite3.connect(self.p(".codex/state_5.sqlite"))
        st.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER)")
        st.execute("CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT)")
        st.execute("CREATE TABLE rollout_migration_state (migration_id TEXT, last_checked_thread_id TEXT)")
        st.executemany("INSERT INTO threads VALUES (?,?,?)", [(self.A, old, int(OLD)), (self.B, new, int(NEW))])
        st.execute("INSERT INTO thread_spawn_edges VALUES (?,?)", (self.A, self.B))
        st.execute("INSERT INTO rollout_migration_state VALUES ('m1', ?)", (self.B,))
        st.commit()
        st.close()
        th = sqlite3.connect(self.p(".codex/thread_history_1.sqlite"))
        th.execute("CREATE TABLE thread_items (thread_id TEXT, item_id TEXT, created_at_ms INTEGER, item_json TEXT)")
        th.executemany("INSERT INTO thread_items VALUES (?,?,?,?)", [
            (self.A, "1", int(OLD * 1000), "old text"), (self.B, "2", int(NEW * 1000), "new text"),
            (self.C, "3", int(NEW * 1000), "stray text")])
        th.commit()
        th.close()
        lg = sqlite3.connect(self.p(".codex/logs_2.sqlite"))
        lg.execute("CREATE TABLE logs (id INTEGER, ts INTEGER, feedback_log_body TEXT, thread_id TEXT)")
        lg.executemany("INSERT INTO logs VALUES (?,?,?,?)", [(1, 0, "b", self.B), (2, 0, "none", None)])
        lg.commit()
        lg.close()
        self.write(self.p(".codex/session_index.jsonl"),
                   json.dumps({"id": self.A, "thread_name": "old"}) + "\n" + json.dumps({"id": self.B, "thread_name": "new"}) + "\n")
        self.write(self.p(".codex/history.jsonl"),
                   json.dumps({"ts": int(OLD), "text": "o"}) + "\n" + json.dumps({"ts": int(NEW), "text": "n"}) + "\n")
        return old, new

    def rows(self, db, q):
        con = sqlite3.connect(self.p(".codex", db))
        try:
            return con.execute(q).fetchall()
        finally:
            con.close()

    def test_hour_removes_the_new_thread_everywhere(self):
        old, new = self.build()
        o = run_item(I.Codex(), self.env, self.hour())
        self.assertEqual((o.status, o.removed), ("cleared", 3))   # B, C, one prompt
        self.assertTrue(os.path.exists(old))
        self.assertFalse(os.path.exists(new))
        self.assertEqual(self.rows("state_5.sqlite", "SELECT id FROM threads"), [(self.A,)])
        self.assertEqual(self.rows("state_5.sqlite", "SELECT * FROM thread_spawn_edges"), [])
        self.assertEqual(self.rows("state_5.sqlite", "SELECT * FROM rollout_migration_state"), [("m1", self.B)])
        self.assertEqual(self.rows("thread_history_1.sqlite", "SELECT thread_id FROM thread_items"), [(self.A,)])
        self.assertEqual(self.rows("logs_2.sqlite", "SELECT id FROM logs"), [(2,)])
        with open(self.p(".codex/session_index.jsonl")) as f:
            self.assertEqual([json.loads(l)["id"] for l in f], [self.A])
        with open(self.p(".codex/history.jsonl")) as f:
            self.assertEqual([json.loads(l)["text"] for l in f], ["o"])

    def test_rows_left_behind_grade_remaining(self):
        self.build()
        real = I.Codex._thread_columns
        with mock.patch.object(I.Codex, "_thread_columns",
                               staticmethod(lambda con: {k: v for k, v in real(con).items() if k != "thread_items"})):
            o = I.Codex().clear(self.env, self.hour())
        self.assertGreater(o, 0)
        self.assertEqual(I.Codex().verify(self.env, self.hour()).count, 2)  # B and C still in thread_items


class Screenshots(Fixture):
    def test_pair(self):
        d = I.Screenshots().path(self.env)   # translated folder name under any locale
        old = self.write(os.path.join(d, "a.png"), b"a", OLD)
        new = self.write(os.path.join(d, "b.png"), b"b", NEW)
        o = run_item(I.Screenshots(), self.env, self.hour())
        self.assertEqual((o.status, o.removed), ("cleared", 1))
        self.assertTrue(os.path.exists(old))
        self.assertFalse(os.path.exists(new))


class ReviewFindings(Fixture):
    """One pair per defect the 2026-12-08 review found."""

    def test_non_object_json_lines_do_not_crash(self):                       # M3
        self.write(self.p(".claude/history.jsonl"),
                   "[]\n1\n" + json.dumps({"display": "new", "timestamp": int(NEW * 1000)}) + "\n")
        self.write(self.p(".codex/history.jsonl"), "[]\n" + json.dumps({"ts": int(NEW)}) + "\n")
        self.assertEqual(run_item(I.ClaudeCodePrompts(), self.env, self.hour()).status, "cleared")
        self.assertEqual(run_item(I.Codex(), self.env, self.hour()).status, "cleared")
        with open(self.p(".claude/history.jsonl")) as f:
            self.assertEqual(f.read(), "[]\n1\n")

    def test_absurd_pid_record_is_ignored(self):                              # M3
        self.write(self.p(".claude/sessions/1.json"), '{"pid": 1e999, "sessionId": "x"}')
        self.assertEqual(I.ClaudeCode().live_sessions(self.env), set())

    def test_raising_item_becomes_an_outcome(self):                           # M3
        class Boom(I.Thumbnails):
            def blocker(self, env):
                raise RuntimeError("boom")
        o = run_item(Boom(), self.env, None)
        self.assertEqual((o.status, o.message), ("error", "RuntimeError: boom"))

    def test_read_only_tree_in_trash_is_removed_whole(self):                  # M5
        td = self.p(".local/share/Trash")
        Trash.entry(self, td, "gomod", NEW, is_dir=True)
        ro = os.path.join(td, "files", "gomod", "sub")
        os.chmod(ro, 0o555)
        try:
            o = run_item(I.Trash(), self.env, None)
        finally:
            if os.path.exists(ro):
                os.chmod(ro, 0o755)
        self.assertEqual((o.status, o.removed), ("cleared", 1))
        self.assertFalse(os.path.exists(os.path.join(td, "files", "gomod")))
        self.assertFalse(os.path.exists(os.path.join(td, "info", "gomod.trashinfo")))

    def test_failed_entry_keeps_its_record_and_others_go(self):              # M5
        td = self.p(".local/share/Trash")
        Trash.entry(self, td, "a.txt", NEW)
        Trash.entry(self, td, "b.txt", NEW)
        real, failed = I.remove_path, []
        def flaky(p):                      # the FIRST entry processed fails, whichever it is
            if not failed:
                failed.append(os.path.basename(p))
                raise PermissionError(13, "Permission denied")
            real(p)
        with mock.patch.object(I, "remove_path", flaky):
            o = run_item(I.Trash(), self.env, None)
        self.assertEqual((o.status, o.removed, o.remaining), ("error", 1, 1))
        bad = failed[0]
        good = ({"a.txt", "b.txt"} - {bad}).pop()
        self.assertTrue(os.path.exists(os.path.join(td, "files", bad)))
        self.assertTrue(os.path.exists(os.path.join(td, "info", bad + ".trashinfo")))
        self.assertFalse(os.path.exists(os.path.join(td, "files", good)))

    def test_dotdot_trashinfo_never_reaches_rmtree(self):                     # L1
        td = self.p(".local/share/Trash")
        keep = Trash.entry(self, td, "old.txt", OLD)
        for bad in ("...trashinfo", "..trashinfo"):
            self.write(os.path.join(td, "info", bad), "[Trash Info]\nDeletionDate=2099-01-01T00:00:00\n")
        o = run_item(I.Trash(), self.env, self.hour())
        self.assertEqual(o.status, "nothing")
        self.assertTrue(os.path.exists(keep))

    def test_directorysizes_entry_goes_with_its_folder(self):                 # L4
        td = self.p(".local/share/Trash")
        Trash.entry(self, td, "new dir", NEW, is_dir=True)
        Trash.entry(self, td, "olddir", OLD, is_dir=True)
        self.write(os.path.join(td, "directorysizes"), "10 1 new%20dir\n20 2 olddir\n")
        run_item(I.Trash(), self.env, self.hour())
        with open(os.path.join(td, "directorysizes")) as f:
            self.assertEqual(f.read(), "20 2 olddir\n")

    def test_code_backup_db_is_cleared_too(self):                             # M6
        for suffix in ("", ".backup"):
            p = self.p(".config/Code/User/globalStorage/state.vscdb" + suffix)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            con = sqlite3.connect(p)
            con.execute("CREATE TABLE ItemTable (key TEXT UNIQUE, value BLOB)")
            con.execute("INSERT INTO ItemTable VALUES (?,?)", (I.CodeEditorsRecent.KEY, '{"entries":[{}]}'))
            con.commit()
            con.close()
        o = run_item(I.CodeEditorsRecent(), self.env, None)
        self.assertEqual((o.status, o.removed), ("cleared", 2))

    def test_claude_session_side_folders_and_empty_project(self):            # M7
        sid = "44444444-4444-4444-4444-444444444444"
        self.write(self.p(".claude/projects/-home-secret-project", sid + ".jsonl"), "{}", OLD)
        env_d = self.p(".claude/session-env", sid)
        os.makedirs(env_d)
        todo = self.write(self.p(".claude/todos", f"{sid}-agent-{sid}.json"), "[]", OLD)
        o = run_item(I.ClaudeCode(), self.env, None)
        self.assertEqual((o.status, o.removed), ("cleared", 1))
        self.assertFalse(os.path.exists(env_d) or os.path.exists(todo))
        self.assertFalse(os.path.exists(self.p(".claude/projects/-home-secret-project")))

    def test_recently_written_transcript_is_kept(self):                       # unverified-risk guard
        sid = "55555555-5555-5555-5555-555555555555"
        self.write(self.p(".claude/projects/-x", sid + ".jsonl"), "{}", NOW - 60)
        self.assertEqual(run_item(I.ClaudeCode(), self.env, None).status, "nothing")

    def test_undated_recent_entry_is_not_in_a_range(self):                   # L2b
        path = self.p(".local/share/recently-used.xbel")
        self.write(path, '<?xml version="1.0"?>\n<xbel version="1.0" '
                   'xmlns:bookmark="http://www.freedesktop.org/standards/desktop-bookmarks">\n'
                   '<bookmark href="file:///undated"><info><metadata owner="http://freedesktop.org">'
                   '<bookmark:applications><bookmark:application name="t" exec="t" '
                   'modified="2020-01-01T00:00:00Z" count="1"/></bookmark:applications>'
                   '</metadata></info></bookmark>\n</xbel>\n')
        # GLib stamps a missing date with the REAL load time, so the range must be the real clock's
        real_hour = cutoff_for("hour", time.time())
        self.assertEqual(I.GnomeRecent().scan(self.env, real_hour).count, 0)
        self.assertEqual(I.GnomeRecent().scan(self.env, None).count, 1)

    def test_appless_entry_would_be_dropped_so_nothing_changes(self):        # L2a
        path = self.p(".local/share/recently-used.xbel")
        RecentFiles.make(self, path)
        with open(path) as f:
            text = f.read()
        text = text.replace("</xbel>", '<bookmark href="file:///noapp" added="2020-01-01T00:00:00Z" '
                            'modified="2020-01-01T00:00:00Z" visited="2020-01-01T00:00:00Z"/>\n</xbel>')
        self.write(path, text)
        o = run_item(I.GnomeRecent(), self.env, self.hour())
        self.assertEqual(o.status, "error")
        with open(path) as f:
            self.assertEqual(f.read(), text)

    def test_bash_multiline_entry_goes_whole(self):                           # L3
        bash = self.write(self.p(".bash_history"),
                          f"#{int(OLD)}\nold\n#{int(NEW)}\nfor i in 1; do\necho secret\ndone\n")
        o = run_item(I.ShellHistory(), self.env, self.hour())
        self.assertEqual(o.removed, 1)
        with open(bash) as f:
            self.assertEqual(f.read(), f"#{int(OLD)}\nold\n")

    def test_removed_counts_what_the_reread_shows(self):                      # L5
        self.make_notes = Notifications.make
        Notifications.make(self, [("a.App", "x", NEW), ("a.App", "y", NEW)])

        class Half:
            def __init__(s):
                s.done = False

            def remove(s, app, nid):
                if not s.done:
                    s.done = True
                    left = [e for e in I.Notifications().entries(self.env) if e[1] != nid]
                    Notifications.make(self, left)
        self.env.notifications = Half()
        o = run_item(I.Notifications(), self.env, None)
        self.assertEqual((o.status, o.removed, o.remaining), ("remaining", 1, 1))


class Ranges(Fixture):
    def test_all_time_only_items_refuse_a_range(self):
        for item in I.ITEMS:
            if not item.supports_time:
                self.assertEqual(run_item(item, self.env, self.hour()).status, "blocked", item.key)

    def test_registry(self):
        keys = [i.key for i in I.ITEMS]
        self.assertEqual(len(keys), len(set(keys)))
        cats = {c[0] for c in I.CATEGORIES}
        for i in I.ITEMS:
            self.assertIn(i.category, cats, i.key)
        for c in cats:
            self.assertTrue(any(i.category == c for i in I.ITEMS), c)


if __name__ == "__main__":
    unittest.main()
