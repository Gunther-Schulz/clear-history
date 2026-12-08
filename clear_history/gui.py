"""The window: a time range, categories with a whole-category checkbox, one row per item."""

import json
import os
import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from .core import RANGES, cutoff_for, human_size, run_item  # noqa: E402
from .items import CATEGORIES, ITEMS  # noqa: E402
from .system import system_env  # noqa: E402

APP_ID = "io.github.gunther_schulz.ClearHistory"
STATUS_WORD = {
    "cleared": "✓ Cleared", "nothing": "Nothing to clear", "remaining": "✗ Not fully cleared",
    "unverified": "? Cleared, not checked", "blocked": "Skipped", "error": "✗ Failed",
}


def settings_path(env):
    return os.path.join(env.config_home, "clear-history", "settings.json")


def load_settings(env):
    try:
        with open(settings_path(env)) as f:
            s = json.load(f)
        if isinstance(s, dict):
            return s
    except (OSError, ValueError):
        pass
    return {}


def save_settings(env, s):
    p = settings_path(env)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(s, f, indent=1)


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Clear History", default_width=600, default_height=820)
        self.env = system_env()
        saved = load_settings(self.env)
        self.range_key = saved.get("range", "all")
        if not isinstance(self.range_key, str) or self.range_key not in [r[0] for r in RANGES]:
            self.range_key = "all"
        checked = saved.get("checked")
        if isinstance(checked, list) and all(isinstance(k, str) for k in checked):
            self.checked = set(checked)
        else:   # missing or not ours: the defaults, never a crash
            self.checked = {i.key for i in ITEMS if i.default_on}
        self.scans = {}          # key -> (Scan|None, blocker|None)
        self.generation = 0      # newer scan supersedes older
        self.busy = False
        self.scanning = False    # counts on screen belong to an older range while True
        self._syncing = False

        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Count again")
        self.refresh_btn.connect("clicked", lambda *_: self.rescan())
        header.pack_start(self.refresh_btn)
        view.add_top_bar(header)

        self.toast = Adw.ToastOverlay()
        page = Adw.PreferencesPage()
        self.toast.set_child(page)
        view.set_content(self.toast)

        g = Adw.PreferencesGroup()
        self.range_row = Adw.ComboRow(title="Time range",
                                      model=Gtk.StringList.new([r[1] for r in RANGES]))
        self.range_row.set_selected([r[0] for r in RANGES].index(self.range_key))
        self.range_row.connect("notify::selected", self.on_range)
        g.add(self.range_row)
        page.add(g)

        self.rows = {}           # key -> (row, check)
        self.cat_checks = {}     # cat -> (expander, check)
        for cat, label, desc in CATEGORIES:
            items = [i for i in ITEMS if i.category == cat]
            group = Adw.PreferencesGroup()
            exp = Adw.ExpanderRow(title=label, subtitle=desc, expanded=True)
            ccheck = Gtk.CheckButton(valign=Gtk.Align.CENTER, tooltip_text=f"All of {label}")
            ccheck.connect("toggled", self.on_category, cat)
            exp.add_prefix(ccheck)
            self.cat_checks[cat] = (exp, ccheck)
            for item in items:
                row = Adw.ActionRow(title=item.title, subtitle=item.subtitle, subtitle_lines=3)
                check = Gtk.CheckButton(valign=Gtk.Align.CENTER, active=item.key in self.checked)
                check.connect("toggled", self.on_item, item.key)
                row.add_prefix(check)
                row.set_activatable_widget(check)
                count = Gtk.Label(css_classes=["dim-label", "numeric"], xalign=1)
                row.add_suffix(count)
                exp.add_row(row)
                self.rows[item.key] = (row, check, count)
            group.add(exp)
            page.add(group)

        bar = Gtk.Box(spacing=12, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.summary = Gtk.Label(xalign=0, hexpand=True, css_classes=["dim-label"])
        self.clear_btn = Gtk.Button(label="Clear…", css_classes=["destructive-action", "pill"])
        self.clear_btn.connect("clicked", self.on_clear)
        bar.append(self.summary)
        bar.append(self.clear_btn)
        view.add_bottom_bar(bar)
        self.set_content(view)
        self.rescan()

    # -------------------------------------------------------------- state
    @property
    def cutoff(self):
        return cutoff_for(self.range_key, self.env.now())

    def available(self, item):
        """Whether the row can be ticked under the current range and scan."""
        if self.cutoff is not None and not item.supports_time:
            return False
        scan, blocker = self.scans.get(item.key, (None, None))
        return blocker is None and scan is not None and scan.count is not None

    def selected(self):
        return [i for i in ITEMS if i.key in self.checked and self.available(i)
                and self.scans[i.key][0].count]

    def persist(self):
        save_settings(self.env, {"range": self.range_key, "checked": sorted(self.checked)})

    # ------------------------------------------------------------ scanning
    def rescan(self):
        self.generation += 1
        gen, cutoff = self.generation, self.cutoff
        self.scans = {}          # old counts belong to the old range: never clear from them
        self.scanning = True
        for key, (row, check, count) in self.rows.items():
            count.set_label("…")
        self.update_controls()

        def work():
            for item in ITEMS:
                if cutoff is not None and not item.supports_time:
                    result = (None, "Clears only with All time")
                else:
                    try:
                        result = (item.scan(self.env, cutoff), item.blocker(self.env))
                    except Exception as e:
                        result = (None, f"Could not read: {e}")
                GLib.idle_add(self.apply_scan, gen, item.key, result)
            GLib.idle_add(self.scan_done, gen)
        threading.Thread(target=work, daemon=True).start()

    def apply_scan(self, gen, key, result):
        if gen != self.generation:
            return False
        self.scans[key] = result
        self.render_row(key)
        return False

    def scan_done(self, gen):
        if gen == self.generation:
            self.scanning = False
            self.update_controls()
            if os.environ.get("CLEAR_HISTORY_SMOKE"):
                self.smoke_dump()
        return False

    def smoke_dump(self):
        """Print what the window shows, then exercise one category toggle and quit.
        Read-only: nothing is cleared."""
        for cat, label, _d in CATEGORIES:
            _exp, cc = self.cat_checks[cat]
            print(f"[{'x' if cc.get_active() else ('-' if cc.get_inconsistent() else ' ')}] {label}")
            for i in (i for i in ITEMS if i.category == cat):
                row, check, count = self.rows[i.key]
                sub = row.get_subtitle().split("\n")[1:]
                print(f"    [{'x' if check.get_active() else ' '}] {'' if row.get_sensitive() else '(off) '}"
                      f"{i.title}: {count.get_label().replace(chr(10), ' ')} {' | '.join(sub)}")
        print("summary:", self.summary.get_label())
        before = set(self.checked)
        _exp, cc = self.cat_checks["files"]
        self._syncing = False
        self.on_category(cc, "files")
        files_now = sorted(k for k in self.checked if k in {i.key for i in ITEMS if i.category == "files"})
        print("after toggling files:", files_now, "| summary:", self.summary.get_label())
        self.checked = before           # leave saved settings as they were
        self.persist()
        self.get_application().quit()

    def render_row(self, key, outcome=None):
        item = next(i for i in ITEMS if i.key == key)
        row, check, count = self.rows[key]
        scan, blocker = self.scans.get(key, (None, None))
        lines = [item.subtitle]
        if outcome is not None:
            word = STATUS_WORD.get(outcome.status, outcome.status)
            lines.append(f"{word}" + (f": {outcome.message}" if outcome.message else ""))
        elif blocker:
            lines.append(blocker)
        elif scan is None or scan.count is None:
            lines.append("Could not read" + (f": {'; '.join(scan.notes)}" if scan and scan.notes else ""))
        elif scan.notes:
            lines.append("; ".join(scan.notes))
        row.set_subtitle(GLib.markup_escape_text("\n".join(lines)))
        if scan is None or scan.count is None or blocker:
            count.set_label("")
        else:
            size = human_size(scan.size) if scan.size else ""
            count.set_label(f"{scan.count}" + (f"\n{size}" if size else ""))
        ok = self.available(item)
        row.set_sensitive(ok and not self.busy)
        self._syncing = True
        check.set_active(item.key in self.checked)
        self._syncing = False
        self.sync_category(item.category)

    def sync_category(self, cat):
        exp, ccheck = self.cat_checks[cat]
        items = [i for i in ITEMS if i.category == cat and self.available(i)]
        on = [i for i in items if i.key in self.checked]
        self._syncing = True
        ccheck.set_sensitive(bool(items) and not self.busy)
        ccheck.set_inconsistent(0 < len(on) < len(items))
        ccheck.set_active(bool(items) and len(on) == len(items))
        self._syncing = False

    def update_controls(self):
        sel = self.selected()
        n = sum(self.scans[i.key][0].count for i in sel)
        self.summary.set_label(f"{len(sel)} selected · {n} items" if sel else "Nothing selected")
        self.clear_btn.set_sensitive(bool(sel) and not self.busy and not self.scanning)
        self.refresh_btn.set_sensitive(not self.busy)
        self.range_row.set_sensitive(not self.busy)

    # ------------------------------------------------------------- events
    def on_range(self, row, _pspec):
        self.range_key = RANGES[row.get_selected()][0]
        self.persist()
        self.rescan()

    def on_item(self, check, key):
        if self._syncing:
            return
        (self.checked.add if check.get_active() else self.checked.discard)(key)
        self.persist()
        self.sync_category(next(i.category for i in ITEMS if i.key == key))
        self.update_controls()

    def on_category(self, ccheck, cat):
        if self._syncing:
            return
        items = [i for i in ITEMS if i.category == cat and self.available(i)]
        turn_on = not all(i.key in self.checked for i in items)
        for i in items:
            (self.checked.add if turn_on else self.checked.discard)(i.key)
            self._syncing = True
            self.rows[i.key][1].set_active(turn_on)
            self._syncing = False
        self.persist()
        self.sync_category(cat)
        self.update_controls()

    def on_clear(self, _btn):
        sel = self.selected()
        if not sel or self.scanning or self.busy:
            return
        range_label = RANGES[[r[0] for r in RANGES].index(self.range_key)][1]
        body = "\n".join(f"• {i.title}: {self.scans[i.key][0].count}" for i in sel)
        risky = [i.title for i in sel if i.category in ("ai", "own")]
        if risky:
            body += "\n\nThis includes your own data (" + ", ".join(risky) + ")."
        body += "\n\nThis cannot be undone."
        d = Adw.AlertDialog(heading=f"Clear {len(sel)} item(s) — {range_label}?", body=body)
        d.add_response("cancel", "Cancel")
        d.add_response("clear", "Clear")
        d.set_response_appearance("clear", Adw.ResponseAppearance.DESTRUCTIVE)
        d.set_default_response("cancel")
        d.set_close_response("cancel")
        shown = (self.range_key, self.generation)
        d.connect("response", lambda _d, r: r == "clear" and self.run_clear(sel, shown))
        d.present(self)

    def run_clear(self, sel, shown):
        if shown != (self.range_key, self.generation):
            self.toast.add_toast(Adw.Toast(title="The range changed — check the counts again", timeout=4))
            return
        self.busy = True
        cutoff = self.cutoff
        for key in self.rows:
            self.render_row(key)
        self.update_controls()

        def work():
            outcomes = []
            try:
                for item in sel:
                    o = run_item(item, self.env, cutoff)   # never raises
                    outcomes.append(o)
                    GLib.idle_add(self.render_row, item.key, o)
            finally:   # the window must come back whatever happened
                GLib.idle_add(self.clear_done, outcomes)
        threading.Thread(target=work, daemon=True).start()

    def clear_done(self, outcomes):
        self.busy = False
        bad = [o for o in outcomes if o.status not in ("cleared", "nothing")]
        msg = "Cleared and checked" if not bad else f"{len(bad)} item(s) need a look"
        self.toast.add_toast(Adw.Toast(title=msg, timeout=4))
        # counts again, but keep each row's outcome line until the next range change
        keep = {o.key: o for o in outcomes}
        self.generation += 1
        self.scanning = True
        gen, cutoff = self.generation, self.cutoff

        def work():
            for item in ITEMS:
                if cutoff is not None and not item.supports_time:
                    result = (None, "Clears only with All time")
                else:
                    try:
                        result = (item.scan(self.env, cutoff), item.blocker(self.env))
                    except Exception as e:
                        result = (None, f"Could not read: {e}")
                GLib.idle_add(self._apply_after, gen, item.key, result, keep.get(item.key))
            GLib.idle_add(self.scan_done, gen)
        threading.Thread(target=work, daemon=True).start()
        return False

    def _apply_after(self, gen, key, result, outcome):
        if gen != self.generation:
            return False
        self.scans[key] = result
        self.render_row(key, outcome)
        return False


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)

    def do_activate(self):
        win = self.props.active_window or Window(self)
        win.present()


def main():
    return App().run([sys.argv[0]])
