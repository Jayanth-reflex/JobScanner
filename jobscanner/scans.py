"""When the scans of each person run."""

import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta

from jobscanner import storage
from jobscanner.alerts import alert
from jobscanner.applying import drop_old_pictures
from jobscanner.jobs import new_jobs
from jobscanner.storage import HERE, change_settings, for_everyone, lines, log, report, save_lock, settings

HOURS = (0, 4, 8, 12, 24)  # 0 means: scan only when asked
CLOCK = "%Y-%m-%d %H:%M:%S"
LOCATION = "US"  # the same for everyone
SILENT = 30 * 60  # seconds without a new line from the scanner, after which it counts as stuck. One site can take 15 minutes.
asked = []  # folders of people who clicked "Scan now", oldest first
scanning = None  # folder of the scan that is running
stopped = set()  # folders where Stop scan was clicked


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


def stop_scan(folder):
    with save_lock:
        if folder in asked:
            asked.remove(folder)
        elif scanning == folder:
            stopped.add(folder)


def run_scan(folder):
    """Runs one scan until it ends, is stopped or gets stuck. Returns what went wrong, or an empty text."""
    command = [sys.executable, HERE / "scanner.py", "--once", "--folder", folder, "--location=" + LOCATION]
    with tempfile.TemporaryFile() as said:
        process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=said)
        size, heard, problem = 0, time.time(), ""
        while process.poll() is None and not problem:
            time.sleep(0.5)
            if (now := os.fstat(said.fileno()).st_size) != size:
                size, heard = now, time.time()
            if folder in stopped:
                problem = "The last scan was stopped."
            elif time.time() - heard > SILENT:
                problem = "The last scan got stuck and was ended."
        if problem:  # its browsers close by themselves when it is gone
            process.kill()
            process.wait()
        elif process.returncode:
            said.seek(0)
            last = said.read().decode("utf-8", "replace").strip().splitlines()[-1:]
            problem = "The last scan failed: " + (last[0][:300] if last else f"error {process.returncode}")
    return problem


def run_scans():
    """Runs one scan at a time: first the people who clicked "Scan now", then the planned scan that has waited longest."""
    global scanning
    while True:
        time.sleep(1)
        planned = []

        def plan(folder, planned=planned):
            if (when := next_scan(folder)) and when <= datetime.now():
                planned.append((when, folder))

        try:
            for_everyone(plan)
            with save_lock:
                if not asked and not planned:
                    continue
                scanning = asked[0] if asked else min(planned)[1]
                if scanning in asked:
                    asked.remove(scanning)
            change_settings(scanning, {"last": datetime.now().strftime(CLOCK), "problem": ""})
            start = time.time()
            if problem := run_scan(scanning):
                log.warning("Scan of %s: %s", scanning.name, problem)
                change_settings(scanning, {"problem": problem})
            storage.cache.pop(scanning / "jobs.csv", None)  # read() waits a second after a change
            if new := new_jobs(scanning):
                alert(scanning, "1 new job." if new == 1 else f"{new} new jobs.")
            elif problem and scanning not in stopped:
                alert(scanning, "The last scan had a problem. Open the job scanner to see why.")
            drop_old_pictures(scanning, start)
        except Exception as error:  # one person's problem must not stop the scans of the others
            report("Scans", error)
        finally:
            stopped.discard(scanning)
            scanning = None
