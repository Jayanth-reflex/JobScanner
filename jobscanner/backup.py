"""A daily copy of all profiles, in case a file gets lost or damaged."""

import os
import time
import zipfile
from datetime import datetime

from jobscanner import storage
from jobscanner.storage import log, report, save_lock

KEEP = 14  # copies


def back_up(again=False):
    """Makes the copy of today, if there is none yet or it is asked for again, and removes the oldest ones."""
    folder = storage.PROFILES.with_name("backups")
    today = folder / f"profiles-{datetime.now():%Y-%m-%d}.zip"
    if today.exists() and not again or not storage.USERS.exists():
        return
    folder.mkdir(exist_ok=True)
    temp = today.with_suffix(".tmp")
    with save_lock, zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as copy:  # nothing changes in the meantime
        for file in sorted(storage.PROFILES.rglob("*")):
            if file.is_file() and file.suffix != ".tmp" and ".log" not in file.name:
                copy.write(file, file.relative_to(storage.PROFILES))
    os.replace(temp, today)
    log.info("Backup made: %s", today.name)
    for old in sorted(folder.glob("profiles-*.zip"))[:-KEEP]:
        old.unlink()


def run_backups():
    while True:
        try:
            back_up()
        except Exception as error:  # a file is open in another program, so the next round tries again
            report("Backup", error)
        time.sleep(600)
