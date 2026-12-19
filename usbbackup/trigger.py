"""Start a backup when the drive is plugged in (a systemd --user path unit).

udisks mounts the drive at /run/media/$USER/<label>; the path unit fires when
that folder appears, and the service waits until the drive is unplugged
again before it ends (the path unit is level-triggered, so ending early
would make it fire over and over).
"""
from __future__ import annotations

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


def install(label: str) -> bool:
    """(Re)write the units for this drive label and switch them on."""
    if os.environ.get("USB_BACKUP_HOME"):       # tests never touch systemd
        return True
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    user = os.environ.get("USER") or Path.home().name
    (UNIT_DIR / f"{NAME}.path").write_text(f"""[Unit]
Description=USB Backup: watch for the “{label}” drive

[Path]
DirectoryNotEmpty=/run/media/{user}/{label}
Unit={NAME}.service

[Install]
WantedBy=default.target
""")
    (UNIT_DIR / f"{NAME}.service").write_text(f"""[Unit]
Description=USB Backup: back up when the “{label}” drive is plugged in

[Service]
Type=simple
Nice=10
IOSchedulingClass=idle
ExecStart="{LAUNCHER}" --plugged
""")
    _systemctl("daemon-reload")
    return _systemctl("enable", "--now", f"{NAME}.path")


def remove() -> None:
    _systemctl("disable", "--now", f"{NAME}.path")
    for ext in ("path", "service"):
        (UNIT_DIR / f"{NAME}.{ext}").unlink(missing_ok=True)
    _systemctl("daemon-reload")


def installed() -> bool:
    return (UNIT_DIR / f"{NAME}.path").exists()


def notify(title: str, body: str, show_action: bool = True) -> None:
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
    threading.Thread(target=go, daemon=True).start()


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


def plugged() -> int:
    """Called by the service when the drive appears."""
    s = config.Settings.load()
    for _ in range(30):                      # udisks may still be mounting
        if drivemod.find(s.drive_label):
            break
        time.sleep(2)
    waited = 0
    while old_script_running() and waited < 6 * 3600 and drivemod.find(s.drive_label):
        time.sleep(10)
        waited += 10
    if drivemod.find(s.drive_label):
        if s.on_plug == "window":
            open_window()
        elif s.on_plug == "backup":
            try:
                if s.notify:
                    notify("Backing up to " + s.drive_label,
                           "Copying new and changed files. You can keep working.", True)
                run = engine.Runner(s, "backup", "plug").run()
                if s.notify:
                    notify(*summary(run))
            except engine.Busy:
                pass
    while drivemod.find(s.drive_label):     # stay "active" until unplugged
        time.sleep(5)
    time.sleep(2)                            # let a last notification click through
    return 0
