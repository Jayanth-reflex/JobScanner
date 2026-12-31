"""Files of the profiles: reading, safe writing, and the settings and applications kept in them."""

import csv
import io
import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).parent.parent
WEB = Path(__file__).parent / "web"  # the pages
PROFILES = HERE / "profiles"
USERS = PROFILES / "users.json"
SETTINGS = {"hours": 0, "last": "", "problem": "", "filters": {}, "one_resume": False, "alerts": ""}
cache = {}
save_lock = threading.RLock()
log = logging.getLogger("dashboard")  # goes to profiles/dashboard.log
reported = {}  # what already stands in the log, so a problem that stays is not written every second


class Damaged(Exception):
    """A file cannot be read, and neither can its copy."""


def report(where, error):
    """Writes a problem to the log, once until it changes."""
    text = f"{type(error).__name__}: {error}"
    if reported.get(where) != text:
        reported[where] = text
        log.error("%s: %s", where, text)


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
    if path.suffix == ".json":  # read_json uses this copy when the file gets damaged
        try:
            path.with_name(path.name + ".bak").write_text(text, encoding=encoding, newline="")
        except OSError as error:  # OneDrive can hold it. The file itself is saved.
            report(f"Copy of {path.name}", error)


def read_json(path):
    """The content of a file, or of its copy when the file is damaged or empty. Never takes a damaged file for an empty one."""
    texts = [text for file in (path, path.with_name(path.name + ".bak")) if (text := read(file)).strip()]
    for text in texts:
        try:
            return json.loads(text)
        except ValueError as error:
            report(str(path), error)
    if texts:
        raise Damaged(f"The file {path.name} of this profile is damaged. Put it back from the newest backup.")
    return {}


def rows(path):
    return list(csv.DictReader(io.StringIO(read(path))))


def users():
    return read_json(USERS)


def for_everyone(work):
    """Runs work(folder) for each profile that is not paused. A problem of one person must not stop the others."""
    for person in users().values():
        if person.get("paused"):
            continue
        folder = PROFILES / person["folder"]
        try:
            work(folder)
        except Exception as error:
            report(f"{work.__name__}, {person['name']}", error)


def settings(folder):
    return {**SETTINGS, **read_json(folder / "settings.json")}


def change_settings(folder, changes):
    with save_lock:
        save(folder / "settings.json", json.dumps({**settings(folder), **changes}, indent=1))


def apply_file(folder, name):
    return folder / "apply" / f"{name}.json"


def load(folder, name):
    return read_json(apply_file(folder, name))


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
