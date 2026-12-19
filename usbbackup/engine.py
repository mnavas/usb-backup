"""The backup itself: rsync per folder, tuned for USB flash drives.

Runs as its own process (`python3 -m usbbackup run`), so closing the window
never stops a backup. It writes:
  * state/progress.json  — live progress while it runs (the window polls it)
  * data/runs/<id>.json  — what happened, file by file (the Activity tab)
  * data/logs/<id>.log   — rsync's full output
Only one backup runs at a time (state/lock).

FAT32 drives (like the Lexar) get special care, carried over from usb-sync.sh:
2-second timestamps, no Unix permissions, files over 4 GB can't be stored
(listed as skipped) and names with : ? * | < > " are copied under a safe name.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from . import config, drive as drivemod

PROGRESS = config.STATE_DIR / "progress.json"
LOCK = config.STATE_DIR / "lock"
MAX_FILES_LISTED = 20000          # per run, to keep the history files small
ILLEGAL_FAT = ':?*|<>"'
FAT_EXCLUDES = ["*:*", r"*\?*", r"*\**", "*|*", "*<*", "*>*", '*"*']
NEVER = ["/.git/", "node_modules", "__pycache__"]   # for the illegal-name scan
PROGRESS_RE = re.compile(r"^\s*([\d,.]+)([kMGT]?)\s+(\d+)%\s+(\S+/s)")


class Busy(RuntimeError):
    """Another backup is already running."""


@dataclass
class FolderResult:
    name: str
    dest: str
    path: str
    new: int = 0
    updated: int = 0
    deleted: int = 0
    renamed: int = 0
    skipped: int = 0
    bytes: int = 0
    errors: list[str] = field(default_factory=list)
    status: str = "waiting"      # waiting / running / done / missing / failed / stopped


@dataclass
class Run:
    id: str
    kind: str                    # backup / preview / verify
    trigger: str                 # manual / plug
    mode: str
    drive: str
    mount: str
    started: float
    finished: float = 0.0
    status: str = "running"      # running / done / partial / stopped / failed
    message: str = ""
    folders: list[FolderResult] = field(default_factory=list)
    files: list[dict] = field(default_factory=list)    # {f, p, s, k}
    truncated: bool = False
    drive_id: str = ""

    @property
    def totals(self) -> dict:
        t = {"new": 0, "updated": 0, "deleted": 0, "renamed": 0, "skipped": 0, "bytes": 0}
        for f in self.folders:
            for k in t:
                t[k] += getattr(f, k)
        t["files"] = t["new"] + t["updated"] + t["renamed"]
        return t

    def to_json(self) -> dict:
        d = asdict(self)
        d["totals"] = self.totals
        return d

    def save(self) -> Path:
        config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        p = config.RUNS_DIR / f"{self.id}.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_json()))
        tmp.replace(p)
        return p


def load_run(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def history(limit: int = 100) -> list[dict]:
    """Past runs, newest first."""
    if not config.RUNS_DIR.is_dir():
        return []
    out = []
    for p in sorted(config.RUNS_DIR.glob("*.json"), reverse=True)[:limit]:
        r = load_run(p)
        if r:
            out.append(r)
    return out


def prune_history(keep: int = 200) -> None:
    runs = sorted(config.RUNS_DIR.glob("*.json"), reverse=True)
    for p in runs[keep:]:
        p.unlink(missing_ok=True)
        (config.LOGS_DIR / (p.stem + ".log")).unlink(missing_ok=True)


def read_progress() -> dict | None:
    """Live progress of a running backup, or None if nothing is running."""
    try:
        d = json.loads(PROGRESS.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    try:
        os.kill(int(d.get("pid", 0)), 0)
    except (OSError, ValueError):
        return None
    return d


def stop_running() -> bool:
    d = read_progress()
    if not d:
        return False
    try:
        os.kill(int(d["pid"]), signal.SIGTERM)
        return True
    except (OSError, ValueError, KeyError):
        return False


def last_backup() -> dict | None:
    for r in history(50):
        if r.get("kind") == "backup" and r.get("status") in ("done", "partial"):
            return r
    return None


# ---------------------------------------------------------------------- runner
class Runner:
    def __init__(self, settings: config.Settings, kind: str = "backup", trigger: str = "manual"):
        self.s = settings
        self.kind = kind
        self.trigger = trigger
        self.stop_requested = False
        self.proc: subprocess.Popen | None = None
        self._lock_fd = None
        self._last_write = 0.0
        self.progress = {"pid": os.getpid(), "kind": kind, "folder": "", "folder_index": 0,
                         "folder_count": 0, "percent": 0, "file": "", "files": 0, "bytes": 0,
                         "speed": "", "started": time.time(), "drive": settings.display_name}

    # --------------------------------------------------------------- locking
    def _acquire(self) -> None:
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        self._lock_fd = open(LOCK, "w")
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_fd.close()
            self._lock_fd = None
            raise Busy("A backup is already running")

    def _release(self) -> None:
        PROGRESS.unlink(missing_ok=True)
        if self._lock_fd:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            self._lock_fd.close()
            self._lock_fd = None

    def _write_progress(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_write < 0.4:
            return
        self._last_write = now
        tmp = PROGRESS.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.progress))
        tmp.replace(PROGRESS)

    def request_stop(self, *_):
        self.stop_requested = True
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except OSError:
                pass

    # ------------------------------------------------------------------ run
    def run(self) -> Run:
        self._acquire()
        main = threading.current_thread() is threading.main_thread()
        old = signal.signal(signal.SIGTERM, self.request_stop) if main else None
        try:
            return self._run()
        finally:
            if main:
                signal.signal(signal.SIGTERM, old)
            self._release()

    def _run(self) -> Run:
        d = drivemod.find_linked(self.s)
        if d:
            drivemod.adopt(self.s, d)
        rid = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3] + f"-{self.kind}"
        run = Run(rid, self.kind, self.trigger, self.s.mode, self.s.display_name,
                  str(d.mount) if d else "", time.time())
        run.drive_id = self.s.drive_id
        folders = [f for f in self.s.folders if f.enabled]
        run.folders = [FolderResult(f.name, f.dest, f.path) for f in folders]
        self.progress.update(run_id=rid, folder_count=len(folders))
        if not self.s.linked:
            run.status, run.message = "failed", "No backup drive chosen yet"
            run.finished = time.time()
            return run
        if not d:
            run.status, run.message = "failed", f"{self.s.display_name} isn't plugged in"
            run.finished = time.time()
            if self.kind == "backup":
                run.save()
            return run
        if not folders:
            run.status, run.message = "failed", "No folders to back up yet"
            run.finished = time.time()
            return run
        config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        log = open(config.LOGS_DIR / f"{rid}.log", "w")
        log.write(f"{self.kind} to {d.mount} ({d.fs_name}) at {datetime.now():%c}\n")
        self._write_progress(force=True)
        try:
            for i, (f, res) in enumerate(zip(folders, run.folders)):
                if self.stop_requested:
                    res.status = "stopped"
                    continue
                self.progress.update(folder=f.name, folder_index=i, percent=0, file="")
                self._write_progress(force=True)
                self._do_folder(f, res, d, run, log)
                if self.kind == "backup":
                    run.save()                  # keeps a record even if the power goes
                if any("No space left" in e for e in res.errors):
                    run.message = "The drive is full"
                    break
                if not drivemod.find_linked(self.s):
                    run.message = "The drive was unplugged"
                    break
        finally:
            log.close()
        run.finished = time.time()
        statuses = {r.status for r in run.folders}
        if self.stop_requested:
            run.status = "stopped"
            run.message = run.message or "Stopped"
        elif run.message in ("The drive is full", "The drive was unplugged"):
            run.status = "failed"
        elif "failed" in statuses or "missing" in statuses or any(r.errors for r in run.folders):
            run.status = "partial"
            n = sum(len(r.errors) for r in run.folders)
            run.message = run.message or f"{n} problem{'s' if n != 1 else ''} — see the details"
        else:
            run.status = "done"
        if self.kind in ("backup", "verify"):
            run.save()
            prune_history()
        return run

    def dest_root(self, d: drivemod.Drive) -> Path:
        return d.mount / self.s.base if self.s.base else d.mount

    # ------------------------------------------------------------ one folder
    def _rsync_cmd(self, f: config.Folder, d: drivemod.Drive, dst: Path) -> list[str]:
        cmd = ["rsync", "-rt", "--no-perms", "--no-owner", "--no-group", "--partial",
               "--info=progress2", "--out-format=%i\t%l\t%n"]
        if d.is_fat:
            cmd += ["--modify-window=2", "--max-size=4G-1"]
        for e in self.s.excludes:
            cmd += ["--exclude", e]
        for e in f.excludes:
            cmd += ["--exclude", e]
        if d.is_fat:
            for e in FAT_EXCLUDES:
                cmd += ["--exclude", e]
        if self.kind == "preview":
            cmd += ["--dry-run"]
        elif self.kind == "verify":
            cmd += ["--dry-run", "--checksum"]
        if self.s.mode == "mirror" and self.kind != "verify":
            cmd += ["--delete", "--delete-excluded"]
        # extra rsync options for power users, e.g. USB_BACKUP_RSYNC_ARGS="--bwlimit=20m"
        cmd += os.environ.get("USB_BACKUP_RSYNC_ARGS", "").split()
        cmd += [f.path.rstrip("/") + "/", str(dst) + "/"]
        return cmd

    def _do_folder(self, f: config.Folder, res: FolderResult, d: drivemod.Drive, run: Run,
                   log) -> None:
        src = Path(f.path)
        dst = self.dest_root(d) / f.dest
        if not src.is_dir():
            res.status = "missing"
            res.errors.append(f"{f.path} doesn't exist on this computer")
            return
        if self.s.mode == "mirror" and self.kind == "backup" and not any(src.iterdir()):
            res.status = "failed"
            res.errors.append("The folder is empty on this computer, so mirroring was skipped "
                              "to avoid emptying its copy on the drive")
            return
        res.status = "running"
        if self.kind == "backup":
            try:
                dst.mkdir(parents=True, exist_ok=True)   # (and the base folder above it)
            except OSError as e:
                res.status = "failed"
                res.errors.append(f"Can't write to the drive: {e.strerror}")
                return
        cmd = self._rsync_cmd(f, d, dst)
        log.write("\n$ " + " ".join(cmd) + "\n")
        log.flush()
        env = dict(os.environ, LC_ALL="C")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     stdin=subprocess.DEVNULL, env=env)
        errs: list[str] = []

        def read_err():
            for raw in self.proc.stderr:
                line = raw.decode("utf-8", "replace").rstrip()
                log.write("E " + line + "\n")
                if (line and not line.startswith("rsync error: some files")
                        and "skipping non-regular file" not in line and len(errs) < 200):
                    errs.append(line)
        t = threading.Thread(target=read_err, daemon=True)
        t.start()
        buf = b""
        while True:
            chunk = self.proc.stdout.read1(65536) if hasattr(self.proc.stdout, "read1") \
                else self.proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for p in parts:
                self._line(p.decode("utf-8", "replace"), f, res, run, log)
        if buf:
            self._line(buf.decode("utf-8", "replace"), f, res, run, log)
        rc = self.proc.wait()
        t.join(timeout=5)
        self.proc = None
        if self.stop_requested:
            res.status = "stopped"
            return
        for e in errs:
            res.errors.append(_friendly(e))
        if rc not in (0, 23, 24):
            res.status = "failed"
            if not res.errors:
                res.errors.append(f"rsync stopped with code {rc}")
        else:
            res.status = "done"          # 23/24: some files couldn't be read; listed as errors
        if d.is_fat and self.kind != "verify":
            self._fat_extras(f, res, d, run)

    def _line(self, line: str, f: config.Folder, res: FolderResult, run: Run, log) -> None:
        if not line.strip():
            return
        if "\t" in line:
            code, size, name = (line.split("\t", 2) + ["", ""])[:3]
            code = code.strip()
            try:
                size_n = int(size.replace(",", ""))
            except ValueError:
                size_n = 0
            kind = None
            if code.startswith("*deleting"):
                if not name.endswith("/"):
                    kind = "deleted"
                    res.deleted += 1
            elif len(code) >= 2 and code[1] == "f":
                if self.kind == "verify":
                    if code[0] in "<>c" and "+++" not in code:
                        kind = "differs"
                        res.updated += 1
                    elif "+++" in code:
                        kind = "missing"
                        res.new += 1
                elif code[0] in "<>c":
                    if "+++" in code:
                        kind = "new"
                        res.new += 1
                    else:
                        kind = "updated"
                        res.updated += 1
                    res.bytes += size_n
            if kind:
                log.write(f"{kind}\t{name}\n")
                self.progress["files"] += 1 if kind in ("new", "updated") else 0
                self.progress["bytes"] += size_n if kind in ("new", "updated") else 0
                self.progress["file"] = name
                self._add_file(run, f.name, name, size_n, kind)
                self._write_progress()
            return
        m = PROGRESS_RE.match(line)
        if m:
            self.progress["percent"] = int(m.group(3))
            self.progress["speed"] = m.group(4)
            self._write_progress()

    @staticmethod
    def _add_file(run: Run, folder: str, path: str, size: int, kind: str) -> None:
        if len(run.files) < MAX_FILES_LISTED:
            run.files.append({"f": folder, "p": path, "s": size, "k": kind})
        else:
            run.truncated = True

    def _fat_extras(self, f: config.Folder, res: FolderResult, d: drivemod.Drive, run: Run) -> None:
        """Files FAT32 can't hold as they are: >4 GB (skipped) and illegal names (renamed)."""
        root = Path(f.path)
        excl = self.s.excludes + f.excludes
        try:
            big = subprocess.run(["find", str(root), "-type", "f", "-size", "+4194303k"],
                                 capture_output=True, text=True, timeout=600).stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            big = []
        for p in big:
            rel = os.path.relpath(p, root)
            if _excluded(rel, excl):
                continue
            res.skipped += 1
            self._add_file(run, f.name, rel, _size(p), "too-big")
        try:
            odd = subprocess.run(["find", str(root), "-type", "f", "-name", '*[:?*|<>"]*'],
                                 capture_output=True, text=True, timeout=600).stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            odd = []
        for p in odd:
            rel = os.path.relpath(p, root)
            if any(n in "/" + rel for n in NEVER) or _excluded(rel, excl):
                continue
            safe = rel.translate(str.maketrans(ILLEGAL_FAT, "-" * len(ILLEGAL_FAT)))
            target = self.dest_root(d) / f.dest / safe
            size = _size(p)
            try:
                if target.exists() and abs(target.stat().st_mtime - os.stat(p).st_mtime) <= 2 \
                        and target.stat().st_size == size:
                    continue
                if self.kind == "backup":
                    target.parent.mkdir(parents=True, exist_ok=True)
                    subprocess.run(["cp", "-f", "--preserve=timestamps", p, str(target)], check=True,
                                   capture_output=True, timeout=3600)
                res.renamed += 1
                res.bytes += size
                self._add_file(run, f.name, f"{rel} → {safe}", size, "renamed")
            except (OSError, subprocess.SubprocessError) as e:
                res.errors.append(f"Couldn't copy {rel}: {e}")


