"""Finding the backup drive by its label."""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Drive:
    label: str
    mount: Path
    fstype: str
    total: int
    free: int

    @property
    def is_fat(self) -> bool:
        return self.fstype in ("vfat", "msdos", "fat")

    @property
    def fs_name(self) -> str:
        return {"vfat": "FAT32", "exfat": "exFAT", "ntfs": "NTFS", "ntfs3": "NTFS",
                "fuseblk": "NTFS"}.get(self.fstype, self.fstype or "unknown")


def find(label: str) -> Drive | None:
    """The mounted drive with this filesystem label, or None."""
    fake = os.environ.get("USB_BACKUP_FAKE_MOUNT")   # tests: a plain folder stands in
    if fake:
        m = Path(fake)
        if not m.is_dir():
            return None
        u = shutil.disk_usage(m)
        return Drive(label, m, os.environ.get("USB_BACKUP_FAKE_FS", "vfat"), u.total, u.free)
    try:
        out = subprocess.run(["findmnt", "-nr", "-S", f"LABEL={label}", "-o", "TARGET,FSTYPE"],
                             capture_output=True, text=True, timeout=5).stdout.split("\n")[0]
    except (OSError, subprocess.SubprocessError):
        out = ""
    target, fstype = (out.split(" ", 1) + [""])[:2] if out else ("", "")
    target = target.encode().decode("unicode_escape") if "\\x" in target else target
    if not target:
        for p in (f"/run/media/{os.environ.get('USER', '')}/{label}",
                  f"/media/{os.environ.get('USER', '')}/{label}"):
            if os.path.ismount(p):
                target = p
                break
    if not target or not os.path.isdir(target):
        return None
    try:
        u = shutil.disk_usage(target)
    except OSError:
        return None
    return Drive(label, Path(target), fstype.strip(), u.total, u.free)


def removable_labels() -> list[str]:
    """Labels of the USB drives plugged in right now (for choosing one)."""
    if os.environ.get("USB_BACKUP_FAKE_MOUNT"):
        return ["Lexar"]
    try:
        out = subprocess.run(["lsblk", "-nrpo", "LABEL,TRAN,RM,TYPE,MOUNTPOINT"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    labels: list[str] = []
    for line in out.splitlines():
        parts = line.split(" ")
        if parts and parts[0]:
            label = parts[0].encode().decode("unicode_escape") if "\\x" in parts[0] else parts[0]
            if label not in labels:
                labels.append(label)
    # whole-disk transport ("usb") is on the parent row; keep it simple and list
    # every labelled filesystem that is mounted under /run/media or /media.
    mounted = []
    for label in labels:
        d = find(label)
        if d and (str(d.mount).startswith("/run/media/") or str(d.mount).startswith("/media/")):
            mounted.append(label)
    return mounted


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"
