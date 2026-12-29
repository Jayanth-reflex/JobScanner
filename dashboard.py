"""The dashboard. Only the people in profiles/users.json can log in. Each person has their own links, job roles, settings and results in a folder under profiles."""

import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from apply import NEEDS_YOU, REASONS, Halt, apply, detail
from resumes import convert, read_description
from scanner import JOB_FIELDS, STATE_CODE, STATES, job_keys, launch, link_key, words

HERE = Path(__file__).parent
PROFILES = HERE / "profiles"
USERS = PROFILES / "users.json"

PORT = 8765  # for this PC
WEB_PORT = 8766  # only the web link leads here
HOURS = (0, 4, 8, 12, 24)  # 0 means: scan only when asked
CLOCK = "%Y-%m-%d %H:%M:%S"
LOCATION = "US"  # the same for everyone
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


def change_list(path, pasted, remove):
    """Add the pasted lines to links.txt or jobs.txt, or remove one line. Returns (number added, message)."""
    with save_lock:
        old = lines(path)
        if remove:
            save(path, "".join(line + "\n" for line in old if line != remove))
            return 0, ""
        # "1. ", "2) " and bullets from a pasted list are not part of the link or role. "-security guard" keeps its dash.
        new = [re.sub(r"^\s*(\d+[.)]\s*(?=\D)|[-*•]\s+)", "", line).strip() for line in pasted.splitlines()]
        new, bad = [line for line in new if line], []
        if path.name == "links.txt":
            found = [re.findall(r"https?://[^\s/]+\.[^\s/]+\S*", line, re.I) for line in new]
            bad = [line for line, links in zip(new, found, strict=True) if not links]
            new = [link for links in found for link in links]
        key = link_key if path.name == "links.txt" else lambda line: (line.startswith("-"), *words(line))
        bad += [line for line in new if not words(line)]
        known, added = {key(line) for line in old}, []
        for line in new:
            if words(line) and key(line) not in known:
                known.add(key(line))
                added.append(line)
        if added:
            save(path, "".join(line + "\n" for line in old + added))
        same = len(new) - len(added) - sum(not words(line) for line in new)
        message = f"Added {len(added)}." + (f" {same} already in the list." if same else "")
        if bad:
            message += (
                f" Not added, because {'a link must start with http:// or https://' if path.name == 'links.txt' else 'there are no words in it'}: "
                + ", ".join(bad)
            )
        return len(added), message


def rows(path):
    return list(csv.DictReader(io.StringIO(read(path))))


def area(place):
    """The state a location is in, for the location filter."""
    if re.search("remote", place, re.I):
        return "Remote"
    codes = re.findall(STATE_CODE, place)
    names = re.findall(r"\b(%s)\b" % "|".join(STATES.values()), place)
    return STATES[codes[-1]] if codes else names[-1] if names else "State not shown"


def keys_in(file):
    return set().union(*(job_keys(row) for row in rows(file)))


def open_jobs(folder, name="jobs.csv"):
    """The jobs in this file that are not marked as Applied, Closed or Not interested."""
    marked = keys_in(folder / "applied.csv") | keys_in(folder / "not_interested.csv")
    return [job for job in rows(folder / name) if not job_keys(job) & marked]


def mark(folder, link, state, name="applied.csv"):
    """Save a job in this file with its state, such as Applied, or take it out when state is empty."""
    with save_lock:
        saved = rows(folder / name)
        tried = [a["row"] for a in applications(folder)["jobs"].values()]
        job = next((j for j in saved + rows(folder / "jobs.csv") + rows(folder / "selected.csv") + tried if j["direct link"] == link), None)
        if not job:
            return False
        saved = [row for row in saved if not job_keys(row) & job_keys(job)]
        if state:
            saved.append({**job, "marked": state, "date marked": datetime.now().strftime("%Y-%m-%d %H:%M")})
        text = io.StringIO()
        writer = csv.DictWriter(text, JOB_FIELDS + ["marked", "date marked"])
        writer.writeheader()
        writer.writerows(saved)
        save(folder / name, text.getvalue(), "utf-8-sig")
        return True


# ---------- people ----------

sessions = {}  # login cookie -> user name
started = {}  # login cookie -> time of the login. A login ends after 24 hours, so a forgotten device does not stay logged in.
wrong = {}  # (user name, on this PC or not) -> times of wrong passwords, so guesses from the web cannot lock out this PC
hash_lock = threading.Lock()  # one at a time, because each hash needs 64 MB


def users():
    return json.loads(read(USERS) or "{}")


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
        save(USERS, json.dumps(people, indent=1))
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
        (PROFILES / folder).mkdir()
        change_settings(PROFILES / folder, {})
        people[name.lower()] = {"name": name, "folder": folder, "owner": False, "salt": salt, "password": password}
        save(USERS, json.dumps(people, indent=1))


# ---------- scans ----------

asked = []  # folders of people who clicked "Scan now", oldest first
scanning = None  # folder of the scan that is running


def settings(folder):
    return {**SETTINGS, **json.loads(read(folder / "settings.json") or "{}")}


def change_settings(folder, changes):
    with save_lock:
        save(folder / "settings.json", json.dumps({**settings(folder), **changes}, indent=1))


def first_welcome(folder):
    """True once, for a profile with "welcome" in its settings.json: the flag is saved before the welcome pop-up shows."""
    with save_lock:
        if not settings(folder).get("welcome") or settings(folder).get("welcome_seen"):
            return False
        change_settings(folder, {"welcome_seen": True})
        return True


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
            planned = [(when, folder) for person in users().values() if (when := next_scan(folder := PROFILES / person["folder"])) and when <= datetime.now()]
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


# ---------- resumes ----------

problems = {}  # (folder, job id) -> why the job description could not be read
working = None  # (folder, job id) of the description that is read now


def job_id(job):
    return hashlib.sha256(link_key(job["direct link"]).encode()).hexdigest()[:16]


def description_file(folder, job):
    return folder / "resumes" / f"{job}-job.txt"


def made(folder, job, ending):
    """The files made with the converter page: .json (text, template, name, date), .docx and .pdf. The job "all" is the one resume for all jobs."""
    return folder / "resumes" / f"{job}-made{ending}"


def resume_of(folder, job):
    """Whose converter files this job uses: its own, those for all jobs, or for an applied job the copy that was kept."""
    if any(job_id(row) == job for row in rows(folder / "applied.csv")):
        return job + "-sent" if made(folder, job + "-sent", ".json").exists() else job
    return "all" if settings(folder)["one_resume"] else job


def made_text(folder, job):
    return json.loads(read(made(folder, job, ".json")) or "{}")


def keep_sent(folder, job, state):
    """The one resume can change later, so a selected job that becomes Applied keeps a copy of it."""
    keep = state == "Applied" and settings(folder)["one_resume"] and any(job_id(row) == job for row in rows(folder / "selected.csv"))
    for ending in (".docx", ".pdf", ".json"):
        shared, sent = made(folder, "all", ending), made(folder, job + "-sent", ending)
        sent.unlink(missing_ok=True)
        cache.pop(sent, None)
        if keep and shared.exists():
            shutil.copyfile(shared, sent)


convert_lock = threading.Lock()  # one at a time, because each one starts a browser


def convert_resume(folder, job, text, look):
    with convert_lock:
        name, word, pdf = convert(HERE / "resume-to-word.html", text, look)
        made(folder, job, "").parent.mkdir(exist_ok=True)
        for ending, content in ((".docx", word), (".pdf", pdf)):
            temp = made(folder, job, ending + ".tmp")
            temp.write_bytes(content)
            os.replace(temp, made(folder, job, ending))
        save(made(folder, job, ".json"), json.dumps({"text": text, "template": look, "name": name, "date": datetime.now().strftime("%Y-%m-%d %H:%M")}))


def read_descriptions():
    """Reads the description of every selected job, one job at a time."""
    global working
    while True:
        time.sleep(1)
        for person in users().values():
            folder = PROFILES / person["folder"]
            for row in open_jobs(folder, "selected.csv"):
                job = (folder, job_id(row))
                if job in problems or read(description_file(*job)):
                    continue
                working = job
                try:
                    text, problem = read_description(row["direct link"], row["job title"], row["source link"])
                    if problem:
                        problems[job] = "The job description could not be read: " + problem
                    else:
                        description_file(*job).parent.mkdir(exist_ok=True)
                        save(description_file(*job), text)
                except Exception as error:  # one job's problem must not stop the others
                    problems[job] = f"Something went wrong: {error}"
                finally:
                    working = None
                time.sleep(6)  # so sites don't answer "too many requests"


def resume_state(folder, row):
    job = job_id(row)
    own = made_text(folder, resume_of(folder, job))
    return {
        "id": job,
        "made": own and {"name": own["name"], "date": own["date"]},
        "described": bool(read(description_file(folder, job))),
        "problem": problems.get((folder, job), ""),
        "now": working == (folder, job),
    }


def find_job(folder, job):
    return next((row for row in rows(folder / "selected.csv") + rows(folder / "applied.csv") if job_id(row) == job), None)


# ---------- applying ----------
# Everything here is in the folder "apply" of a profile, and only that person can see it:
# details.json, answers.json, settings.json (test mode, resumes), applications.json, the resumes, and a folder for each job.

APPLY_PAUSE = 30  # seconds between two applications of one person
FILE_START = {".pdf": b"%PDF", ".docx": b"PK", ".doc": b"\xd0\xcf\x11\xe0"}
TEXT_DETAILS = (
    "first_name",
    "last_name",
    "email",
    "phone",
    "street",
    "city",
    "state",
    "zip",
    "country",
    "linkedin",
    "github",
    "website",
    "years",
    "skills",
    "notice",
    "current_pay",
    "expected_pay",
    "authorization",
    "authorized",
    "sponsorship",
)
LIST_DETAILS = {"experience": ("title", "company", "from", "to", "what"), "education": ("school", "degree", "field", "year")}
now_applying = {}  # folder -> what happens now
live = {}  # folder -> job title and latest picture of the form, for the live window. Only in memory.
watching = {}  # folder -> when the live window last asked for a picture
stopped = set()  # folders where Stop was clicked while a form was being filled
apply_threads = set()  # folders with a running thread
last_applied = {}  # folder -> when the last application of this person ended


SENT = "sent.jpg"  # the small picture of the page after sending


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


def resume_choices(folder):
    """The person's own files, and the resumes made with the converter page."""
    choices = [{key: r[key] for key in ("id", "name", "job") if key in r} for r in apply_settings(folder)["resumes"]]
    for job in ["all"] + [job_id(row) for row in open_jobs(folder, "selected.csv")]:
        if own := made_text(folder, job):
            choices.append({"id": "made:" + job, "name": own["name"] + (" (for all jobs)" if job == "all" else " (for this job)"), "job": job})
    return choices


def drop_upload(folder, s, job):
    """Takes the file that was uploaded for this job, or for all jobs, out of the settings."""
    for own in [r for r in s["resumes"] if r.get("job") == job]:
        (folder / "apply" / (own["id"] + Path(own["file"]).suffix)).unlink(missing_ok=True)
        s = {**s, "resumes": [r for r in s["resumes"] if r != own], "default": "" if s["default"] == own["id"] else s["default"]}
    return s


def copy_resume(folder, choice, to):
    """Copies the files of this resume to the folder of the job, so it stays known what was sent."""
    if choice.startswith("made:"):
        job = choice[5:]
        name = " ".join(re.findall(r"[\w-]+", made_text(folder, job)["name"]))[:100]
        files = [(made(folder, job, ending), name + ending) for ending in (".pdf", ".docx")]
    else:
        own = next(r for r in apply_settings(folder)["resumes"] if r["id"] == choice)
        files = [(folder / "apply" / (own["id"] + Path(own["file"]).suffix), own["file"])]
    shutil.rmtree(to, ignore_errors=True)
    to.mkdir(parents=True)
    return [Path(shutil.copyfile(file, to / name)) for file, name in files]


def sent_keys(folder):
    """The jobs that were applied to, or maybe were. They are never applied to again."""
    done = [
        a["row"] for a in applications(folder)["jobs"].values() if a["clicked"] or a["status"] in ("Applied", "Unconfirmed") or a["reason"] == "Already applied"
    ]
    done += [row for row in rows(folder / "applied.csv") if row["marked"] == "Applied"]
    return set().union(*map(job_keys, done))


def start_applying(folder, wanted, test):
    """Puts jobs in the queue. Returns an error message, or nothing."""
    with save_lock:
        if test != apply_settings(folder)["test"]:
            return "Test mode was changed in the meantime. Look at the list again before you start."
        everything, choices = applications(folder), {c["id"] for c in resume_choices(folder)}
        found = {row["direct link"]: row for row in [a["row"] for a in everything["jobs"].values()] + open_jobs(folder, "selected.csv")}
        active = [a for a in everything["jobs"].values() if a["status"] in ("Queued", "Filling")]
        busy = set().union(*(job_keys(a["row"]) for a in active))
        run = everything["run"] if active else {"id": secrets.token_hex(4), "skipped": 0}
        done = sent_keys(folder)
        for one in wanted:
            row = found.get(one["link"])
            if not row or one["resume"] not in choices:
                return "A job or resume in this list is no longer there. Open the list again."
            if job_keys(row) & done:
                run["skipped"] += 1
            elif not job_keys(row) & busy:
                busy |= job_keys(row)
                everything["jobs"].pop(job_id(row), None)  # so it comes last in the queue
                everything["jobs"][job_id(row)] = {
                    "row": row,
                    "resume": one["resume"],
                    "test": test,
                    "run": run["id"],
                    "status": "Queued",
                    "reason": "",
                    "detail": "",
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "clicked": False,
                    "questions": [],
                    "sent": {},
                    "files": [],
                }
        everything["run"] = run
        store(folder, "applications", everything)


def dismiss(folder, link, on):
    """Hides a job from this and all later scans, or puts it back. Returns an error message, or an empty text."""
    with save_lock:
        job = next((row for name in ("jobs.csv", "selected.csv", "not_interested.csv") for row in rows(folder / name) if row["direct link"] == link), None)
        if not job:
            return "This job is no longer in the list."
        tried = {key: a["status"] for key, a in applications(folder)["jobs"].items() if job_keys(a["row"]) & job_keys(job)}
        if on and "Filling" in tried.values():
            return "This job is being applied to right now. Click Stop applying first."
        mark(folder, link, "Not interested" if on else "", "not_interested.csv")
        for key, status in tried.items():
            if on and status in ("Queued", "Waiting for answer"):
                change_application(folder, key, status="Failed", reason="Stopped by user", detail="", questions=[])
        return ""


def stop_applying(folder):
    with save_lock:
        everything = applications(folder)
        for a in everything["jobs"].values():
            if a["status"] in ("Queued", "Waiting for answer"):
                a.update(status="Failed", reason="Stopped by user", detail="", questions=[])
            elif a["status"] == "Filling":
                stopped.add(folder)
        store(folder, "applications", everything)


def drop_picture(folder, job):
    """Deletes the picture of the page after sending."""
    with save_lock:
        everything = applications(folder)
        a = everything["jobs"][job]
        if SENT in a["files"]:
            for wait in (0.2, 0.5, 1, 0):  # OneDrive can hold the file for a moment
                try:
                    (folder / "apply" / job / SENT).unlink(missing_ok=True)
                    break
                except PermissionError:
                    if not wait:
                        raise
                    time.sleep(wait)
            a["files"].remove(SENT)
            store(folder, "applications", everything)


def drop_old_pictures(folder, before):
    for job, a in applications(folder)["jobs"].items():
        file = folder / "apply" / job / SENT
        if SENT in a["files"] and (not file.exists() or file.stat().st_mtime < before):
            drop_picture(folder, job)


def go_on(folder):
    """Puts jobs back in the queue when all their questions have an answer now."""
    with save_lock:
        everything, answers, person = applications(folder), load(folder, "answers"), load(folder, "details")
        for a in everything["jobs"].values():
            if a["status"] == "Waiting for answer" and all(
                q["key"] in answers or q["general"] in answers or q["detail"] and detail(person, q["detail"]) for q in a["questions"]
            ):
                a.update(status="Queued", reason="", detail="", questions=[])
        store(folder, "applications", everything)


def apply_one(browser, folder, job):
    a = applications(folder)["jobs"][job]
    here = folder / "apply" / job

    def check():
        if folder in stopped:
            raise Halt("Stopped by user")

    def claim(sending=True):
        """The last check before a click that can send the form. claim(False) takes it back when nothing was sent."""
        with save_lock:
            if sending:
                check()
                if apply_settings(folder)["test"]:
                    raise Halt("Test mode, not submitted", "Test mode was turned on before the form was sent.")
                if job_keys(a["row"]) & sent_keys(folder):
                    raise Halt("Already applied", "You already applied to this job.")
            change_application(folder, job, clicked=sending)

    def watch(take):
        if time.time() - watching.get(folder, 0) > 5:
            return False
        live[folder] = {"title": a["row"]["job title"], "picture": base64.b64encode(take()).decode()}
        return True

    live[folder] = {"title": a["row"]["job title"], "picture": ""}
    try:
        files = copy_resume(folder, a["resume"], here)
    except (OSError, KeyError, StopIteration):
        return {
            "result": "Resume upload failed",
            "detail": "The resume file is no longer there.",
            "questions": [],
            "sent": {},
            "clicked": False,
            "before": b"",
            "after": b"",
        }
    done = apply(
        browser,
        a["row"],
        load(folder, "details"),
        load(folder, "answers"),
        files,
        a["test"] or apply_settings(folder)["test"],
        lambda text: now_applying.update({folder: text}),
        check,
        claim,
        watch,
    )
    done["files"] = [file.name for file in files if done["sent"].get("Resume") == file.name]
    for name, file in (("before", "before.png"), ("after", SENT if done["clicked"] else "after.png")):
        if done[name]:
            (here / file).write_bytes(done[name])
            done["files"].append(file)
    return done


def finish(folder, job, done):
    """Saves how the application ended."""
    result, a = done["result"], applications(folder)["jobs"][job]
    status = (
        "Applied"
        if result == "Applied"
        else "Unconfirmed"
        if result == "Unconfirmed"
        else "Waiting for answer"
        if done["questions"]
        else "Needs you"
        if result in NEEDS_YOU or result in ("Missing details", "Waiting for your consent or answer")
        else "Tested"
        if result.startswith("Test mode")
        else "Failed"
    )
    change_application(
        folder,
        job,
        status=status,
        reason="" if status == "Applied" else "Unknown" if status == "Unconfirmed" else result,
        detail=done["detail"],
        questions=done["questions"],
        sent=done["sent"],
        clicked=done["clicked"],
        files=done.get("files", []),
    )
    if status == "Applied":
        try:
            mark(folder, a["row"]["direct link"], "Applied")
            keep_sent(folder, job, "Applied")
        except OSError as error:
            change_application(folder, job, detail=f"{done['detail']} The list applied.csv could not be changed: {error}")