def _size(p: str) -> int:
    try:
        return os.stat(p).st_size
    except OSError:
        return 0


def _excluded(rel: str, patterns: list[str]) -> bool:
    """Rough check of rsync exclude patterns, for the FAT32 extras scan."""
    import fnmatch
    parts = rel.split("/")
    for pat in patterns:
        anchored = pat.startswith("/")
        is_dir = pat.endswith("/")
        core = pat.strip("/")
        if anchored:
            if rel == core or rel.startswith(core + "/"):
                return True
            continue
        names = parts[:-1] if is_dir else parts
        if any(fnmatch.fnmatch(n, core) for n in names):
            return True
    return False


def _friendly(line: str) -> str:
    """rsync's error lines, in plain words where we can."""
    m = re.search(r'"([^"]+)"', line)
    who = m.group(1) if m else ""
    if "No space left on device" in line:
        return "No space left on device — the drive is full"
    if "File too large" in line:
        return f"Too large for this drive: {who}"
    if "Permission denied" in line:
        return f"Permission denied: {who}"
    if "Input/output error" in line:
        return f"Read/write error (is the drive OK?): {who}"
    if "vanished" in line:
        return f"Changed while copying (will be copied next time): {who}"
    if "skipping non-regular file" in line or "symlink" in line:
        return f"Skipped a link: {who}" if who else line
    return line.replace("rsync: ", "")
