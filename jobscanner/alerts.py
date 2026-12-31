"""Short messages to the phone of a person, through the free app ntfy. They only say how many, never which job, company or person."""

import json
import secrets
import urllib.request

from jobscanner.storage import change_settings, report, settings

SERVER = "https://ntfy.sh"


def alert(folder, text):
    """Sends a message if this person turned alerts on. Returns an error message, or an empty text."""
    topic = settings(folder)["alerts"]
    if not topic:
        return ""
    body = json.dumps({"topic": topic, "title": "Job scanner", "message": text}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(SERVER, body, {"Content-Type": "application/json"}), timeout=15).close()
    except OSError as error:  # an alert is never a reason to stop the work
        report(f"Alert, {folder.name}", error)
        return "The alert could not be sent. Check the internet connection of the PC and try again."
    return ""


def turn_alerts(folder, on):
    """The topic is long and random, because whoever knows it can read the messages. Returns an error message, or an empty text."""
    old = settings(folder)["alerts"]
    change_settings(folder, {"alerts": (old or "jobs-" + secrets.token_hex(16)) if on else ""})
    error = alert(folder, "Alerts are on.")
    if error and not old:
        change_settings(folder, {"alerts": ""})
    return error
