"""Engine tests: a plain folder stands in for the USB drive, and every file
the app writes goes to a temporary folder (USB_BACKUP_HOME).

    python3 -m pytest -q tests
"""
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="usb-backup-test-"))
os.environ["USB_BACKUP_HOME"] = str(TMP / "app")
os.environ["USB_BACKUP_FAKE_MOUNT"] = str(TMP / "drive")
os.environ["USB_BACKUP_FAKE_FS"] = "vfat"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from usbbackup import config, engine  # noqa: E402

SRC = TMP / "home"
DRIVE = TMP / "drive"


def write(p: Path, text: str = "x", mtime: float | None = None) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


@pytest.fixture(autouse=True)
def fresh():
    subprocess.run(["rm", "-rf", str(SRC), str(DRIVE), str(TMP / "app")])
    SRC.mkdir()
    DRIVE.mkdir()
    yield


def settings(*folders: Path, **kw) -> config.Settings:
    s = config.Settings(drive_label="Lexar", **kw)
    for f in folders:
        s.add_folder(str(f))
    return s


def run(s, kind="backup"):
    return engine.Runner(s, kind).run()


def files_of(r, kind=None):
    return sorted(f["p"] for f in r.files if kind is None or f["k"] == kind)


def test_backup_lists_new_then_nothing_then_updated():
    docs = SRC / "Docs"
    write(docs / "a.txt", "hello")
    write(docs / "sub" / "b.txt", "world")
    s = settings(docs)
    r = run(s)
    assert r.status == "done", r.message
    assert files_of(r, "new") == ["a.txt", "sub/b.txt"]
    assert (DRIVE / "Docs" / "sub" / "b.txt").read_text() == "world"
    assert r.totals["bytes"] == 10
    r2 = run(s)
    assert r2.totals["files"] == 0                  # nothing changed
    write(docs / "a.txt", "hello again", mtime=time.time() + 10)
    r3 = run(s)
    assert files_of(r3, "updated") == ["a.txt"]
    hist = engine.history()
    assert [h["id"] for h in hist] == [r3.id, r2.id, r.id]
    assert hist[0]["totals"]["updated"] == 1


def test_excludes_global_preset_and_folder_specific():
    code = SRC / "Code"
    write(code / "app" / "main.py")
    write(code / "app" / "__pycache__" / "main.pyc")
    write(code / "web" / "node_modules" / "lib.js")
    write(code / "big-data" / "huge.bin")
    s = settings(code)
    s.folders[0].excludes.append("/big-data/")
    r = run(s)
    assert files_of(r) == ["app/main.py"]
    assert not (DRIVE / "Code" / "big-data").exists()


def test_add_only_never_deletes_and_mirror_does():
    docs = SRC / "Docs"
    write(docs / "keep.txt")
    gone = write(docs / "gone.txt")
    s = settings(docs)
    run(s)
    gone.unlink()
    r = run(s)
    assert (DRIVE / "Docs" / "gone.txt").exists() and r.totals["deleted"] == 0
    s.mode = "mirror"
    r = run(s)
    assert files_of(r, "deleted") == ["gone.txt"]
    assert not (DRIVE / "Docs" / "gone.txt").exists()
    assert (DRIVE / "Docs" / "keep.txt").exists()


def test_mirror_refuses_to_empty_the_copy_when_folder_is_empty():
    docs = SRC / "Docs"
    f = write(docs / "a.txt")
    s = settings(docs, mode="mirror")
    run(s)
    f.unlink()
    r = run(s)
    assert r.status == "partial" and "empty" in r.folders[0].errors[0]
    assert (DRIVE / "Docs" / "a.txt").exists()


def test_fat32_illegal_names_are_copied_under_a_safe_name():
    papers = SRC / "Papers"
    write(papers / "Title: a study?.pdf", "pdf")
    write(papers / "ok.pdf", "pdf")
    s = settings(papers)
    r = run(s)
    assert (DRIVE / "Papers" / "Title- a study-.pdf").read_text() == "pdf"
    assert files_of(r, "renamed") == ["Title: a study?.pdf → Title- a study-.pdf"]
    r2 = run(s)
    assert r2.totals["renamed"] == 0                # already there, not copied again


def test_preview_changes_nothing():
    docs = SRC / "Docs"
    write(docs / "a.txt")
    r = run(settings(docs), "preview")
    assert files_of(r, "new") == ["a.txt"]
    assert not (DRIVE / "Docs" / "a.txt").exists()
    assert engine.history() == []                   # previews aren't history


def test_verify_finds_a_corrupted_copy():
    docs = SRC / "Docs"
    write(docs / "a.txt", "good", mtime=1_700_000_000)
    s = settings(docs)
    run(s)
    write(DRIVE / "Docs" / "a.txt", "bad!", mtime=1_700_000_000)   # same size and time
    r = run(s, "verify")
    assert files_of(r, "differs") == ["a.txt"]


def test_drive_missing_and_missing_folder():
    docs = SRC / "Docs"
    write(docs / "a.txt")
    s = settings(docs)
    s.add_folder(str(SRC / "Nope"))
    os.rmdir(DRIVE)
    r = run(s)
    assert r.status == "failed" and "isn't plugged in" in r.message
    DRIVE.mkdir()
    r = run(s)
    assert r.status == "partial"
    assert [f.status for f in r.folders] == ["done", "missing"]


