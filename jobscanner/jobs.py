"""The job lists of a person: links, roles, and which jobs are open, selected, applied or dismissed."""

import csv
import hashlib
import io
import re
from datetime import datetime

from jobscanner.scanner import JOB_FIELDS, STATE_CODE, STATES, job_keys, link_key, words
from jobscanner.storage import applications, change_application, lines, rows, save, save_lock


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
