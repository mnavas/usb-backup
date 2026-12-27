"""USB drives: listing them, linking one as the backup drive, finding it again.

A linked drive carries a small hidden file, `.usb-backup.json`, with an id.
That id, not the drive's name, is how the app recognises it: renaming the
drive or plugging in another stick with the same name changes nothing.
Settings from before linking existed (a drive name only) still work and are
upgraded to a link the first time the drive is seen.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
import uuid as uuidmod
from dataclasses import dataclass
from pathlib import Path

MARKER = ".usb-backup.json"


@dataclass
class Drive:
    label: str                  # filesystem name ("Lexar"), may be ""
    mount: Path | None          # None while it isn't opened (mounted)
    fstype: str
    total: int
    free: int
    device: str = ""            # /dev/sda1
    uuid: str = ""              # filesystem UUID
    model: str = ""             # "SanDisk Ultra"
    marker_id: str = ""         # id from .usb-backup.json, if it has one

    @property
    def is_fat(self) -> bool:
        return self.fstype in ("vfat", "msdos", "fat")

    @property
    def fs_name(self) -> str:
        return {"vfat": "FAT32", "exfat": "exFAT", "ntfs": "NTFS", "ntfs3": "NTFS",
                "fuseblk": "NTFS", "ext4": "ext4", "btrfs": "Btrfs"}.get(self.fstype,
                                                                       self.fstype or "unknown")

    @property
    def name(self) -> str:
        if self.label:
            return self.label
        if self.model:
            return f"{self.model} ({human(self.total)})" if self.total else self.model
        return f"USB drive ({human(self.total)})" if self.total else "USB drive"


def _fake() -> list[Drive] | None:
    """Tests and screenshots: plain folders stand in for drives."""
    many = os.environ.get("USB_BACKUP_FAKE_MOUNTS")
    one = os.environ.get("USB_BACKUP_FAKE_MOUNT")
    if not many and not one:
        return None
    out = []
    paths = many.split(",") if many else [one]
    for p in paths:
        m = Path(p)
        if not m.is_dir():
            continue
        u = shutil.disk_usage(m)
        label = os.environ.get("USB_BACKUP_FAKE_LABEL", "Lexar") if not many else m.name
        d = Drive(label, m, os.environ.get("USB_BACKUP_FAKE_FS", "vfat"), u.total, u.free,
                  device=f"/dev/fake-{m.name}", model="Test drive")
        d.marker_id = read_marker(m).get("id", "")
        out.append(d)
    return out


def list_usb() -> list[Drive]:
    """Filesystems on USB drives that are plugged in now (opened or not)."""
    fake = _fake()
    if fake is not None:
        return fake
    try:
        out = subprocess.run(["lsblk", "-J", "-b", "-o",
                              "PATH,PKNAME,LABEL,UUID,FSTYPE,SIZE,MOUNTPOINTS,TRAN,HOTPLUG,TYPE,MODEL,VENDOR"],
                             capture_output=True, text=True, timeout=5).stdout
        tree = json.loads(out)["blockdevices"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return []
    return _drives_from_lsblk(tree)


def _drives_from_lsblk(tree: list[dict]) -> list[Drive]:
    """Some lsblk versions nest partitions under their disk ("children"),
    others list them flat with PKNAME pointing at the disk. Handle both."""
    nodes: list[dict] = []

    def walk(items, parent=None):
        for n in items:
            if parent is not None and not n.get("pkname"):
                n = {**n, "pkname": parent}
            nodes.append(n)
            walk(n.get("children") or [], n.get("path"))
    walk(tree)
    disks = {n.get("path"): n for n in nodes if n.get("type") == "disk"}
    for n in nodes:   # pkname may be a bare name ("sda") or a path
        pk = n.get("pkname")
        if pk and pk not in disks and ("/dev/" + pk) in disks:
            n["pkname"] = "/dev/" + pk
    has_parts = {n.get("pkname") for n in nodes if n.get("type") != "disk"}
    drives: list[Drive] = []
    for part in nodes:
        if part.get("type") == "disk":
            if part.get("path") in has_parts:
                continue          # its partitions are listed on their own
            disk = part           # a stick formatted without partitions
        else:
            disk = disks.get(part.get("pkname"))
            if disk is None:
                continue
        if disk.get("tran") != "usb" and not disk.get("hotplug"):
            continue
        model = " ".join(x for x in ((disk.get("vendor") or "").strip(),
                                     (disk.get("model") or "").strip()) if x)
        fstype = part.get("fstype") or ""
        if not fstype or fstype in ("swap", "LVM2_member", "crypto_LUKS"):
            continue
        mounts = [m for m in (part.get("mountpoints") or []) if m]
        mount = Path(mounts[0]) if mounts else None
        total = int(part.get("size") or 0)
        free = 0
        if mount:
            try:
                u = shutil.disk_usage(mount)
                total, free = u.total, u.free
            except OSError:
                mount = None
        d = Drive(part.get("label") or "", mount, fstype, total, free,
                  device=part.get("path") or "", uuid=part.get("uuid") or "", model=model)
        if mount:
            d.marker_id = read_marker(mount).get("id", "")
        drives.append(d)
    return drives


def read_marker(mount: Path) -> dict:
    try:
        return json.loads((mount / MARKER).read_text())
    except (OSError, ValueError):
        return {}


def find_linked(s) -> Drive | None:
    """The settings' backup drive, if it's plugged in and opened."""
    if not s.drive_id and not s.drive_label:
        return None
    drives = [d for d in list_usb() if d.mount]
    if s.drive_id:
        for d in drives:
            if d.marker_id == s.drive_id:
                return d
        # linked drive without its marker yet (an old setup upgraded elsewhere)
        for d in drives:
            if not d.marker_id and s.drive_uuid and d.uuid == s.drive_uuid:
                return d
        return None
    for d in drives:                    # settings from before linking: by name
        if d.label == s.drive_label and (not d.marker_id or d.marker_id == s.drive_id):
            return d
    return None


def link(s, d: Drive, base: str | None = None) -> str:
    """Make `d` the backup drive. Writes (or reuses) its hidden marker file.
    Returns "" on success, or a reason it couldn't."""
    if not d.mount:
        return "The drive isn't opened yet"
    m = read_marker(d.mount)
    did = m.get("id") or uuidmod.uuid4().hex
    host = socket.gethostname().split(".")[0] or "this computer"
    bases = m.get("bases") if isinstance(m.get("bases"), dict) else {}
    if base is None:            # this computer used the drive before: same folder again
        base = bases.get(host, default_base())
    if not m.get("id") or bases.get(host) != base:
        m.update({"id": did, "app": "USB Backup",
                  "note": "This file lets USB Backup recognise this drive. "
                          "Deleting it unlinks the drive; your backups stay."})
        m.setdefault("linked", time.time())
        bases[host] = base
        m["bases"] = bases
        try:
            tmp = d.mount / (MARKER + ".tmp")
            tmp.write_text(json.dumps(m, indent=1))
            tmp.replace(d.mount / MARKER)
        except OSError as e:
            return f"Can't write to the drive ({e.strerror or e})"
    d.marker_id = did
    s.drive_id = did
    s.drive_label = d.label
    s.drive_name = d.name
    s.drive_uuid = d.uuid
    s.base = base
    s.save()
    return ""


