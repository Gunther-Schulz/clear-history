"""The real session's backends, kept out of core so tests never reach them."""

import os
import signal
import subprocess

from .core import Env


class ShellNotifications:
    """GNOME Shell's org.gtk.Notifications service (js/ui/notificationDaemon.js)."""

    def remove(self, app_id, notification_id):
        from gi.repository import Gio, GLib
        Gio.bus_get_sync(Gio.BusType.SESSION, None).call_sync(
            "org.gtk.Notifications", "/org/gtk/Notifications", "org.gtk.Notifications",
            "RemoveNotification", GLib.Variant("(ss)", (app_id, notification_id)),
            None, Gio.DBusCallFlags.NONE, 5000, None)


def _terminate(pid):
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass  # gone already, or not ours (pids_named filters by uid; a race leaves it alone)


def system_env():
    in_session = bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
    return Env(run=subprocess.run if in_session else None,
               notifications=ShellNotifications() if in_session else None,
               signal_process=_terminate if in_session else None)
