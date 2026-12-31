"""People who can log in: passwords, logins and new profiles."""

import hashlib
import hmac
import json
import re
import secrets
import shutil
import threading
import time

from jobscanner import storage
from jobscanner.storage import change_settings, log, save, save_lock, settings, users

sessions = {}  # login cookie -> user name, time of the login, and the salt of the password that was used
wrong = {}  # what is counted -> times of wrong passwords, see limits()
hash_lock = threading.Lock()  # one at a time, because each hash needs 64 MB
waiting = []  # logins that wait for hash_lock
THIS_PC = "this PC"
MOST_WAITING = 8


def hashed(password, salt):
    with hash_lock:
        return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**16, r=8, p=2, maxmem=2**28).hex()


def start_session(name):
    """Returns the cookie of a new login."""
    token = secrets.token_urlsafe(32)
    sessions[token] = {"name": name, "time": time.time(), "salt": users()[name]["salt"]}
    return token


def may_log_in(session):
    person = users().get(session["name"], {})
    return session["salt"] == person.get("salt") and not person.get("paused")


def who(token):
    """The name behind a cookie. A login ends after 24 hours, so a forgotten device does not stay logged in, and when the password changes or the profile is paused."""
    session = sessions.get(token)
    if session and (time.time() - session["time"] > 86400 or not may_log_in(session)):
        sessions.pop(token, None)
        return None
    return session and session["name"]


def limits(name, address):
    """What is counted for a guess, and how many wrong ones are allowed in 15 minutes. Guesses from the web cannot lock out this PC."""
    most = {(name, address): 5}
    if address != THIS_PC:
        most["name", name] = 20  # from all addresses together
        if address:  # empty when the web link does not say who asks
            most["address", address] = 10  # with any name
    return most


def log_in(name, password, address):
    """Returns an error message, or nothing when the password is right."""
    person, most = users().get(name.lower()), limits(name.lower()[:100], address)
    with save_lock:  # counted before the check, so many guesses at the same moment count too. Unknown names count too, so nobody learns which names exist.
        for old in [k for k, times in wrong.items() if time.time() - times[-1] > 900]:
            wrong.pop(old)
        recent = {key: [t for t in wrong.get(key, []) if time.time() - t < 900] for key in most}
        if any(len(recent[key]) >= most[key] for key in most):
            return "Too many wrong passwords. Try again in 15 minutes."
        if address != THIS_PC and len(waiting) >= MOST_WAITING:
            return "Too many logins at the moment. Try again in a minute."
        now = time.time()
        wrong.update({key: times + [now] for key, times in recent.items()})
        waiting.append(now)
    try:
        right = hashed(password, person["salt"] if person else "00" * 16)
    finally:
        waiting.remove(now)
    known = person["name"] if person else "an unknown name"  # what was typed is not logged, because it can be a password
    if person and hmac.compare_digest(right, person["password"]):
        with save_lock:
            wrong.pop((name.lower()[:100], address), None)
            for key in most:
                if now in wrong.get(key, []):
                    wrong[key].remove(now)
                if not wrong.get(key):
                    wrong.pop(key, None)
        if person.get("paused"):
            return "This profile is paused. Ask the owner."
        log.info("Login: %s from %s", known, address or "the web")
        return
    log.warning("Wrong password: %s from %s", known, address or "the web")
    return "The username or password is not right."


def change_password(name, old, new, token, address):
    """Returns an error message, or nothing when the password is changed. Other browsers of this person must log in again."""
    if len(new) < 10:
        return "Use a new password of at least 10 characters."
    if error := log_in(name, old, address):
        return "The current password is not right." if error.startswith("The username") else error
    salt = secrets.token_hex(16)
    password = hashed(new, salt)
    with save_lock:
        people = users()
        people[name].update(salt=salt, password=password)
        save(storage.USERS, json.dumps(people, indent=1))
        sessions[token]["salt"] = salt  # who() ends all other logins of this person
    log.info("Password changed: %s", name)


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
    log.info("Profile added: %s", name)


def another_person(name):
    """The profile that the owner wants to pause or delete. Never an owner, so there is always someone who can undo it."""
    person = users().get(name.lower())
    return person if person and not person["owner"] else None


def pause_profile(name, on):
    """A paused person cannot log in, and nothing runs for them. Their data stays."""
    with save_lock:
        people = users()
        people[name.lower()]["paused"] = on
        save(storage.USERS, json.dumps(people, indent=1))
    log.info("Profile %s: %s", "paused" if on else "goes on", people[name.lower()]["name"])


def delete_profile(name):
    """Returns an error message, or an empty text. The caller makes a backup first."""
    with save_lock:
        people = users()
        person = people.pop(name.lower())
        folder = storage.PROFILES / person["folder"]
        save(storage.USERS, json.dumps(people, indent=1))
        for file in [file for file in storage.cache if folder in file.parents]:
            storage.cache.pop(file)
    log.info("Profile deleted: %s", person["name"])
    shutil.rmtree(folder, ignore_errors=True)
    return f"The profile is gone, but Windows still holds some of its files. Delete the folder profiles\\{folder.name} by hand." if folder.exists() else ""


def first_welcome(folder):
    """The texts under "welcome" in settings.json, only once: the flag is saved before the welcome pop-up shows."""
    with save_lock:
        texts = settings(folder).get("welcome")
        if not isinstance(texts, list) or not texts or settings(folder).get("welcome_seen"):
            return []
        change_settings(folder, {"welcome_seen": True})
        return texts
