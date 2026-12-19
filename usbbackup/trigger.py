"""Start a backup when the drive is plugged in (a systemd --user path unit).

A systemd --user path unit watches where the desktop mounts drives
(/run/media/$USER, /media/$USER). When anything appears there, the service
checks for the linked drive's hidden file and backs up once per plug-in.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

from . import config, drive as drivemod, engine

UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
NAME = "usb-backup"
APP_ID = "io.github.mnavas.UsbBackup"
LAUNCHER = Path(__file__).resolve().parent.parent / "usb-backup"


def _systemctl(*args: str) -> bool:
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True,
                              timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _watch_dirs() -> list[str]:
    user = os.environ.get("USER") or Path.home().name
    return [f"/run/media/{user}", f"/media/{user}"]


def install(label: str | None = None) -> bool:
    """Switch on "back up when the drive is plugged in".

    One watcher for every drive: when anything is mounted under the usual
    places, the service checks whether it's the linked drive (by its hidden
    file) and backs up once per plug-in. Re-running this is harmless.
    """
    if os.environ.get("USB_BACKUP_HOME"):       # tests never touch systemd
        return True
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    watches = "\n".join(f"PathChanged={d}" for d in _watch_dirs())
    (UNIT_DIR / f"{NAME}.path").write_text(f"""[Unit]
Description=USB Backup: notice when a drive is plugged in

[Path]
{watches}
Unit={NAME}.service

[Install]
WantedBy=default.target
""")
    (UNIT_DIR / f"{NAME}.service").write_text(f"""[Unit]
Description=USB Backup: back up if the linked drive was plugged in

[Service]
Type=oneshot
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=infinity
ExecStart="{LAUNCHER}" --plugged
""")
    _systemctl("daemon-reload")
    ok = _systemctl("enable", f"{NAME}.path")
    _systemctl("restart", f"{NAME}.path")
    return ok


def remove() -> None:
    _systemctl("disable", "--now", f"{NAME}.path")
    for ext in ("path", "service"):
        (UNIT_DIR / f"{NAME}.{ext}").unlink(missing_ok=True)
    _systemctl("daemon-reload")


def installed() -> bool:
    return (UNIT_DIR / f"{NAME}.path").exists()


def notify(title: str, body: str, show_action: bool = True) -> threading.Thread:
    """Desktop notification; clicking it opens the window."""
    def go():
        cmd = ["notify-send", "-a", "USB Backup", "-i", APP_ID, title, body]
        if show_action:
            cmd[1:1] = ["-A", "default=Show", "-A", "show=Show details", "--wait"]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=3600).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return
        if out in ("default", "show"):
            open_window()
    t = threading.Thread(target=go, daemon=True)
    t.start()
    return t


def open_window() -> None:
    try:
        subprocess.Popen([str(LAUNCHER)], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def summary(run: engine.Run) -> tuple[str, str]:
    t = run.totals
    if run.status in ("done", "partial"):
        if t["files"] == 0 and t["deleted"] == 0:
            title, body = "Backup up to date", f"Nothing had changed since the last backup to {run.drive}."
        else:
            bits = [f"{t['files']} file{'s' if t['files'] != 1 else ''} ({drivemod.human(t['bytes'])})"]
            if t["deleted"]:
                bits.append(f"{t['deleted']} removed")
            title, body = "Backup finished", f"Copied {', '.join(bits)} to {run.drive}."
        if run.status == "partial":
            title = "Backup finished with problems"
            body += " " + run.message
        return title, body
    if run.status == "stopped":
        return "Backup stopped", "Files copied so far are on the drive."
    return "Backup failed", run.message


def old_script_running() -> bool:
    """The usb-sync.sh script this app replaces (its system-wide trigger may
    still exist). Two copies onto one drive at once only slow each other down."""
    try:
        return subprocess.run(["pgrep", "-f", r"/usb-sync\.sh"], capture_output=True,
                              timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


LAST_PLUG = config.STATE_DIR / "last-plug.json"


def plugged() -> int:
    """Called when something is mounted or unmounted. Backs up if it's the
    linked drive and this plug-in hasn't been backed up yet."""
    s = config.Settings.load()
    if not s.linked or not s.auto_start:
        return 0
    d = None
    for _ in range(8):                       # the mount may still be settling
        d = drivemod.find_linked(s)
        if d:
            break
        time.sleep(1)
    if not d:
        return 0                             # another drive, or an unplug
    mid = drivemod.mount_id(d.mount)
    try:
        last = json.loads(LAST_PLUG.read_text())
    except (OSError, ValueError):
        last = {}
    if mid and last.get("mount") == mid:
        return 0                             # already handled this plug-in
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    LAST_PLUG.write_text(json.dumps({"mount": mid, "at": time.time()}))
    waited = 0
    while old_script_running() and waited < 6 * 3600 and drivemod.find_linked(s):
        time.sleep(10)
        waited += 10
    if s.on_plug == "window":
        open_window()
    elif s.on_plug == "backup":
        try:
            if s.notify:
                notify("Backing up to " + s.display_name,
                       "Copying new and changed files. You can keep working.", True)
            run = engine.Runner(s, "backup", "plug").run()
            if s.notify:
                notify(*summary(run)).join(timeout=120)   # a click on it opens the window
        except engine.Busy:
            pass
    return 0
