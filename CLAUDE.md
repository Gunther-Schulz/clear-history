# clear-history — agent notes

GTK4/libadwaita tool that permanently deletes GNOME desktop traces. Humans: README.md.

## Rules (operator decisions, 2026-12-08)

- **Everything selectable.** Each item and each whole category can be ticked
  on/off; a time range applies where the store carries dates. Items that
  cannot be dated are offered with All time only, never guessed into a range.
- **Packaging:** PKGBUILD in the repo, not on the AUR yet. Release = tag
  `vX.Y.Z`, then a separate commit "PKGBUILD: sha256 for vX.Y.Z tarball".
- **Your own data is opt-in.** AI chat logs, shell history and screenshots are
  off by default; the confirm dialog names them.

## Design facts (each with its basis)

- **Three answers.** `scan()` returns a count, 0, or None = could not read; an
  unreadable store is never cleared. `run_item` reports cleared only after a
  re-read finds 0 (`core.py`, `run_item`).
- **Notifications are removed through the shell**, never by deleting the file:
  GNOME Shell holds them in memory and rewrites
  `~/.local/share/gnome-shell/notifications` on every change
  (gnome-shell 51.2 `js/ui/notificationDaemon.js`, `_saveNotifications`;
  `RemoveNotificationAsync` has no sender check). Probed live 2026-12-08: an
  added test notification appeared in the file (20 → 21) and RemoveNotification
  took it out again (→ 20).
- **Frequent apps are NOT clearable** while logged in: `shell-app-usage.c`
  saves in-memory scores every 5 min and turning `remember-app-usage` off does
  not clear them (gnome-shell 51.2, `update_enable_monitoring`).
- **Clipboard:** `wl-copy --clear` works on GNOME 51; `wl-paste --list-types`
  answers "Nothing is copied" with exit 1 afterwards (probed 2026-12-08).
  `wl-paste` infers the MIME type from an output FILE's name — never redirect
  it to a backup file without `--type`.
- **Recent lists** go through `GLib.BookmarkFile`, GTK's own parser, for
  writing. Dates come from the XML attributes, never GLib's getters: GLib stamps
  a missing date with the LOAD time, which puts an undated entry in every range.
  GLib drops entries with no registered application on save, so a ranged clear
  that would drop one refuses, and fixtures add an app.
- **Drive trash is attacker-writable.** Anyone who can write a drive's root can
  plant `.Trash-UID` as a symlink. Every level is lstat'ed: real dirs, owned by
  the user, the shared `.Trash` sticky (freedesktop trash spec).
- **A Codex conversation is a thread**: rollout file, `threads` row, every row
  in any `~/.codex/*.sqlite` table with a `thread_id` column (or
  `*_thread_id` in a `thread*` table), its `session_index.jsonl` line. Found
  from the schema, so new tables are covered. Schema read 2026-12-08 (state_5,
  thread_history_1, logs_2, memories_1, goals_1, queue_1).
- **Running Claude Code sessions** are kept by `sessions/<pid>.json` with a
  live pid, AND any transcript written in the last 5 minutes. The second guard
  exists because whether the pid record names the CURRENT transcript after
  `/clear` or for `claude -p` is unverified.
- **A deleting item never raises out of `run_item`**, and `removed` is what
  the re-read shows went, not what was attempted.

## Verify

```sh
python3 -m unittest discover -s tests      # fixture home; never touches the real one
python3 -m py_compile clear_history/*.py
CLEAR_HISTORY_SMOKE=1 ./clear-history      # opens the window, prints rows, toggles a category, quits; clears nothing
```

A change to a deleting path keeps its pair in `tests/test_items.py` (in range
removed, out of range kept) and the "clear did nothing → remaining" case.
