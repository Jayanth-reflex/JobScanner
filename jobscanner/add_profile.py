"""Adds a person who can log in, or gives an existing one a new password. The first person is the owner and sees every profile."""

import json
import re
import secrets
from getpass import getpass

from jobscanner.accounts import hashed
from jobscanner.storage import PROFILES, USERS, change_settings, save, users


def main():
    PROFILES.mkdir(exist_ok=True)
    people = users()
    name = input("Username: ").strip()
    while not re.fullmatch(r"[A-Za-z0-9_.-]{3,30}", name):
        name = input("Use 3 to 30 letters, digits, dots, dashes or underscores. Username: ").strip()
    if name.lower() in people:
        print(f"{name} already has a profile. It keeps its data and gets a new password.")
    password = getpass("Password, at least 10 characters (it stays hidden while you type): ")
    while len(password) < 10 or getpass("The same password again: ") != password:
        password = getpass("Too short, or not the same. Password, at least 10 characters: ")

    person = people.get(name.lower()) or {"name": name, "folder": secrets.token_hex(8), "owner": not people}
    if name.lower() not in people:
        (PROFILES / person["folder"]).mkdir()
        change_settings(PROFILES / person["folder"], {})
    salt = secrets.token_hex(16)
    people[name.lower()] = {**person, "salt": salt, "password": hashed(password, salt)}
    save(USERS, json.dumps(people, indent=1))
    print(f"Saved. {person['name']} can log in." + (" This is the owner profile, which can see and change every profile." if person["owner"] else ""))


if __name__ == "__main__":
    main()
