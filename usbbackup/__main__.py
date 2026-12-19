"""usb-backup [--plugged | run | preview | verify | stop]

No arguments opens the window.
  run / preview / verify   back up, list what would change, or compare by checksum
  --plugged                what the plug-in trigger runs
  stop                     stop the running backup
"""
import json
import sys


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] in ("run", "preview", "verify"):
        from . import config, engine
        kind = {"run": "backup"}.get(args[0], args[0])
        try:
            r = engine.Runner(config.Settings.load(), kind,
                              "plug" if "--plug" in args else "manual").run()
        except engine.Busy as e:
            print(e, file=sys.stderr)
            return 3
        if "--json" in args:
            print(json.dumps(r.to_json()))
        else:
            t = r.totals
            print(f"{r.status}: {t['new']} new, {t['updated']} updated, {t['deleted']} deleted, "
                  f"{t['renamed']} renamed, {t['skipped']} skipped. {r.message}")
        return 0 if r.status in ("done", "partial") else 1
    if args and args[0] == "stop":
        from . import engine
        return 0 if engine.stop_running() else 1
    if args and args[0] == "--plugged":
        from . import trigger
        return trigger.plugged()
    from . import app
    return app.main(args)


if __name__ == "__main__":
    sys.exit(main())
