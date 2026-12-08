"""clear-history: clear GNOME desktop traces. No arguments opens the window.

  clear-history list  [--range R]                 what each item would clear
  clear-history clear [--range R] ITEM... [--yes]  without --yes: a dry run
  clear-history clear [--range R] --category C ...
Ranges: hour, day, week, month, all (default all).
Exit status of clear --yes: 0 every item verified empty, 1 something remained or
failed, 2 something could not be checked or was blocked.
"""

import argparse
import sys

from .core import RANGE_KEYS, cutoff_for, human_size, run_item, safe_scan
from .items import BY_KEY, CATEGORIES, ITEMS


def _describe(item, env, cutoff):
    if cutoff is not None and not item.supports_time:
        return "-", "all time only"
    try:
        reason = item.blocker(env)
    except Exception as e:
        reason = f"{type(e).__name__}: {e}"
    s = safe_scan(item, env, cutoff)
    count = "?" if s.count is None else str(s.count)
    extra = [x for x in (human_size(s.size) if s.size else "", "; ".join(s.notes), reason or "") if x]
    return count, " · ".join(extra)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        from .gui import main as gui_main
        return gui_main()
    from .system import system_env

    ap = argparse.ArgumentParser(prog="clear-history", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("list", "clear"):
        p = sub.add_parser(name)
        p.add_argument("--range", default="all", choices=RANGE_KEYS)
        if name == "clear":
            p.add_argument("items", nargs="*", help="item keys (see list)")
            p.add_argument("--category", action="append", default=[],
                           choices=[c[0] for c in CATEGORIES])
            p.add_argument("--yes", action="store_true", help="really clear")
    a = ap.parse_args(argv)
    env = system_env()
    cutoff = cutoff_for(a.range, env.now())

    if a.cmd == "list":
        for cat, label, _d in CATEGORIES:
            print(f"{label} [{cat}]")
            for item in (i for i in ITEMS if i.category == cat):
                count, extra = _describe(item, env, cutoff)
                print(f"  {'*' if item.default_on else ' '} {item.key:22} {count:>6}  {extra}")
        print("\n* = on by default in the window. ? = could not read.")
        return 0

    chosen = list(a.items)
    for cat in a.category:
        chosen += [i.key for i in ITEMS if i.category == cat and i.key not in chosen]
    unknown = [k for k in chosen if k not in BY_KEY]
    if unknown or not chosen:
        ap.error(f"unknown item(s): {', '.join(unknown)}" if unknown else "name items or --category")
    if not a.yes:
        print(f"Dry run ({a.range}); add --yes to clear:")
        for k in chosen:
            count, extra = _describe(BY_KEY[k], env, cutoff)
            print(f"  {k:22} {count:>6}  {extra}")
        return 0
    worst = 0
    for k in chosen:
        o = run_item(BY_KEY[k], env, cutoff)
        print(f"  {k:22} {o.status:10} removed {o.removed:<6} {o.message}")
        worst = max(worst, {"cleared": 0, "nothing": 0, "remaining": 1, "error": 1}.get(o.status, 2))
    return worst


if __name__ == "__main__":
    sys.exit(main())