def apply_queue(folder):
    """Applies to the queued jobs of one person, one after the other."""
    try:
        while job := next((job for job, a in applications(folder)["jobs"].items() if a["status"] == "Queued"), None):
            if time.time() - last_applied.get(folder, 0) < APPLY_PAUSE:
                now_applying[folder] = "Pause before the next job"
                time.sleep(1)
                continue
            now_applying[folder] = "Starting"
            with save_lock:
                if applications(folder)["jobs"][job]["status"] != "Queued":
                    continue
                change_application(folder, job, status="Filling")
            try:
                with sync_playwright() as playwright:
                    browser = launch(playwright)
                    try:
                        done = apply_one(browser, folder, job)
                    finally:
                        browser.close()
            except Exception as error:
                clicked = applications(folder)["jobs"][job]["clicked"]
                done = {
                    "result": "Unconfirmed" if clicked else "Unknown",
                    "detail": str(error).splitlines()[0] if str(error) else type(error).__name__,
                    "questions": [],
                    "sent": {},
                    "clicked": clicked,
                }
            finish(folder, job, done)
            stopped.discard(folder)
            go_on(folder)  # an answer given in the meantime
            last_applied[folder] = time.time()
    finally:
        now_applying.pop(folder, None)
        apply_threads.discard(folder)


def run_applications():
    """Starts a thread for each person with queued jobs. After a restart nothing goes on by itself."""
    for person in users().values():
        folder = PROFILES / person["folder"]
        for job, a in applications(folder)["jobs"].items():
            if a["status"] in ("Queued", "Filling"):
                change_application(
                    folder,
                    job,
                    status="Unconfirmed" if a["clicked"] else "Failed",
                    reason="Unknown",
                    detail="The dashboard program was restarted "
                    + ("while the form was being sent." if a["clicked"] else "before this job was finished. Nothing was submitted."),
                )
    while True:
        time.sleep(1)
        for person in users().values():
            folder = PROFILES / person["folder"]
            if folder not in apply_threads and any(a["status"] == "Queued" for a in applications(folder)["jobs"].values()):
                apply_threads.add(folder)
                threading.Thread(target=apply_queue, args=(folder,), daemon=True).start()
            try:
                drop_old_pictures(folder, time.time() - 86400)
            except OSError:  # OneDrive holds the file for a moment, so the next round tries again
                pass


def apply_data(folder):
    everything, s = applications(folder), apply_settings(folder)
    jobs = everything["jobs"]
    done = sent_keys(folder)
    closed = {row["direct link"] for row in rows(folder / "applied.csv") if row["marked"] == "Closed"}
    dismissed = keys_in(folder / "not_interested.csv")
    run = [a for a in jobs.values() if a["run"] == everything["run"].get("id")]
    counts = {}
    for a in run:
        if a["status"] not in ("Applied", "Queued", "Filling"):
            counts[a["reason"]] = counts.get(a["reason"], 0) + 1
    if skipped := everything["run"].get("skipped"):
        counts["Already applied"] = counts.get("Already applied", 0) + skipped
    choices = resume_choices(folder)
    default = s["default"] if any(c["id"] == s["default"] for c in choices) else ""
    return {
        "test": s["test"],
        "resumes": choices,
        "default": default,
        "own": s["resumes"],
        "details": load(folder, "details"),
        "reasons": REASONS,
        "answers": [{"key": key, "question": a["question"], "answer": a["answer"]} for key, a in load(folder, "answers").items()],
        "jobs": [
            {
                **{k: v for k, v in a.items() if k != "row"},
                "id": job,
                "link": a["row"]["direct link"],
                "title": a["row"]["job title"],
                "company": a["row"]["company"],
                "location": a["row"]["location"],
                "closed": a["row"]["direct link"] in closed or bool(job_keys(a["row"]) & dismissed),
            }
            for job, a in reversed(jobs.items())
        ],
        "now": now_applying.get(folder, ""),
        "summary": {
            "id": everything["run"].get("id", ""),
            "total": len(run) + (skipped or 0),
            "applied": sum(a["status"] == "Applied" for a in run),
            "left": sum(a["status"] in ("Queued", "Filling") for a in run),
            "counts": counts,
        },
        "sent": [job_id(row) for row in open_jobs(folder) + open_jobs(folder, "selected.csv") if job_keys(row) & done],
    }


def data(name):
    person = users()[name]
    folder = PROFILES / person["folder"]
    log = read(folder / "scanner.log").splitlines()
    history, total = [], None
    for line in log:
        if re.search(r"^\S+ Scan started$", line):
            total = None
        elif m := re.search(r"Total: (\d+) jobs \((\d+) new\), (\d+) failures", line):
            total = [int(n) for n in m.groups()]
        elif m := re.search(r"Last scan: (\S+ \S+)", line):
            history.append({"started": m[1], "counts": total})
    s, following = settings(folder), next_scan(folder)
    waiting = folder in asked or following and following <= datetime.now()
    selected = keys_in(folder / "selected.csv")
    return {
        "jobs": [{**j, "id": job_id(j), "area": area(j["location"]), "selected": bool(job_keys(j) & selected)} for j in open_jobs(folder)],
        "selected": [{**j, "selected": True, "resume": resume_state(folder, j)} for j in open_jobs(folder, "selected.csv")],
        "applied": [{**j, "area": area(j["location"]), "resume": resume_state(folder, j)} for j in rows(folder / "applied.csv")],
        "dismissed": [{**j, "id": job_id(j), "area": area(j["location"])} for j in rows(folder / "not_interested.csv")],
        "failed": rows(folder / "failed.csv"),
        "titles": [t for t in lines(folder / "jobs.txt") if not t.startswith("-")],
        "sources": lines(folder / "links.txt"),
        "roles": lines(folder / "jobs.txt"),
        "state": "scanning" if scanning == folder else "queued" if waiting else "waiting" if following else "stopped",
        "activity": log[-1][9:].strip() if log else "",
        "missing": missing(folder),
        "last": s["last"] or (history[-1]["started"] if history else ""),
        "next": following.strftime(CLOCK) if following else "",
        "history": history[:-21:-1],
        "name": person["name"],
        "location": LOCATION,
        "hours": s["hours"],
        "filters": s["filters"],
        "one_resume": s["one_resume"],
        "shared": {key: text for key, text in made_text(folder, "all").items() if key in ("name", "date")},
    }


# ---------- web server ----------


