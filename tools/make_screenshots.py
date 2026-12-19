"""Build a demo world (fake home, stand-in drive, history) and screenshot every screen.

    python3 tools/make_screenshots.py OUTDIR setup      # build the demo world
    gtk4-broadwayd :7 &                                  # hidden display
    GDK_BACKEND=broadway BROADWAY_DISPLAY=:7 GSETTINGS_BACKEND=memory \
        python3 tools/make_screenshots.py OUTDIR

Nothing touches your real settings, history or drive (USB_BACKUP_HOME / FAKE_MOUNT).
"""
import os, sys, time, subprocess, json
from pathlib import Path
S = Path(sys.argv[1]); mode = sys.argv[2] if len(sys.argv) > 2 else "shots"
os.environ["USB_BACKUP_HOME"] = str(S / "app")
os.environ["USB_BACKUP_FAKE_MOUNT"] = str(S / "Lexar")
os.environ["USB_BACKUP_FAKE_FS"] = "vfat"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
home = S / "home"
if mode == "setup":
    subprocess.run(["rm", "-rf", str(home), str(S / "Lexar"), str(S / "app")])
    (S / "Lexar").mkdir()
    import random
    random.seed(4)
    def w(p, n=2000):
        p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(os.urandom(n))
    for proj in ("game-recorder", "image-editor", "usb-backup", "quizbuilder"):
        for i in range(12):
            w(home / "Code" / proj / f"src/module_{i}.py", random.randint(800, 9000))
        w(home / "Code" / proj / "README.md", 3000)
        w(home / "Code" / proj / ".venv/lib/site.py", 5000)
    for i in range(20):
        w(home / "Papers" / f"paper_{i:02d}.pdf", random.randint(200000, 900000))
    w(home / "Papers" / "DynamicPCA" / "The Illusion of Correctness: Online PCA.pdf", 400000)
    for i in range(8):
        w(home / "Arduino" / f"sketch_{i}" / f"sketch_{i}.ino", 1500)
    from usbbackup import config, engine
    s = config.Settings(folders=[])
    for n in ("Arduino", "Code", "Papers"):
        s.add_folder(str(home / n))
    s.folders[1].excludes.append("/quizbuilder/")
    s.save()
    engine.Runner(s, "backup", "plug").run()
    for i in range(5):
        w(home / "Code" / "game-recorder" / f"src/new_{i}.py", 4000)
    w(home / "Code" / "image-editor" / "src/module_3.py", 5000)
    os.utime(home / "Code" / "image-editor" / "src/module_3.py", (time.time()+30, time.time()+30))
    engine.Runner(s, "backup", "manual").run()
    for i in range(6):
        w(home / "Papers" / f"Thesis/chapter_{i+1}_draft.pdf", 900000)
    w(home / "Code" / "usb-backup" / "usbbackup/app.py", 40000)
    sys.exit(0)

import gi
gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk, Gdk, Graphene
from usbbackup import app as appmod
appmod.APP_ID = "io.github.mnavas.UsbBackup.Demo"
appmod.trigger.installed = lambda: True
a = appmod.App()
Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
a.set_application_id("io.github.mnavas.UsbBackup.Demo")
out = S / "shots"; out.mkdir(exist_ok=True)
SCALE = float(os.environ.get("SHOT_SCALE", "2"))


def snap(name, w=None):
    w = w or a.win
    p = Gtk.WidgetPaintable.new(w); W, H = w.get_width(), w.get_height()
    snap_ = Gtk.Snapshot(); snap_.scale(SCALE, SCALE); p.snapshot(snap_, W, H)
    node = snap_.to_node()
    if node is None:
        raise RuntimeError("empty")
    r = w.get_native().get_renderer()
    if r is None:
        raise RuntimeError("empty")
    tex = r.render_texture(node, Graphene.Rect().init(0, 0, W * SCALE, H * SCALE))
    tex.save_to_png(str(out / f"{name}.png")); print("saved", name)
steps = [
    (1.5, lambda: a.win.queue_draw()),
    (0.1, lambda: a.win.stack.set_visible_child_name("folders")),
    (0.6, lambda: list(a.win.fold_rows)[1].set_expanded(True)),
    (1.5, lambda: snap("folders")),
    (0.1, lambda: a.win.stack.set_visible_child_name("skip")),
    (1.0, lambda: snap("skipped")),
    (0.1, lambda: a.win.stack.set_visible_child_name("activity")),
    (0.3, lambda: a.win.show_run(a.win._last_runs[-1])),
    (1.2, lambda: snap("details")),
    (0.1, lambda: a.win.nav.pop()),
    (0.6, lambda: globals().__setitem__("PD", appmod.Prefs(a.win)) or PD.present(a.win)),
    (1.2, lambda: snap("settings", PD)),
    (0.1, lambda: PD.close()),
    (0.1, lambda: os.environ.__setitem__("USB_BACKUP_RSYNC_ARGS", "--bwlimit=400k")),
    (0.5, lambda: a.win.backup_or_stop()),
    (4.5, lambda: snap("activity")),
    (0.1, lambda: a.win.backup_or_stop()),
    (2.0, lambda: a.quit()),
]
def run(i=0, tries=0):
    if i >= len(steps): return
    d, fn = steps[i]
    def go():
        try: fn()
        except RuntimeError as e:
            if str(e) == "empty" and tries < 15:
                run(i, tries + 1) if False else GLib.timeout_add(150, lambda: (retry(i, tries + 1), False)[1])
                return False
            import traceback; traceback.print_exc()
        except Exception: import traceback; traceback.print_exc()
        run(i + 1); return False
    GLib.timeout_add(int(d * 1000) if tries == 0 else 0, go)
def retry(i, tries):
    run_at(i, tries)
def run_at(i, tries):
    d, fn = steps[i]
    steps[i] = (0, fn)
    run(i, tries)
a.connect_after("activate", lambda *_: (a.win.set_default_size(760, 780), run()))
a.run([])
