# USB Backup

Keeps folders backed up to a USB drive, by itself when you plug the drive in.
A small GNOME app around `rsync`, made for slow FAT32 flash drives.
**Website:** https://mnavas.github.io/usb-backup/

![USB Backup](assets/screenshots/activity.png)

## What it does

- **Backs up on plug-in.** Plug the drive in and new and changed files are copied
  in the background, with a notification when it starts and when it's done. You
  can choose to open the window instead, or do nothing.
- **Shows what was copied.** The **Activity** tab lists every backup. Open one to
  see each folder and every file it copied, updated, removed, renamed or
  skipped, with search and filters.
- **Back up now and Stop** from the drive card, with live progress (folder, file,
  amount copied, speed). Closing the window never stops a backup: it runs as its
  own process.
- **Check what would change** (Ctrl+P) lists what the next backup would copy,
  without copying anything.
- **Check the copy for damage** compares every file on the drive with this
  computer by content (slow, reads everything).
- **Folders tab:** add folders (button, Ctrl+O, or drop them on the window), turn
  one off for a while, skip a folder inside one ("Skip a folder inside…"), or
  stop backing one up. The drive copy is kept, and Undo is offered.
- **Skipped tab:**
  - one-click presets for things that can be rebuilt: Python environments,
    `node_modules` and builds, caches, temp files;
  - your own patterns (`*.iso`, `videos/`).
- **Settings:**
  - the backup drive: **Change…** to start on a new drive (lost or full),
    **Forget** to stop backing up to it (the backups on it stay);
  - what happens on plug-in, and notifications;
  - whether files deleted on this computer are kept on the drive (default) or
    deleted there too (mirror, with a warning).

### Your backup drive

- **First open:** three steps. Choose the drive, choose folders (Documents,
  Pictures and Desktop are suggested), then start the first backup.
- **Any USB stick or disk.** Nothing on it is deleted or formatted. Backups go
  into `USB Backup/<computer name>/` on it, so one drive can hold several
  computers.
- **Recognised by a small hidden file** (`.usb-backup.json`), not by its name or
  port. Renaming the drive is fine. Delete that file to unlink the drive.
- **Lost or full drive:** Settings → Change… → pick the new one. Your folders
  and skip rules are kept; the first backup copies everything again.
- **Forget a drive:** Settings → Forget. Automatic backups stop. Choosing the
  same drive again carries on where it left off.

### FAT32 care

These rules were carried over from the earlier `usb-sync.sh` script:

- **Timestamps:** FAT32 keeps them to 2 s, so files aren't copied again for
  nothing.
- **Permissions:** no Unix permissions or owners are copied.
- **Files over 4 GB** can't be stored. They're listed as *too big* after each
  backup.
- **Names with `: ? * | < > "`** are copied under a safe name (`:` becomes `-`)
  and listed as *renamed*.

### Safety

- **One backup at a time.** A second one, from the window or a plug-in, waits or
  is refused.
- **Mirror never empties a copy:** a folder that is empty on this computer is
  never mirrored onto the drive.
- **If the drive fills up or is unplugged,** the backup stops and says so. The
  files copied so far stay on the drive.

## Install

```bash
sudo apt install rsync gir1.2-adw-1 libnotify-bin   # usually already there on Ubuntu
cd ~/Code/usb-backup
./install-desktop.sh            # app grid + start on plug-in
./install-desktop.sh --remove   # undo (settings, history and backups stay)
```

No drivers, no BIOS/Secure Boot setup, and the install itself needs no
password: everything runs as your user.

The installer:

- **App grid:** adds **USB Backup** to the app grid.
- **Plug-in start:** adds a `systemd --user` path unit that notices drives
  appearing under `/run/media/$USER`. It backs up once per plug-in, and only
  when your own backup drive is the one plugged in.
- **Old trigger:** turns off the old `lexar-backup.path` trigger if it's there.
  It also prints how to remove the older system-wide one, which needs sudo.
  Until you do, USB Backup waits for that script to finish instead of copying at
  the same time.

## Keyboard

| Key | Action |
|---|---|
| Ctrl+B | Back up now / stop |
| Ctrl+P | Check what would change |
| Ctrl+O | Add a folder |
| Ctrl+1 / 2 / 3 | Activity, Folders, Skipped |
| Ctrl+F | Find a file (in backup details) |
| Esc | Back |
| Ctrl+, | Settings |
| F1 | Shortcuts |

## Command line

```bash
./usb-backup               # the window
./usb-backup run           # back up now (prints a summary)
./usb-backup preview       # what would change
./usb-backup verify        # compare by checksum
./usb-backup stop          # stop the running backup
```

Extra rsync options for power users: `USB_BACKUP_RSYNC_ARGS="--bwlimit=20m"`.

## Where things are

| What | Where |
|---|---|
| Settings | `~/.config/usb-backup/settings.json` |
| History, one file per backup | `~/.local/share/usb-backup/runs/` |
| rsync output | `~/.local/share/usb-backup/logs/` |
| On the drive | `USB Backup/<computer>/` with one folder per backed-up folder, plus the hidden `.usb-backup.json` |

## Development

```bash
python3 -m venv --system-site-packages .venv && .venv/bin/pip install pytest
.venv/bin/python -m pytest -q tests      # a plain folder stands in for the drive
```

`tools/make_screenshots.py` builds a demo world and screenshots every screen on
a hidden display.

MIT licence.
