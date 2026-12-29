"""People who can log in: passwords, logins and new profiles."""

import hashlib
import hmac
import json
import re
import secrets
import threading
import time

from jobscanner import storage
from jobscanner.storage import change_settings, save, save_lock, settings, users

sessions = {}  # login cookie -> user name
started = {}  # login cookie -> time of the login. A login ends after 24 hours, so a forgotten device does not stay logged in.
wrong = {}  # (user name, on this PC or not) -> times of wrong passwords, so guesses from the web cannot lock out this PC
hash_lock = threading.Lock()  # one at a time, because each hash needs 64 MB


def hashed(password, salt):
    with hash_lock:
        return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**16, r=8, p=2, maxmem=2**28).hex()


def log_in(name, password, on_this_pc):
    """Returns an error message, or nothing when the password is right."""
    person, key = users().get(name.lower()), (name.lower()[:100], on_this_pc)
    with save_lock:  # counted before the check, so many guesses at the same moment count too. Unknown names count too, so nobody learns which names exist.
        for old in [k for k, times in wrong.items() if time.time() - times[-1] > 900]:
            wrong.pop(old)
        recent = [t for t in wrong.get(key, []) if time.time() - t < 900]
        if len(recent) >= 5:
            return "Too many wrong passwords. Try again in 15 minutes."
        wrong[key] = recent + [time.time()]
    right = hashed(password, person["salt"] if person else "00" * 16)
    if person and hmac.compare_digest(right, person["password"]):
        wrong.pop(key, None)
        return
    return "The username or password is not right."


def change_password(name, old, new, token, on_this_pc):
    """Returns an error message, or nothing when the password is changed. Other browsers of this person must log in again."""
    if len(new) < 10:
        return "Use a new password of at least 10 characters."
    if error := log_in(name, old, on_this_pc):
        return "The current password is not right." if error.startswith("The username") else error
    salt = secrets.token_hex(16)
    password = hashed(new, salt)
    with save_lock:
        people = users()
        people[name].update(salt=salt, password=password)
        save(storage.USERS, json.dumps(people, indent=1))
        for other in [t for t, user in list(sessions.items()) if user == name and t != token]:
            sessions.pop(other, None)


def add_profile(name, password):
    """Returns an error message, or nothing when the new person can log in. A new profile is never an owner."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,30}", name):
        return "Use 3 to 30 letters, digits, dots, dashes or underscores for the username."
    if not 10 <= len(password) <= 200:
        return "Use a password of at least 10 characters."
    salt = secrets.token_hex(16)
    password = hashed(password, salt)
    with save_lock:
        people = users()
        if name.lower() in people:
            return "This username already has a profile."
        folder = secrets.token_hex(8)
        (storage.PROFILES / folder).mkdir()
        change_settings(storage.PROFILES / folder, {})
        people[name.lower()] = {"name": name, "folder": folder, "owner": False, "salt": salt, "password": password}
        save(storage.USERS, json.dumps(people, indent=1))


def first_welcome(folder):
    """True once, for a profile with "welcome" in its settings.json: the flag is saved before the welcome pop-up shows."""
    with save_lock:
        if not settings(folder).get("welcome") or settings(folder).get("welcome_seen"):
            return False
        change_settings(folder, {"welcome_seen": True})
        return True