class Handler(BaseHTTPRequestHandler):
    timeout = 30
    server_version, sys_version = "Job scanner", ""  # not which Python this is

    def start(self):
        """Works out who asks. The login cookie decides whose data is used. Only the owner can ask for another profile."""
        self.host = self.headers.get("Host", "")
        self.on_this_pc = self.server.server_port == PORT
        cookies = dict(c.split("=", 1) for c in self.headers.get("Cookie", "").split("; ") if "=" in c)
        self.token = cookies.get("login", "")
        if time.time() - started.get(self.token, time.time()) > 86400:
            sessions.pop(self.token, None)
            started.pop(self.token, None)
        self.user = sessions.get(self.token)
        self.path, _, query = self.path.partition("?")
        self.job = parse_qs(query).get("job", [""])[0]
        self.file = parse_qs(query).get("file", [""])[0]
        self.profile = parse_qs(query).get("profile", [self.user])[0]
        if self.user and self.profile != self.user and not (users()[self.user]["owner"] and self.profile in users()):
            return False
        # On this PC's own port, any other address is another site pointing here.
        return not self.on_this_pc or self.host in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def people(self):
        """Who is logged in, and for the owner the profiles to choose from."""
        me = users()[self.user]
        return {"me": me["name"], "people": [person["name"] for person in users().values()] if me["owner"] else []}

    def do_GET(self):
        if not self.start():
            self.send_error(403)
        elif self.path == "/":
            self.reply(PAGE.replace("THEME", THEME, 1).replace("COLORS", COLORS, 1)) if self.user else self.login_page()
        elif self.path == "/data":
            self.reply(
                json.dumps(
                    {
                        **data(self.profile),
                        **self.people(),
                        "apply": apply_data(PROFILES / users()[self.profile]["folder"]) if self.profile == self.user else None,
                    }
                ),
                "application/json",
            ) if self.user else self.send_error(403)
        elif self.path == "/resume-to-word.html":
            self.reply(
                read(HERE / "resume-to-word.html").replace("</body>", IN_JOB.replace("COLORS", COLORS) + "</body>"), frame="SAMEORIGIN"
            ) if self.user else self.send_error(403)
        elif self.path in ("/resume", "/made.docx", "/made.pdf"):
            self.send_resume() if self.user else self.send_error(403)
        elif self.path == "/live" and self.user and self.profile == self.user:
            folder = PROFILES / users()[self.user]["folder"]
            watching[folder] = time.time()
            self.reply(json.dumps({"title": "", "picture": "", **live.get(folder, {}), "now": now_applying.get(folder, "")}), "application/json")
        elif self.path in ("/apply-file", "/own-resume"):
            self.send_apply_file() if self.user and self.profile == self.user else self.send_error(403)
        else:
            self.send_error(404)

    def send_apply_file(self):
        """A screenshot or resume kept with an application, or one of the person's own resumes."""
        folder = PROFILES / users()[self.profile]["folder"]
        if self.path == "/own-resume":
            own = next((r for r in apply_settings(folder)["resumes"] if r["id"] == self.job), None)
            file, name = (folder / "apply" / (own["id"] + Path(own["file"]).suffix), own["file"]) if own else (None, "")
        else:
            a = applications(folder)["jobs"].get(self.job)
            name = self.file if a and self.file in a["files"] else ""
            file = folder / "apply" / self.job / name
        if not name or not file.exists():
            return self.send_error(404)
        self.reply(file.read_bytes(), {".png": "image/png", ".jpg": "image/jpeg", ".pdf": "application/pdf"}.get(file.suffix, WORD), name)

    def send_resume(self):
        folder = PROFILES / users()[self.profile]["folder"]
        row = find_job(folder, self.job)
        if not row and self.job != "all":
            return self.send_error(404)
        used = resume_of(folder, self.job) if row else "all"
        own = made_text(folder, used)
        if self.path.startswith("/made"):
            if not own:
                return self.send_error(404)
            ending = self.path[5:]
            return self.reply(made(folder, used, ending).read_bytes(), WORD if ending == ".docx" else "application/pdf", own["name"] + ending)
        self.reply(json.dumps({"description": read(description_file(folder, self.job)), "made": own}), "application/json")

    def do_POST(self):
        size = self.headers.get("Content-Length", "")
        # The page that asks must be this dashboard itself, so other websites cannot change anything here.
        if (
            not self.start()
            or self.headers.get("Origin") not in (f"http://{self.host}", f"https://{self.host}")
            or not size.isdecimal()
            or int(size) > (8_000_000 if self.path == "/apply-resume" and self.user else 1_000_000)
        ):
            return self.send_error(403)
        body = self.rfile.read(int(size)).decode("utf-8", "replace")
        if self.path == "/login":
            form = {key: values[0] for key, values in parse_qs(body).items()}
            name = form.get("username", "").strip()
            error = log_in(name, form.get("password", ""), self.on_this_pc)
            if error:
                return self.login_page(error)
            token = secrets.token_urlsafe(32)
            sessions[token], started[token] = name.lower(), time.time()
            return self.go_home(token)
        if not self.user:
            return self.send_error(403)
        if self.path == "/logout":
            sessions.pop(self.token, None)
            return self.go_home("")
        folder = PROFILES / users()[self.profile]["folder"]
        try:
            answer = self.change(folder, json.loads(body))
        except PermissionError as error:
            answer = {"added": 0, "error": f"Not saved, because {Path(error.filename or 'a file').name} is open in another program. Close it and try again."}
        except (KeyError, TypeError, ValueError, AttributeError):
            return self.send_error(400)
        self.reply(json.dumps(answer), "application/json")

    def change(self, folder, ask):
        if self.path == "/list":
            if ask["file"] not in ("links.txt", "jobs.txt"):
                raise ValueError
            added, message = change_list(folder / ask["file"], ask["add"], ask["remove"])
            return {"added": added, "message": message}
        if self.path == "/mark":
            if ask["state"] not in ("Applied", "Closed", ""):
                raise ValueError
            if not mark(folder, ask["link"], ask["state"]):
                return {"error": "This job is no longer in the list."}
            job = job_id({"direct link": ask["link"]})
            keep_sent(folder, job, ask["state"])
            tried = applications(folder)["jobs"].get(job)
            if tried and ask["state"] == "Applied" and tried["status"] != "Applied":
                change_application(folder, job, by_hand=tried["status"], status="Applied", questions=[])
            elif tried and tried.get("by_hand") and ask["state"] != "Applied":
                change_application(
                    folder, job, status="Failed" if tried["by_hand"] in ("Queued", "Filling", "Waiting for answer") else tried["by_hand"], by_hand=""
                )
            return {"error": ""}
        if self.path == "/select":
            return {"error": "" if mark(folder, ask["link"], "Selected" if ask["on"] else "", "selected.csv") else "This job is no longer in the list."}
        if self.path == "/welcome":
            return {"show": self.profile == self.user and first_welcome(folder)}
        if self.path == "/dismiss":
            if not isinstance(ask["on"], bool):
                raise ValueError
            return {"error": dismiss(folder, ask["link"], ask["on"])}
        if self.path == "/read-again":
            problems.pop((folder, ask["job"]), None)
            return {"error": ""}
        if self.path == "/one-resume":
            if not isinstance(ask["on"], bool):
                raise ValueError
            change_settings(folder, {"one_resume": ask["on"]})
            return {"error": ""}
        if self.path == "/make-resume":
            text, look = ask["text"].strip(), ask["template"]
            if ask["job"] != "all" and not find_job(folder, ask["job"]) or not re.fullmatch(r"[a-z]{1,20}", look):
                raise ValueError
            if not text:
                return {"error": "Paste your resume text first."}
            try:
                convert_resume(folder, ask["job"], text, look)
            except PlaywrightError:
                return {"error": "The files could not be made. Try again."}
            with save_lock:
                s = apply_settings(folder)
                if any(r.get("job") == ask["job"] for r in s["resumes"]):  # the resume saved last is the one that counts
                    store(folder, "settings", drop_upload(folder, s, ask["job"]))
            return {"error": ""}
        if self.path.startswith("/apply-"):
            return {"error": self.change_applying(folder, ask) if self.profile == self.user else "Only this person can do that."}
        if self.path == "/settings":
            hours, filters = ask["hours"], ask["filters"]
            if hours not in HOURS or not all(isinstance(text, str) for item in filters.items() for text in item):
                raise ValueError
            change_settings(folder, {"hours": hours, "filters": filters})
            return {"error": ""}
        if self.path == "/password":
            return {"error": change_password(self.user, ask["old"], ask["new"], self.token, self.on_this_pc) or ""}
        if self.path == "/add-profile":
            return {
                "error": (add_profile(ask["name"].strip(), ask["password"]) or "")
                if users()[self.user]["owner"] and self.profile == self.user
                else "Only the owner can do that."
            }
        if self.path == "/scan":
            with save_lock:
                if missing(folder):
                    return {"error": "First add " + ", ".join(missing(folder)) + "."}
                if folder not in asked and scanning != folder:
                    asked.append(folder)
            return {"error": ""}
        raise ValueError

    def change_applying(self, folder, ask):
        """Returns an error message, or an empty text."""

        def text(value, longest=5000):
            if not isinstance(value, str) or len(value) > longest:
                raise ValueError
            return value.strip()

        with save_lock:
            s = apply_settings(folder)
            if self.path == "/apply-start":
                if not isinstance(ask["test"], bool) or not ask["jobs"]:
                    raise ValueError
                return start_applying(folder, ask["jobs"], ask["test"]) or ""
            if self.path == "/apply-stop":
                stop_applying(folder)
            elif self.path == "/apply-test":
                if not isinstance(ask["on"], bool):
                    raise ValueError
                store(folder, "settings", {**s, "test": ask["on"]})
            elif self.path == "/apply-details":
                new = {key: text(ask[key]) for key in TEXT_DETAILS}
                new |= {
                    name: [entry for e in ask[name][:30] if any((entry := {key: text(e[key]) for key in keys}).values())] for name, keys in LIST_DETAILS.items()
                }
                store(folder, "details", new)
                go_on(folder)
            elif self.path == "/apply-answer":
                a, answers = applications(folder)["jobs"][ask["job"]], load(folder, "answers")
                for question, given in zip(a["questions"], ask["answers"], strict=True):
                    answer = [text(one) for one in given["answer"]] if question["kind"] == "many" else text(given["answer"])
                    allowed = ["Yes", "No"] if question["kind"] == "box" else question["options"]
                    if not answer or allowed and not set([answer] if isinstance(answer, str) else answer) <= set(allowed):
                        return "Answer every question first."
                    answers[question["general"] if given["all"] and question["general"] else question["key"]] = {
                        "question": question["question"],
                        "answer": answer,
                    }
                store(folder, "answers", answers)
                go_on(folder)
            elif self.path == "/apply-seen":
                drop_picture(folder, ask["job"])
            elif self.path == "/apply-forget":
                store(folder, "answers", {key: a for key, a in load(folder, "answers").items() if key != ask["key"]})
            elif self.path == "/apply-resume":
                name, file, job = text(ask["name"], 80), re.sub(r"[^\w .()-]", "_", text(ask["file"], 150)), text(ask.get("job", ""), 40)
                content, ending = base64.b64decode(ask["content"], validate=True), Path(file).suffix.lower()
                if job:
                    row = next((row for row in open_jobs(folder, "selected.csv") if job_id(row) == job), None)
                    if not row and job != "all":
                        return "This job is no longer in the list."
                    name = f"{file} (uploaded for {row['job title'] + ', ' + row['company'] if row else 'all jobs'})"
                elif not name:
                    return "Give this resume a name."
                if ending not in FILE_START or not content.startswith(FILE_START[ending]):
                    return "Choose a PDF or Word file."
                if not job and name.lower() in [r["name"].lower() for r in s["resumes"]]:
                    return "You already have a resume with this name."
                new = {"id": secrets.token_hex(8), "name": name, "file": file, **({"job": job} if job else {})}
                (folder / "apply").mkdir(exist_ok=True)
                (folder / "apply" / (new["id"] + Path(file).suffix)).write_bytes(content)
                s = drop_upload(folder, s, job) if job else s
                store(folder, "settings", {**s, "resumes": s["resumes"] + [new], "default": s["default"] or ("" if job else new["id"])})
            elif self.path == "/apply-default":
                if ask["id"] not in [c["id"] for c in resume_choices(folder)]:
                    raise ValueError
                store(folder, "settings", {**s, "default": ask["id"]})
            elif self.path == "/apply-delete":
                own = {r["id"]: r for r in s["resumes"]}[ask["id"]]
                (folder / "apply" / (own["id"] + Path(own["file"]).suffix)).unlink(missing_ok=True)
                store(folder, "settings", {**s, "resumes": [r for r in s["resumes"] if r != own], "default": "" if s["default"] == own["id"] else s["default"]})
            else:
                raise ValueError
            return ""

    def login_page(self, error=""):
        self.reply(LOGIN.replace("THEME", THEME).replace("COLORS", COLORS).replace("ERROR", error))

    def go_home(self, token):
        self.send_response(303)
        self.send_header("Set-Cookie", f"login={token}; Path=/; HttpOnly; SameSite=Lax" + ("" if self.on_this_pc else "; Secure"))
        self.send_header("Location", "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def reply(self, body, kind="text/html", file="", frame="DENY"):
        body = body if file else body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", kind + ("" if file else "; charset=utf-8"))
        if file:
            plain = re.sub(r"[^\w .()-]", "_", file.encode("ascii", "ignore").decode())
            self.send_header(
                "Content-Disposition",
                f"{'inline' if file.endswith(('.pdf', '.png', '.jpg')) else 'attachment'}; filename=\"{plain}\"; filename*=UTF-8''{quote(file)}",
            )
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", frame)
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        """Rules for the browser of the person, on every answer."""
        # The page only talks to this dashboard, and cannot use the camera, microphone, location or USB of the device that opens it.
        self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline' data: blob:; object-src 'none'; base-uri 'none'; form-action 'self'")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), usb=(), serial=(), bluetooth=(), hid=(), midi=(), display-capture=()")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        # Other websites cannot reach into this page or load anything from it, and search engines leave it out.
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Robots-Tag", "noindex")
        if self.server.server_port == WEB_PORT:  # the web link is only ever opened encrypted
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        super().end_headers()

    def log_message(self, *args):
        pass


WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
# Added to the converter page when it is shown for a job: its text and files are kept with that job, not in a folder.
IN_JOB = """<style>#pdf, #folder { display:none; }
@media (max-width: 640px) { header { flex-wrap:wrap; gap:8px; padding:10px 12px; } h1 { display:none; } #message { flex:1 1 100%; text-align:left; } .input { height:auto; } main.choosing { display:block; } }
/* the look of the dashboard. The resume itself stays white like paper */
COLORS
body { font-family:"Segoe UI", system-ui, sans-serif; color:var(--ink); background:var(--page); } h1, #templates h2 { font-family:Bahnschrift, "Avenir Next", system-ui, sans-serif; } h1 { font-size:20px; } header, .input, #templates { background:var(--surface); border-color:var(--line); color:var(--ink); }
textarea { background:var(--page); border-color:var(--edge); border-radius:10px; transition:border-color .15s, box-shadow .15s; } textarea:focus-visible { outline:0; border-color:var(--blue); box-shadow:0 0 0 3px color-mix(in srgb, var(--blue) 26%, transparent); } .input p, #templates p, .choice small { color:var(--muted); }
button { border-radius:10px; color:var(--on); background:var(--blue); transition:transform .15s, background .15s, filter .15s; } button:hover { background:var(--blue); filter:brightness(1.12); } button:active { transform:scale(.97); } button:disabled { color:var(--muted); background:var(--line); filter:none; }
.plain, .choice { background:none; color:var(--ink); border-color:var(--edge); } .plain:hover, .choice:hover { background:var(--tint); filter:none; } .choice { transition:transform .2s, background .15s; } .choice:hover { transform:translateY(-3px); } .choice[aria-pressed=true] { background:var(--tint); box-shadow:0 0 0 2px var(--blue); }
#templates:not([hidden]) { animation:side .3s cubic-bezier(.2,.8,.2,1); } @keyframes side { from { opacity:0; transform:translateX(40px); } } .output > .page { box-shadow:0 2px 4px rgba(8,18,22,.12), 0 16px 40px rgba(8,18,22,.18); }
#message.busy::before { content:""; display:inline-block; width:13px; height:13px; margin-right:8px; vertical-align:-2px; border:2px solid var(--line); border-top-color:var(--blue); border-radius:50%; animation:turn .8s linear infinite; }</style>
<script>
save.textContent = 'Save with this job';
window.openJob = (text, look) => { document.documentElement.dataset.theme = parent.document.documentElement.dataset.theme; input.value = text; input.scrollTop = 0; update(); if (look) useTemplate(look); say(''); };
window.jobText = () => input.value;
document.addEventListener('click', async event => {
  if (event.target !== save) return;
  event.stopPropagation();
  const message = document.getElementById('message');
  say('Making the Word and PDF files...');
  message.classList.add('busy');
  say(await parent.saveResume(input.value, template.id));
  message.classList.remove('busy');
}, true);
</script>"""


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"  # on Windows this would let two dashboards share the port


# The light or dark choice of this browser. Without a choice, the one of the device counts.
COLORS = """:root { --page:#edf2f2; --surface:#fff; --ink:#10252c; --muted:#54686f; --line:#d7e0e2; --edge:#7a8e95;
  --blue:#00696e; --on:#fff; --link:#005f64; --tint:#dff0ee; --good:#0a6b2d; --warn:#fbb315; --band:#0c2229; --signal:#c6f24e; --shadow:0 1px 2px rgba(16,37,44,.06), 0 6px 20px rgba(16,37,44,.06); }
[data-theme=dark] { color-scheme:dark; --page:#081216; --surface:#101e24; --ink:#e6eff0; --muted:#94a7ad; --line:#21343b; --edge:#6a7f86;
  --blue:#43d2c4; --on:#05201e; --link:#74e0d5; --tint:#133036; --good:#5fd27c; --band:#0c1a20; --shadow:0 1px 2px rgba(0,0,0,.4), 0 6px 20px rgba(0,0,0,.25); }
.radar { flex:none; position:relative; display:inline-block; border-radius:50%; border:1px solid rgba(198,242,78,.5); overflow:hidden;
  background:radial-gradient(circle, var(--signal) 0 6%, transparent 7% 38%, rgba(198,242,78,.4) 39% 41%, transparent 42%), var(--band); }
.radar::before { content:""; position:absolute; inset:0; border-radius:50%; background:conic-gradient(transparent 62%, rgba(198,242,78,.75)); }
@keyframes turn { to { transform:rotate(1turn); } } @keyframes rise { from { opacity:0; transform:translateY(14px); } }
@keyframes drop { from { opacity:0; transform:translateY(-10px); } } @keyframes grow { from { transform:scaleX(0); } } @keyframes pop { 40% { scale:1.12; } } @keyframes glow { 50% { opacity:.35; } }
@media (prefers-reduced-motion: reduce) { *, ::before, ::after { animation:none !important; transition:none !important; } }
"""

THEME = (
    "<script>document.documentElement.dataset.theme = localStorage.theme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');</script>"
)

LOGIN = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Job scanner</title>
THEME<style>COLORS
* { box-sizing:border-box; } body { margin:0; min-height:100vh; display:grid; place-items:center; padding:24px 20px; overflow:hidden auto; font:16px/1.5 "Segoe UI", system-ui, sans-serif; color:var(--ink); background:var(--page); }
.big { position:fixed; width:150vmax; height:150vmax; left:50%; top:50%; margin:-75vmax; border-radius:50%; opacity:.5; background:repeating-radial-gradient(circle, transparent 0 calc(9vmax - 1px), var(--edge) calc(9vmax - 1px) 9vmax); mask:radial-gradient(circle, #000, transparent 60%); }
.big::before { content:""; position:absolute; inset:0; border-radius:50%; background:conic-gradient(transparent 80%, var(--blue)); animation:turn 7s linear infinite; }
main { position:relative; width:100%; max-width:380px; padding:32px 30px; background:var(--surface); border:1px solid var(--line); border-radius:18px; box-shadow:0 20px 60px rgba(8,18,22,.22); animation:rise .5s cubic-bezier(.2,.8,.2,1) backwards; }
.radar { width:52px; height:52px; } .radar::before { animation:turn 2.6s linear infinite; }
h1 { font:600 30px/1.1 Bahnschrift, "Avenir Next", system-ui, sans-serif; margin:14px 0 18px; } p { margin:0 0 12px; font-weight:600; color:#b3261e; } [data-theme=dark] p { color:#ff9d94; } p:not(:empty) { animation:drop .3s; }
label { display:block; font-weight:600; font-size:14px; } input { font:inherit; display:block; width:100%; padding:11px 13px; margin:5px 0 16px; color:inherit; background:var(--page); border:1px solid var(--edge); border-radius:10px; transition:border-color .15s, box-shadow .15s; }
input:focus { outline:0; border-color:var(--blue); box-shadow:0 0 0 3px color-mix(in srgb, var(--blue) 28%, transparent); }
button { font:inherit; font-weight:600; width:100%; min-height:48px; margin-top:4px; color:var(--on); background:var(--blue); border:0; border-radius:10px; cursor:pointer; transition:transform .15s, filter .15s; } button:hover { filter:brightness(1.12); transform:translateY(-1px); } button:active { transform:scale(.98); } button:focus-visible { outline:3px solid var(--ink); outline-offset:2px; }</style></head>
<body><div class="big" aria-hidden="true"></div><main><span class="radar" aria-hidden="true"></span><h1>Job scanner</h1><p role="alert">ERROR</p>
<form method="post" action="/login"><label>Username <input name="username" autocomplete="username" required></label>
<label>Password <input name="password" type="password" autocomplete="current-password" required></label><button>Log in</button></form></main>
</body></html>"""

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Job scanner</title>
THEME
<style>
COLORS
* { box-sizing: border-box; }
body { margin:0; background:var(--page); color:var(--ink); font:15px/1.45 "Segoe UI", system-ui, sans-serif; overflow-x:clip; }
h1, h2, h3, #tiles b { font-family:Bahnschrift, "Avenir Next", system-ui, sans-serif; font-weight:600; }
main { max-width:1240px; margin:0 auto; padding:0 20px 60px; }
h1 { font-size:26px; margin:0; line-height:1.1; } h2 { font-size:19px; margin:0 0 12px; }
/* the dark band across the whole window. While a scan runs, the radar turns and a line sweeps along the band */
header { position:relative; display:flex; flex-wrap:wrap; gap:10px 14px; align-items:center; padding:18px 0; color:#e6eff0; z-index:2; }
header::before { content:""; position:absolute; z-index:-1; top:0; bottom:0; left:calc(50% - 50vw); width:100vw; background:var(--band); }
header .radar { width:38px; height:38px; } header:has(.scanning) .radar::before { animation:turn 1.8s linear infinite; }
header::after { content:""; position:absolute; bottom:0; left:calc(50% - 50vw); width:100vw; height:3px; background:linear-gradient(90deg, transparent, var(--signal), transparent) no-repeat 0 0/35vw 100%, #1c3840; background-size:0 0, auto; }
header:has(.scanning)::after { background-size:35vw 100%, auto; animation:sweep 1.9s linear infinite; } @keyframes sweep { from { background-position:-35vw 0, 0 0; } to { background-position:100vw 0, 0 0; } }
#state { font-weight:600; } #state::before { content:""; display:inline-block; width:9px; height:9px; border-radius:50%; background:var(--edge); margin-right:7px; }
#state.scanning::before { background:var(--signal); animation:glow 1.1s infinite; } #state.waiting::before { background:#5fd27c; }
#activity { color:#a9bbc0; overflow-wrap:anywhere; flex:1 1 200px; } #activity:empty { display:none; }
section { background:var(--surface); border:1px solid var(--line); border-radius:16px; padding:20px; margin-bottom:18px; box-shadow:var(--shadow); }
.panel:not([hidden]) { animation:drop .28s cubic-bezier(.2,.8,.2,1); }
#tiles { display:grid; grid-template-columns:repeat(3,1fr); gap:14px; padding:0; background:none; border:0; box-shadow:none; }
#tiles div { padding:14px 16px; background:var(--surface); border:1px solid var(--line); border-radius:14px; box-shadow:var(--shadow); transition:transform .2s, border-color .2s; } #tiles div:hover { transform:translateY(-3px); border-color:var(--blue); }
#tiles span { color:var(--muted); font-size:13px; display:block; } #tiles b { font-size:32px; line-height:1.2; font-variant-numeric:tabular-nums; }
#tiles .new { color:#10252c; background:var(--signal); border-color:var(--signal); } #tiles .new span { color:#33470a; }
/* grey blocks until the first data is there */
#tiles:empty, #new:empty { min-height:92px; border-radius:14px; background:linear-gradient(100deg, transparent 35%, var(--tint) 50%, transparent 65%) 0 0/250% 100% var(--surface); animation:shine 1.2s linear infinite; } @keyframes shine { from { background-position:130% 0; } to { background-position:-60% 0; } }
/* once, when the page opens */
.enter #tiles div, .enter #jobs-part > section, .enter .pair { animation:rise .5s cubic-bezier(.2,.8,.2,1) backwards; } .enter #tiles div:nth-child(n+3) { animation-delay:.07s; } .enter #tiles ~ section { animation-delay:.12s; } .enter .pair { animation-delay:.2s; }
.enter .bar i { transform-origin:left; animation:grow .8s .35s cubic-bezier(.2,.8,.2,1) backwards; }
.pair { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,380px),1fr)); gap:16px; }
#by-title, #by-source { max-height:420px; overflow-y:auto; }
.bar { display:block; width:100%; text-align:left; background:none; border:1px solid transparent; border-radius:7px; padding:7px 8px; font:inherit; color:inherit; cursor:pointer; }
.bar:hover { background:var(--tint); } .bar[aria-pressed=true] { background:var(--tint); border-color:var(--blue); }
.bar { transition:background .15s; } .bar div { display:flex; justify-content:space-between; gap:12px; overflow-wrap:anywhere; }
.bar i { display:block; height:8px; margin-top:5px; background:var(--blue); border-radius:4px; }
.filters { display:flex; flex-wrap:wrap; gap:10px; margin-bottom:12px; align-items:center; }
input, select, .filters button { font:inherit; color:inherit; background:var(--surface); border:1px solid var(--edge); border-radius:9px; padding:8px 11px; max-width:100%; transition:border-color .15s, box-shadow .15s, background .15s; }
:is(input, select, textarea):hover { border-color:var(--blue); } :is(input, select, textarea):focus { outline:0; border-color:var(--blue); box-shadow:0 0 0 3px color-mix(in srgb, var(--blue) 26%, transparent); }
button, .made .row a { transition:transform .15s, background .15s, border-color .15s, color .15s, box-shadow .15s; } button:not(:disabled):active { transform:scale(.96); }
input { flex:1 1 220px; } select { flex:0 1 190px; min-width:0; } .filters button { cursor:pointer; }
:focus-visible { outline:2px solid var(--blue); outline-offset:2px; }
.top { display:flex; flex-wrap:wrap; gap:8px; } .top button, .add button { font:inherit; font-weight:600; color:inherit; background:var(--surface); border:1px solid var(--edge); border-radius:9px; padding:8px 14px; cursor:pointer; }
header .top { margin-left:auto; } header .top button { background:#16323b; border-color:#35525b; } header .top button:hover { background:#1f434d; border-color:var(--signal); } header .top button[aria-expanded=true] { color:#10252c; background:#e6eff0; border-color:#e6eff0; }
header #scan { color:#10252c; background:var(--signal); border-color:var(--signal); } header #scan:not(:disabled):hover { background:#d8ff66; transform:translateY(-1px); }
#menu-button::after { content:""; display:inline-block; width:7px; height:7px; margin:0 1px 3px 10px; border:solid; border-width:0 2px 2px 0; transform:rotate(45deg); transition:transform .2s; } #menu-button[aria-expanded=true]::after { transform:translateY(4px) rotate(225deg); }
#menu-button { display:inline-flex; align-items:center; gap:9px; padding:4px 14px 4px 5px !important; border-radius:30px !important; } #menu-button::after { margin-left:3px !important; }
/* the round picture: the first letter of the name, with a color made from the name. Its ring turns while a scan runs */
.face { position:relative; flex:none; display:grid; place-items:center; width:32px; height:32px; border-radius:50%; font:600 16px/1 Bahnschrift, "Avenir Next", system-ui, sans-serif; color:#0c2229; background:linear-gradient(140deg, hsl(var(--hue) 85% 76%), hsl(calc(var(--hue) + 45) 75% 60%)); transition:transform .3s cubic-bezier(.3,1.6,.5,1); }
#menu-button:hover .face { transform:rotate(-10deg) scale(1.1); }
.who .face::before, header:has(.scanning) #menu-button .face::before { content:""; position:absolute; inset:-4px; border-radius:50%; background:conic-gradient(var(--signal), transparent 65%); mask:radial-gradient(closest-side, transparent calc(100% - 3px), #000 calc(100% - 2px)); animation:turn 1.6s linear infinite; }
.who .face::before { inset:-6px; animation-duration:5s; } header:has(.scanning) .who .face::before { animation-duration:1.6s; }
:is(#menu, #scan-menu):not([hidden]) { position:absolute; right:0; top:calc(100% + 6px); width:310px; max-width:100%; display:grid; padding:8px; color:var(--ink); background:var(--surface); border:1px solid var(--line); border-radius:18px; box-shadow:0 20px 60px rgba(8,18,22,.4); transform-origin:88% 0; animation:open .28s cubic-bezier(.2,1.2,.4,1); }
header:has(:is(#menu, #scan-menu):not([hidden])) { z-index:3; }
@keyframes open { from { opacity:0; transform:scale(.88) translateY(-12px); } }
.who { display:flex; flex-wrap:wrap; align-items:center; gap:10px 16px; padding:18px 16px 12px; color:#e6eff0; background:radial-gradient(circle at 42px 44px, transparent 42px, rgba(198,242,78,.16) 43px 44px, transparent 45px 68px, rgba(198,242,78,.1) 69px 70px, transparent 71px), var(--band); border-radius:12px; }
.who .face { width:52px; height:52px; font-size:26px; } .who .name { display:block; font:600 21px/1.2 Bahnschrift, "Avenir Next", system-ui, sans-serif; overflow-wrap:anywhere; } #kind { color:#a9bbc0; font-size:13px; }
#facts { display:flex; flex:1 1 100%; gap:18px; margin:4px 0 0; font-size:13px; color:#a9bbc0; } #facts b { color:var(--signal); font-size:17px; font-variant-numeric:tabular-nums; }
#menu h3 { margin:12px 12px 4px; font-size:13px; color:var(--muted); }
:is(#menu, #scan-menu) > button { display:flex; align-items:center; gap:12px; font:inherit; font-weight:600; text-align:left; color:inherit; background:none; border:0; border-radius:10px; padding:9px 12px; cursor:pointer; animation:rise .3s .05s backwards; } :is(#menu, #scan-menu) > button:hover, :is(#menu, #scan-menu) > button[aria-expanded=true] { background:var(--tint); }
#menu > button:nth-of-type(n+3) { animation-delay:.09s; } #menu > button:nth-of-type(n+5) { animation-delay:.13s; }
:is(#menu, #scan-menu) svg { flex:none; width:22px; height:22px; fill:none; stroke:var(--link); stroke-width:1.8; stroke-linecap:round; stroke-linejoin:round; transition:transform .2s; } :is(#menu, #scan-menu) > button:hover svg { transform:translateX(3px) scale(1.1); }
:is(#menu, #scan-menu) > button b { margin-left:auto; min-width:30px; padding:1px 9px; border-radius:20px; text-align:center; font-size:13px; background:var(--tint); } :is(#menu, #scan-menu) > button:hover b { background:var(--surface); }
#people:not([hidden]) { display:flex; flex-wrap:wrap; gap:6px; padding:10px 4px 0; } #people button { flex:1; display:flex; align-items:center; gap:8px; font:inherit; font-weight:600; color:inherit; background:none; border:1px solid var(--line); border-radius:30px; padding:4px 12px 4px 5px; cursor:pointer; } #people button:hover { background:var(--tint); } #people button[aria-pressed=true] { border-color:var(--blue); box-shadow:inset 0 0 0 1px var(--blue); } #people .face { width:28px; height:28px; font-size:14px; }
#theme::before { order:3; margin-left:auto; } #menu #logout { margin-top:6px; } #menu #logout:hover { color:#b3261e; } #menu #logout:hover svg { stroke:#b3261e; } [data-theme=dark] #menu #logout:hover { color:#ff9d94; } [data-theme=dark] #menu #logout:hover svg { stroke:#ff9d94; }
.panel { position:relative; } .panel > h2 { padding-right:80px; min-height:30px; } .panel > .close { position:absolute; top:16px; right:16px; font:inherit; font-weight:600; color:inherit; background:none; border:1px solid var(--edge); border-radius:9px; padding:6px 14px; cursor:pointer; } .panel > .close:hover { background:var(--tint); border-color:var(--blue); }
#range { flex:1 1 260px; max-width:380px; --at:calc(11px + (100% - 22px) * var(--from)); --to:calc(11px + (100% - 22px) * var(--under)); } #years-text { font-weight:600; }
#range div { position:relative; height:28px; margin-top:4px; } #range div::before { content:''; position:absolute; inset:11px 0; border-radius:3px; background:linear-gradient(to right, var(--edge) var(--at), var(--blue) var(--at) var(--to), var(--edge) var(--to)); }
#range input { position:absolute; inset:0; width:100%; height:28px; margin:0; padding:0; border:0; background:none; appearance:none; -webkit-appearance:none; pointer-events:none; }
#range input::-webkit-slider-runnable-track { background:none; } #range input::-moz-range-track { background:none; }
#range input::-webkit-slider-thumb { -webkit-appearance:none; width:22px; height:22px; border:3px solid var(--surface); border-radius:50%; background:var(--blue); box-shadow:0 0 0 1px var(--blue), 0 2px 6px rgba(8,18,24,.25); cursor:grab; pointer-events:auto; }
#range input::-moz-range-thumb { box-sizing:border-box; width:22px; height:22px; border:3px solid var(--surface); border-radius:50%; background:var(--blue); box-shadow:0 0 0 1px var(--blue); cursor:grab; pointer-events:auto; }
#range input:focus { box-shadow:none; outline:0; } #range input:focus-visible::-webkit-slider-thumb { box-shadow:0 0 0 4px var(--blue); } #range input:focus-visible::-moz-range-thumb { box-shadow:0 0 0 4px var(--blue); }
#range p { display:flex; justify-content:space-between; margin:0 5px; color:var(--muted); font-size:13px; } #range i { width:12px; display:flex; justify-content:center; font-style:normal; }
#filters[hidden] { display:none; } #filters:not([hidden]) { padding:14px; background:var(--page); border:1px solid var(--line); border-radius:12px; animation:drop .25s; } #filters-button { font-weight:600; } #filters-button[aria-expanded=true] { background:var(--tint); border-color:var(--blue); }
#theme::before { content:""; width:34px; height:20px; border-radius:20px; background:radial-gradient(circle at 10px 50%, #fff 7px, transparent 7.5px) var(--edge); }
#theme[aria-checked=true]::before { background:radial-gradient(circle at 24px 50%, #fff 7px, transparent 7.5px) #2aa79b; }
.top button:disabled { opacity:.5; cursor:default; } #settings label { display:flex; gap:8px; align-items:center; }
.top button:hover, .top button[aria-expanded=true], .add button:hover { background:var(--tint); border-color:var(--blue); }
.add { display:flex; flex-wrap:wrap; gap:10px; align-items:flex-start; margin:10px 0; }
textarea { font:inherit; color:inherit; background:var(--surface); border:1px solid var(--edge); border-radius:7px; padding:8px 10px; flex:1 1 300px; min-height:84px; }
.bubbles { display:flex; flex-wrap:wrap; gap:8px; margin:8px 0 16px; } .bubbles span { display:inline-flex; align-items:center; gap:4px; max-width:100%; padding:4px 5px 4px 16px; font-weight:600; overflow-wrap:anywhere; background:var(--tint); border:1px solid var(--blue); border-radius:30px; } .bubbles.ignored span { background:none; border-color:var(--edge); color:var(--muted); }
.bubbles button { flex:none; width:28px; height:28px; min-height:0; padding:0; font:inherit; font-size:13px; line-height:1; color:inherit; background:none; border:0; border-radius:50%; cursor:pointer; } .bubbles button:hover { color:var(--surface); background:var(--blue); }
.entries { max-height:360px; overflow-y:auto; } .entries td:last-child { width:90px; }
h3 { font-size:15px; margin:16px 0 4px; } h3.big, summary { font-size:16px; font-weight:600; margin:18px 0 6px; } summary { cursor:pointer; }
hr { border:0; border-top:1px solid var(--line); margin:26px 0 0; }
#one-resume { width:min(100%, 580px); } #one-resume button { flex:1; min-height:44px; font:inherit; color:inherit; background:var(--surface); cursor:pointer; }
#view, #one-resume { display:inline-flex; border:1px solid var(--edge); border-radius:9px; overflow:hidden; }
#view button, #one-resume button { border:0; border-radius:0; padding:7px 16px; } :is(#view, #one-resume) button:not([aria-pressed=true]):hover { background:var(--tint); } :is(#view, #one-resume) button[aria-pressed=true] { background:var(--blue); color:var(--on); font-weight:600; }
td button:not(.round) { font:inherit; font-size:13px; color:inherit; background:none; border:1px solid var(--edge); border-radius:6px; padding:3px 9px; margin-right:6px; cursor:pointer; }
td button:not([aria-pressed=true]):hover { background:var(--tint); }
.round { position:relative; flex:none; width:22px; height:22px; min-width:0; min-height:0; margin:0; padding:0; border:2px solid var(--edge); border-radius:50%; line-height:1; background:none; color:transparent; cursor:pointer; }
.round::after { content:""; position:absolute; inset:-10px; }  /* easier to hit with a finger */
.round:hover { border-color:var(--blue); transform:scale(1.15); } .round[aria-pressed=true] { background:var(--blue); border-color:var(--blue); color:var(--on); } .pick { display:flex; gap:10px; }
#new-badge { background:var(--signal); color:#10252c; font-weight:600; border-radius:20px; padding:3px 12px; }
#shown { color:var(--muted); margin-left:auto; }
.jobs tbody tr:not(.more) { transition:background .15s, box-shadow .15s; } .jobs tbody tr:not(.more):hover { background:var(--tint); box-shadow:-10px 0 0 var(--tint), -13px 0 0 var(--blue); }
.jobs td:first-child a { font-weight:600; text-decoration-color:transparent; text-underline-offset:3px; transition:text-decoration-color .15s; } .jobs td:first-child a:hover { text-decoration-color:currentColor; }
.scroll { overflow-x:auto; padding-left:13px; margin-left:-13px; } table { border-collapse:collapse; width:100%; font-size:14px; }
th, td { text-align:left; padding:9px 12px 9px 0; border-bottom:1px solid var(--line); vertical-align:top; overflow-wrap:anywhere; min-width:86px; }
.jobs td:first-child { min-width:220px; } .jobs td:nth-child(3) { min-width:112px; } .jobs td:nth-child(n+5) { white-space:nowrap; }
/* the two buttons at the end of a job: more, and not interested */
.acts { display:flex; gap:8px; justify-content:flex-end; } td .acts button { width:34px; height:34px; min-width:0; min-height:0; margin:0; padding:0; font-size:18px; line-height:1; color:var(--muted); border-color:var(--line); border-radius:50%; } td .acts button:hover, td .acts button[aria-expanded=true] { color:var(--ink); background:var(--tint); border-color:var(--blue); }
.extra { display:flex; flex-wrap:wrap; gap:8px 18px; align-items:center; padding:2px 0 6px 32px; color:var(--muted); animation:drop .2s; } .extra button { color:var(--ink) !important; }
#undo { position:fixed; z-index:4; left:50%; bottom:max(16px, env(safe-area-inset-bottom)); transform:translateX(-50%); display:flex; align-items:center; gap:14px; width:max-content; max-width:calc(100vw - 24px); padding:10px 10px 10px 18px; color:#e6eff0; background:var(--band); border:1px solid #35525b; border-radius:14px; box-shadow:0 12px 40px rgba(8,18,22,.45); } #undo span { overflow-wrap:anywhere; } #undo button { flex:none; font:inherit; font-weight:600; color:#10252c; background:var(--signal); border:0; border-radius:9px; min-height:40px; padding:8px 16px; cursor:pointer; }
#scan-details > summary { margin:0; } #scan-details section { box-shadow:none; } .bad td { width:50%; min-width:240px; }
th { color:var(--muted); font-weight:500; white-space:nowrap; } th button { all:unset; cursor:pointer; } th button:focus-visible { outline:2px solid var(--blue); }
a { color:var(--link); } td:last-child { font-variant-numeric:tabular-nums; }
.tag { border:1px solid var(--edge); border-radius:20px; padding:1px 9px; font-size:12px; color:var(--muted); white-space:nowrap; }
.tag.Applied { background:var(--good); border-color:var(--good); color:var(--surface); font-weight:600; }
/* the two pages of the dashboard. The tabs stay in view while the list scrolls */
html { scroll-padding-top:76px; }
#tabs { position:sticky; top:0; z-index:2; display:flex; gap:6px; margin-bottom:22px; padding-top:10px; background:var(--band); box-shadow:0 0 0 100vmax var(--band); clip-path:inset(0 -100vmax); }
#tabs button { position:relative; display:flex; align-items:center; justify-content:center; gap:10px; min-height:52px; padding:10px 26px; font:600 18px/1.2 Bahnschrift, "Avenir Next", system-ui, sans-serif; color:#c3d2d6; background:none; border:0; border-radius:14px 14px 0 0; cursor:pointer; } #tabs button:hover { color:#fff; background:#16323b; }
#tabs button[aria-current] { color:var(--ink); background:var(--page); animation:tab .25s; } @keyframes tab { from { transform:translateY(12px); } }
#tabs b { min-width:30px; padding:3px 9px; border-radius:20px; font-size:15px; font-variant-numeric:tabular-nums; color:#e6eff0; background:#29464f; } #tabs button[aria-current] b { color:var(--ink); background:var(--tint); } #tabs #selected-button.some b { color:#10252c; background:var(--signal); } #selected-button.pop b { animation:pop .45s; }
#selected-part.enter .card { animation:rise .45s .12s cubic-bezier(.2,.8,.2,1) backwards; } #selected-part.enter .card:nth-child(n+2) { animation-delay:.19s; } #selected-part.enter .card:nth-child(n+3) { animation-delay:.26s; }
#selected-part .top { justify-content:space-between; align-items:center; margin-bottom:18px; } #selected-part h2 { margin:0; font-size:24px; }
#selected { display:grid; grid-template-columns:repeat(auto-fill, minmax(min(100%, 440px), 1fr)); gap:18px; align-items:start; } #selected .card { margin:0; min-width:0; } #selected .card:has(#text), #selected .empty { grid-column:1/-1; } #shared-resume { margin:0 0 18px; }
.resume { font-size:13px; font-weight:400; color:var(--muted); margin:6px 0 0 32px; } .resume button { margin-top:4px; }
.resume button.copy.done, .card .resume button.copy.done { color:var(--surface); background:var(--good); border-color:var(--good); animation:pop .35s; }
.busy::before { content:""; display:inline-block; width:9px; height:9px; margin-right:7px; border-radius:50%; background:var(--blue); animation:glow 1.1s infinite; }
#live { position:fixed; right:16px; bottom:16px; z-index:3; width:min(380px, calc(100vw - 32px)); padding:12px; background:var(--surface); border:1px solid var(--line); border-radius:14px; box-shadow:0 14px 44px rgba(8,18,24,.35); animation:rise .3s; } #live.large { width:min(960px, calc(100vw - 32px), calc((100vh - 150px) * 16 / 9)); }
#live > div:first-child { display:flex; gap:8px; align-items:center; } #live-title { flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
@media (max-width:440px) { #live-size { display:none; } }  /* already as wide as the phone */
#live-box { aspect-ratio:16/9; margin:10px 0 8px; background:var(--tint); border:1px solid var(--line); border-radius:8px; overflow:hidden; } #live-picture { display:block; width:100%; } #live-now { margin:0; font-size:14px; overflow-wrap:anywhere; }
#word-part { position:fixed; inset:0; z-index:4; background:var(--page); } #word-part:not([hidden]) { display:flex; flex-direction:column; animation:rise .3s cubic-bezier(.2,.8,.2,1); } #word-page { flex:1; width:100%; border:0; }
.bar-top { display:flex; flex-wrap:wrap; gap:4px 14px; align-items:center; padding:8px 12px; } #word-close { font:inherit; font-weight:600; border:1px solid var(--blue); border-radius:9px; min-height:44px; padding:8px 16px; cursor:pointer; color:var(--link); background:var(--surface); } #word-close:hover { background:var(--tint); }
.made .row a:hover { border-color:var(--blue); background:var(--tint); }
.made { margin-top:10px; font-size:13px; font-weight:400; color:var(--muted); } .made a { color:var(--link); font-size:14px; font-weight:600; overflow-wrap:anywhere; }
.kept { display:flex; flex-wrap:wrap; align-items:center; gap:6px; margin-top:8px; } .kept:empty { display:none; } #applied .kept .chip { min-width:0; min-height:0; margin:0; padding:5px 12px; font-size:13px; font-weight:500; line-height:1.4; text-decoration:none; color:inherit; background:none; border:1px solid var(--edge); border-radius:8px; } #applied .kept .chip:hover { border-color:var(--blue); background:var(--tint); }
#shared-resume .made { margin:0; } .card .made .row:first-child { margin-top:0; }
.card .made { padding:12px; border:1px solid var(--line); border-radius:10px; background:var(--tint); } .card .made .row { display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; }
.card .made .row > * { flex:1 1 130px; min-height:42px; padding:9px 12px; font-size:15px; font-weight:600; text-align:center; color:var(--ink); background:var(--surface); border:1px solid var(--edge); border-radius:9px; }
/* a job in Selected jobs */
.card { background:var(--surface); border:1px solid var(--line); border-radius:16px; padding:18px; margin-top:14px; box-shadow:var(--shadow); transition:border-color .2s, transform .2s; } #selected .card:hover { border-color:var(--blue); transform:translateY(-2px); }
.card a { font-size:17px; font-weight:600; color:var(--ink); text-decoration:none; overflow-wrap:anywhere; } .card a:hover { text-decoration:underline; } .card p { margin:2px 0 0; color:var(--muted); }
.facts { display:flex; flex-wrap:wrap; gap:6px; margin:12px 0; } .facts span { background:var(--tint); border-radius:20px; padding:3px 11px; font-size:13px; }
.card button:not(.round) { font:inherit; font-weight:600; color:inherit; background:none; border:1px solid var(--edge); border-radius:9px; min-height:42px; padding:8px 16px; cursor:pointer; } .card button:not(.round):hover { background:var(--tint); }
.card .resume { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:0; } .card .resume button { margin:0; flex:1 1 130px; font-size:15px; color:var(--ink); }
.card #text { margin-top:12px; } .done { display:flex; gap:8px; margin-top:14px; padding-top:14px; border-top:1px solid var(--line); } .done button { flex:1; }
/* applying */
[hidden] { display:none !important; }
.apply-row { display:flex; flex-wrap:wrap; align-items:center; gap:10px 16px; margin-bottom:18px; } .main { font:inherit; font-weight:600; color:var(--on); background:var(--blue); border:1px solid var(--blue); border-radius:9px; min-height:44px; padding:9px 18px; cursor:pointer; } .main:not(:disabled):hover { filter:brightness(1.12); } .main:disabled { opacity:.5; cursor:default; }
#apply-how { flex:1 1 260px; color:var(--muted); } .stop { font:inherit; font-weight:600; color:#fff; background:#b3261e; border:1px solid #b3261e; border-radius:9px; min-height:44px; padding:9px 18px; cursor:pointer; } .stop:hover { background:#8f1d17; } .apply-row :is(.main, .stop) { min-height:52px; font-size:17px; flex:0 1 320px; } .side { font:inherit; font-weight:600; color:inherit; background:var(--surface); border:1px solid var(--edge); border-radius:9px; min-height:42px; padding:8px 16px; cursor:pointer; } .side:hover { background:var(--tint); border-color:var(--blue); }
#run:not([hidden]), #needs:not([hidden]) { display:flex; flex-wrap:wrap; gap:8px 14px; align-items:center; animation:drop .25s; } #run, #needs { background:var(--surface); border:1px solid var(--line); border-left:5px solid var(--blue); border-radius:12px; padding:12px 16px; margin-bottom:16px; box-shadow:var(--shadow); } #needs { border-left-color:var(--warn); }
:is(#run, #needs) button:not(.chip) { margin-left:auto; } #run progress { flex:1 1 100%; width:100%; height:8px; accent-color:var(--blue); } #run-text, #needs-text { flex:1 1 260px; overflow-wrap:anywhere; }
.chip { font:inherit; font-size:13px; color:inherit; background:var(--tint); border:1px solid transparent; border-radius:20px; padding:4px 12px; cursor:pointer; } .chip:hover { border-color:var(--blue); }
.status { display:inline-block; font-size:12px; font-weight:600; border-radius:20px; padding:2px 10px; background:var(--tint); color:var(--ink); white-space:nowrap; } .status.Applied { background:var(--good); color:var(--surface); } .status.you { background:var(--warn); color:#0b0b0b; }
td .status { margin:5px 0 0 32px; } .card .pick .status { margin-top:6px; }
#missed { display:grid; gap:16px; } #missed .card { margin:0; min-width:0; } #missed .head { display:flex; flex-wrap:wrap; justify-content:space-between; gap:6px 14px; } #missed .head > div { flex:1 1 260px; min-width:0; } #missed .why { margin:12px 0 0; color:var(--ink); overflow-wrap:anywhere; } #missed .done { flex-wrap:wrap; } #missed .done > * { flex:0 1 auto; } #missed .done a { font-size:15px; display:inline-flex; align-items:center; min-height:42px; padding:8px 16px; color:var(--on); background:var(--blue); border-radius:9px; }
#missed-part .top { justify-content:space-between; align-items:center; margin-bottom:18px; } #missed-part h2 { margin:0; font-size:24px; }
.questions { display:grid; gap:14px; margin-top:14px; padding:14px; border:1px solid var(--line); border-radius:12px; background:var(--page); } .questions label { display:block; font-weight:600; } .questions :is(input:not([type=checkbox]), select, textarea) { display:block; width:100%; margin-top:5px; font-weight:400; } .questions label.tick { font-weight:400; margin-top:6px; } .questions .main { justify-self:start; color:var(--on) !important; background:var(--blue) !important; }
.tick { display:flex !important; gap:9px; align-items:flex-start; } input[type=checkbox] { flex:none; width:18px; height:18px; margin:2px 0 0; padding:0; accent-color:var(--blue); }
.fields { display:grid; grid-template-columns:repeat(auto-fill, minmax(min(100%, 230px), 1fr)); gap:12px 14px; margin:10px 0; } .fields label { font-weight:600; font-size:14px; min-width:0; } .fields :is(input, select, textarea) { display:block; width:100%; margin-top:4px; font-weight:400; } .fields .wide { grid-column:1/-1; }
.entry { position:relative; border:1px solid var(--line); border-radius:12px; padding:4px 14px 12px; margin:10px 0; background:var(--page); }
dialog { width:min(720px, calc(100vw - 24px)); max-height:min(86vh, 860px); max-height:min(86dvh, 860px); padding:0; color:var(--ink); background:var(--surface); border:1px solid var(--line); border-radius:18px; box-shadow:0 20px 60px rgba(8,18,22,.4); } dialog[open] { display:flex; flex-direction:column; animation:rise .25s; } dialog::backdrop { background:rgba(8,18,22,.55); }
#welcome[open] { align-items:center; justify-content:center; gap:36px; min-height:min(60vh, 420px); padding:40px 24px; text-align:center; } #welcome p { margin:0; font:600 clamp(44px, 13vw, 92px)/1.1 Bahnschrift, "Avenir Next", system-ui, sans-serif; text-wrap:balance; } #welcome button { min-width:96px; min-height:60px; font-size:24px; }
dialog h2 { margin:0; padding:18px 70px 10px 20px; font-size:22px; overflow-wrap:anywhere; } .x { position:absolute; z-index:1; top:10px; right:12px; width:44px; height:44px; font-size:22px; line-height:1; color:var(--ink); background:var(--tint); border:1px solid var(--edge); border-radius:50%; cursor:pointer; }
.shot { flex:none; width:52px; height:34px; min-width:0 !important; min-height:0; margin:0 !important; padding:0 !important; overflow:hidden; border:1px solid var(--edge); border-radius:6px; background:var(--tint); cursor:zoom-in; vertical-align:middle; } .shot img { display:block; width:100%; height:100%; object-fit:cover; object-position:top; }
/* a tap on a screenshot shows it larger, inside the window, so the close button never moves away */
.inside img { cursor:zoom-in; touch-action:pan-x pan-y; } .inside img.big { max-width:none; cursor:zoom-out; } .inside { overflow:auto; padding:6px 20px 14px; overflow-wrap:anywhere; } .inside img { display:block; max-width:100%; margin:6px 0 14px; border:1px solid var(--line); border-radius:8px; } .foot { display:flex; flex-wrap:wrap; gap:10px; justify-content:flex-end; padding:14px 20px; border-top:1px solid var(--line); }
.note { background:var(--tint); border-radius:10px; padding:10px 14px; margin:8px 0; } .note.real { background:var(--warn); color:#0b0b0b; font-weight:600; }
#apply-jobs { list-style:none; margin:10px 0 0; padding:0; } #apply-jobs li { display:flex; flex-wrap:wrap; gap:6px 14px; align-items:center; padding:10px 0; border-top:1px solid var(--line); } #apply-jobs li > :first-child { flex:1 1 260px; min-width:0; } #apply-jobs li > :last-child { flex:0 1 270px; } #apply-jobs small, #proof dt { color:var(--muted); display:block; } #proof dl { margin:8px 0; } #proof dd { margin:0 0 8px; font-weight:600; white-space:pre-wrap; }
#text { animation:drop .25s; max-height:55vh; overflow-y:auto; overscroll-behavior:contain; padding:4px 14px 14px; border:2px solid var(--blue); border-radius:10px; font-size:14px; font-weight:400; }
#text pre { font:inherit; white-space:pre-wrap; overflow-wrap:anywhere; border:1px solid var(--line); border-radius:7px; padding:12px; margin:6px 0 0; }
.empty { color:var(--muted); margin:8px 0; }
.warning { background:var(--warn); color:#0b0b0b; padding:10px 14px; border-radius:8px; margin-bottom:16px; }
@media (max-width: 640px) {
  main { padding:0 12px 40px; } header { padding:14px 0; } section { padding:14px; }
  input, select, textarea { font-size:16px !important; }  /* smaller text makes an iPhone zoom in */
  header .top { width:100%; flex-wrap:nowrap; gap:6px; } header .top button { padding:8px 9px; font-size:14px; } header .top #menu-button { margin-left:auto; min-width:0; } header .top .name { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  #tabs { gap:2px; } #tabs button { flex:1 1 auto; padding:10px 4px; font-size:14px; gap:5px; white-space:nowrap; } #tabs b { min-width:0; padding:3px 7px; font-size:13px; } td .status { margin-left:32px; } .apply-row :is(.main, .stop) { flex:1 1 100%; } #one-resume { width:100%; }
  .filters > *, .filters label, .add button { flex:1 1 100%; min-width:0; } #settings label > * { min-width:0; } #shown { margin:0; }
  #tiles { gap:8px; padding:0; } #tiles div { padding:10px 12px; } #tiles b { font-size:26px; } .scroll { padding-left:0; margin-left:0; } .jobs tbody tr:not(.more):hover { box-shadow:none; }
  button, summary { min-height:42px; } summary { padding:8px 0; } #view button { flex:1 1 auto; padding:7px 4px; }
  /* each job is a card, and the headings are a row of sort buttons */
  .jobs table, .jobs tbody, .jobs tr, .jobs td { display:block; min-width:0 !important; white-space:normal !important; }
  .jobs thead tr { display:flex; flex-wrap:wrap; gap:0 16px; } .jobs th { padding:0; border:0; min-width:0; } .jobs th button { line-height:42px; } .jobs th:last-child { display:none; }
  .jobs .more td:first-child { font-size:14px; font-weight:400; } .jobs tbody tr.more { border:0; } .jobs tbody tr { border-top:1px solid var(--edge); padding:10px 0; } .jobs td { border:0; padding:3px 0; }
  .jobs td:first-child { font-size:16px; font-weight:600; }
  .jobs td:not(:first-child):not(:last-child) { display:inline; color:var(--muted); } .jobs td:nth-child(n+3):not(:last-child)::before { content:" · "; }
  .jobs tr:has(.acts) { position:relative; padding-right:92px !important; } .jobs td:has(> .acts) { position:absolute; top:8px; right:0; padding:0; } td .acts button { width:40px; height:40px; min-width:0 !important; margin:0; } .extra { padding-left:0; }
  td button:not(.round) { min-width:84px; font-size:15px; margin-top:4px; }
}
@media (max-width: 480px) { #tabs button { flex-wrap:wrap; white-space:normal; padding:8px 2px; } }
</style>
</head>
<body class="enter"><main>
<header><span class="radar" aria-hidden="true"></span><h1>Job scanner</h1><span id="state" role="status"></span><span id="new-badge" role="status" hidden></span><span id="activity"></span>
  <span class="top"><button id="scan" type="button">Scan now</button>
  <button id="scan-menu-button" type="button" aria-expanded="false" aria-controls="scan-menu">Scan settings</button>
  <button id="menu-button" type="button" aria-label="Profile" aria-expanded="false" aria-controls="menu"><i class="face"></i><span class="name">Profile</span></button></span>
  <div id="scan-menu" hidden>
  <button id="links-button" type="button" aria-expanded="false" aria-controls="links"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10 14a4 4 0 0 0 6 .4l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-6-.4l-3 3a4 4 0 0 0 5.7 5.7l1-1"/></svg><span>Links</span><b></b></button>
  <button id="roles-button" type="button" aria-expanded="false" aria-controls="roles"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 8h16v11H4zM9 8V5h6v3M4 13h16"/></svg><span>Job roles</span><b></b></button>
  <button id="bad-button" type="button" aria-expanded="false" aria-controls="bad"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4 21 20H3zM12 10v4M12 17v.1"/></svg><span>Bad links</span><b></b></button>
  <button id="settings-button" type="button" aria-expanded="false" aria-controls="settings"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 8h9M17 8h3M4 16h3M11 16h9M15 6v4M9 14v4"/></svg><span>Schedule</span></button></div>
  <div id="menu" hidden><div class="who"><i class="face"></i><div><b class="name"></b><span id="kind"></span></div><p id="facts"></p></div>
  <div id="people" role="group" aria-label="Show another profile" hidden></div>
  <h3>You</h3>
  <button id="details-button" type="button" aria-expanded="false" aria-controls="details"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM4 21c0-4 3.5-6 8-6s8 2 8 6"/></svg><span>My details</span></button>
  <button id="applying-button" type="button" aria-expanded="false" aria-controls="applying"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 4 3 11l7 3 3 7zM10 14l5-5"/></svg><span>Auto-apply</span><b></b></button>
  <button id="password-button" type="button" aria-expanded="false" aria-controls="password"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 11h12v9H6zM8.5 11V8a3.5 3.5 0 0 1 7 0v3"/></svg><span>Change password</span></button>
  <button id="new-profile-button" type="button" aria-expanded="false" aria-controls="new-profile" hidden><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM3 20c0-3.5 3-5.5 7-5.5s7 2 7 5.5M19 8v6M16 11h6"/></svg><span>Add profile</span></button>
  <button id="theme" type="button" role="switch"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z"/></svg><span>Dark mode</span></button>
  <button id="logout" type="button"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10 4H5v16h5M9 12h11M16 8l4 4-4 4"/></svg><span>Log out</span></button></div></header>
<nav id="tabs" aria-label="Pages"><button id="jobs-button" type="button" aria-current="page">All jobs <b></b></button><button id="selected-button" type="button">Selected jobs <b></b></button><button id="applied-button" type="button">Applied <b></b></button><button id="missed-button" type="button">Not applied <b></b></button></nav>
<div id="offline" class="warning" role="alert" hidden>The dashboard program has stopped, so this page is no longer updating. Start dashboard.py again.</div>
<section id="links" class="panel" hidden><h2>Links to scan</h2>
  <p class="empty">Changes count from the next scan. If you remove a link, its jobs leave the list in that scan.</p>
  <div class="add"><textarea id="links-text" aria-label="Links to add" placeholder="Paste one or more links, one on each line"></textarea><button id="links-add" type="button">Add links</button></div>
  <p id="links-message" role="status"></p><div class="entries" id="links-list"></div>
</section>
<section id="roles" class="panel" hidden><h2>Job roles to look for</h2>
  <p class="empty">Changes count from the next scan. A job matches if its title has all the words of a role. A line that starts with "-", such as "-security guard", lists words to ignore in job titles.</p>
  <div class="add"><textarea id="roles-text" aria-label="Job roles to add" placeholder="Paste one or more job roles, one on each line"></textarea><button id="roles-add" type="button">Add job roles</button></div>
  <p id="roles-message" role="status"></p><div id="roles-list"></div>
</section>
<section id="settings" class="panel" hidden><h2>Schedule</h2>
  <div class="filters"><span>Location: <b id="location"></b></span>
  <label>Scan <select id="hours"><option value="0">Only when I click Scan now</option><option value="4">Every 4 hours</option><option value="8">Every 8 hours</option><option value="12">Every 12 hours</option><option value="24">Every 24 hours</option></select></label>
  <button id="settings-save" type="button">Save</button><span id="settings-message" role="status"></span></div>
</section>
<section id="password" class="panel" hidden><h2>Change password</h2>
  <form class="filters" id="password-form"><input id="password-old" type="password" autocomplete="current-password" placeholder="Current password" aria-label="Current password" required>
  <input id="password-new" type="password" autocomplete="new-password" minlength="10" placeholder="New password, at least 10 characters" aria-label="New password, at least 10 characters" required>
  <input id="password-again" type="password" autocomplete="new-password" placeholder="New password again" aria-label="New password again" required>
  <button>Save</button><span id="password-message" role="status"></span></form>
</section>
<section id="new-profile" class="panel" hidden><h2>Add profile</h2>
  <p class="empty">A new person starts with empty lists and sees only their own profile. You can open it in the "Profile" menu. 10 or more characters make a password hard to guess.</p>
  <form class="filters" id="new-profile-form"><input id="new-profile-name" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="Username" aria-label="Username" required>
  <input id="new-profile-password" type="password" autocomplete="new-password" minlength="10" placeholder="Password, at least 10 characters" aria-label="Password, at least 10 characters" required>
  <input id="new-profile-again" type="password" autocomplete="new-password" placeholder="Password again" aria-label="Password again" required>
  <button>Add profile</button><span id="new-profile-message" role="status"></span></form>
</section>
<section id="bad" class="panel" hidden><h2>Bad links in the latest results</h2>
  <h3 id="bad-jobs-name"></h3><div class="scroll bad" id="bad-jobs"></div>
  <h3 id="bad-sources-name"></h3><div class="scroll bad" id="bad-sources"></div>
</section>
<section id="details" class="panel" hidden><h2>My details</h2>
  <p class="empty">Auto-apply fills these into application forms. Only you can see them here. Leave a field empty if you want to be asked. Nothing is ever guessed.</p>
  <div class="fields" id="details-fields"></div>
  <h3>Work experience, latest job first</h3><div id="details-experience"></div><button class="side" id="add-experience" type="button">Add a job</button>
  <h3>Education, latest first</h3><div id="details-education"></div><button class="side" id="add-education" type="button">Add a school</button>
  <p class="add"><button class="main" id="details-save" type="button">Save my details</button><span id="details-message" role="status"></span></p>
</section>
<section id="applying" class="panel" hidden><h2>Auto-apply</h2>
  <div id="test-state"></div>
  <h3>My resumes</h3><p class="empty">These files are attached to applications. The default one is chosen first when you apply. Resumes you made in Selected jobs are listed too.</p>
  <div class="entries" id="resume-list"></div>
  <div class="add"><input id="own-name" maxlength="80" placeholder="Name, such as SOC analyst" aria-label="Name for this resume"><input id="own-file" type="file" accept=".pdf,.doc,.docx" aria-label="Resume file"><button id="own-add" type="button">Add resume</button></div>
  <p id="own-message" role="status"></p>
  <h3>Saved answers</h3><p class="empty">An answer is used again only for the same question. Remove it if you want to be asked again.</p>
  <div class="entries" id="answer-list"></div>
</section>
<div id="not-saved" class="warning" role="alert" hidden></div>
<div id="needs" role="status" hidden><span id="needs-text"></span><button class="main" id="needs-show" type="button">Show</button></div>
<div id="run" hidden><span id="run-text" role="status"></span><span id="run-counts"></span><span id="run-shots"></span><button class="side" id="live-open" type="button" hidden>Show live window</button><button class="side" id="run-button" type="button"></button><progress id="run-bar"></progress></div>
<div id="jobs-part">
<section id="tiles"></section>
<section><h2>Jobs</h2>
  <div class="filters"><input id="search" type="search" placeholder="Search title, company or location" aria-label="Search jobs">
    <button id="filters-button" type="button" aria-expanded="false" aria-controls="filters">Filters</button><span id="shown" role="status"></span></div>
  <div class="filters" id="filters" hidden>
    <div id="view" role="group" aria-label="Which jobs to show"><button type="button" value="all" aria-pressed="true">All</button><button type="button" value="open" aria-pressed="false">Open</button><button type="button" value="applied" aria-pressed="false">Applied</button></div>
    <select id="title" aria-label="Matched title"></select>
    <select id="exact" aria-label="How to use the years of experience"><option value=""></option><option value="yes"></option></select>
    <div id="range"><span id="years-text"></span><div><input id="from" type="range" min="0" max="20" value="0" aria-label="Experience from"><input id="years" type="range" min="0" max="20" value="5" aria-label="Experience under"></div>
      <p aria-hidden="true"><i>0</i><i>5</i><i>10</i><i>15</i><i>20+</i></p></div>
    <select id="requires" aria-label="Citizenship and clearance"><option value="no">No citizenship or clearance needed</option><option value="any">All requirements</option></select>
    <select id="sponsor" aria-label="Visa sponsorship"><option value="any">Visa sponsorship: any</option><option value="Yes">Sponsors a visa</option></select>
    <select id="company" aria-label="Company"></select>
    <select id="area" aria-label="Location"></select>
    <select id="source" aria-label="Source link"></select>
    <select id="day" aria-label="Date checked"></select>
    <button id="clear" type="button">Reset filters</button>
  </div>
  <div id="open-part">
    <h3 class="big" id="new-name"></h3><div class="scroll jobs" id="new"></div>
    <details id="seen-part"><summary id="seen-name"></summary><div class="scroll jobs" id="seen"></div></details>
  </div>
  <hr id="divider">
  <div id="applied-part"><details id="applied-list"><summary id="applied-name"></summary><div class="scroll jobs" id="applied"></div></details>
    <details><summary id="dismissed-name"></summary><div class="scroll jobs" id="dismissed"></div></details></div>
</section>
<section><details id="scan-details"><summary>Scan details</summary>
  <p id="scan-facts"></p>
  <div class="pair">
    <section><h2>Open jobs for each title</h2><div id="by-title"></div></section>
    <section><h2>Open jobs for each source link</h2><div id="by-source"></div></section>
  </div>
  <h2>Finished scans</h2><div class="scroll" id="history"></div></details></section>
</div>
<div id="selected-part" hidden><div class="top"><h2 id="selected-name">Jobs you want to apply for</h2>
  <div id="one-resume" role="group" aria-label="Resumes"><button type="button" value="">Apply with individual resumes</button><button type="button" value="one">Apply with one resume for all</button></div></div>
  <div class="apply-row" id="apply-row"><button class="main" id="apply-go" type="button"></button><span id="apply-how"></span></div>
  <input id="job-file" type="file" accept=".pdf,.doc,.docx" aria-label="Resume file" hidden>
  <div id="shared-resume" class="card" hidden></div>
  <div id="selected"></div></div>
<div id="missed-part" hidden><div class="top"><h2>Not applied</h2><select id="reason" aria-label="Reason"></select></div>
  <div id="missed"></div></div>
</main>
<div id="undo" role="status" hidden><span id="undo-text"></span><button id="undo-button" type="button">Undo</button></div>
<dialog id="apply" aria-labelledby="apply-name"><button class="x" type="button" aria-label="Close" onclick="$('apply').close()">✕</button><h2 id="apply-name"></h2><div class="inside"><div id="apply-note"></div><div id="apply-choice"></div><ul id="apply-jobs"></ul></div>
  <div class="foot"><span id="apply-message" role="alert"></span><button class="side" type="button" onclick="$('apply').close()">Cancel</button><button class="main" id="apply-start" type="button"></button></div></dialog>
<dialog id="welcome" aria-labelledby="welcome-text"><p id="welcome-text">AKKA</p><button id="welcome-next" class="main" type="button" aria-label="Next">→</button></dialog>
<dialog id="proof" aria-labelledby="proof-name"><button class="x" type="button" aria-label="Close" onclick="$('proof').close()">✕</button><h2 id="proof-name"></h2><div class="inside" id="proof-text"></div><div class="foot"><button class="side" type="button" onclick="$('proof').close()">Close</button></div></dialog>
<aside id="live" aria-label="Live window" hidden><div><b id="live-title"></b><button id="live-size" class="side" type="button">Larger</button><button id="live-close" class="side" type="button">Close</button></div>
  <div id="live-box"><img id="live-picture" alt="The form that is being filled in" hidden></div><p id="live-now"></p></aside>
<div id="word-part" hidden><div class="bar-top"><button id="word-close" type="button">Back to Selected jobs</button><b id="word-job"></b></div><iframe id="word-page" title="Resume to Word or PDF" allow="clipboard-read; clipboard-write; local-fonts"></iframe></div>
<div hidden><div id="text">
  <h3>Resume</h3><pre id="text-resume"></pre><h3>Job description</h3><pre id="text-job"></pre></div></div>
<script>
const $ = id => document.getElementById(id);
const who = window.location.search;  // the owner looks at another profile with ?profile=name
const textBox = $('text');  // the resume and description of one job, moved below the job that is open
let shownText = '';  // id of that job
let moreOf = '';  // link of the job in the results whose details are open
let info = null, raw = '', view = 'all', sort = {key: 'years', down: false};

// Page text always goes in as text, never as HTML, because titles come from other sites.
function el(tag, props = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) k in e ? e[k] = v : e.setAttribute(k, v);
  e.append(...kids);
  return e;
}
const short = url => url.replace(/^https?:\/\/(www\.)?/, '').replace(/\/$/, '');
const link = (url, text) => /^https?:\/\//.test(url) ? el('a', {href: url, target: '_blank', rel: 'noopener noreferrer'}, text) : text;
const when = t => t ? new Date(t.replace(' ', 'T')).toLocaleString([], {month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'}) : '';
const MOST = 20;  // the right end of the experience bar means no upper limit
function showYears() {
  const from = +$('from').value, under = +$('years').value, only = !!$('exact').value, one = under === MOST ? `${MOST}+ years` : under === 1 ? '1 year' : `${under} years`;
  const text = only ? 'only ' + one : under === MOST ? `${from} to ${MOST}+ years` : `${from} to under ${under} years`;
  $('exact').options[0].text = under === MOST ? 'No upper limit' : 'Under ' + one;
  $('exact').options[1].text = 'Only ' + one;
  $('from').hidden = only;
  $('years-text').textContent = 'Experience: ' + text;
  for (const id of ['from', 'years']) $(id).setAttribute('aria-valuetext', text);
  $('range').style.setProperty('--from', (only ? under : from) / MOST);
  $('range').style.setProperty('--under', under / MOST);
}
const day = j => j['date checked'].slice(0, 10);
// A job that states no years is kept. Selected and marked jobs always stay in their own section.
const yearsFit = n => {
  const under = +$('years').value;
  if ($('exact').value) return under === MOST ? n >= MOST : n === under;
  return n >= +$('from').value && (under === MOST || n < under);
};
const fits = j => (!j.years || yearsFit(+j.years)) && ($('requires').value === 'any' || !j.requires) && ($('sponsor').value === 'any' || j.sponsorship === $('sponsor').value);
const order = (j, key) => key === 'years' ? j.years || '99' : j[key] || '';
const matched = j => j['matched title'].split('; ');

function table(box, heads, rows, empty) {
  box.replaceChildren(rows.length
    ? el('table', {}, el('thead', {}, el('tr', {}, ...heads)), el('tbody', {}, ...rows.flatMap(r => [
        el('tr', {}, ...r.map((c, i) => el('td', {'data-label': heads[i].textContent.replace(/ [↑↓]$/, '')}, c))), ...(r.more ? [el('tr', {className: 'more'}, el('td', {colSpan: heads.length}, r.more))] : [])])))
    : el('p', {className: 'empty'}, empty));
}

function bars(box, names, count, select, label) {
  names = [...names].sort((a, b) => count(b) - count(a));
  const most = Math.max(1, ...names.map(count));
  box.replaceChildren(...names.map(name => {
    const on = select.value === name;
    const bar = el('i'); bar.style.width = 100 * count(name) / most + '%';
    const b = el('button', {className: 'bar', type: 'button', title: 'Show only these jobs'}, el('div', {}, el('span', {}, label(name)), el('b', {}, String(count(name)))), bar);
    b.setAttribute('aria-pressed', on);
    b.onclick = () => { const i = names.indexOf(name); select.value = on ? '' : name; draw(); box.children[i].focus(); };
    return b;
  }));
}

// The round picture of a person.
function face(box, name) {
  box.textContent = name[0].toUpperCase();
  box.setAttribute('aria-hidden', true);
  box.style.setProperty('--hue', [...name.toLowerCase()].reduce((sum, c) => sum * 31 + c.charCodeAt(0), 0) % 360);
  return box;
}

// A number that counts from its old value to the new one.
const calm = matchMedia('(prefers-reduced-motion: reduce)').matches, counted = {};
function count(name, value) {
  const from = counted[name] || 0, start = performance.now(), b = el('b', {}, String(calm ? value : from));
  counted[name] = value;
  const step = now => {
    const part = Math.min(1, (now - start) / 600);
    b.textContent = Math.round(from + (value - from) * (1 - (1 - part) ** 3));
    if (part < 1) requestAnimationFrame(step);
  };
  if (!calm && from !== value) requestAnimationFrame(step);
  return b;
}

function options(select, first, names, label) {
  const old = select.value;
  select.replaceChildren(el('option', {value: ''}, first), ...names.map(n => el('option', {value: n}, label(n))));
  select.value = names.includes(old) ? old : '';
}

function drawPeople() {
  $('new-profile-button').hidden = !info.people.length || info.name !== info.me;  // only for the owner, in their own profile
  $('people').hidden = info.people.length < 2;
  if ($('people').children.length === info.people.length) return;
  $('people').replaceChildren(...info.people.map(name => {
    const b = el('button', {type: 'button', value: name.toLowerCase()}, face(el('i', {className: 'face'}), name), name);
    b.setAttribute('aria-pressed', name === info.name);
    b.onclick = () => { window.location.search = '?profile=' + encodeURIComponent(b.value); };
    return b;
  }));
}

function draw() {
  drawPeople();
  const {selected, applied, dismissed, failed, history} = info;
  const jobs = info.jobs.filter(fits), hidden = info.jobs.length - jobs.length;
  const isNew = j => j.status === 'NEW', fresh = jobs.filter(isNew).length;
  // Titles and links removed from the text files still show while jobs.csv has jobs for them.
  const titles = [...new Set([...info.titles, ...[...jobs, ...applied].flatMap(matched)])];
  const sources = [...new Set([...info.sources, ...[...jobs, ...applied].map(j => j['source link'])])];

  $('state').className = info.state;
  $('state').textContent = {scanning: 'Scanning now', queued: 'Your scan starts when the running scan ends', waiting: 'Waiting for the next scan', stopped: 'No scan planned'}[info.state];
  $('activity').textContent = info.state === 'scanning' ? info.activity : info.missing.length ? `To start, add ${info.missing.join(', ')}.` : '';
  $('scan').disabled = info.state === 'scanning' || info.state === 'queued';
  $('logout').querySelector('span').textContent = `Log out ${info.me}`;
  $('menu-button').setAttribute('aria-label', `Profile: ${info.name}`);
  for (const name of document.querySelectorAll('header .name')) name.textContent = info.name;
  for (const f of document.querySelectorAll('#menu-button .face, .who .face')) face(f, info.name);
  $('kind').textContent = info.name !== info.me ? `Opened by ${info.me}` : info.people.length ? 'Owner, sees every profile' : 'Your own links, roles and jobs';
  $('facts').replaceChildren(...[[jobs.length, 'open'], [selected.length, 'selected'], [applied.length, 'done']].map(([n, text]) => el('span', {}, el('b', {}, String(n)), ' ' + text)));
  const tile = (name, value) => el('div', {className: name === 'New' && value ? 'new' : ''}, el('span', {}, name), count(name, value));
  $('tiles').replaceChildren(
    tile('New', fresh), tile('Open jobs', jobs.length), tile('Applied or closed', applied.length));
  $('scan-facts').textContent = `Last scan started: ${when(info.last) || 'none yet'}. Next scan: ${when(info.next) || 'not scheduled'}. Bad links: ${failed.length}.`;

  $('new-badge').hidden = !fresh;
  $('new-badge').textContent = fresh === 1 ? '1 new job found' : `${fresh} new jobs found`;

  options($('title'), 'All titles', titles, t => t);
  options($('source'), 'All source links', sources, short);
  const values = get => [...new Set([...jobs, ...applied].map(get))].sort((a, b) => a.localeCompare(b));
  options($('company'), 'All companies', values(j => j.company), c => c);
  options($('area'), 'All locations', values(j => j.area), a => a);
  options($('day'), 'Any date checked', values(day).reverse(), d => when(d + ' 00:00').split(',')[0]);
  bars($('by-title'), titles, t => jobs.filter(j => matched(j).includes(t)).length, $('title'), t => t);
  bars($('by-source'), sources, s => jobs.filter(j => j['source link'] === s).length, $('source'), short);

  const words = $('search').value.toLowerCase().split(/\s+/).filter(Boolean);
  const sorted = list => list.sort((a, b) => order(a, sort.key).localeCompare(order(b, sort.key), undefined, {numeric: true}) * (sort.down ? -1 : 1) || a['job title'].localeCompare(b['job title']));
  const pick = list => sorted(list.filter(j => {
    const text = [j['job title'], j.company, j.location].join(' ').toLowerCase();
    return words.every(w => text.includes(w))
      && (!$('title').value || matched(j).includes($('title').value)) && (!$('source').value || j['source link'] === $('source').value)
      && (!$('company').value || j.company === $('company').value) && (!$('area').value || j.area === $('area').value)
      && (!$('day').value || day(j) === $('day').value);
  }));
  const lists = {new: pick(jobs.filter(isNew)), seen: pick(jobs.filter(j => !isNew(j))), applied: pick(applied), dismissed: pick(dismissed)};
  const shown = view === 'applied' ? lists.applied.length : lists.new.length + lists.seen.length;
  const all = view === 'applied' ? applied.length : jobs.length;
  $('shown').textContent = `Showing ${shown} of ${all}` + (hidden && view !== 'applied' ? `, ${hidden} more hidden by filters` : '');
  showYears();
  const off = {from: '0', years: String(MOST), requires: 'any', sponsor: 'any'};  // the choices that hide nothing
  const used = SAVED.filter(id => $(id).value !== (off[id] || '')).length + (view === 'open');
  $('filters-button').textContent = `Filters (${used} on)`;
  for (const b of $('view').children) b.setAttribute('aria-pressed', b.value === view);
  $('open-part').hidden = view === 'applied';
  $('applied-part').hidden = view === 'open';
  $('divider').hidden = view !== 'all';
  $('new-name').textContent = `New in the latest scan (${lists.new.length})`;
  $('seen-name').textContent = `Previously seen, still open (${lists.seen.length})`;
  const tab = $('selected-button'), number = tab.querySelector('b');
  if (number.textContent && number.textContent !== String(selected.length)) {
    tab.classList.add('pop');
    number.onanimationend = () => tab.classList.remove('pop');
  }
  number.textContent = selected.length;
  tab.classList.toggle('some', selected.length > 0);
  $('jobs-button').querySelector('b').textContent = jobs.length;
  $('applied-button').querySelector('b').textContent = applied.length;
  $('applied-name').textContent = `Applied / Closed jobs (${lists.applied.length})`;
  $('dismissed-name').textContent = `Not interested (${lists.dismissed.length})`;

  const focused = document.activeElement.dataset.key, scrolled = textBox.scrollTop;
  const heads = (box, ...last) => [['Job title', 'job title'], ['Company', 'company'], ['Location', 'location'], ['Experience', 'years'], ...last].map(([name, key]) => {
    const on = sort.key === key;
    const b = el('button', {type: 'button', title: 'Sort'}, name + (on ? (sort.down ? ' ↓' : ' ↑') : ''));
    b.dataset.key = box + ' ' + key;
    b.onclick = () => { sort = {key, down: on && !sort.down}; draw(); };
    const th = el('th', {scope: 'col'}, b);
    if (on) th.setAttribute('aria-sort', sort.down ? 'descending' : 'ascending');
    return th;
  }).concat(el('th', {scope: 'col', 'aria-label': 'Actions'}));
  const act = (j, name, state) => {
    const b = el('button', {type: 'button'}, name);
    b.setAttribute('aria-label', name + ': ' + j['job title']);
    b.onclick = () => mark(j['direct link'], state);
    return b;
  };
  const round = (j, box) => {
    const b = el('button', {type: 'button', className: 'round', title: j.selected ? 'Take out of Selected jobs' : 'Keep in Selected jobs'}, '✓');
    b.setAttribute('aria-label', 'Select: ' + j['job title']);
    b.setAttribute('aria-pressed', j.selected);
    b.dataset.key = box + ' ' + encodeURI(j['direct link']);
    b.onclick = () => send('/select', {link: j['direct link'], on: !j.selected});
    return b;
  };
  const made = j => {
    const m = j.resume.made, file = (ending, text) => el('a', {href: jobUrl('/made' + ending, j.resume.id), download: m.name + ending}, text);
    const make = el('button', {type: 'button'}, m.name ? 'Change resume' : 'Make with the converter');
    make.setAttribute('aria-label', make.textContent + ': ' + j['job title']);
    make.dataset.key = 'make ' + j.resume.id;
    make.onclick = () => openWord(j);
    const all = j.resume.id === 'all', change = all || !info.one_resume;
    if (!m.name && !change) return '';
    const upload = info.apply && uploadFor(j.resume.id);
    if (info.apply && change) {
      const up = el('button', {type: 'button'}, upload ? 'Upload another file' : 'Upload resume');
      up.setAttribute('aria-label', up.textContent + ': ' + j['job title']);
      up.dataset.key = 'upload ' + j.resume.id;
      up.onclick = () => { $('job-file').dataset.job = j.resume.id; $('job-file').value = ''; $('job-file').click(); };
      if (upload) return el('div', {className: 'made'}, `Resume for ${all ? 'all selected jobs' : 'this job'}, uploaded`, el('br'), el('a', {href: jobUrl('/own-resume', upload.id), target: '_blank'}, upload.file),
        el('div', {className: 'row'}, up, el('button', {type: 'button', onclick: () => send('/apply-delete', {id: upload.id})}, 'Remove'), make));
      if (!m.name) return el('div', {className: 'made'}, all ? 'No resume for all jobs yet' : 'No resume for this job yet', el('div', {className: 'row'}, up, make));
      return el('div', {className: 'made'}, `Resume for ${all ? 'all selected jobs' : 'this job'}, saved ` + when(m.date), el('br'), el('a', {href: jobUrl('/made.pdf', j.resume.id), target: '_blank'}, m.name),
        el('div', {className: 'row'}, file('.docx', 'Download Word'), file('.pdf', 'Download PDF'), up, make));
    }
    return el('div', {className: 'made'}, ...(m.name ? [`Resume for ${all || info.one_resume ? 'all selected jobs' : 'this job'}, saved ` + when(m.date), el('br'), el('a', {href: jobUrl('/made.pdf', j.resume.id), target: '_blank'}, m.name)] : []),
      el('div', {className: 'row'}, ...(m.name ? [file('.docx', 'Download Word'), ' ', file('.pdf', 'Download PDF')] : []), ...(change ? [make] : [])));
  };
  const resume = j => {
    const r = j.resume, line = el('div', {className: 'resume'});
    const b = el('button', {type: 'button'}, (r.id === shownText ? 'Hide ' : 'Read ') + (r.made.name ? 'resume' : 'description'));
    b.setAttribute('aria-expanded', r.id === shownText);
    b.setAttribute('aria-label', b.textContent + ': ' + j['job title']);
    b.dataset.key = 'read ' + r.id;
    b.onclick = () => showText(j);
    const copy = el('button', {type: 'button', className: 'copy'}, 'Copy description');
    copy.setAttribute('aria-label', 'Copy description: ' + j['job title']);
    copy.dataset.key = 'copy ' + r.id;
    copy.onclick = async () => {
      // The text is fetched inside the copy step, because an iPhone only allows copying right after the tap.
      const text = fetch(jobUrl('/resume', r.id)).then(a => a.json()).then(t => new Blob([t.description], {type: 'text/plain'}));
      try {
        await navigator.clipboard.write([new ClipboardItem({'text/plain': text})]);
        copy.textContent = 'Copied';
        copy.classList.add('done');
      } catch (e) { copy.textContent = 'Not copied'; }
      setTimeout(() => { copy.textContent = 'Copy description'; copy.classList.remove('done'); }, 2000);
    };
    const retry = el('button', {type: 'button'}, 'Try again');
    retry.dataset.key = 'retry ' + r.id;
    retry.onclick = () => send('/read-again', {job: r.id});
    if (r.described) line.append(b, copy);
    line.append(r.now ? el('span', {className: 'busy'}, 'Reading the job description...') : r.problem ? r.problem + ' ' : r.described ? '' : 'Waiting for its turn');
    if (r.problem) line.append(retry);
    return line;
  };
  const chip = j => {
    const a = info.apply?.jobs.find(a => a.id === (j.id || j.resume.id));
    if (!a || a.closed) return '';
    if (a.files.length) {
      const b = el('button', {type: 'button', className: 'chip'}, 'See what was filled in');
      b.dataset.key = 'proof ' + a.id;
      b.onclick = () => showProof(a);
      return el('div', {}, statusTag(a), ' ', b);
    }
    return el('div', {}, statusTag(a));
  };
  // One line under an applied job: the picture, what was filled in, and the resume, only to download. The file that was sent comes first.
  const kept = j => {
    const id = j.resume.id, m = j.resume.made, a = info.apply?.jobs.find(a => a.id === id && !a.closed), upload = info.apply && uploadFor(id);
    const sent = a?.files.find(name => !/\.(png|jpg)$/.test(name)), name = sent || upload?.file;
    const file = (href, text, name) => el('a', {className: 'chip', href, download: name, title: name}, '↓ ' + text);
    const files = m.name && (!name || name.startsWith(m.name.match(/[\p{L}\p{N}_-]+/gu).join(' ') + '.'))
      ? [file(jobUrl('/made.docx', id), 'Resume Word', m.name + '.docx'), file(jobUrl('/made.pdf', id), 'Resume PDF', m.name + '.pdf')]
      : name ? [file(sent ? jobUrl('/apply-file', id) + '&file=' + encodeURIComponent(sent) : jobUrl('/own-resume', upload.id), 'Resume', name)] : [];
    const proof = a?.files.length ? button('See what was filled in', () => showProof(a), 'chip') : '';
    if (proof) proof.dataset.key = 'proof ' + id;
    return el('div', {className: 'kept'}, a ? shot(a) : '', proof, ...files);
  };
  const visa = {Yes: 'sponsors a visa', No: 'no visa sponsorship'};
  const cells = (j, box) => [el('div', {}, box ? el('span', {className: 'pick'}, round(j, box), link(j['direct link'], j['job title'])) : link(j['direct link'], j['job title']), j.marked && j.resume ? kept(j) : chip(j)),
    j.company, j.location || 'Location not shown', (j.years ? j.years + '+ years' : 'Years not stated') + (j.requires ? ', needs ' + j.requires : '') + (visa[j.sponsorship] ? ', ' + visa[j.sponsorship] : '')];
  // Each result has two small buttons: the rest of its details, and "Not interested".
  const openRow = box => j => {
    const url = j['direct link'], open = moreOf === url;
    const more = el('button', {type: 'button', title: 'More', onclick: () => { moreOf = open ? '' : url; draw(); }}, '⋯');
    more.setAttribute('aria-label', 'More: ' + j['job title']);
    more.setAttribute('aria-expanded', open);
    more.dataset.key = 'more ' + encodeURI(url);
    const no = el('button', {type: 'button', title: 'Not interested', onclick: () => dismiss(j)}, '✕');
    no.setAttribute('aria-label', 'Not interested: ' + j['job title']);
    no.dataset.key = 'no ' + encodeURI(url);
    return Object.assign([...cells(j, box), el('div', {className: 'acts'}, more, no)], {more: open ? el('div', {className: 'extra'},
      el('span', {}, 'Matched: ' + j['matched title']), el('span', {}, 'Found on: ', link(j['source link'], short(j['source link']))), el('span', {}, 'Checked: ' + when(j['date checked'])),
      el('span', {}, act(j, 'Applied', 'Applied'), act(j, 'Closed', 'Closed'))) : null});
  };
  table($('new'), heads('new'), lists.new.map(openRow('new')), fresh ? 'No jobs match these filters.' : 'No new jobs in the latest scan.');
  table($('seen'), heads('seen'), lists.seen.map(openRow('seen')), 'No jobs to show here.');
  for (const b of $('one-resume').children) b.setAttribute('aria-pressed', !!b.value === info.one_resume);
  $('one-resume').hidden = !selected.length;
  $('shared-resume').hidden = !info.one_resume || !selected.length;
  $('shared-resume').replaceChildren(made({'job title': 'One resume for all selected jobs', company: '', resume: {id: 'all', made: info.shared}}));
  const card = j => el('article', {className: 'card'},
    el('div', {className: 'pick'}, round(j, 'selected'), el('div', {}, link(j['direct link'], j['job title']), el('p', {}, `${j.company} · ${j.location || 'Location not shown'}`), chip(j))),
    el('div', {className: 'facts'}, ...[j.years ? j.years + '+ years' : 'Years not stated', j.requires && 'needs ' + j.requires, visa[j.sponsorship]].filter(Boolean).map(fact => el('span', {}, fact))),
    resume(j), made(j), j.resume.id === shownText ? textBox : '');
  $('selected').replaceChildren(...(selected.length ? sorted(selected).map(card) : [el('p', {className: 'empty'}, 'Nothing here yet. Click the round button next to a job to keep it here.')]));
  table($('applied'), heads('applied', ['Marked', 'date marked']), lists.applied.map(j => [...cells(j),
    el('span', {}, el('span', {className: 'tag ' + j.marked}, j.marked), ' ' + when(j['date marked'])), act(j, 'Open again', '')]),
    applied.length ? 'No jobs match these filters.' : 'Nothing here yet. Click ⋯ next to a job, then Applied or Closed, to move it here.');
  table($('dismissed'), heads('dismissed', ['Removed', 'date marked']), lists.dismissed.map(j => {
    const back = el('button', {type: 'button', onclick: () => send('/dismiss', {link: j['direct link'], on: false})}, 'Put back');
    back.setAttribute('aria-label', 'Put back: ' + j['job title']);
    return [...cells(j), when(j['date marked']), back];
  }), dismissed.length ? 'No jobs match these filters.' : 'Nothing here yet. Click ✕ next to a job, and later scans will not show it again.');
  drawApplying();
  textBox.scrollTop = scrolled;
  if (focused) document.querySelector(`[data-key="${focused}"]`)?.focus();

  const plain = names => names.map(n => el('th', {scope: 'col'}, n));
  const cut = (id, line, text) => {
    const b = el('button', {type: 'button', title: 'Remove'}, text);
    b.setAttribute('aria-label', 'Remove ' + line);
    b.onclick = () => change(id, '', line);
    return b;
  };
  $('links-button').querySelector('b').textContent = info.sources.length;
  table($('links-list'), plain(['Links', '']), info.sources.map(line => [link(line, short(line)), cut('links', line, 'Remove')]), 'The list is empty.');
  $('roles-button').querySelector('b').textContent = info.roles.length;
  const bubbles = (name, list, look = '') => list.length ? [el('h3', {}, `${name} (${list.length})`),
    el('div', {className: 'bubbles ' + look}, ...list.map(line => el('span', {}, line.replace(/^-\s*/, ''), cut('roles', line, '✕'))))] : [];
  const ignored = info.roles.filter(line => line.startsWith('-')), wanted = info.roles.filter(line => !line.startsWith('-'));
  $('roles-list').replaceChildren(...bubbles('Looking for', wanted), ...bubbles('Ignoring', ignored, 'ignored'), info.roles.length ? '' : el('p', {className: 'empty'}, 'The list is empty.'));
  const badJobs = failed.filter(f => f['job link']), badSources = failed.filter(f => !f['job link']);
  $('bad-button').querySelector('b').textContent = failed.length;
  $('bad-jobs-name').textContent = `Job links that were rejected (${badJobs.length})`;
  $('bad-sources-name').textContent = `Links from links.txt with a problem (${badSources.length})`;
  table($('bad-jobs'), plain(['Job link', 'Reason']), badJobs.map(f => [link(f['job link'], short(f['job link'])), f.reason]), 'None.');
  table($('bad-sources'), plain(['Link', 'Reason']), badSources.map(f => [link(f['source link'], short(f['source link'])), f.reason]), 'None.');
  table($('history'), plain(['Started', 'Jobs', 'New', 'Failures']),
    history.map(h => [when(h.started), ...(h.counts || ['Scan failed, see scanner.log', '', '']).map(String)]), 'No finished scans yet.');
}

async function update() {
  try {
    const answer = await fetch('/data' + who);
    if (answer.status === 403) return window.location.reload();  // logged out
    const text = await answer.text();
    $('offline').hidden = true;
    if (text !== raw) {
      const first = !info;
      info = JSON.parse(text); raw = text;
      if (first) {
        for (const id of ['from', 'years', 'exact', 'requires', 'sponsor']) if (info.filters[id]) $(id).value = info.filters[id];
        $('location').textContent = info.location; $('hours').value = info.hours;
        if (info.apply) fillDetails(info.apply.details);
      }
      draw();
      if (first) {
        for (const id of SAVED) if (info.filters[id]) $(id).value = info.filters[id];
        for (const id of SAVED) if ($(id).selectedIndex < 0) $(id).selectedIndex = 0;
        draw();
      }
      if (first) enter(document.body);
      if (first) welcome();
      if (first) $('seen-part').open = !info.jobs.some(j => fits(j) && j.status === 'NEW');
    }
  } catch (e) { $('offline').hidden = false; }
}
async function post(path, body) {
  try {
    return await (await fetch(path + who, {method: 'POST', body: JSON.stringify(body)})).json();
  } catch (e) { return {error: 'Not saved. The dashboard program is not running.'}; }
}
async function saveSettings(typed) {
  const filters = Object.fromEntries(SAVED.map(id => [id, $(id).value]));
  return (await post('/settings', {hours: typed ? +$('hours').value : info.hours, filters})).error;
}
$('settings-save').onclick = async () => { $('settings-message').textContent = await saveSettings(true) || 'Saved.'; await update(); };
$('password-form').onsubmit = async event => {
  event.preventDefault();
  let error = 'The two new passwords are not the same.';
  if ($('password-new').value === $('password-again').value) error = (await post('/password', {old: $('password-old').value, new: $('password-new').value})).error;
  $('password-message').textContent = error || 'Password changed.';
  if (!error) event.target.reset();
};
$('new-profile-form').onsubmit = async event => {
  event.preventDefault();
  const name = $('new-profile-name').value.trim();
  let error = 'The two passwords are not the same.';
  if ($('new-profile-password').value === $('new-profile-again').value) error = (await post('/add-profile', {name, password: $('new-profile-password').value})).error;
  $('new-profile-message').textContent = error || `${name} can log in now.`;
  if (!error) event.target.reset();
  await update();
};
$('scan').onclick = async () => {
  const error = (await post('/scan', {})).error;
  $('not-saved').hidden = !error;
  $('not-saved').textContent = error;
  await update();
};
const showTheme = () => $('theme').setAttribute('aria-checked', document.documentElement.dataset.theme === 'dark');
$('theme').onclick = () => {
  localStorage.theme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  const change = () => {
    document.documentElement.dataset.theme = localStorage.theme;
    showTheme();
  };
  document.startViewTransition && !calm ? document.startViewTransition(change) : change();
};
showTheme();
$('logout').onclick = async () => { await fetch('/logout', {method: 'POST', body: ''}); window.location.reload(); };
const jobUrl = (path, job) => path + (who ? who + '&' : '?') + 'job=' + job;
async function showText(j) {
  const id = j.resume.id;
  if (shownText === id) { shownText = ''; return draw(); }
  try {
    const texts = await (await fetch(jobUrl('/resume', id))).json();
    $('text-resume').replaceChildren(...(texts.made.text || 'Not made yet.').split('\n').map(line =>
      el(/^#/.test(line) ? 'b' : 'span', {}, line.replace(/^#+ /, '').replaceAll('**', '').replace(/^- /, '• ') + '\n')));
    $('text-job').textContent = texts.description;
    shownText = id;
    draw();
    textBox.scrollTop = 0;
    textBox.closest('.card').scrollIntoView({block: 'start'});
  } catch (e) { $('offline').hidden = false; }
}
// Only one of these is open at a time. An empty id closes them all.
const PANELS = ['links', 'roles', 'bad', 'details', 'applying', 'settings', 'password', 'new-profile'];
function showPanel(open) {
  for (const id of PANELS) {
    $(id).hidden = id !== open;
    $(id + '-button').setAttribute('aria-expanded', id === open);
  }
}
const MENUS = ['menu', 'scan-menu'];
function showMenu(open) {
  for (const id of MENUS) {
    $(id).hidden = id !== open;
    $(id + '-button').setAttribute('aria-expanded', id === open);
  }
}
for (const id of MENUS) $(id + '-button').onclick = () => showMenu($(id).hidden ? id : '');
// A click outside closes what is open. Selecting text inside and letting go outside does not count.
let pressed = [];
document.addEventListener('pointerdown', event => { pressed = event.composedPath(); }, true);
document.addEventListener('click', event => {
  const path = [...pressed, ...event.composedPath()], outside = (...ids) => !path.some(e => ids.includes(e.id)), from = pressed[0];
  pressed = [];
  const dialog = event.target.closest('dialog:not(#welcome)');
  if (dialog) {
    const box = dialog.getBoundingClientRect();
    if (event.target === dialog && from === dialog && (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom)) dialog.close();
    return;
  }
  if (outside(...MENUS, ...MENUS.map(id => id + '-button'))) {
    showMenu('');
    if (outside(...PANELS)) showPanel('');
  }
  if (outside('filters', 'filters-button')) showFilters(false);
}, true);
for (const id of PANELS) $(id).prepend(el('button', {type: 'button', className: 'close', onclick: () => showPanel('')}, 'Close'));
function showFilters(open) {
  $('filters').hidden = !open;
  $('filters-button').setAttribute('aria-expanded', open);
}
$('filters-button').onclick = () => showFilters($('filters').hidden);
// The movement of opening plays once, not each time the list is drawn again.
function enter(box) {
  box.classList.add('enter');
  setTimeout(() => box.classList.remove('enter'), 1300);
}
let place = 0, page = 'jobs';  // how far the list of all jobs was scrolled, and which page is open
function showPage(name) {
  if (name === page) return;
  if (page === 'jobs') place = window.scrollY;
  if (name !== 'jobs') showPanel('');
  const part = name === 'applied' ? 'jobs' : name;  // "Applied" is the page of all jobs, with only the applied list
  for (const id of ['jobs', 'selected', 'missed']) $(id + '-part').hidden = id !== part;
  for (const id of ['jobs', 'selected', 'applied', 'missed']) {
    if (id === name) $(id + '-button').setAttribute('aria-current', 'page'); else $(id + '-button').removeAttribute('aria-current');
  }
  page = name;
  if (name === 'applied') { view = 'applied'; $('applied-list').open = true; draw(); }
  if (name === 'jobs' && view === 'applied') { view = 'all'; draw(); }
  if (name === 'selected') enter($('selected-part'));
  drawApplying();
  window.scrollTo(0, name === 'jobs' ? place : Math.min(place, document.querySelector('header').offsetHeight));
}
// The converter page, for one job. Text that is not saved yet stays until the dashboard is reloaded.
const drafts = {};
let wordJob = null, wordText = '', wordReady = null;
async function openWord(j) {
  const id = j.resume.id, page = $('word-page');
  try {
    const texts = await (await fetch(jobUrl('/resume', id))).json();
    wordReady ??= new Promise(done => { page.onload = done; page.src = '/resume-to-word.html'; });
    $('word-part').hidden = false;
    await wordReady;
    wordJob = id;
    wordText = texts.made.text ?? '';
    $('word-job').textContent = [j['job title'], j.company].filter(Boolean).join(' · ');
    page.contentWindow.openJob(drafts[id] ?? wordText, texts.made.template);
    $('word-close').focus();
  } catch (e) { $('offline').hidden = false; }
}
function closeWord() {
  const text = $('word-page').contentWindow.jobText();
  if (text === wordText) delete drafts[wordJob]; else drafts[wordJob] = text;
  $('word-part').hidden = true;
  document.querySelector(`[data-key="make ${wordJob}"]`)?.focus();
}
window.saveResume = async (text, template) => {
  const error = (await post('/make-resume', {job: wordJob, text, template})).error;
  if (error) return error;
  wordText = text;
  await update();
  closeWord();
  return '';
};
$('word-close').onclick = closeWord;
for (const b of $('one-resume').children) b.onclick = () => { shownText = ''; send('/one-resume', {on: !!b.value}); };
for (const id of ['jobs', 'selected', 'applied', 'missed']) $(id + '-button').onclick = () => showPage(id);
document.onkeydown = event => {
  if (event.key !== 'Escape' || document.querySelector('dialog[open]')) return;
  showMenu('');
  $('word-part').hidden ? showPage('jobs') : closeWord();
};
const mark = (url, state) => send('/mark', {link: url, state});
async function send(path, body) {
  const error = (await post(path, body)).error;
  $('not-saved').hidden = !error;
  $('not-saved').textContent = error;
  await update();
  return error;
}
// The one-time welcome. The server decides who gets it, and only once.
async function welcome() {
  if (!(await post('/welcome', {})).show) return;
  const lines = ['Job Kottala.', 'ee Tool nee kosam aa chesna.'];
  $('welcome').onkeydown = event => { if (event.key === 'Escape') event.preventDefault(); };
  $('welcome-next').onclick = () => {
    if (lines.length) $('welcome-text').textContent = lines.shift();
    else $('welcome').close();
  };
  $('welcome').showModal();
}
let undoTimer;
async function dismiss(j) {
  moreOf = '';
  if (await send('/dismiss', {link: j['direct link'], on: true})) return $('not-saved').scrollIntoView({block: 'center'});
  $('undo-text').textContent = `Not interested: ${j['job title']}`;
  $('undo-button').onclick = () => { $('undo').hidden = true; send('/dismiss', {link: j['direct link'], on: false}); };
  $('undo').hidden = false;
  $('undo-button').focus({preventScroll: true});
  clearTimeout(undoTimer);
  undoTimer = setTimeout(() => { $('undo').hidden = true; }, 8000);
}
// ---------- applying ----------
// The live window asks for a new picture about once a second, and only while it is open.
let liveRun = false;
async function showLive() {
  liveRun = true;
  $('live').hidden = false;
  $('live-picture').hidden = true;
  $('live-title').textContent = 'Live window';
  $('live-now').textContent = 'Starting';
  let begun = false;  // until then the answer can still be about the run before
  while (!$('live').hidden) {
    try {
      const answer = await fetch('/live');
      if (!answer.ok) break;
      const now = await answer.json();
      begun ||= !!now.now;
      if (begun && now.title) {
        if (now.picture) $('live-picture').src = 'data:image/jpeg;base64,' + now.picture;
        $('live-picture').hidden = !now.picture;
        $('live-title').textContent = now.title;
      }
      if (now.now) $('live-now').textContent = (info.apply.test ? 'Test mode, nothing is sent. ' : '') + now.now;
      else if (!info.apply.summary.left) { $('live-now').textContent = 'Finished.'; break; }
    } catch (e) { $('live-now').textContent = 'No connection to the dashboard program.'; }
    await new Promise(done => setTimeout(done, 700));
  }
  liveRun = false;
}
$('live-close').onclick = () => { $('live').hidden = true; if (info.apply.summary.left) localStorage.live = 'off'; draw(); };
$('live-open').onclick = () => { localStorage.live = 'on'; draw(); };
$('live-size').onclick = () => { $('live-size').textContent = $('live').classList.toggle('large') ? 'Smaller' : 'Larger'; };
const NEEDS = ['Waiting for answer', 'Needs you', 'Unconfirmed'];
const statusTag = a => el('span', {className: 'status ' + (NEEDS.includes(a.status) ? 'you' : a.status)}, a.status === 'Tested' ? 'Tested, not submitted' : a.status);
const missedJobs = () => info.apply.jobs.filter(a => !a.closed && !['Applied', 'Queued', 'Filling'].includes(a.status));
const uploadFor = job => info.apply.own.find(r => r.job === job);
const button = (text, onclick, className = 'side') => el('button', {type: 'button', className, onclick}, text);
const missedCards = new Map();  // kept as long as nothing changes in them, so typed text stays

function drawApplying() {
  const a = info.apply;
  for (const id of ['missed-button', 'apply-row', 'details-button', 'applying-button']) $(id).hidden = !a;
  if (!a) return;
  $('apply-row').hidden = !info.selected.length && !a.summary.left;
  const running = a.summary.left > 0;  // while jobs are applied to, the same button stops it
  $('apply-go').className = running ? 'stop' : 'main';
  $('apply-go').textContent = running ? 'Stop applying' : `Apply to ${info.selected.length === 1 ? '1 job' : info.selected.length + ' jobs'}`;
  $('apply-how').textContent = running ? 'Stops every application that is not submitted yet.' : info.one_resume ? 'Every job gets the same resume. Upload it or make it below.' : 'Each job gets its own resume. Upload it or make it at the job.';
  $('applying-button').querySelector('b').textContent = a.test ? 'Test' : 'On';

  const missed = missedJobs(), needs = missed.filter(j => NEEDS.includes(j.status));
  $('missed-button').querySelector('b').textContent = missed.length;
  $('missed-button').classList.toggle('some', needs.length > 0);
  document.title = (needs.length ? `(${needs.length}) ` : '') + 'Job scanner';
  const key = j => j.id + j.time + j.status, seen = JSON.parse(localStorage.seenNeeds || '[]');
  if (page === 'missed') localStorage.seenNeeds = JSON.stringify(needs.map(key));
  $('needs').hidden = page === 'missed' || needs.every(j => seen.includes(key(j)));
  $('needs-text').textContent = needs.length === 1 ? `"${needs[0].title}" needs you: ${needs[0].reason}` : `${needs.length} jobs need you.`;

  const run = a.summary, filling = a.jobs.find(j => j.status === 'Filling'), counts = Object.entries(run.counts);
  // The result stands on the page where the jobs went, so Selected jobs stays clear.
  $('run').hidden = !run.left && (!run.id || localStorage.closedRun === run.id || page !== (run.applied ? 'applied' : 'missed'));
  $('run-bar').hidden = !run.left;
  $('run-bar').max = run.total; $('run-bar').value = run.total - run.left;
  $('run-button').textContent = run.left ? 'Stop applying' : 'Close';
  $('run-button').className = run.left ? 'stop' : 'side';
  $('run-button').onclick = () => { if (run.left) return send('/apply-stop', {}); localStorage.closedRun = run.id; draw(); };
  $('run-text').textContent = run.left ? `Applying${a.test ? ' (test mode)' : ''}: ${run.total - run.left} of ${run.total} done. ` + (filling ? `${filling.title}, ${filling.company}: ${a.now || 'Starting'}` : a.now || 'Starting')
    : `Finished: ${run.applied} applied, ${counts.reduce((sum, [, n]) => sum + n, 0)} not applied.`;
  $('live-open').hidden = !run.left || !$('live').hidden;
  if (run.left && !liveRun && localStorage.live !== 'off') showLive();
  const pictures = a.jobs.filter(j => j.run === run.id && j.files.includes('sent.jpg')), ids = pictures.map(j => j.id).join();
  if ($('run-shots').dataset.ids !== ids) { $('run-shots').dataset.ids = ids; $('run-shots').replaceChildren(...pictures.map(shot)); }
  $('run-counts').replaceChildren(...(run.left ? [] : counts.flatMap(([reason, n]) => [button(`${reason}: ${n}`, () => { showPage('missed'); $('reason').value = missed.some(j => j.reason === reason) ? reason : ''; drawApplying(); }, 'chip'), ' '])));

  const old = $('reason').value, reasons = [...new Set(missed.map(j => j.reason))].sort();
  $('reason').replaceChildren(el('option', {value: ''}, `All reasons (${missed.length})`), ...reasons.map(r => el('option', {value: r}, `${r} (${missed.filter(j => j.reason === r).length})`)));
  $('reason').value = reasons.includes(old) ? old : '';
  const shown = missed.filter(j => !$('reason').value || j.reason === $('reason').value).sort((x, y) => NEEDS.includes(y.status) - NEEDS.includes(x.status));
  const cards = shown.map(j => {
    const state = JSON.stringify(j);
    if (missedCards.get(j.id)?.state !== state) missedCards.set(j.id, {state, card: missedCard(j)});
    return missedCards.get(j.id).card;
  });
  if (cards.length !== $('missed').children.length || cards.some((c, i) => c !== $('missed').children[i])) {
    const focused = document.activeElement;
    $('missed').replaceChildren(...(cards.length ? cards : [el('p', {className: 'empty'}, 'Nothing here. Jobs that were not submitted appear here with the reason.')]));
    if (focused.isConnected) focused.focus();
  }
  drawSettings(a);
}

function missedCard(j) {
  const again = !j.clicked && j.status !== 'Unconfirmed' && j.status !== 'Waiting for answer' && j.reason !== 'Already applied';
  return el('article', {className: 'card'},
    el('div', {className: 'head'}, el('div', {}, link(j.link, j.title), el('p', {}, `${j.company} · ${j.location || 'Location not shown'}`)), el('div', {}, statusTag(j), ' ', el('span', {className: 'empty'}, when(j.time)))),
    el('p', {className: 'why'}, el('b', {}, j.status === 'Unconfirmed' ? 'Maybe submitted' : j.reason), j.detail && j.reason !== 'CAPTCHA required' && j.status !== 'Waiting for answer' ? ': ' + j.detail : ''),
    el('p', {}, 'Next step: ' + (j.status === 'Unconfirmed' ? (j.files.includes('sent.jpg') ? 'Open the small picture of the page after sending, and look' : 'Look') + ' in your email for a confirmation. Mark the job Applied if you find one.' : info.apply.reasons[j.reason])),
    j.questions.length ? questionForm(j) : '', shot(j),
    el('div', {className: 'done'}, link(j.link, 'Open job'), again ? button('Retry', () => openApply('each', [{...j, resume: undefined, choice: j.resume}])) : '',
      button('Mark Applied', () => mark(j.link, 'Applied')), j.reason === 'Job closed or expired' ? button('Mark Closed', () => mark(j.link, 'Closed')) : '',
      j.files.length ? button('See what was filled in', () => showProof(j)) : ''));
}

function questionForm(j) {
  const message = el('span', {role: 'alert'});
  const rows = j.questions.map(q => {
    let field, answer;
    const choices = q.kind === 'box' ? ['Yes', 'No'] : q.options;
    if (q.kind === 'many') {
      const ticks = choices.map(text => [text, el('input', {type: 'checkbox'})]);
      field = el('div', {role: 'group', 'aria-label': q.question}, el('b', {}, q.question), ...ticks.map(([text, tick]) => el('label', {className: 'tick'}, tick, text)));
      answer = () => ticks.filter(([, tick]) => tick.checked).map(([text]) => text);
    } else {
      const input = choices.length ? el('select', {}, el('option', {value: ''}, 'Choose'), ...choices.map(text => el('option', {value: text}, q.kind === 'box' ? {Yes: 'Yes, tick this box', No: 'No, do not tick it'}[text] : text)))
        : q.long ? el('textarea') : el('input', {type: ['number', 'date'].includes(q.type) ? q.type : 'text'});
      if (q.max && !choices.length) input.maxLength = q.max;
      field = el('label', {}, q.question, input);
      answer = () => input.value.trim();
    }
    const all = el('input', {type: 'checkbox'});
    return {field: el('div', {}, field, q.general ? el('label', {className: 'tick'}, all, 'Use this answer for the same question at other companies too') : ''), answer, all};
  });
  const save = button('Save answers and go on', async () => {
    const answers = rows.map(r => ({answer: r.answer(), all: r.all.checked}));
    message.textContent = answers.some(a => !a.answer.length) ? 'Answer every question first.' : (await post('/apply-answer', {job: j.id, answers})).error;
    if (!message.textContent) await update();
  }, 'main');
  return el('div', {className: 'questions'}, ...rows.map(r => r.field), save, message);
}

// The small picture of the page after sending. The server deletes it as soon as it is opened.
const shots = {};
function shot(a) {
  if (!a.files.includes('sent.jpg')) return '';
  const image = el('img', {alt: ''}), text = 'Open the page after sending. The picture is deleted after that.';
  shots[a.id] ??= fetch(jobUrl('/apply-file', a.id) + '&file=sent.jpg').then(r => r.ok ? r.blob() : Promise.reject()).then(b => URL.createObjectURL(b));
  shots[a.id].then(src => image.src = src).catch(() => delete shots[a.id]);
  const b = button('', async () => {
    if (!image.src) return;
    $('proof-name').textContent = a.title;
    $('proof-text').replaceChildren(el('p', {className: 'empty'}, 'The page after sending. This picture is deleted now, so you see it only once. Tap it to make it larger or smaller.'), el('img', {src: image.src, alt: 'The page after sending', onclick: event => event.target.classList.toggle('big')}));
    $('proof').showModal();
    $('proof').addEventListener('close', () => { URL.revokeObjectURL(image.src); $('proof-text').replaceChildren(); }, {once: true});
    delete shots[a.id];
    await send('/apply-seen', {job: a.id});
  }, 'shot');
  b.title = text;
  b.setAttribute('aria-label', a.title + ': ' + text);
  b.append(image);
  return b;
}

function showProof(a) {
  const file = name => jobUrl('/apply-file', a.id) + '&file=' + encodeURIComponent(name), picture = (name, text) => a.files.includes(name) ? [el('h3', {}, text), el('p', {className: 'empty'}, 'Tap the picture to make it larger or smaller.'), el('img', {src: file(name), alt: text, onclick: event => event.target.classList.toggle('big')})] : [];
  $('proof-name').textContent = a.title;
  $('proof-text').replaceChildren(el('p', {}, `${a.company}. ${a.status}, ${when(a.time)}`),
    ...a.files.filter(name => !/\.(png|jpg)$/.test(name)).map(name => el('p', {}, 'Resume: ', el('a', {href: file(name), target: '_blank'}, name))),
    el('h3', {}, a.clicked ? 'Answers sent' : 'Answers filled in, not sent'),
    el('dl', {}, ...Object.entries(a.sent).flatMap(([question, answer]) => [el('dt', {}, question), el('dd', {}, [answer].flat().join(', '))])),
    ...picture('before.png', 'The form before sending'), ...(a.files.includes('before.png') ? [] : picture('after.png', 'Where it ended')));
  $('proof').showModal();
}

// The list of jobs and resumes, to confirm once. "each": a choice for each job, "one": one choice for all.
function openApply(way, jobs) {
  const a = info.apply, busy = a.jobs.filter(j => ['Queued', 'Filling'].includes(j.status)).map(j => j.id);
  const id = j => j.id || j.resume.id, open = jobs.filter(j => !a.sent.includes(id(j)) && !busy.includes(id(j)));
  const choice = (value, usable) => { const s = el('select', {}, el('option', {value: ''}, 'Choose a resume'), ...usable.map(c => el('option', {value: c.id}, c.name))); s.value = usable.some(c => c.id === value) ? value : ''; return s; };
  // The resume of this job: the uploaded file, else the one from the converter, else the default.
  const best = job => uploadFor(job)?.id || (a.resumes.some(c => c.id === 'made:' + job) ? 'made:' + job : a.default);
  const one = choice(best('all'), a.resumes.filter(c => !c.job || c.job === 'all'));
  one.setAttribute('aria-label', 'Resume for all these jobs');
  const list = open.map(j => {
    const own = way === 'each' ? choice(j.choice || best(id(j)), a.resumes.filter(c => !c.job || c.job === 'all' || c.job === id(j))) : el('span');
    if (way === 'each') own.setAttribute('aria-label', 'Resume for ' + (j.title || j['job title']));
    return {link: j.link || j['direct link'], own, row: el('li', {}, el('span', {}, el('b', {}, j.title || j['job title']), el('small', {}, j.company)), own)};
  });
  const picked = j => way === 'each' ? j.own.value : one.value;
  const check = () => {
    for (const j of list) if (way !== 'each') j.own.textContent = one.value ? one.selectedOptions[0].text : 'No resume yet';
    $('apply-start').disabled = !list.length || list.some(j => !picked(j));
  };
  one.onchange = check;
  for (const j of list) j.own.onchange = check;
  const n = list.length, count = n === 1 ? '1 job' : `${n} jobs`, d = a.details, empty = [['first_name', 'first name'], ['last_name', 'last name'], ['email', 'email'], ['phone', 'phone']].filter(([key]) => !d[key]).map(([, name]) => name);
  const settings = (text, panel) => el('p', {className: 'note'}, text + ' ', button('Open', () => { $('apply').close(); showPanel(panel); $(panel).scrollIntoView({block: 'start'}); }));
  $('apply-name').textContent = `Apply to ${count}`;
  $('apply-note').replaceChildren(
    el('p', {className: 'note' + (a.test ? '' : ' real')}, a.test ? 'Test mode is on. Each form is filled in and a screenshot is taken, but nothing is submitted. Your resume is attached to the form, so some job sites receive the file already.' : 'Test mode is off. These applications are really sent to the companies.'),
    jobs.length > n ? el('p', {}, `${jobs.length - n} left out, because you already applied or they are in the queue.`) : '',
    empty.length ? settings(`Not filled in yet: ${empty.join(', ')}. You will be asked for them.`, 'details') : '',
    a.resumes.length ? '' : el('p', {className: 'note'}, 'No resume yet. Close this window, then upload or make one in Selected jobs.'));
  $('apply-choice').replaceChildren(...(way === 'one' ? [el('label', {}, el('b', {}, 'Resume for all these jobs '), one)] : []));
  $('apply-jobs').replaceChildren(...list.map(j => j.row));
  $('apply-start').textContent = a.test ? `Start test with ${count}` : `Send ${n === 1 ? '1 application' : n + ' applications'}`;
  $('apply-message').textContent = '';
  $('apply-start').onclick = async () => {
    $('apply-start').disabled = true;
    const error = (await post('/apply-start', {jobs: list.map(j => ({link: j.link, resume: picked(j)})), test: a.test})).error;
    $('apply-message').textContent = error;
    if (!error) $('apply').close();
    await update();
    if (error) $('apply-start').disabled = false;
  };
  check();
  $('apply').showModal();
}
$('apply-go').onclick = () => info.apply.summary.left ? send('/apply-stop', {}) : openApply(info.one_resume ? 'one' : 'each', info.selected);
$('needs-show').onclick = () => { $('reason').value = ''; showPage('missed'); };
$('reason').onchange = () => drawApplying();

function drawSettings(a) {
  const now = JSON.stringify([a.test, a.resumes, a.default, a.own, a.answers]);
  if ($('applying').dataset.now === now) return;
  $('applying').dataset.now = now;
  const test = on => send('/apply-test', {on});
  const off = button('Turn test mode off', () => off.replaceWith(el('b', {}, 'Really send applications from now on? '), button('Yes, turn test mode off', () => test(false)), ' ', button('Keep test mode on', () => { $('applying').dataset.now = ''; draw(); })));
  $('test-state').replaceChildren(el('p', {className: 'note' + (a.test ? '' : ' real')}, a.test ? 'Test mode is on: forms are filled in, but never submitted. ' : 'Test mode is off: applications are really sent. '), a.test ? off : button('Turn test mode on', () => test(true)));
  const head = names => names.map(n => el('th', {scope: 'col'}, n));
  table($('resume-list'), head(['Resume', 'Default', '']), a.resumes.map(c => {
    const own = a.own.find(r => r.id === c.id), row = el('span');
    if (own) row.append(button('Delete', () => send('/apply-delete', {id: c.id})));
    return [el('a', {href: own ? jobUrl('/own-resume', c.id) : jobUrl('/made.pdf', c.job), target: '_blank'}, c.name), c.job && c.job !== 'all' ? '' : c.id === a.default ? el('span', {className: 'status Applied'}, 'Default') : button('Make default', () => send('/apply-default', {id: c.id})), row];
  }), 'No resume yet.');
  table($('answer-list'), head(['Question', 'Answer', '']), a.answers.map(x => [x.question + (x.key.includes(' @') ? ` (${x.key.split(' @').pop()})` : ''), [x.answer].flat().join(', '), button('Remove', () => send('/apply-forget', {key: x.key}))]), 'No saved answers yet.');
}
async function sendFile(file, more) {
  if (!file) return 'Choose a file first.';
  if (file.size > 5000000) return 'The file is too large. The limit is 5 MB.';
  const content = await new Promise(done => { const r = new FileReader(); r.onload = () => done(r.result.split(',')[1]); r.readAsDataURL(file); });
  return (await post('/apply-resume', {name: '', file: file.name, content, ...more})).error;
}
$('own-add').onclick = async () => {
  const error = await sendFile($('own-file').files[0], {name: $('own-name').value});
  $('own-message').textContent = error || 'Added.';
  if (!error) $('own-name').value = $('own-file').value = '';
  await update();
};
$('job-file').onchange = async () => {
  const error = await sendFile($('job-file').files[0], {job: $('job-file').dataset.job});
  $('not-saved').hidden = !error;
  $('not-saved').textContent = error;
  if (error) $('not-saved').scrollIntoView({block: 'center'});
  await update();
};

const DETAILS = [['first_name', 'First name'], ['last_name', 'Last name'], ['email', 'Email'], ['phone', 'Phone, with country code'], ['street', 'Street and number'], ['city', 'City'], ['state', 'State'], ['zip', 'ZIP code'], ['country', 'Country'],
  ['linkedin', 'LinkedIn link'], ['github', 'GitHub link'], ['website', 'Website'], ['years', 'Years of experience'], ['notice', 'Notice period'], ['current_pay', 'Current pay'], ['expected_pay', 'Expected pay'],
  ['authorized', 'Allowed to work in the US?', true], ['sponsorship', 'Need visa sponsorship, now or later?', true], ['authorization', 'Work authorization, such as H-1B'], ['skills', 'Skills']];
const ENTRIES = {experience: [['title', 'Job title'], ['company', 'Company'], ['from', 'From, such as 03/2021'], ['to', 'To, empty if you work there now'], ['what', 'What you did']],
  education: [['school', 'School'], ['degree', 'Degree'], ['field', 'Field of study'], ['year', 'Year finished']]};
const detailFields = (list, values) => list.map(([key, name, choice]) => {
  const long = ['skills', 'what'].includes(key), field = choice ? el('select', {}, ...['', 'Yes', 'No'].map(v => el('option', {value: v}, v || 'Ask me'))) : el(long ? 'textarea' : 'input');
  field.name = key; field.value = values[key] || '';
  return el('label', {className: long ? 'wide' : ''}, name, field);
});
function addEntry(group, values = {}) {
  const box = el('div', {className: 'entry'}, el('div', {className: 'fields'}, ...detailFields(ENTRIES[group], values)));
  box.append(button('Remove', () => box.remove()));
  $('details-' + group).append(box);
}
function fillDetails(d) {
  $('details-fields').replaceChildren(...detailFields(DETAILS, d));
  for (const group in ENTRIES) for (const values of d[group]?.length ? d[group] : [{}]) addEntry(group, values);
}
for (const group in ENTRIES) $('add-' + group).onclick = () => addEntry(group);
$('details-save').onclick = async () => {
  const values = box => Object.fromEntries([...box.querySelectorAll('input, select, textarea')].map(f => [f.name, f.value]));
  $('details-message').textContent = (await post('/apply-details', {...values($('details-fields')), ...Object.fromEntries(Object.keys(ENTRIES).map(g => [g, [...$('details-' + g).children].map(values)]))})).error || 'Saved.';
  await update();
};

for (const b of $('view').children) b.onclick = () => {
  view = b.value;
  showPage(view === 'applied' ? 'applied' : 'jobs');
  if (view === 'open') $('seen-part').open = true;
  draw();
};
const SAVED = ['title', 'from', 'years', 'exact', 'requires', 'sponsor', 'company', 'area', 'source', 'day'];
const FILTERS = ['search', 'title', 'company', 'area', 'source', 'day'];
// The two ends of the experience bar push each other, so there is always at least one year between them.
$('from').oninput = () => { $('from').value = Math.min($('from').value, MOST - 1); $('years').value = Math.max($('years').value, +$('from').value + 1); draw(); };
$('years').oninput = () => { $('years').value = Math.max($('years').value, 1); $('from').value = Math.min($('from').value, $('years').value - 1); draw(); };
$('from').onchange = $('years').onchange = () => saveSettings();
$('exact').onchange = () => { $('from').value = '0'; draw(); saveSettings(); };
for (const id of [...FILTERS, 'requires', 'sponsor']) $(id).addEventListener('input', () => { draw(); if (id !== 'search') saveSettings(); });
async function change(id, add, remove) {
  const file = id === 'links' ? 'links.txt' : 'jobs.txt';
  const answer = await post('/list', {file, add, remove});
  $(id + '-message').textContent = answer.error || answer.message || `Removed "${remove}".`;
  if (answer.added) $(id + '-text').value = '';
  await update();
}
for (const id of ['links', 'roles']) $(id + '-add').onclick = () => {
  if ($(id + '-text').value.trim()) change(id, $(id + '-text').value, '');
};
for (const id of PANELS) $(id + '-button').onclick = () => {
  showMenu('');
  showPanel($(id).hidden ? id : '');
};
$('clear').onclick = () => { for (const id of FILTERS) $(id).value = ''; $('from').value = '0'; $('years').value = '5'; $('exact').value = ''; $('requires').value = 'no'; $('sponsor').value = 'any'; draw(); saveSettings(); };
update();
setInterval(update, 5000);
</script></body></html>
"""


def show(address):
    """Opens the dashboard in its own window with Edge, or else in the normal browser. "--quiet" opens nothing."""
    if "--quiet" in sys.argv:
        return
    if os.name != "nt" or subprocess.run(f'start "" msedge --app={address}', shell=True, stderr=subprocess.DEVNULL, check=False).returncode:
        webbrowser.open(address)


if __name__ == "__main__":
    address = f"http://127.0.0.1:{PORT}/"
    try:
        server, web = Server(("127.0.0.1", PORT), Handler), Server(("127.0.0.1", WEB_PORT), Handler)
    except OSError:
        show(address)
        raise SystemExit(f"The dashboard is already running at {address}") from None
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
