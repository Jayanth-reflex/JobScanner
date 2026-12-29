"""Job descriptions, and the resumes made with the converter page."""

import json
import os
import shutil
import threading
import time
from datetime import datetime

from jobscanner import storage
from jobscanner.jobs import job_id, open_jobs
from jobscanner.resumes import convert, read_description
from jobscanner.storage import WEB, cache, read, rows, save, settings, users

problems = {}  # (folder, job id) -> why the job description could not be read
working = None  # (folder, job id) of the description that is read now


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
        name, word, pdf = convert(WEB / "resume-to-word.html", text, look)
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
            folder = storage.PROFILES / person["folder"]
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