def test_only_one_backup_at_a_time_and_stop():
    big = SRC / "Big"
    for i in range(300):
        write(big / f"f{i:03d}.bin", "x" * 20000)
    s = settings(big)
    runner = engine.Runner(s)
    result = {}
    # slow rsync down so there's time to try a second run and to stop it
    runner._rsync_cmd_orig = runner._rsync_cmd
    runner._rsync_cmd = lambda *a: runner._rsync_cmd_orig(*a)[:1] + ["--bwlimit=200"] + \
        runner._rsync_cmd_orig(*a)[1:]
    t = threading.Thread(target=lambda: result.setdefault("r", runner.run()))
    t.start()
    for _ in range(50):
        if engine.read_progress():
            break
        time.sleep(0.1)
    p = engine.read_progress()
    assert p and p["folder"] == "Big"
    with pytest.raises(engine.Busy):
        engine.Runner(s).run()
    time.sleep(1)
    runner.request_stop()
    t.join(timeout=30)
    assert result["r"].status == "stopped"
    assert engine.read_progress() is None
    engine.Runner(s).run()                          # lock released


def test_settings_round_trip_and_unique_drive_names():
    s = config.Settings(folders=[])
    a = s.add_folder(str(SRC / "x" / "Code"))
    b = s.add_folder(str(SRC / "y" / "Code"))
    assert (a.dest, b.dest) == ("Code", "Code-2")
    assert s.add_folder(str(SRC / "x" / "Code")) is a
    s.save()
    t = config.Settings.load()
    assert [f.dest for f in t.folders] == ["Code", "Code-2"]
    assert t.folder_for(SRC / "y" / "Code" / "deep" / "file").dest == "Code-2"


# ------------------------------------------------------------- linking drives
def test_old_name_only_setup_is_upgraded_to_a_link():
    docs = SRC / "Docs"
    write(docs / "a.txt")
    s = settings(docs)                               # drive_label="Lexar", no id
    assert not s.drive_id
    run(s)
    assert s.drive_id and (DRIVE / ".usb-backup.json").exists()
    assert (DRIVE / "Docs" / "a.txt").exists()       # old layout kept: top level


def test_linked_drive_is_found_by_its_marker_not_its_name(monkeypatch):
    from usbbackup import drive
    other = TMP / "Other"
    subprocess.run(["rm", "-rf", str(other)])
    other.mkdir()
    monkeypatch.delenv("USB_BACKUP_FAKE_MOUNT")
    monkeypatch.setenv("USB_BACKUP_FAKE_MOUNTS", f"{DRIVE},{other}")
    docs = SRC / "Docs"
    write(docs / "a.txt")
    s = config.Settings(folders=[])
    s.add_folder(str(docs))
    target = [d for d in drive.list_usb() if d.mount == other][0]
    assert drive.link(s, target, base=drive.default_base()) == ""
    assert drive.find_linked(s).mount == other
    s.drive_label = "drive"                          # same name as the other stick
    assert drive.find_linked(s).mount == other
    r = run(s)
    assert r.status == "done"
    assert (other / drive.default_base() / "Docs" / "a.txt").exists()
    assert not (DRIVE / "Docs").exists()


def test_forget_and_relink_keeps_the_same_id():
    from usbbackup import drive
    s = config.Settings(folders=[])
    d = drive.list_usb()[0]
    drive.link(s, d)
    first = s.drive_id
    drive.unlink(s)
    assert not s.linked and drive.find_linked(s) is None
    r = run(s)
    assert r.status == "failed" and "No backup drive" in r.message
    drive.link(s, drive.list_usb()[0])
    assert s.drive_id == first                       # same drive, same backups


def test_plug_in_backs_up_once_per_plug(monkeypatch):
    from usbbackup import drive, trigger
    docs = SRC / "Docs"
    write(docs / "a.txt")
    s = settings(docs, notify=False)
    drive.link(s, drive.list_usb()[0])
    monkeypatch.setattr(trigger, "old_script_running", lambda: False)
    monkeypatch.setattr(drive, "mount_id", lambda p: "mount-1")
    (config.STATE_DIR / "last-plug.json").unlink(missing_ok=True)
    trigger.plugged()
    trigger.plugged()                                # e.g. another stick plugged in later
    assert [h["trigger"] for h in engine.history()] == ["plug"]
    monkeypatch.setattr(drive, "mount_id", lambda p: "mount-2")   # unplugged and back
    trigger.plugged()
    assert len(engine.history()) == 2


def test_new_user_starts_with_nothing():
    s = config.Settings.first_run()
    assert not s.linked and s.folders == []


def test_lsblk_flat_and_nested_layouts():
    """Some lsblk versions list partitions flat (PKNAME -> disk) instead of
    nesting them under the disk; both must find the USB partition, and an
    internal disk never counts."""
    from usbbackup import drive
    usb = {"path": "/dev/sda", "type": "disk", "tran": "usb", "hotplug": True,
           "vendor": "Lexar   ", "model": "USB Flash Drive", "fstype": None}
    part = {"path": "/dev/sda1", "type": "part", "label": "Lexar", "uuid": "3319-31B7",
            "fstype": "vfat", "size": 10, "mountpoints": [None]}
    internal = {"path": "/dev/nvme0n1", "type": "disk", "tran": "nvme", "hotplug": False,
                "children": [{"path": "/dev/nvme0n1p2", "type": "part", "fstype": "ext4",
                              "size": 5, "mountpoints": ["/"]}]}
    flat = [dict(usb), {**part, "pkname": "sda"}, internal]
    nested = [{**usb, "children": [dict(part)]}, internal]
    bare = [{"path": "/dev/sdc", "type": "disk", "tran": "usb", "hotplug": True,
             "fstype": "exfat", "label": "Bare", "size": 7, "mountpoints": []}]
    for tree in (flat, nested):
        found = drive._drives_from_lsblk(tree)
        assert [(d.device, d.label, d.model) for d in found] == \
            [("/dev/sda1", "Lexar", "Lexar USB Flash Drive")]
    assert [d.device for d in drive._drives_from_lsblk(bare)] == ["/dev/sdc"]
