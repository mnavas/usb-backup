"""USB Backup window (GTK 4 + libadwaita).

The window never copies anything itself: "Back up now" starts
`usb-backup run` as its own process and the window follows its progress file,
so closing the window never stops a backup, and a backup started by plugging
the drive in shows up here the same way.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk  # noqa: E402

from . import config, drive as drivemod, engine, trigger  # noqa: E402

APP_ID = trigger.APP_ID
HERE = Path(__file__).resolve().parent.parent
LAUNCHER = HERE / "usb-backup"

CSS = """
:root { --accent-bg-color: #26A269; --accent-color: #57E389; --accent-fg-color: #ffffff; }
@define-color accent_bg_color #26A269;
@define-color accent_color #57E389;
.drive-card { padding: 18px 20px; border-radius: 14px; }
.drive-name { font-size: 1.45em; font-weight: 800; }
.dot { min-width: 10px; min-height: 10px; border-radius: 5px; }
.dot.ok { background: #33D17A; }
.dot.off { background: #77767B; }
.dot.busy { background: #F6D32D; }
.big-button { padding: 10px 26px; font-weight: 700; font-size: 1.05em; }
.kind { font-size: 0.78em; font-weight: 800; padding: 1px 7px; border-radius: 5px; }
.kind.new { background: alpha(#33D17A, 0.18); color: #57E389; }
.kind.updated { background: alpha(#62A0EA, 0.18); color: #99C1F1; }
.kind.deleted { background: alpha(#ED333B, 0.18); color: #F66151; }
.kind.renamed, .kind.too-big, .kind.differs, .kind.missing
  { background: alpha(#F6D32D, 0.18); color: #F8E45C; }
.path { font-family: monospace; font-size: 0.92em; }
.chip { padding: 3px 12px; border-radius: 99px; min-height: 0; }
.problem { color: #F8E45C; }
"""

KIND_LABEL = {"new": "NEW", "updated": "UPDATED", "deleted": "REMOVED", "renamed": "RENAMED",
              "too-big": "TOO BIG", "differs": "DIFFERS", "missing": "MISSING"}
FILTERS = [("all", "All"), ("new", "New"), ("updated", "Updated"), ("deleted", "Removed"),
           ("problems", "Renamed & skipped")]


def when(ts: float) -> str:
    d = datetime.fromtimestamp(ts)
    today = datetime.now().date()
    if d.date() == today:
        return f"Today {d:%H:%M}"
    if (today - d.date()).days == 1:
        return f"Yesterday {d:%H:%M}"
    return f"{d:%a %d %b %H:%M}"


def ago(ts: float) -> str:
    s = time.time() - ts
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    days = int(s // 86400)
    return "yesterday" if days == 1 else f"{days} days ago"


def took(sec: float) -> str:
    sec = int(max(0, sec))
    if sec < 60:
        return f"{sec} s"
    if sec < 3600:
        return f"{sec // 60} min {sec % 60:02d} s"
    return f"{sec // 3600} h {sec % 3600 // 60:02d} min"


def tilde(p: str) -> str:
    h = str(Path.home())
    return "~" + p[len(h):] if p == h or p.startswith(h + "/") else p


def run_headline(r: dict) -> str:
    t = r.get("totals", {})
    kind, status = r.get("kind"), r.get("status")
    if kind == "verify":
        if status in ("done", "partial"):
            n = t.get("updated", 0) + t.get("new", 0)
            return "Checked the copy: everything matches" if n == 0 else \
                f"Checked the copy: {n} file{'s' if n != 1 else ''} differ"
        return "Check didn't finish"
    if status == "failed":
        return "Backup failed"
    if status == "stopped":
        return f"Backup stopped · {t.get('files', 0)} files copied"
    if status == "running":
        return "Backing up…"
    if t.get("files", 0) == 0 and t.get("deleted", 0) == 0:
        return "Up to date · nothing had changed"
    bits = f"Backed up {t['files']} file{'s' if t['files'] != 1 else ''} ({drivemod.human(t.get('bytes', 0))})"
    if t.get("deleted"):
        bits += f" · {t['deleted']} removed"
    return bits


class FileItem(GObject.Object):
    def __init__(self, d: dict):
        super().__init__()
        self.folder = d.get("f", "")
        self.path = d.get("p", "")
        self.size = d.get("s", 0)
        self.kind = d.get("k", "")


# --------------------------------------------------------------------- window
class Window(Adw.ApplicationWindow):
    def __init__(self, app: "App"):
        super().__init__(application=app, title="USB Backup", default_width=760,
                         default_height=760)
        self.app = app
        self.s = app.settings
        self.drive: drivemod.Drive | None = None
        self.progress: dict | None = None
        self._was_running = False
        self._last_runs: list[dict] = []
        self._expect_after: str | None = None     # newest run id when we started one
        self._busy_toast: Adw.Toast | None = None

        self.toasts = Adw.ToastOverlay()
        self.nav = Adw.NavigationView()
        self.toasts.set_child(self.nav)
        self.set_content(self.toasts)
        self.main_page = self._build_main()
        self.nav.add(self.main_page)

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)

        self.refresh_drive()
        self.refresh_history()
        self.refresh_folders()
        self.refresh_skips()
        GLib.timeout_add(500, self._tick)
        GLib.timeout_add_seconds(3, self._tick_drive)
        if not self.s.linked and not self.s.folders:
            self.start_welcome()

    # ------------------------------------------------------------- building
    def _build_main(self) -> Adw.NavigationPage:
        tv = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        menu = Gio.Menu()
        sec1 = Gio.Menu()
        sec1.append("Check what would change", "app.preview")
        sec1.append("Check the copy for damage", "app.verify")
        menu.append_section(None, sec1)
        sec2 = Gio.Menu()
        sec2.append("Settings", "app.settings")
        sec2.append("Open the drive", "app.open-drive")
        sec2.append("Keyboard shortcuts", "app.shortcuts")
        sec2.append("About USB Backup", "app.about")
        menu.append_section(None, sec2)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Menu", primary=True))
        tv.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(self._build_drive_card())
        self.stack.add_titled_with_icon(self._build_activity(), "activity", "Activity",
                                        "document-open-recent-symbolic")
        self.stack.add_titled_with_icon(self._build_folders(), "folders", "Folders",
                                        "folder-symbolic")
        self.stack.add_titled_with_icon(self._build_skips(), "skip", "Skipped",
                                        "action-unavailable-symbolic")
        self.stack.set_vexpand(True)
        box.append(self.stack)
        tv.set_content(box)
        return Adw.NavigationPage(child=tv, title="USB Backup", tag="main")

    def _build_drive_card(self) -> Gtk.Widget:
        clamp = Adw.Clamp(maximum_size=720, margin_top=12, margin_bottom=6,
                          margin_start=12, margin_end=12)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                       css_classes=["card", "drive-card"])
        top = Gtk.Box(spacing=14)
        icon = Gtk.Image(icon_name="drive-removable-media-symbolic", pixel_size=40,
                         valign=Gtk.Align.CENTER)
        top.append(icon)
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, hexpand=True,
                       valign=Gtk.Align.CENTER)
        row = Gtk.Box(spacing=8)
        self.dot = Gtk.Box(css_classes=["dot", "off"], valign=Gtk.Align.CENTER)
        row.append(self.dot)
        self.drive_name = Gtk.Label(xalign=0, css_classes=["drive-name"])
        row.append(self.drive_name)
        info.append(row)
        self.drive_sub = Gtk.Label(xalign=0, wrap=True, css_classes=["dim-label"])
        info.append(self.drive_sub)
        self.last_label = Gtk.Label(xalign=0, wrap=True, css_classes=["caption"])
        info.append(self.last_label)
        top.append(info)
        self.main_btn = Gtk.Button(label="Back up now", valign=Gtk.Align.CENTER,
                                   css_classes=["pill", "suggested-action", "big-button"],
                                   tooltip_text="Copy new and changed files to the drive (Ctrl+B)")
        self.main_btn.connect("clicked", lambda *_: self.backup_or_stop())
        top.append(self.main_btn)
        card.append(top)

        # live progress, only while a backup runs
        self.prog_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, visible=False)
        self.prog_title = Gtk.Label(xalign=0, css_classes=["heading"])
        self.prog_box.append(self.prog_title)
        self.prog_bar = Gtk.ProgressBar()
        self.prog_box.append(self.prog_bar)
        self.prog_file = Gtk.Label(xalign=0, ellipsize=3, css_classes=["path", "dim-label"])
        self.prog_box.append(self.prog_file)
        self.prog_stats = Gtk.Label(xalign=0, css_classes=["caption"])
        self.prog_box.append(self.prog_stats)
        card.append(self.prog_box)
        clamp.set_child(card)
        return clamp

    def _page(self) -> tuple[Gtk.ScrolledWindow, Gtk.Box]:
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        clamp = Adw.Clamp(maximum_size=720, margin_top=6, margin_bottom=18,
                          margin_start=12, margin_end=12)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        clamp.set_child(box)
        sw.set_child(clamp)
        return sw, box

    # Activity -------------------------------------------------------------
    def _build_activity(self) -> Gtk.Widget:
        self.act_stack = Gtk.Stack()
        self.act_empty = Adw.StatusPage(icon_name="document-open-recent-symbolic",
                                        title="No backups yet",
                                        description="Plug in the drive, or press Back up now. "
                                                    "Each backup is listed here with every file "
                                                    "it copied.")
        self.act_stack.add_named(self.act_empty, "empty")
        sw, box = self._page()
        self.act_group = Adw.PreferencesGroup(title="Recent backups")
        self.act_list = Gtk.ListBox(css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE)
        self.act_group.add(self.act_list)
        box.append(self.act_group)
        self.act_stack.add_named(sw, "list")
        return self.act_stack

    # Folders --------------------------------------------------------------
    def _build_folders(self) -> Gtk.Widget:
        sw, box = self._page()
        self.fold_group = Adw.PreferencesGroup(
            title="Folders to keep backed up",
            description="Each one is copied to a folder of the same name on the drive. "
                        "Drop folders here to add them.")
        add = Gtk.Button(icon_name="list-add-symbolic", label="Add folder…",
                         css_classes=["flat"], tooltip_text="Add a folder (Ctrl+O)")
        add.set_child(Adw.ButtonContent(icon_name="list-add-symbolic", label="Add folder…"))
        add.connect("clicked", lambda *_: self.add_folder_dialog())
        self.fold_group.set_header_suffix(add)
        box.append(self.fold_group)
        self.fold_rows: list[Gtk.Widget] = []
        self.fold_empty = Adw.ActionRow(title="No folders yet",
                                        subtitle="Press Add folder… or drop a folder here")
        return sw

    # Skipped --------------------------------------------------------------
    def _build_skips(self) -> Gtk.Widget:
        sw, box = self._page()
        self.preset_group = Adw.PreferencesGroup(
            title="Skip things that can be rebuilt",
            description="Skipping these makes backups much faster; they can be downloaded "
                        "or regenerated again.")
        self.preset_rows = {}
        for name, pats in config.PRESETS.items():
            r = Adw.SwitchRow(title=GLib.markup_escape_text(name), subtitle=GLib.markup_escape_text(
                ", ".join(pats[:6]) + (" …" if len(pats) > 6 else "")))
            r.connect("notify::active", self._on_preset, name)
            self.preset_group.add(r)
            self.preset_rows[name] = r
        box.append(self.preset_group)

        self.pat_group = Adw.PreferencesGroup(
            title="Also skip",
            description="Matched in every folder. *.iso skips files, a trailing / means a "
                        "folder (videos/). To skip one particular folder, use Skip a folder "
                        "inside… on the Folders tab.")
        self.pat_entry = Adw.EntryRow(title="Add a pattern, e.g. *.iso or videos/",
                                      show_apply_button=True)
        self.pat_entry.connect("apply", self._on_add_pattern)
        self.pat_entry.connect("entry-activated", self._on_add_pattern)
        self.pat_group.add(self.pat_entry)
        box.append(self.pat_group)
        self.pat_rows: list[Gtk.Widget] = []

        self.fat_group = Adw.PreferencesGroup(title="This drive's limits")
        self.fat_row = Adw.ActionRow(
            title="FAT32 can't hold files over 4 GB",
            subtitle=GLib.markup_escape_text(
                "They're listed as skipped after each backup. Names with : ? * | < > \" "
                "are copied under a safe name (: becomes -)."))
        self.fat_row.add_prefix(Gtk.Image(icon_name="dialog-information-symbolic"))
        self.fat_group.add(self.fat_row)
        box.append(self.fat_group)
        return sw

    # ------------------------------------------------------------ refreshing
    def refresh_drive(self):
        self.drive = drivemod.find_linked(self.s)
        if self.drive and not self.s.drive_id:
            drivemod.adopt(self.s, self.drive)      # older setup: give the drive its marker
        running = self.progress is not None
        self.drive_name.set_label(self.s.display_name if self.s.linked else "No backup drive")
        if running:
            self.dot.set_css_classes(["dot", "busy"])
        elif self.drive:
            self.dot.set_css_classes(["dot", "ok"])
        else:
            self.dot.set_css_classes(["dot", "off"])
        if self.drive:
            d = self.drive
            self.drive_sub.set_label(f"Plugged in · {drivemod.human(d.free)} free of "
                                     f"{drivemod.human(d.total)} · {d.fs_name}")
        elif not self.s.linked:
            self.drive_sub.set_label("Choose a USB stick or external disk to keep your backups on")
        else:
            auto = {"backup": "it backs up by itself when you plug it in",
                    "window": "this window opens when you plug it in",
                    "nothing": "plug it in, then press Back up now"}[self.s.on_plug]
            if not (trigger.installed() and self.s.auto_start):
                auto = "plug it in, then press Back up now"
            self.drive_sub.set_label(f"Not plugged in — {auto}")
        self.fat_group.set_visible(bool(self.drive and self.drive.is_fat) or not self.drive)
        last = engine.last_backup()
        if last:
            self.last_label.set_label(f"Last backup {ago(last['finished'] or last['started'])} · "
                                      + run_headline(last))
        else:
            self.last_label.set_label("Never backed up from this app")
        if not running and not self.s.linked:
            self.main_btn.set_label("Choose a drive…")
            self.main_btn.set_css_classes(["pill", "suggested-action", "big-button"])
            self.main_btn.set_sensitive(True)
            self.main_btn.set_tooltip_text("Pick the USB drive to back up to")
        elif not running:
            self.main_btn.set_label("Back up now")
            self.main_btn.set_css_classes(["pill", "suggested-action", "big-button"])
            ok = bool(self.drive) and any(f.enabled for f in self.s.folders)
            self.main_btn.set_sensitive(ok)
            self.main_btn.set_tooltip_text(
                "Copy new and changed files to the drive (Ctrl+B)" if ok else
                ("Plug in the drive first" if not self.drive else "Add a folder first"))
        self.app.lookup_action("preview").set_enabled(bool(self.drive) and not running)
        self.app.lookup_action("verify").set_enabled(bool(self.drive) and not running)
        self.app.lookup_action("open-drive").set_enabled(bool(self.drive))

    def refresh_history(self):
        runs = engine.history(60)
        self._last_runs = runs
        while (c := self.act_list.get_first_child()):
            self.act_list.remove(c)
        self.act_stack.set_visible_child_name("list" if runs else "empty")
        for r in runs:
            row = Adw.ActionRow(title=GLib.markup_escape_text(run_headline(r)), activatable=True)
            sub = [when(r["started"]), r.get("drive", "")]
            sub.append("when plugged in" if r.get("trigger") == "plug" else "started by hand")
            if r.get("finished"):
                sub.append("took " + took(r["finished"] - r["started"]))
            if r.get("status") == "partial" and r.get("message"):
                sub.append(r["message"])
            elif r.get("status") == "failed" and r.get("message"):
                sub.append(r["message"])
            row.set_subtitle(GLib.markup_escape_text(" · ".join(s for s in sub if s)))
            icon = {"done": ("object-select-symbolic", "success"),
                    "partial": ("dialog-warning-symbolic", "warning"),
                    "stopped": ("media-playback-stop-symbolic", "dim-label"),
                    "failed": ("dialog-error-symbolic", "error"),
                    "running": ("emblem-synchronizing-symbolic", "accent")}.get(
                r.get("status"), ("object-select-symbolic", "dim-label"))
            row.add_prefix(Gtk.Image(icon_name=icon[0], css_classes=[icon[1]]))
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            row.connect("activated", lambda _r, rr=r: self.show_run(rr))
            self.act_list.append(row)

    def refresh_folders(self):
        for r in self.fold_rows:
            self.fold_group.remove(r)
        self.fold_rows = []
        last = engine.last_backup()
        per = {f["name"]: f for f in (last or {}).get("folders", [])}
        if not self.s.folders:
            self.fold_group.add(self.fold_empty)
            self.fold_rows.append(self.fold_empty)
        for f in self.s.folders:
            exp = Adw.ExpanderRow(title=GLib.markup_escape_text(f.name))
            dest = "/".join(x for x in (self.s.display_name if self.s.linked else "drive",
                                        self.s.base, f.dest) if x)
            sub = f"{tilde(f.path)} → {dest}"
            info = per.get(f.name)
            if not Path(f.path).is_dir():
                sub += " · missing on this computer"
            elif info and last:
                n = info.get("new", 0) + info.get("updated", 0) + info.get("renamed", 0)
                sub += (f" · {n} file{'s' if n != 1 else ''} copied {ago(last['started'])}" if n
                        else f" · up to date {ago(last['started'])}")
            if f.excludes:
                sub += f" · skips {len(f.excludes)} inside"
            exp.set_subtitle(GLib.markup_escape_text(sub))
            exp.add_prefix(Gtk.Image(icon_name="folder-symbolic"))
            sw = Gtk.Switch(active=f.enabled, valign=Gtk.Align.CENTER,
                            tooltip_text="Include this folder in backups")
            sw.connect("notify::active", self._on_folder_switch, f)
            exp.add_suffix(sw)
            for pat in f.excludes:
                r = Adw.ActionRow(title=GLib.markup_escape_text(pat.strip("/")),
                                  subtitle="Skipped inside this folder")
                r.add_prefix(Gtk.Image(icon_name="action-unavailable-symbolic"))
                rm = Gtk.Button(icon_name="edit-delete-symbolic", css_classes=["flat"],
                                valign=Gtk.Align.CENTER, tooltip_text="Back it up again")
                rm.connect("clicked", self._on_unskip_inside, f, pat)
                r.add_suffix(rm)
                exp.add_row(r)
            actions = Adw.ActionRow(title="")
            skip_btn = Gtk.Button(valign=Gtk.Align.CENTER, css_classes=["flat"])
            skip_btn.set_child(Adw.ButtonContent(icon_name="action-unavailable-symbolic",
                                                 label="Skip a folder inside…"))
            skip_btn.connect("clicked", lambda _b, ff=f: self.skip_inside_dialog(ff))
            actions.add_prefix(skip_btn)
            rm_btn = Gtk.Button(valign=Gtk.Align.CENTER, css_classes=["flat", "error"])
            rm_btn.set_child(Adw.ButtonContent(icon_name="list-remove-symbolic",
                                               label="Stop backing up"))
            rm_btn.connect("clicked", lambda _b, ff=f: self.remove_folder(ff))
            actions.add_suffix(rm_btn)
            exp.add_row(actions)
            self.fold_group.add(exp)
            self.fold_rows.append(exp)

    def refresh_skips(self):
        cur = set(self.s.excludes)
        self._updating = True
        for name, r in self.preset_rows.items():
            r.set_active(all(p in cur for p in config.PRESETS[name]))
        self._updating = False
        for r in self.pat_rows:
            self.pat_group.remove(r)
        self.pat_rows = []
        preset_pats = {p for pats in config.PRESETS.values() for p in pats}
        for pat in [p for p in self.s.excludes if p not in preset_pats]:
            r = Adw.ActionRow(title=GLib.markup_escape_text(pat),
                              subtitle="A folder, everywhere" if pat.endswith("/") else "Files, everywhere")
            r.add_css_class("path")
            rm = Gtk.Button(icon_name="edit-delete-symbolic", css_classes=["flat"],
                            valign=Gtk.Align.CENTER, tooltip_text="Stop skipping")
            rm.connect("clicked", self._on_remove_pattern, pat)
            r.add_suffix(rm)
            self.pat_group.add(r)
            self.pat_rows.append(r)

    # -------------------------------------------------------------- polling
    def _tick(self):
        p = engine.read_progress()
        running = p is not None
        self.progress = p
        if running:
            if not self._was_running:
                self.refresh_drive()
                self.main_btn.set_label("Stop")
                self.main_btn.set_css_classes(["pill", "destructive-action", "big-button"])
                self.main_btn.set_sensitive(True)
                self.main_btn.set_tooltip_text("Stop the backup; what's copied so far stays (Ctrl+B)")
            self.prog_box.set_visible(True)
            kind = p.get("kind")
            verb = "Checking" if kind == "verify" else ("Looking at" if kind == "preview" else "Backing up")
            n, i = p.get("folder_count", 0), p.get("folder_index", 0)
            self.prog_title.set_label(f"{verb} {p.get('folder', '')} · folder {i + 1} of {n}"
                                      if n else f"{verb}…")
            # whole backup: finished folders plus this folder's share
            pct = min(1.0, p.get("percent", 0) / 100)
            self.prog_bar.set_fraction(max(0.02, (i + pct) / n) if n else 0.0)
            self.prog_file.set_label(p.get("file") or "Comparing files…")
            el = time.time() - p.get("started", time.time())
            stats = [f"{p.get('files', 0)} files", drivemod.human(p.get("bytes", 0))]
            if p.get("speed"):
                stats.append(p["speed"])
            stats.append(took(el))
            self.prog_stats.set_label(" · ".join(stats) + "   ·   You can close this window; "
                                                          "the backup keeps going.")
        elif self._was_running or self._expect_after is not None:
            newest = engine.history(1)
            new_id = newest[0]["id"] if newest else ""
            if self._was_running or (new_id and new_id != self._expect_after):
                self.prog_box.set_visible(False)
                self.refresh_drive()
                self.refresh_history()
                self.refresh_folders()
                if self._last_runs and new_id != self._expect_after:
                    r = self._last_runs[0]
                    self.toast(run_headline(r), r)
                self._expect_after = None
        self._was_running = running
        return True

    def _tick_drive(self):
        had = self.drive is not None
        if not self.progress:
            self.refresh_drive()
        if had != (self.drive is not None):
            self.toast(f"{self.s.display_name} plugged in" if self.drive else
                       f"{self.s.display_name} unplugged")
        return True

    # -------------------------------------------------------------- actions
    def toast(self, text: str, run: dict | None = None):
        t = Adw.Toast(title=GLib.markup_escape_text(text), timeout=5)
        if run:
            t.set_button_label("Details")
            t.connect("button-clicked", lambda *_: self.show_run(run))
        self.toasts.add_toast(t)

    def backup_or_stop(self):
        if self.progress:
            engine.stop_running()
            self.toast("Stopping… files copied so far stay on the drive")
            return
        if not self.s.linked:
            self.choose_drive()
            return
        if not self.drive:
            self.toast(f"Plug in {self.s.display_name} first")
            return
        if not any(f.enabled for f in self.s.folders):
            self.toast("Add a folder to back up first")
            self.stack.set_visible_child_name("folders")
            return
        self.s.save()
        self._expect_after = self._last_runs[0]["id"] if self._last_runs else ""
        subprocess.Popen([str(LAUNCHER), "run"], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.main_btn.set_sensitive(False)
        self.toast("Backup started")

    def preview(self, kind: str = "preview"):
        if self.progress or not self.drive:
            return
        self.s.save()
        if kind == "verify":
            self._expect_after = self._last_runs[0]["id"] if self._last_runs else ""
            subprocess.Popen([str(LAUNCHER), "verify"], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.toast("Checking every file on the drive against this computer — this reads "
                       "everything, so it takes a while")
            return
        self._busy_toast = Adw.Toast(title="Looking for new and changed files…", timeout=0)
        self.toasts.add_toast(self._busy_toast)

        def done(r):
            if self._busy_toast:
                self._busy_toast.dismiss()
                self._busy_toast = None
            self.show_run(r)

        def work():
            try:
                out = subprocess.run([str(LAUNCHER), "preview", "--json"], capture_output=True,
                                     text=True, timeout=3600).stdout
                r = json.loads(out.strip().splitlines()[-1])
            except Exception:  # noqa: BLE001
                GLib.idle_add(lambda: (self._busy_toast and self._busy_toast.dismiss(),
                                       self.toast("Couldn't check — is a backup already running?")))
                return
            GLib.idle_add(done, r)
        threading.Thread(target=work, daemon=True).start()

    def add_folder_dialog(self):
        dlg = Gtk.FileDialog(title="Choose a folder to back up", modal=True,
                             initial_folder=Gio.File.new_for_path(str(Path.home())))
        dlg.select_multiple_folders(self, None, self._on_folders_chosen)

    def _on_folders_chosen(self, dlg, res):
        try:
            files = dlg.select_multiple_folders_finish(res)
        except GLib.Error:
            return
        self.add_paths([files.get_item(i).get_path() for i in range(files.get_n_items())])

    def add_paths(self, paths: list[str]):
        added, skipped = [], []
        for p in paths:
            if not p or not Path(p).is_dir():
                skipped.append(p)
                continue
            inside = self.s.folder_for(p)
            if inside and inside.path != str(Path(p).resolve()):
                skipped.append(p)
                continue
            n = len(self.s.folders)
            f = self.s.add_folder(p)
            if len(self.s.folders) > n:
                added.append(f.name)
        self.s.save()
        self.refresh_folders()
        self.refresh_drive()
        if added:
            self.toast(f"Added {', '.join(added)} — it's copied on the next backup")
        if skipped and not added:
            self.toast("Only folders can be added, and not ones already inside a backed-up folder")

    def remove_folder(self, f: config.Folder):
        i = self.s.folders.index(f)
        self.s.folders.remove(f)
        self.s.save()
        self.refresh_folders()
        self.refresh_drive()
        t = Adw.Toast(title=GLib.markup_escape_text(
            f"{f.name} won't be backed up any more. Its copy on the drive stays."),
            button_label="Undo", timeout=7)

        def undo(*_):
            self.s.folders.insert(min(i, len(self.s.folders)), f)
            self.s.save()
            self.refresh_folders()
            self.refresh_drive()
        t.connect("button-clicked", undo)
        self.toasts.add_toast(t)

    def skip_inside_dialog(self, f: config.Folder):
        dlg = Gtk.FileDialog(title=f"Skip a folder inside {f.name}", modal=True,
                             initial_folder=Gio.File.new_for_path(f.path))
        dlg.select_folder(self, None, self._on_skip_chosen, f)

    def _on_skip_chosen(self, dlg, res, f):
        try:
            path = dlg.select_folder_finish(res).get_path()
        except GLib.Error:
            return
        try:
            rel = Path(path).resolve().relative_to(Path(f.path))
        except ValueError:
            self.toast(f"That folder isn't inside {f.name}")
            return
        if str(rel) == ".":
            self.toast("To stop backing up the whole folder, use Stop backing up")
            return
        pat = f"/{rel}/"
        if pat not in f.excludes:
            f.excludes.append(pat)
        self.s.save()
        self.refresh_folders()
        self.toast(f"Skipping {f.name}/{rel} from now on")

    def _on_unskip_inside(self, _b, f, pat):
        f.excludes.remove(pat)
        self.s.save()
        self.refresh_folders()
        self.toast(f"{f.name}/{pat.strip('/')} is backed up again")

    def _on_folder_switch(self, sw, _p, f):
        f.enabled = sw.get_active()
        self.s.save()
        self.refresh_drive()

    def _on_preset(self, row, _p, name):
        if getattr(self, "_updating", False):
            return
        pats = config.PRESETS[name]
        if row.get_active():
            self.s.excludes += [p for p in pats if p not in self.s.excludes]
        else:
            self.s.excludes = [p for p in self.s.excludes if p not in pats]
        self.s.save()
        self.toast(("Skipping " if row.get_active() else "Backing up ") + name.lower())

    def _on_add_pattern(self, row, *_):
        pat = row.get_text().strip()
        if not pat:
            return
        if pat.startswith("/") or pat.startswith("~"):
            self.toast("To skip one particular folder, open it on the Folders tab and use "
                       "Skip a folder inside…")
            return
        if pat not in self.s.excludes:
            self.s.excludes.append(pat)
            self.s.save()
        row.set_text("")
        self.refresh_skips()
        self.toast(f"Skipping {pat} everywhere from the next backup")

    def _on_remove_pattern(self, _b, pat):
        self.s.excludes.remove(pat)
        self.s.save()
        self.refresh_skips()
        t = Adw.Toast(title=GLib.markup_escape_text(f"{pat} is backed up again"),
                      button_label="Undo", timeout=6)

        def undo(*_):
            self.s.excludes.append(pat)
            self.s.save()
            self.refresh_skips()
        t.connect("button-clicked", undo)
        self.toasts.add_toast(t)

    def _on_drop(self, _t, value, *_):
        self.add_paths([f.get_path() for f in value.get_files()])
        self.stack.set_visible_child_name("folders")
        return True

    # ------------------------------------------------------------ run details
    def show_run(self, r: dict):
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        sw, box = self._page()
        preview = r.get("kind") == "preview"
        t = r.get("totals", {})

        head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=6)
        if preview:
            n = t.get("files", 0)
            title = "Nothing to copy — the drive is up to date" if n == 0 and not t.get("deleted") \
                else f"The next backup would copy {n} file{'s' if n != 1 else ''} " \
                     f"({drivemod.human(t.get('bytes', 0))})"
        else:
            title = run_headline(r)
        head.append(Gtk.Label(label=title, xalign=0, wrap=True, css_classes=["title-2"]))
        sub = [when(r["started"]), r.get("drive", "")]
        if r.get("finished") and not preview:
            sub.append("took " + took(r["finished"] - r["started"]))
        if r.get("message") and r.get("status") != "done":
            sub.append(r["message"])
        head.append(Gtk.Label(label=" · ".join(s for s in sub if s), xalign=0, wrap=True,
                              css_classes=["dim-label"]))
        box.append(head)

        if preview and t.get("files", 0) + t.get("deleted", 0):
            go = Gtk.Button(label="Back up now", halign=Gtk.Align.START,
                            css_classes=["pill", "suggested-action"])
            go.connect("clicked", lambda *_: (self.nav.pop(), self.backup_or_stop()))
            box.append(go)

        g = Adw.PreferencesGroup(title="Folders")
        for f in r.get("folders", []):
            n = f.get("new", 0) + f.get("updated", 0) + f.get("renamed", 0)
            parts = []
            if f.get("status") == "missing":
                parts.append("missing on this computer")
            elif n == 0 and not f.get("deleted") and not f.get("skipped"):
                parts.append("no changes" if f.get("status") not in ("waiting", "stopped") else
                             ("not reached" if f.get("status") == "waiting" else "stopped"))
            else:
                parts.append(f"{n} file{'s' if n != 1 else ''} · {drivemod.human(f.get('bytes', 0))}")
                if f.get("deleted"):
                    parts.append(f"{f['deleted']} removed")
                if f.get("skipped"):
                    parts.append(f"{f['skipped']} too big for the drive")
                if f.get("status") == "stopped":
                    parts.append("stopped")
                if f.get("status") == "waiting":
                    parts.append("not reached")
            errs = f.get("errors", [])
            if errs:
                exp = Adw.ExpanderRow(title=GLib.markup_escape_text(f["name"]),
                                      subtitle=GLib.markup_escape_text(
                                          " · ".join(parts) + f" · {len(errs)} problem"
                                          + ("s" if len(errs) != 1 else "")))
                exp.add_prefix(Gtk.Image(icon_name="dialog-warning-symbolic", css_classes=["warning"]))
                for e in errs[:50]:
                    er = Adw.ActionRow(title=GLib.markup_escape_text(e))
                    er.set_title_lines(3)
                    exp.add_row(er)
                g.add(exp)
            else:
                row = Adw.ActionRow(title=GLib.markup_escape_text(f["name"]),
                                    subtitle=GLib.markup_escape_text(" · ".join(parts)))
                row.add_prefix(Gtk.Image(icon_name="folder-symbolic"))
                g.add(row)
        box.append(g)

        files = r.get("files", [])
        if files:
            fg = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            label = "Files" + (f" (first {len(files)})" if r.get("truncated") else f" ({len(files)})")
            fg.append(Gtk.Label(label=label, xalign=0, css_classes=["heading"]))
            bar = Gtk.Box(spacing=6)
            search = Gtk.SearchEntry(placeholder_text="Find a file…", hexpand=True)
            bar.append(search)
            fg.append(bar)
            chips = Gtk.Box(spacing=6)
            store = Gio.ListStore(item_type=FileItem)
            for d in files:
                store.append(FileItem(d))
            state = {"kind": "all", "q": ""}
            flt = Gtk.CustomFilter.new(lambda it: self._match(it, state))
            model = Gtk.FilterListModel(model=store, filter=flt)
            count = Gtk.Label(xalign=1, hexpand=True, css_classes=["dim-label", "caption"])

            def changed(*_):
                flt.changed(Gtk.FilterChange.DIFFERENT)
                count.set_label(f"{model.get_n_items()} shown")
            group = None
            for key, text in FILTERS:
                n = len(files) if key == "all" else sum(
                    1 for x in files if (x["k"] == key if key != "problems"
                                         else x["k"] in ("renamed", "too-big", "differs", "missing")))
                if n == 0 and key != "all":
                    continue
                b = Gtk.ToggleButton(label=f"{text} {n}", css_classes=["chip"], group=group,
                                     active=key == "all")
                group = group or b
                b.connect("toggled", lambda btn, k=key: btn.get_active() and (
                    state.update(kind=k), changed()))
                chips.append(b)
            chips.append(count)
            fg.append(chips)
            search.connect("search-changed", lambda e: (state.update(q=e.get_text().lower()), changed()))

            fac = Gtk.SignalListItemFactory()
            fac.connect("setup", self._file_setup)
            fac.connect("bind", self._file_bind)
            lv = Gtk.ListView(model=Gtk.NoSelection(model=model), factory=fac,
                              css_classes=["boxed-list"])
            frame = Gtk.ScrolledWindow(min_content_height=360, max_content_height=520,
                                       propagate_natural_height=True,
                                       hscrollbar_policy=Gtk.PolicyType.NEVER)
            frame.set_child(lv)
            fg.append(frame)
            changed()
            box.append(fg)
            key = Gtk.ShortcutController()
            key.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string("<Control>f"),
                                              Gtk.CallbackAction.new(lambda *_: search.grab_focus() or True)))
            tv.add_controller(key)
        tv.set_content(sw)
        page = Adw.NavigationPage(child=tv, title="What would change" if preview else "Backup details")
        self.nav.push(page)

    @staticmethod
    def _match(it: FileItem, state: dict) -> bool:
        k = state["kind"]
        if k == "problems":
            if it.kind not in ("renamed", "too-big", "differs", "missing"):
                return False
        elif k != "all" and it.kind != k:
            return False
        q = state["q"]
        return not q or q in it.path.lower() or q in it.folder.lower()

    @staticmethod
    def _file_setup(_f, item):
        row = Gtk.Box(spacing=10, margin_top=6, margin_bottom=6, margin_start=12, margin_end=12)
        kind = Gtk.Label(css_classes=["kind"], width_chars=9)
        path = Gtk.Label(xalign=0, hexpand=True, ellipsize=1, css_classes=["path"])
        size = Gtk.Label(xalign=1, css_classes=["dim-label", "caption"])
        row.append(kind)
        row.append(path)
        row.append(size)
        item.set_child(row)

    @staticmethod
    def _file_bind(_f, item):
        it: FileItem = item.get_item()
        row = item.get_child()
        kind = row.get_first_child()
        path = kind.get_next_sibling()
        size = path.get_next_sibling()
        kind.set_label(KIND_LABEL.get(it.kind, it.kind.upper()))
        kind.set_css_classes(["kind", it.kind])
        path.set_label(f"{it.folder}/{it.path}")
        path.set_tooltip_text(f"{it.folder}/{it.path}")
        size.set_label(drivemod.human(it.size) if it.kind != "deleted" else "")


    # ---------------------------------------------------------- choosing a drive
    def choose_drive(self):
        """Use a different drive (or the first one): pick, link, done."""
        def chosen(d: drivemod.Drive):
            old = self.s.drive_id
            err = drivemod.link(self.s, d)
            if err:
                self.toast(f"Couldn't use {d.name}: {err}")
                return
            if self.s.auto_start:
                trigger.install()
            self.nav.pop_to_tag("main")
            self.refresh_drive()
            self.refresh_folders()
            same = old and old == self.s.drive_id
            self.toast(f"Backing up to {d.name}" + ("" if same else
                       " — the first backup copies everything"))
        self.nav.push(self._drive_page(chosen, "Choose a backup drive", welcome=False))

    def _drive_page(self, on_chosen, title: str, welcome: bool) -> Adw.NavigationPage:
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar(show_back_button=not welcome))
        sw, box = self._page()
        if welcome:
            theme = Gtk.IconTheme.get_for_display(self.get_display())
            box.append(Gtk.Image(icon_name=APP_ID if theme.has_icon(APP_ID)
                                 else "drive-removable-media-symbolic",
                                 pixel_size=96, margin_top=12))
            box.append(Gtk.Label(label="Welcome to USB Backup", css_classes=["title-1"]))
            box.append(Gtk.Label(
                label="Your folders are copied to a USB drive, and from then on just the "
                      "changes, by itself whenever you plug it in. Three steps.",
                wrap=True, justify=Gtk.Justification.CENTER, css_classes=["dim-label"]))
        group = Adw.PreferencesGroup(
            title=("1 · " if welcome else "") + "Choose the drive",
            description="Any USB stick or external disk. Nothing on it is deleted: backups go "
                        "into their own folder, “USB Backup”.")
        box.append(group)
        status = Adw.StatusPage(icon_name="drive-removable-media-symbolic",
                                title="Plug in a USB drive",
                                description="It appears here as soon as it's plugged in.")
        status.set_child(Gtk.Spinner(spinning=True, width_request=24, height_request=24))
        status.add_css_class("compact")
        box.append(status)
        rows: list[Gtk.Widget] = []
        state = {"sig": None, "busy": False}

        def use(_b, d):
            if state["busy"]:
                return
            state["busy"] = True
            if d.mount:
                state["busy"] = False
                on_chosen(d)
                return
            self.toast(f"Opening {d.name}…")

            def work():
                got, err = drivemod.mount(d)
                GLib.idle_add(after, got, err)

            def after(got, err):
                state["busy"] = False
                if got:
                    on_chosen(got)
                else:
                    self.toast(f"Couldn't open {d.name}: {err}. Open it in Files, then try again")
            threading.Thread(target=work, daemon=True).start()

        def fill():
            if state.get("page") is not None and state["page"].get_parent() is None \
                    and state.get("shown"):
                return False                    # the page was closed
            drives = drivemod.list_usb()
            sig = [(d.device, str(d.mount), d.marker_id, d.free // 10**8) for d in drives]
            if sig == state["sig"]:
                return True
            state["sig"] = sig
            for r in rows:
                group.remove(r)
            rows.clear()
            status.set_visible(not drives)
            group.set_visible(bool(drives))
            for d in drives:
                bits = [drivemod.human(d.total), d.fs_name]
                if d.mount:
                    bits.append(f"{drivemod.human(d.free)} free")
                else:
                    bits.append("not opened yet")
                if d.marker_id and d.marker_id == self.s.drive_id:
                    bits.append("your backup drive now")
                elif d.marker_id:
                    bits.append("already has USB Backup backups")
                if d.is_fat:
                    bits.append("files over 4 GB can't go on FAT32")
                row = Adw.ActionRow(title=GLib.markup_escape_text(d.name),
                                    subtitle=GLib.markup_escape_text(" · ".join(bits)))
                row.add_prefix(Gtk.Image(icon_name="drive-removable-media-symbolic",
                                         pixel_size=32))
                current = d.marker_id and d.marker_id == self.s.drive_id
                btn = Gtk.Button(label="Using it" if current else "Use this drive",
                                 valign=Gtk.Align.CENTER, sensitive=not current,
                                 css_classes=["pill"] + ([] if current else ["suggested-action"]))
                btn.connect("clicked", use, d)
                row.add_suffix(btn)
                row.set_activatable_widget(btn)
                group.add(row)
                rows.append(row)
            return True
        fill()
        GLib.timeout_add_seconds(2, fill)
        page = Adw.NavigationPage(child=tv, title=title, tag="drive-picker" if not welcome else "welcome")
        state["page"] = page
        page.connect("shown", lambda *_: state.__setitem__("shown", True))
        tv.set_content(sw)
        return page

    # -------------------------------------------------------------- welcome
    def start_welcome(self):
        """First run: drive → folders → ready."""
        def chosen(d: drivemod.Drive):
            self._welcome_drive = d
            self.nav.push(self._welcome_folders())
        root = self._drive_page(chosen, "Welcome", welcome=True)
        self.nav.replace([root])

    def _welcome_folders(self) -> Adw.NavigationPage:
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        sw, box = self._page()
        group = Adw.PreferencesGroup(
            title="2 · Choose what to back up",
            description="Your usual folders are suggested. You can change this any time on the "
                        "Folders tab.")
        box.append(group)
        picks: dict[str, Adw.SwitchRow] = {}
        suggestions = [(GLib.UserDirectory.DIRECTORY_DOCUMENTS, True),
                       (GLib.UserDirectory.DIRECTORY_PICTURES, True),
                       (GLib.UserDirectory.DIRECTORY_DESKTOP, True),
                       (GLib.UserDirectory.DIRECTORY_MUSIC, False),
                       (GLib.UserDirectory.DIRECTORY_VIDEOS, False)]
        home = str(Path.home())
        cont = Gtk.Button(label="Continue", halign=Gtk.Align.END,
                          css_classes=["pill", "suggested-action"])

        def update(*_):
            cont.set_sensitive(any(r.get_active() for r in picks.values()))

        def add_row(path: str, on: bool):
            if path in picks or not path or path == home or not Path(path).is_dir():
                return
            r = Adw.SwitchRow(title=GLib.markup_escape_text(Path(path).name),
                              subtitle=GLib.markup_escape_text(tilde(path)), active=on)
            r.add_prefix(Gtk.Image(icon_name="folder-symbolic"))
            r.connect("notify::active", update)
            group.add(r)
            picks[path] = r
        for kind, on in suggestions:
            add_row(GLib.get_user_special_dir(kind) or "", on)
        for f in self.s.folders:
            add_row(f.path, True)
        more = Gtk.Button(halign=Gtk.Align.START, css_classes=["flat"])
        more.set_child(Adw.ButtonContent(icon_name="list-add-symbolic", label="Add another folder…"))

        def chosen_more(dlg, res):
            try:
                files = dlg.select_multiple_folders_finish(res)
            except GLib.Error:
                return
            for i in range(files.get_n_items()):
                add_row(files.get_item(i).get_path(), True)
            update()
        more.connect("clicked", lambda *_: Gtk.FileDialog(
            title="Add folders to back up", initial_folder=Gio.File.new_for_path(home)
        ).select_multiple_folders(self, None, chosen_more))
        box.append(more)
        box.append(Gtk.Label(
            label="Things that can be rebuilt (Python environments, node_modules, caches, "
                  "temp files) are skipped. Change that on the Skipped tab.",
            wrap=True, xalign=0, css_classes=["dim-label", "caption"]))

        def go(*_):
            self._welcome_paths = [p for p, r in picks.items() if r.get_active()]
            self.nav.push(self._welcome_ready())
        cont.connect("clicked", go)
        box.append(cont)
        update()
        tv.set_content(sw)
        return Adw.NavigationPage(child=tv, title="What to back up")

    def _welcome_ready(self) -> Adw.NavigationPage:
        d = self._welcome_drive
        paths = self._welcome_paths
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        sw, box = self._page()
        group = Adw.PreferencesGroup(title="3 · Ready")
        names = ", ".join(Path(p).name for p in paths)
        summary = Adw.ActionRow(
            title=GLib.markup_escape_text(f"Back up {len(paths)} folder{'s' if len(paths) != 1 else ''} "
                                          f"to {d.name}"),
            subtitle=GLib.markup_escape_text(f"{names} → {d.name}/{drivemod.default_base()}"))
        summary.set_subtitle_lines(3)
        summary.add_prefix(Gtk.Image(icon_name="drive-removable-media-symbolic"))
        group.add(summary)
        auto = Adw.SwitchRow(title="Back up by itself when it's plugged in",
                             subtitle="Only new and changed files are copied, in the background",
                             active=True)
        group.add(auto)
        box.append(group)
        btns = Gtk.Box(spacing=12, halign=Gtk.Align.END)
        later = Gtk.Button(label="Not now", css_classes=["pill"])
        start = Gtk.Button(label="Start the first backup", css_classes=["pill", "suggested-action"])
        btns.append(later)
        btns.append(start)
        box.append(btns)

        def finish(run_now: bool):
            for p in paths:
                self.s.add_folder(p)
            self.s.auto_start = auto.get_active()
            err = drivemod.link(self.s, d)
            if err:
                self.toast(f"Couldn't use {d.name}: {err}")
                return
            if self.s.auto_start:
                trigger.install()
            self.s.save()
            self.nav.replace([self.main_page])
            self.refresh_drive()
            self.refresh_folders()
            self.refresh_history()
            if run_now:
                self.backup_or_stop()
            else:
                self.toast("All set — plug the drive in any time, or press Back up now")
        later.connect("clicked", lambda *_: finish(False))
        start.connect("clicked", lambda *_: finish(True))
        tv.set_content(sw)
        return Adw.NavigationPage(child=tv, title="Ready")


# ------------------------------------------------------------------ settings
class Prefs(Adw.PreferencesDialog):
    def __init__(self, win: Window):
        super().__init__(title="Settings", search_enabled=False)
        self.win = win
        s = win.s
        page = Adw.PreferencesPage()
        g = Adw.PreferencesGroup(title="Backup drive")
        if s.linked:
            where = f"in “{s.base}”" if s.base else "at the top level"
            self.drive_row = Adw.ActionRow(
                title=GLib.markup_escape_text(s.display_name),
                subtitle=GLib.markup_escape_text(
                    f"Backups are kept {where} on it. It's recognised by a small hidden "
                    "file, so renaming it is fine."))
            self.drive_row.add_prefix(Gtk.Image(icon_name="drive-removable-media-symbolic"))
            change = Gtk.Button(label="Change…", valign=Gtk.Align.CENTER,
                                tooltip_text="Back up to a different drive, e.g. a new one")
            change.connect("clicked", lambda *_: (self.close(), win.choose_drive()))
            self.drive_row.add_suffix(change)
            forget = Gtk.Button(label="Forget", valign=Gtk.Align.CENTER,
                                css_classes=["destructive-action"],
                                tooltip_text="Stop backing up to this drive")
            forget.connect("clicked", lambda *_: self._forget())
            self.drive_row.add_suffix(forget)
        else:
            self.drive_row = Adw.ActionRow(title="No backup drive",
                                           subtitle="Choose the USB drive to keep your backups on")
            pick = Gtk.Button(label="Choose…", valign=Gtk.Align.CENTER,
                              css_classes=["suggested-action"])
            pick.connect("clicked", lambda *_: (self.close(), win.choose_drive()))
            self.drive_row.add_suffix(pick)
        g.add(self.drive_row)
        self.auto_row = Adw.SwitchRow(title="Start when the drive is plugged in",
                                      subtitle="Runs in the background, even with this window closed",
                                      active=s.auto_start and trigger.installed(),
                                      sensitive=s.linked)
        self.auto_row.connect("notify::active", self._on_auto)
        g.add(self.auto_row)
        self.plug_row = Adw.ComboRow(title="When it's plugged in",
                                     model=Gtk.StringList.new(list(config.ON_PLUG.values())),
                                     selected=list(config.ON_PLUG).index(s.on_plug),
                                     sensitive=s.linked and s.auto_start)
        self.plug_row.connect("notify::selected", self._on_plug)
        g.add(self.plug_row)
        self.notify_row = Adw.SwitchRow(title="Notifications",
                                        subtitle="When a backup starts and finishes",
                                        active=s.notify)
        self.notify_row.connect("notify::active", lambda r, *_: self._set("notify", r.get_active()))
        g.add(self.notify_row)
        page.add(g)

        g2 = Adw.PreferencesGroup(title="Copying")
        self.mode_row = Adw.ComboRow(title="Files deleted on this computer",
                                     subtitle="Keeping them is safest: a mistake here can't empty the backup",
                                     model=Gtk.StringList.new(["Keep on the drive",
                                                               "Delete there too (mirror)"]),
                                     selected=0 if s.mode == "add" else 1)
        self.mode_row.connect("notify::selected", self._on_mode)
        g2.add(self.mode_row)
        page.add(g2)

        g3 = Adw.PreferencesGroup(title="History")
        logs = Adw.ActionRow(title="Backup logs", subtitle=tilde(str(config.LOGS_DIR)),
                             activatable=True)
        logs.add_suffix(Gtk.Image(icon_name="folder-open-symbolic"))
        logs.connect("activated", lambda *_: (config.LOGS_DIR.mkdir(parents=True, exist_ok=True),
                                              Gtk.FileLauncher.new(Gio.File.new_for_path(
                                                  str(config.LOGS_DIR))).launch(win, None, None, None)))
        g3.add(logs)
        page.add(g3)
        self.add(page)

    def _set(self, k, v):
        setattr(self.win.s, k, v)
        self.win.s.save()
        self.win.refresh_drive()

    def _forget(self):
        name = self.win.s.display_name
        dlg = Adw.AlertDialog(
            heading=f"Forget {name}?",
            body="USB Backup stops backing up to it, also when it's plugged in. The backups "
                 "already on the drive stay there, and your folders and settings stay here. "
                 "Choosing it again later carries on where it left off.")
        dlg.add_response("cancel", "Keep it")
        dlg.add_response("forget", "Forget drive")
        dlg.set_response_appearance("forget", Adw.ResponseAppearance.DESTRUCTIVE)

        def done(d, res):
            if d.choose_finish(res) != "forget":
                return
            drivemod.unlink(self.win.s)
            trigger.remove()
            self.close()
            self.win.refresh_drive()
            self.win.refresh_folders()
            self.win.toast(f"Forgot {name} — its backups stay on it. Choose a drive to start again")
        dlg.choose(self, None, done)

    def _on_auto(self, row, *_):
        self._set("auto_start", row.get_active())
        if row.get_active():
            ok = trigger.install()
            self.win.toast("Backups start by themselves when the drive is plugged in" if ok
                           else "Couldn't set up the automatic start (systemd)")
        else:
            trigger.remove()
            self.win.toast("Automatic start is off — use Back up now")
        self.plug_row.set_sensitive(row.get_active())
        self.win.refresh_drive()

    def _on_plug(self, row, *_):
        self._set("on_plug", list(config.ON_PLUG)[row.get_selected()])

    def _on_mode(self, row, *_):
        mode = "add" if row.get_selected() == 0 else "mirror"
        if mode == self.win.s.mode:
            return
        if mode == "mirror":
            dlg = Adw.AlertDialog(
                heading="Delete from the drive too?",
                body="With mirroring, files you delete on this computer are also deleted from "
                     "the drive at the next backup, and so is anything you choose to skip. "
                     "If you delete something by mistake, the backup won't have it either.")
            dlg.add_response("cancel", "Keep them")
            dlg.add_response("mirror", "Mirror")
            dlg.set_response_appearance("mirror", Adw.ResponseAppearance.DESTRUCTIVE)

            def done(d, res):
                if d.choose_finish(res) == "mirror":
                    self._set("mode", "mirror")
                    self.win.toast("Mirroring: deletions are copied to the drive too")
                else:
                    self.mode_row.set_selected(0)
            dlg.choose(self, None, done)
        else:
            self._set("mode", "add")
            self.win.toast("Files deleted here stay on the drive")


# ------------------------------------------------------------------------ app
class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        GLib.set_application_name("USB Backup")
        self.settings = config.Settings.load()
        if not config.PATH.exists():
            self.settings.save()
        try:        # watcher from an older version (one drive name only): update it
            unit = (trigger.UNIT_DIR / f"{trigger.NAME}.path").read_text()
            if "DirectoryNotEmpty" in unit and self.settings.auto_start:
                trigger.install()
        except OSError:
            pass
        self.win: Window | None = None
        for name, cb, accel in [
            ("backup", lambda *_: self.win.backup_or_stop(), "<Control>b"),
            ("preview", lambda *_: self.win.preview("preview"), "<Control>p"),
            ("verify", lambda *_: self.win.preview("verify"), None),
            ("add-folder", lambda *_: self.win.add_folder_dialog(), "<Control>o"),
            ("settings", lambda *_: Prefs(self.win).present(self.win), "<Control>comma"),
            ("open-drive", lambda *_: self._open_drive(), None),
            ("shortcuts", lambda *_: self._shortcuts(), "F1"),
            ("about", lambda *_: self._about(), None),
            ("quit", lambda *_: self.quit(), "<Control>q"),
        ]:
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", cb)
            self.add_action(a)
            if accel:
                self.set_accels_for_action(f"app.{name}", [accel])
        for i, tab in enumerate(("activity", "folders", "skip"), 1):
            a = Gio.SimpleAction.new(f"tab-{tab}", None)
            a.connect("activate", lambda *_, t=tab: self.win.stack.set_visible_child_name(t))
            self.add_action(a)
            self.set_accels_for_action(f"app.tab-{tab}", [f"<Control>{i}"])
        self.set_accels_for_action("app.shortcuts", ["F1", "<Control>question"])

    def do_startup(self):
        Adw.Application.do_startup(self)
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.PREFER_DARK)
        Gtk.Window.set_default_icon_name(APP_ID)

    def do_activate(self):
        if not self.win:
            self.win = Window(self)
        self.win.present()

    def _open_drive(self):
        d = drivemod.find_linked(self.settings)
        if d:
            Gtk.FileLauncher.new(Gio.File.new_for_path(str(d.mount))).launch(self.win, None, None, None)

    def _shortcuts(self):
        rows = [("Ctrl+B", "Back up now / stop"), ("Ctrl+P", "Check what would change"),
                ("Ctrl+O", "Add a folder"), ("Ctrl+1 / 2 / 3", "Activity, Folders, Skipped"),
                ("Ctrl+F", "Find a file (in backup details)"), ("Esc", "Back"),
                ("Ctrl+,", "Settings"), ("F1", "This list"), ("Ctrl+Q", "Quit")]
        body = "\n".join(f"<b>{k}</b>   {GLib.markup_escape_text(v)}" for k, v in rows)
        dlg = Adw.AlertDialog(heading="Keyboard shortcuts", body=body, body_use_markup=True)
        dlg.add_response("ok", "Close")
        dlg.present(self.win)

    def _about(self):
        Adw.AboutDialog(application_name="USB Backup", application_icon=APP_ID,
                        developer_name="Mario Navas", version="0.1.0",
                        comments="Keeps folders backed up to a USB drive, by itself when you "
                                 "plug it in. Uses rsync; FAT32-aware.",
                        license_type=Gtk.License.MIT_X11).present(self.win)


def main(argv: list[str]) -> int:
    return App().run([sys.argv[0]] + argv)
