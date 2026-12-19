"""Settings: which drive, which folders, what to skip, what to do on plug-in.

Stored as JSON in ~/.config/usb-backup/settings.json (USB_BACKUP_HOME moves
every file this app writes, for tests).
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

HOME = Path.home()
ROOT = Path(os.environ["USB_BACKUP_HOME"]) if os.environ.get("USB_BACKUP_HOME") else None
CONFIG_DIR = (ROOT / "config") if ROOT else HOME / ".config" / "usb-backup"
DATA_DIR = (ROOT / "data") if ROOT else HOME / ".local" / "share" / "usb-backup"
STATE_DIR = (ROOT / "state") if ROOT else HOME / ".local" / "state" / "usb-backup"
RUNS_DIR = DATA_DIR / "runs"
LOGS_DIR = DATA_DIR / "logs"
PATH = CONFIG_DIR / "settings.json"

# Regenerable junk, grouped so the app can offer them as one-click presets.
PRESETS: dict[str, list[str]] = {
    "Python environments & caches": ["myenv/", ".venv*/", "venv*/", "env/", "virtualenv/",
                                     "*.egg-info/", "__pycache__/", "*.pyc", "*.pyo",
                                     ".pytest_cache/", ".mypy_cache/", ".ipynb_checkpoints/"],
    "JavaScript dependencies & builds": ["node_modules/", ".next/", "dist/", "build/"],
    "Caches": [".cache/"],
    "Temporary & system files": ["*.tmp", "*.swp", "*.part", ".DS_Store", "Thumbs.db", ".Trash-*/"],
}
DEFAULT_EXCLUDES = [p for group in PRESETS.values() for p in group]

ON_PLUG = {
    "backup": "Back up and let me know",
    "window": "Open this window",
    "nothing": "Do nothing",
}
MODES = {
    "add": "Add and update only",       # never deletes on the drive
    "mirror": "Mirror",                 # also deletes what's gone from the computer
}


@dataclass
class Folder:
    path: str                       # absolute path on this computer
    dest: str                       # folder name on the drive
    excludes: list[str] = field(default_factory=list)   # anchored to this folder ("/sub/dir/")
    enabled: bool = True

    @property
    def name(self) -> str:
        return Path(self.path).name or self.path


@dataclass
class Settings:
    drive_id: str = ""              # id in the drive's .usb-backup.json ("" = no drive linked)
    drive_label: str = ""           # its name when linked (older setups: the only key)
    drive_name: str = ""            # how to call it in the window
    drive_uuid: str = ""            # filesystem UUID, a fallback
    base: str = ""                  # folder on the drive that holds the backups ("" = top level)
    auto_start: bool = True         # back up when the drive is plugged in
    folders: list[Folder] = field(default_factory=list)
    excludes: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDES))
    mode: str = "add"
    on_plug: str = "backup"
    notify: bool = True

    # ------------------------------------------------------------------ io
    @classmethod
    def load(cls) -> "Settings":
        try:
            data = json.loads(PATH.read_text())
        except (OSError, json.JSONDecodeError):
            return cls.first_run()
        s = cls(**{k: v for k, v in data.items() if k in {
            "drive_id", "drive_label", "drive_name", "drive_uuid", "base", "auto_start",
            "excludes", "mode", "on_plug", "notify"}})
        s.folders = [Folder(**{k: v for k, v in f.items() if k in Folder.__dataclass_fields__})
                     for f in data.get("folders", [])]
        return s

    @classmethod
    def first_run(cls) -> "Settings":
        """A new user: no drive, no folders yet — the welcome screen asks."""
        return cls()

    @property
    def linked(self) -> bool:
        return bool(self.drive_id or self.drive_label)

    @property
    def display_name(self) -> str:
        return self.drive_name or self.drive_label or "the backup drive"

    def save(self) -> None:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2))
        tmp.replace(PATH)

    # ------------------------------------------------------------- folders
    def add_folder(self, path: str) -> Folder:
        path = str(Path(path).expanduser().resolve())
        for f in self.folders:
            if f.path == path:
                return f
        base = Path(path).name or "folder"
        dest, n = base, 2
        taken = {f.dest for f in self.folders}
        while dest in taken:
            dest, n = f"{base}-{n}", n + 1
        f = Folder(path=path, dest=dest)
        self.folders.append(f)
        return f

    def folder_for(self, path: str | Path) -> Folder | None:
        """The backed-up folder that contains `path`, if any."""
        p = Path(path).resolve()
        for f in self.folders:
            try:
                p.relative_to(f.path)
                return f
            except ValueError:
                continue
        return None
