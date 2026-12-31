"""The queue of auto-apply.

Everything here is in the folder "apply" of a profile, and only that person can see it:
details.json, answers.json, settings.json (test mode, resumes), applications.json, the resumes, and a folder for each job.
"""

import base64
import re
import secrets
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

from jobscanner.alerts import alert
from jobscanner.apply import NEEDS_YOU, Halt, apply, detail
from jobscanner.job_resumes import keep_sent, made, made_text
from jobscanner.jobs import APPLIED, job_id, mark, open_jobs
from jobscanner.scanner import job_keys, launch
from jobscanner.storage import applications, apply_settings, change_application, for_everyone, load, report, rows, save_lock, store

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
    done += [row for row in rows(folder / "applied.csv") if row["marked"] in APPLIED]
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
    """Saves how the application ended. Returns the status."""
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
    return status


def apply_queue(folder):
    """Applies to the queued jobs of one person, one after the other."""
    needs = 0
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
            needs += finish(folder, job, done) in ("Waiting for answer", "Needs you", "Unconfirmed")
            stopped.discard(folder)
            go_on(folder)  # an answer given in the meantime
            last_applied[folder] = time.time()
        if needs:
            alert(folder, "1 application needs you." if needs == 1 else f"{needs} applications need you.")
    except Exception as error:  # look_for_jobs sorts out the job that was being filled
        report(f"Applying, {folder.name}", error)
    finally:
        stopped.discard(folder)  # so an old Stop cannot reach the next job
        now_applying.pop(folder, None)
        apply_threads.discard(folder)


def settle(folder, states, why):
    """Ends jobs that nobody works on any more. If the form was perhaps sent, the job is never tried again."""
    for job, a in applications(folder)["jobs"].items():
        if a["status"] in states:
            change_application(
                folder,
                job,
                status="Unconfirmed" if a["clicked"] else "Failed",
                reason="Unknown",
                detail=why + (" while the form was being sent." if a["clicked"] else " before this job was finished. Nothing was submitted."),
            )


def settle_after_restart(folder):
    settle(folder, ("Queued", "Filling"), "The dashboard program was restarted")


def look_for_jobs(folder):
    """Starts a thread for a person with queued jobs."""
    if folder not in apply_threads:
        settle(folder, ("Filling",), "The result could not be saved, or the program had a problem,")
        if any(a["status"] == "Queued" for a in applications(folder)["jobs"].values()):
            apply_threads.add(folder)
            threading.Thread(target=apply_queue, args=(folder,), daemon=True).start()
    try:
        drop_old_pictures(folder, time.time() - 86400)
    except OSError:  # OneDrive holds the file for a moment, so the next round tries again
        pass


def run_applications():
    """After a restart nothing goes on by itself."""
    work = settle_after_restart
    while True:
        try:
            for_everyone(work)
            work = look_for_jobs
        except Exception as error:  # users.json is damaged
            report("Applying", error)
        time.sleep(1)
