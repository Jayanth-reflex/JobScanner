"""When the scans of each person run."""

import subprocess
import sys
import time
from datetime import datetime, timedelta

from jobscanner import storage
from jobscanner.applying import drop_old_pictures
from jobscanner.storage import HERE, change_settings, lines, save_lock, settings, users

HOURS = (0, 4, 8, 12, 24)  # 0 means: scan only when asked
CLOCK = "%Y-%m-%d %H:%M:%S"
LOCATION = "US"  # the same for everyone
asked = []  # folders of people who clicked "Scan now", oldest first
scanning = None  # folder of the scan that is running


def missing(folder):
    """What a person must still fill in before a scan can run."""
    return [
        what
        for what, there in (("job roles", any(not t.startswith("-") for t in lines(folder / "jobs.txt"))), ("links", lines(folder / "links.txt")))
        if not there
    ]


def next_scan(folder):
    """Time of the next planned scan, or nothing."""
    s = settings(folder)
    if s["hours"] and not missing(folder):
        return datetime.strptime(s["last"], CLOCK) + timedelta(hours=s["hours"]) if s["last"] else datetime.now()


def run_scans():
    """Runs one scan at a time: first the people who clicked "Scan now", then the planned scan that has waited longest."""
    global scanning
    while True:
        time.sleep(1)
        try:
            planned = [
                (when, folder) for person in users().values() if (when := next_scan(folder := storage.PROFILES / person["folder"])) and when <= datetime.now()
            ]
            with save_lock:
                if not asked and not planned:
                    continue
                scanning = asked[0] if asked else min(planned)[1]
                if scanning in asked:
                    asked.remove(scanning)
            change_settings(scanning, {"last": datetime.now().strftime(CLOCK)})
            start = time.time()
            subprocess.run(
                [sys.executable, HERE / "scanner.py", "--once", "--folder", scanning, "--location=" + LOCATION],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            drop_old_pictures(scanning, start)
        except Exception as error:  # one person's problem must not stop the scans of the others
            print("Scan problem:", error)
        finally:
            scanning = None
