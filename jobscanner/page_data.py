"""What the dashboard page shows, as one answer for each profile."""

import csv
import io
import re
from datetime import datetime

from jobscanner import scans, storage
from jobscanner.apply import REASONS
from jobscanner.applying import now_applying, resume_choices, sent_keys
from jobscanner.job_resumes import made_text, resume_state
from jobscanner.jobs import area, job_id, keys_in, open_jobs
from jobscanner.scanner import JOB_FIELDS, US_PATTERN, job_keys, squash, words
from jobscanner.scans import CLOCK, LOCATION, asked, missing, next_scan
from jobscanner.storage import applications, apply_settings, lines, load, read, rows, settings, users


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


def same_job(j):
    """What a job has in common with its copy on another site, or nothing when the page does not say enough."""
    if not j["company"] or area(j["location"]) == "State not shown":
        return None
    city = re.sub(US_PATTERN, " ", j["location"])
    return squash(j["company"]), tuple(sorted(words(j["job title"]))), area(j["location"]), tuple(sorted(words(city)))


def one_of_each(folder, jobs):
    """A job that stands on two sites is shown once, with a link to its copy. The selected one comes first."""
    marked = {same_job(row): row for name in ("applied.csv", "not_interested.csv") for row in rows(folder / name)}
    shown = {}
    for j in sorted(jobs, key=lambda j: not j["selected"]):
        same = same_job(j)
        first = same and shown.get(same)
        if first and first["source link"] != j["source link"] and not j["selected"]:
            first["also"].append(j["direct link"])
            continue
        twin = marked.get(same) if same else None
        j = {**j, "also": [], "twin": twin["marked"] if twin and twin["source link"] != j["source link"] else ""}
        shown[same or j["direct link"]] = shown.get(same or j["direct link"], j)
        yield j


def lists_csv(folder):
    """All jobs of a person as one table, for Excel."""
    text = io.StringIO()
    writer = csv.DictWriter(text, ["list", *JOB_FIELDS, "marked", "date marked"], extrasaction="ignore")
    writer.writeheader()
    for name, found in (
        ("Open", open_jobs(folder)),
        ("Selected", open_jobs(folder, "selected.csv")),
        ("Applied or closed", rows(folder / "applied.csv")),
        ("Not interested", rows(folder / "not_interested.csv")),
    ):
        for row in found:  # Excel would run a text that starts like a formula
            writer.writerow({"list": name, **{key: "'" + value if value and value[0] in "=+-@\t\r" else value for key, value in row.items() if key}})
    return text.getvalue().encode("utf-8-sig")


def data(name):
    person = users()[name]
    folder = storage.PROFILES / person["folder"]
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
        "jobs": list(
            one_of_each(folder, [{**j, "id": job_id(j), "area": area(j["location"]), "selected": bool(job_keys(j) & selected)} for j in open_jobs(folder)])
        ),
        "selected": [{**j, "selected": True, "resume": resume_state(folder, j)} for j in open_jobs(folder, "selected.csv")],
        "applied": [{**j, "area": area(j["location"]), "resume": resume_state(folder, j)} for j in rows(folder / "applied.csv")],
        "dismissed": [{**j, "id": job_id(j), "area": area(j["location"])} for j in rows(folder / "not_interested.csv")],
        "failed": rows(folder / "failed.csv"),
        "titles": [t for t in lines(folder / "jobs.txt") if not t.startswith("-")],
        "sources": lines(folder / "links.txt"),
        "roles": lines(folder / "jobs.txt"),
        "state": "scanning" if scans.scanning == folder else "queued" if waiting else "waiting" if following else "stopped",
        "activity": log[-1][9:].strip() if log else "",
        "missing": missing(folder),
        "problem": s["problem"],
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
