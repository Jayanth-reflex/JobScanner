"""Starts the dashboard. Only the people in profiles/users.json can log in. Each person has their own links, job roles, settings and results in a folder under profiles."""

import logging
import os
import subprocess
import sys
import threading
import webbrowser
from logging.handlers import RotatingFileHandler

from jobscanner import storage
from jobscanner.applying import run_applications
from jobscanner.backup import run_backups
from jobscanner.job_resumes import read_descriptions
from jobscanner.scans import run_scans
from jobscanner.server import PORT, WEB_PORT, Handler, Server


def show(address):
    """Opens the dashboard in its own window with Edge, or else in the normal browser. "--quiet" opens nothing."""
    if "--quiet" in sys.argv:
        return
    if os.name != "nt" or subprocess.run(f'start "" msedge --app={address}', shell=True, stderr=subprocess.DEVNULL, check=False).returncode:
        webbrowser.open(address)


def main():
    address = f"http://127.0.0.1:{PORT}/"
    try:
        server, web = Server(("127.0.0.1", PORT), Handler), Server(("127.0.0.1", WEB_PORT), Handler)
    except OSError:
        show(address)
        raise SystemExit(f"The dashboard is already running at {address}") from None
    storage.PROFILES.mkdir(exist_ok=True)
    file = RotatingFileHandler(storage.PROFILES / "dashboard.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=[file])
    storage.log.info("Dashboard started")
    threading.Thread(target=run_backups, daemon=True).start()
    threading.Thread(target=run_scans, daemon=True).start()
    threading.Thread(target=read_descriptions, daemon=True).start()
    threading.Thread(target=run_applications, daemon=True).start()
    threading.Thread(target=web.serve_forever, daemon=True).start()
    print(f"Dashboard: {address}  (Ctrl+C to stop)")
    show(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


if __name__ == "__main__":
    main()
