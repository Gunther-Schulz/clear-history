# Clear History

Clear the traces a GNOME desktop keeps, when you ask — like a browser's
"Clear browsing data", for the whole desktop. Tick items or whole categories,
pick a time range, see how much each would remove, then clear. Every item is
read back afterwards; a row says **✓ Cleared** only when the store is empty.

GNOME Shell 51, Wayland. GTK 4 + libadwaita.

## What it can clear

| Category | Item | Time range | On by default |
|---|---|---|---|
| Recently used files | GNOME recent files (Files → Recent, file dialogs) | yes | yes |
| | Text Editor's own recent list | yes | yes |
| | LibreOffice recent documents | all time only | yes |
| | VS Code / Cursor / VSCodium recent folders (and the editor's backup copy) | all time only | yes |
| | VLC recent media | all time only | yes |
| Desktop | Clipboard and middle-click selection | all time only | yes |
| | Saved notifications | yes | yes |
| Previews and indexes | Thumbnails | yes | yes |
| | Per-file metadata (gvfs: last page read, folder views) | all time only | yes |
| | Search index (LocalSearch; rebuilds itself) | all time only | no |
| Trash | Home trash and every local drive's `.Trash-UID` | yes (deletion date) | yes |
| AI chat logs | Claude Code conversations: transcript, edit backups, session environment, todos (running sessions and any transcript written in the last 5 minutes are kept) | yes | no |
| | Claude Code prompt history and pasted text | yes | no |
| | Codex CLI conversations: session file, every database row keyed by the thread, session index, prompt history | yes | no |
| Your own data | Shell history (fish, zsh, bash) | yes, where the file has timestamps | no |
| | Screenshots (deleted permanently) | yes | no |

Items that cannot be dated are offered only with **All time**. Apps that would
write their list back from memory (LibreOffice, VS Code/Cursor, VLC, Text Editor,
Codex) must be closed first; the row says so.

Not included: browser data (use the browser's own Clear browsing data), Claude
desktop and ChatGPT chats (stored on their servers), Cursor's AI chats and Zed
threads (inside app databases), GNOME's "frequent apps" (the shell keeps it in
memory and rewrites the file every few minutes, so it cannot be cleared while
you are logged in), and shader caches (no private content; clearing them makes
games stutter). Claude Code's own settings file (`~/.claude.json`) keeps a list
of project paths with their per-project settings; it is left alone. Text
Editor's session (open documents) and unsaved drafts are left alone too —
drafts are your unsaved work.

## Command line

```sh
clear-history                                  # the window
clear-history list --range day                 # what each item would clear
clear-history clear --range hour recent-files thumbnails          # dry run
clear-history clear --range hour --category files --yes           # really
```

Exit status of `clear --yes`: 0 every item checked empty, 1 something remained
or failed, 2 something was skipped or could not be checked.

## Install

Not on the AUR yet. From a checkout:

```sh
makepkg -si
```

## License

GPL-2.0-or-later
