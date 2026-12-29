"""Files of the profiles: reading, safe writing, and the settings and applications kept in them."""

import csv
import io
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).parent.parent
WEB = Path(__file__).parent / "web"  # the pages
PROFILES = HERE / "profiles"
USERS = PROFILES / "users.json"
SETTINGS = {"hours": 0, "last": "", "filters": {}, "one_resume": False}
cache = {}
save_lock = threading.RLock()


def read(path):
    """File text. A file is opened only after it changed, so the scanner is not disturbed while it writes."""
    try:
        changed = path.stat().st_mtime
        old = cache.get(path)
        if not old or (old[0] != changed and time.time() - changed > 1):
            cache[path] = (changed, path.read_text(encoding="utf-8-sig", errors="replace"))
    except OSError:
        pass
    return cache.get(path, (0, ""))[1]


def lines(path):
    return list(dict.fromkeys(s.strip() for s in read(path).splitlines() if s.strip()))


def save(path, text, encoding="utf-8"):
    """Write to a temporary file first, so a stop never leaves half a file."""
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding=encoding, newline="")
    os.replace(temp, path)
    cache[path] = (path.stat().st_mtime, path.read_text(encoding="utf-8-sig"))


def rows(path):
    return list(csv.DictReader(io.StringIO(read(path))))


def users():
    return json.loads(read(USERS) or "{}")


def settings(folder):
    return {**SETTINGS, **json.loads(read(folder / "settings.json") or "{}")}


def change_settings(folder, changes):
    with save_lock:
        save(folder / "settings.json", json.dumps({**settings(folder), **changes}, indent=1))


def apply_file(folder, name):
    return folder / "apply" / f"{name}.json"


def load(folder, name):
    return json.loads(read(apply_file(folder, name)) or "{}")


def store(folder, name, value):
    apply_file(folder, name).parent.mkdir(exist_ok=True)
    for wait in (0.2, 0.5, 1, 2, 0):  # OneDrive or a virus scanner can hold the file for a moment
        try:
            return save(apply_file(folder, name), json.dumps(value, indent=1))
        except PermissionError:
            if not wait:
                raise
            time.sleep(wait)


def applications(folder):
    return {"jobs": {}, "run": {}, **load(folder, "applications")}


def apply_settings(folder):
    return {"test": True, "resumes": [], "default": "", **load(folder, "settings")}


def change_application(folder, job, **changes):
    with save_lock:
        everything = applications(folder)
        everything["jobs"][job].update(time=datetime.now().strftime("%Y-%m-%d %H:%M"), **changes)
        store(folder, "applications", everything)
