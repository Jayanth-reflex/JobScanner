"""The job lists of a person: links, roles, and which jobs are open, selected, applied or dismissed."""

import csv
import hashlib
import io
import re
from datetime import datetime

from jobscanner.scanner import JOB_FIELDS, STATE_CODE, STATES, US_PATTERN, job_keys, link_key, squash, words
from jobscanner.storage import applications, change_application, lines, rows, save, save_lock, settings

APPLIED = ("Applied", "Interview", "Offer", "Rejected")  # Closed is not in here, because nothing was sent
MOST_YEARS = 20  # the right end of the experience bar, which means no limit
MARKED_FIELDS = JOB_FIELDS + ["marked", "date marked", "note", "follow up"]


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


def area(place):
    """The state a location is in, for the location filter."""
    if re.search("remote", place, re.I):
        return "Remote"
    codes = re.findall(STATE_CODE, place)
    names = re.findall(r"\b(%s)\b" % "|".join(STATES.values()), place, re.I)
    known = {name.lower(): name for name in STATES.values()}
    return STATES[codes[-1]] if codes else known[names[-1].lower()] if names else "State not shown"


def keys_in(file):
    return set().union(*(job_keys(row) for row in rows(file)))


def open_jobs(folder, name="jobs.csv"):
    """The jobs in this file that are not marked as Applied, Closed or Not interested."""
    marked = keys_in(folder / "applied.csv") | keys_in(folder / "not_interested.csv")
    return [job for job in rows(folder / name) if not job_keys(job) & marked]


def write_marked(file, jobs):
    text = io.StringIO()
    writer = csv.DictWriter(text, MARKED_FIELDS)
    writer.writeheader()
    writer.writerows(jobs)
    save(file, text.getvalue(), "utf-8-sig")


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
        write_marked(folder / name, saved)
        return True


def track(folder, link, state, note, follow_up):
    """Saves what happened after applying. Returns whether the job is in the list of applied jobs."""
    with save_lock:
        saved = rows(folder / "applied.csv")
        job = next((row for row in saved if row["direct link"] == link and row["marked"] in APPLIED), None)
        if job:
            job.update({"marked": state, "note": note, "follow up": follow_up})
            write_marked(folder / "applied.csv", saved)
        return bool(job)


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
    for j in sorted(jobs, key=lambda j: not j.get("selected")):
        same = same_job(j)
        first = same and shown.get(same)
        if first and first["source link"] != j["source link"] and not j.get("selected"):
            first["also"].append(j["direct link"])
            continue
        twin = marked.get(same) if same else None
        j = {**j, "also": [], "twin": twin["marked"] if twin and twin["source link"] != j["source link"] else ""}
        shown[same or j["direct link"]] = shown.get(same or j["direct link"], j)
        yield j


def new_jobs(folder):
    """How many jobs the last scan found that are new and fit the filters of the person, like the page counts them."""
    chosen = {"from": "0", "years": "5", "exact": "", "requires": "no", "sponsor": "any", **settings(folder)["filters"]}
    least, under = int(chosen["from"]), int(chosen["years"])

    def fits(job):
        years = int(job["years"] or -1)
        if chosen["exact"]:
            right = years == under or years > under == MOST_YEARS
        else:
            right = years >= least and (years < under or under == MOST_YEARS)
        return (
            (right or years < 0)
            and (chosen["requires"] == "any" or not job["requires"])
            and (chosen["sponsor"] == "any" or job["sponsorship"] == chosen["sponsor"])
        )

    return sum(job["status"] == "NEW" and fits(job) for job in one_of_each(folder, open_jobs(folder)))


def job_id(job):
    return hashlib.sha256(link_key(job["direct link"]).encode()).hexdigest()[:16]


def find_job(folder, job):
    return next((row for row in rows(folder / "selected.csv") + rows(folder / "applied.csv") if job_id(row) == job), None)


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
