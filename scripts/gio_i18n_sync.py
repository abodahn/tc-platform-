"""Splice Garments IO strings (app/gio/i18n_keys.all_keys()) into the runtime
i18n JSON files. Idempotent: existing keys are updated, new keys appended, nothing
else is touched. Keeps each file's line endings and key order.

    python scripts/gio_i18n_sync.py          # write
    python scripts/gio_i18n_sync.py --check  # exit 1 if a file is out of date
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.gio.i18n_keys import all_keys  # noqa: E402

LANGS = {"en": 0, "ar": 1, "tr": 2}


def main(check=False):
    keys = all_keys()
    stale = []
    for lang, idx in LANGS.items():
        path = ROOT / "app" / "static" / "i18n" / f"{lang}.json"
        raw = path.read_bytes()
        crlf = b"\r\n" in raw
        data = json.loads(raw.decode("utf-8"))
        changed = False
        for k, vals in keys.items():
            v = vals[idx]
            if not v or not str(v).strip():
                raise SystemExit(f"blank {lang} value for {k}")
            if data.get(k) != v:
                data[k] = v
                changed = True
        if changed:
            stale.append(lang)
            if not check:
                text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
                if crlf:
                    text = text.replace("\n", "\r\n")
                path.write_bytes(text.encode("utf-8"))
    if check and stale:
        print("out of date:", ", ".join(stale))
        return 1
    print(("checked" if check else "synced"), len(keys), "keys", ("(changed: " + ", ".join(stale) + ")") if stale else "")
    return 0


if __name__ == "__main__":
    sys.exit(main("--check" in sys.argv))