def adopt(s, d: Drive) -> None:
    """Upgrade a name-only setup to a link the first time its drive is seen."""
    if d and d.mount and not s.drive_id:
        link(s, d, base=s.base)        # keep the old layout (backups at the top level)


def unlink(s) -> None:
    s.drive_id = ""
    s.drive_label = ""
    s.drive_name = ""
    s.drive_uuid = ""
    s.save()


def mount(d: Drive) -> tuple[Drive | None, str]:
    """Open (mount) a plugged-in drive the way the file manager would."""
    if d.mount:
        return d, ""
    try:
        p = subprocess.run(["udisksctl", "mount", "--no-user-interaction", "-b", d.device],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return None, str(e)
    if p.returncode != 0:
        return None, (p.stderr.strip().splitlines() or ["couldn't open it"])[-1]
    for x in list_usb():
        if x.device == d.device and x.mount:
            return x, ""
    return None, "Opened, but couldn't find where"


def mount_id(path: Path) -> str:
    """Changes every time the drive is mounted (to back up once per plug-in)."""
    try:
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            f = line.split()
            if len(f) > 4 and f[4] == str(path):
                return f[0]
    except OSError:
        pass
    try:
        st = os.stat(path)
        return f"{st.st_dev}-{st.st_ino}-{int(st.st_ctime)}"
    except OSError:
        return ""


def default_base() -> str:
    """Where new links keep backups on the drive: one folder per computer."""
    host = socket.gethostname().split(".")[0] or "this computer"
    return f"USB Backup/{host}"


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"
