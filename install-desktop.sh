#!/usr/bin/env bash
# install-desktop.sh — add USB Backup to the app grid and start backups when
# the drive is plugged in (your user only, no sudo).
#   ./install-desktop.sh            install / update
#   ./install-desktop.sh --remove   remove it again (your backups and history stay)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ID=io.github.mnavas.UsbBackup
APPS="$HOME/.local/share/applications"
ICONS="$HOME/.local/share/icons/hicolor/scalable/apps"
cd "$HERE"

if [ "${1:-}" = "--remove" ]; then
    python3 -c "from usbbackup import trigger; trigger.remove()"
    rm -f "$APPS/$ID.desktop" "$ICONS/$ID.svg"
    update-desktop-database -q "$APPS" 2>/dev/null || true
    echo "Removed. Your settings and history are in ~/.config/usb-backup and ~/.local/share/usb-backup."
    exit 0
fi

missing=()
command -v rsync >/dev/null || missing+=("rsync")
python3 -c "import gi; gi.require_version('Adw','1')" 2>/dev/null || missing+=("gir1.2-adw-1 (libadwaita for Python)")
command -v notify-send >/dev/null || missing+=("libnotify-bin (notifications; optional)")
if [ ${#missing[@]} -gt 0 ]; then
    echo "Please install first: ${missing[*]}"
    echo "  e.g. sudo apt install rsync gir1.2-adw-1 libnotify-bin"
fi

chmod +x "$HERE/usb-backup"
mkdir -p "$APPS" "$ICONS"
cp "$HERE/assets/$ID.svg" "$ICONS/$ID.svg"
cat > "$APPS/$ID.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=USB Backup
GenericName=Backup to a USB drive
Comment=Keep folders backed up to a USB drive, by itself when you plug it in
Exec="$HERE/usb-backup"
Icon=$ID
Terminal=false
Categories=Utility;Archiving;
Keywords=backup;usb;sync;rsync;lexar;copy;drive;
StartupNotify=true
Actions=backup;

[Desktop Action backup]
Name=Back up now
Exec="$HERE/usb-backup" run
DESKTOP
gtk-update-icon-cache -q -t "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
update-desktop-database -q "$APPS" 2>/dev/null || true

# Take over from the older usb-sync.sh trigger, if it's there (reversible:
#   systemctl --user enable --now lexar-backup.path)
if [ -f "$HOME/.config/systemd/user/lexar-backup.path" ] && \
   systemctl --user is-enabled lexar-backup.path >/dev/null 2>&1; then
    systemctl --user disable lexar-backup.path >/dev/null 2>&1 || true
    echo "Turned off the old lexar-backup.path trigger (USB Backup replaces it)."
fi

# Back up on plug-in: a systemd --user watcher for drives being plugged in.
DRIVE="$(python3 -c 'from usbbackup import config; s = config.Settings.load(); print(s.display_name if s.linked and s.auto_start else "")')"
python3 -c "from usbbackup import config, trigger; import sys; s = config.Settings.load(); sys.exit(0 if (not s.auto_start or trigger.install()) else 1)" \
    || echo "Couldn't set up the automatic start; use Back up now (or Settings → Start when plugged in)."
if [ -n "$DRIVE" ]; then
    echo "Backups start by themselves when “$DRIVE” is plugged in."
else
    echo "Open USB Backup to choose your drive and folders."
fi

if [ -f /etc/systemd/system/lexar-backup.service ] || [ -f /etc/udev/rules.d/99-lexar-backup.rules ]; then
    cat <<NOTE

Note: an older system-wide trigger still starts usb-sync.sh on plug-in. USB Backup waits
for it to finish, but you only need one. To remove the old one:
  sudo rm /etc/systemd/system/lexar-backup.service /etc/udev/rules.d/99-lexar-backup.rules
  sudo systemctl daemon-reload && sudo udevadm control --reload-rules
NOTE
fi
echo "Installed: look for “USB Backup” in your apps."
