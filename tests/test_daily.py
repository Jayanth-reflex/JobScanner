"""The things people use every day: pay and dates, copies of a job, lists for Excel, and a page that only loads what changed."""

import csv
import gzip
import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import wait_for

from jobscanner import alerts, applying, jobs, page_data, scanner, scans, storage


def job(link, source="https://a.example/jobs", **more):
    return {
        **dict.fromkeys(scanner.JOB_FIELDS, ""),
        "status": "NEW",
        "company": "Example Inc",
        "job title": "Security Analyst",
        "location": "Dallas, TX",
        "direct link": link,
        "source link": source,
        "date checked": "2026-01-01 10:00",
        **more,
    }


def write(folder, name, *found, fields=scanner.JOB_FIELDS):
    text = io.StringIO()
    writer = csv.DictWriter(text, fields)
    writer.writeheader()
    writer.writerows(found)
    storage.save(folder / name, text.getvalue(), "utf-8-sig")


# ---------- pay ----------


@pytest.mark.parametrize(
    "said, text, pay",
    [
        (["120000", "150000", "YEAR", "USD"], "", "$120,000 - $150,000 a year"),
        (["60", "", "HOUR", "USD"], "", "$60 an hour"),
        (["0", "0", "YEAR", "USD"], "", ""),  # an empty template
        (["from 5", "", "YEAR", "USD"], "", ""),
        (["900000", "", "YEAR", "INR"], "", ""),
        (None, "The salary range is $120,000 - $150,000 per year.", "$120,000 - $150,000 per year"),
        (None, "Pay: $60-$75/hr", "$60-$75/hr"),
        (None, "Base pay $120k to $150k", "$120k to $150k"),
        (None, "Compensation includes a $5,000 to $10,000 bonus.", ""),
        (None, "We manage $20,000 to $900,000 budgets each year.", ""),
        (None, "Annual revenue of $500,000 to $900,000", ""),
        (None, "Salary depends on experience.", ""),
    ],
)
def test_pay_of(said, text, pay):
    assert scanner.pay_of(said, text) == pay


# ---------- Workday ----------


class Workday:
    """Answers like the job list of a Workday site, 20 jobs at a time."""

    def __init__(self, jobs):
        self.jobs, self.asked, self.request = jobs, [], self

    def post(self, url, data, timeout):
        self.asked.append(url)
        assert data["limit"] == 20
        answer = type("Answer", (), {"ok": True, "status": 200})()
        answer.json = lambda: {"total": len(self.jobs), "jobPostings": self.jobs[data["offset"] : data["offset"] + 20]}
        return answer


def test_all_jobs_of_a_workday_site_are_read(monkeypatch):
    monkeypatch.setattr(scanner, "PAGE_GAP", 0)
    jobs = [{"title": f"Analyst {n}", "externalPath": f"/job/Dallas/Analyst_R{n}", "locationsText": "Dallas, TX"} for n in range(45)]
    jobs[1]["locationsText"] = "2 Locations"
    site = Workday(jobs)
    board = scanner.find_board("https://example.wd5.myworkdayjobs.com/en-US/Careers?q=x https://example.wd5.myworkdayjobs.com/en-US/Careers/job/Dallas/A_R1")
    found = scanner.read_board(site, board)
    assert len(found) == 45
    assert found[0] == {"href": "https://example.wd5.myworkdayjobs.com/en-US/Careers/job/Dallas/Analyst_R0", "title": "Analyst 0", "location": "Dallas, TX"}
    assert found[1]["location"] == "", "the job page names the places"
    assert set(site.asked) == {"https://example.wd5.myworkdayjobs.com/wday/cxs/example/Careers/jobs"}


# ---------- the log ----------


def test_the_log_keeps_only_the_last_scans(tmp_path):
    log = tmp_path / "scanner.log"
    log.write_text("".join(f"10:00:00 Scan started\n10:00:01 Last scan: 2026-01-01 10:00:{n:02}\n" for n in range(50)))
    scanner.shorten_log(log)
    kept = log.read_text()
    assert kept.startswith("10:00:00 Scan started\n") and kept.endswith("10:00:49\n")
    assert kept.count("Scan started") == scanner.KEEP_SCANS - 1, "with the one that starts now there are 20"


# ---------- copies of a job ----------


def test_a_job_on_two_sites_is_shown_once(profiles):
    folder = profiles / "folder-bob"
    write(
        folder,
        "jobs.csv",
        job("https://a.example/jobs/11111"),
        job("https://b.example/x/22222", "https://b.example/list", location="Dallas, Texas, US"),
        job("https://b.example/x/33333", "https://b.example/list", location="Austin, TX"),
        job("https://a.example/jobs/44444"),  # the same site lists it twice, so these are two jobs
        job("https://b.example/x/55555", "https://b.example/list", location=""),  # not clear enough
    )
    shown = {j["direct link"]: j["also"] for j in page_data.data("bob")["jobs"]}
    assert shown == {
        "https://a.example/jobs/11111": ["https://b.example/x/22222"],
        "https://b.example/x/33333": [],
        "https://a.example/jobs/44444": [],
        "https://b.example/x/55555": [],
    }


def test_the_copy_of_an_applied_job_says_so(profiles, client):
    folder = profiles / "folder-bob"
    first, copy = job("https://a.example/jobs/11111"), job("https://b.example/x/22222", "https://b.example/list")
    write(folder, "jobs.csv", first, copy)
    bob = client()
    assert bob.login("bob")
    bob.post("/mark", {"link": first["direct link"], "state": "Applied"})
    assert [(j["direct link"], j["twin"]) for j in bob.data()["jobs"]] == [(copy["direct link"], "Applied")]


# ---------- the page ----------


def test_the_page_gets_its_data_small_and_only_after_a_change(profiles, client):
    folder = profiles / "folder-bob"
    write(folder, "jobs.csv", *[job(f"https://a.example/jobs/{n}") for n in range(10000, 10100)])
    bob = client()
    assert bob.login("bob")
    first = bob.ask("GET", "/data", **{"Accept-Encoding": "gzip"})
    assert len(json.loads(gzip.decompress(first.body))["jobs"]) == 100
    assert len(first.body) < len(bob.get("/data").body) / 5
    again = bob.ask("GET", "/data", **{"If-None-Match": first.getheader("ETag")})
    assert (again.status, again.body) == (304, b"")
    bob.post("/dismiss", {"link": "https://a.example/jobs/10000", "on": True})
    assert bob.ask("GET", "/data", **{"If-None-Match": first.getheader("ETag")}).status == 200


def test_the_list_for_excel(profiles, client):
    folder = profiles / "folder-bob"
    write(folder, "jobs.csv", job("https://a.example/jobs/11111", company="=HYPERLINK(1)"), job("https://a.example/jobs/22222"))
    bob = client()
    assert bob.login("bob")
    bob.post("/mark", {"link": "https://a.example/jobs/22222", "state": "Applied"})
    table = list(csv.DictReader(io.StringIO(bob.get("/lists.csv").body.decode("utf-8-sig"))))
    assert [(row["list"], row["company"], row["marked"]) for row in table] == [("Open", "'=HYPERLINK(1)", ""), ("Applied or closed", "Example Inc", "Applied")]


def test_a_list_from_before_the_new_columns_still_works(profiles):
    old = [f for f in scanner.JOB_FIELDS if f not in ("posted", "pay")]
    row = {k: v for k, v in job("https://a.example/jobs/11111").items() if k in old}
    write(profiles / "folder-bob", "jobs.csv", row, fields=old)
    assert len(page_data.data("bob")["jobs"]) == 1
    assert page_data.lists_csv(profiles / "folder-bob")


# ---------- after applying ----------


def test_a_job_can_be_followed_after_applying(profiles, client):
    link = "https://a.example/jobs/11111"
    write(profiles / "folder-bob", "jobs.csv", job(link))
    bob = client()
    assert bob.login("bob")
    step = {"link": link, "state": "Interview", "note": 'Call with Kim, "soon"\nsecond line', "follow_up": "2026-02-01"}
    assert json.loads(bob.post("/track", step).body)["error"], "not applied yet"
    bob.post("/mark", {"link": link, "state": "Applied"})
    assert json.loads(bob.post("/track", step).body) == {"error": ""}
    kept = bob.data()["applied"][0]
    assert (kept["marked"], kept["note"], kept["follow up"]) == ("Interview", step["note"], "2026-02-01")
    assert applying.sent_keys(profiles / "folder-bob"), "it still counts as applied, so it is never applied to again"
    assert bob.data()["jobs"] == []
    for wrong in ({"state": "Closed"}, {"follow_up": "tomorrow"}, {"note": "x" * 2001}, {"note": 5}):
        assert bob.post("/track", {**step, **wrong}).status == 400


# ---------- alerts ----------


@pytest.fixture
def phone(monkeypatch):
    """Takes the messages instead of ntfy."""
    got = []

    class Ntfy(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Ntfy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(alerts, "SERVER", f"http://127.0.0.1:{server.server_port}")
    yield got
    server.shutdown()
    server.server_close()


def test_alerts_are_off_until_the_person_turns_them_on(profiles, client, phone):
    folder = profiles / "folder-bob"
    assert alerts.alert(folder, "1 new job.") == "" and phone == []
    ann, bob = client(), client()
    assert ann.login("ann") and bob.login("bob")
    assert json.loads(ann.post("/alerts?profile=bob", {"on": True}).body)["error"], "not even the owner can do it for somebody"
    assert json.loads(bob.post("/alerts", {"on": True}).body) == {"error": ""}
    topic = bob.data()["apply"]["alerts"]
    assert phone == [{"topic": topic, "title": "Job scanner", "message": "Alerts are on."}] and len(topic) > 30
    assert topic not in ann.get("/data?profile=bob").body.decode()
    bob.post("/alerts", {"on": False})
    alerts.alert(folder, "1 new job.")
    assert len(phone) == 1


def test_an_alert_that_cannot_be_sent_stops_nothing(profiles, client):
    bob = client()
    assert bob.login("bob")
    assert "could not be sent" in json.loads(bob.post("/alerts", {"on": True}).body)["error"]
    assert bob.data()["apply"]["alerts"] == ""


def test_new_jobs_counts_like_the_page(profiles):
    folder = profiles / "folder-bob"
    more = [{"years": "3"}, {"years": "7"}, {"requires": "US citizenship"}, {"status": "SEEN"}, {}]
    write(folder, "jobs.csv", *[job(f"https://a.example/jobs/{n + 10000}", **one) for n, one in enumerate(more)])
    assert jobs.new_jobs(folder) == 2
    storage.change_settings(folder, {"filters": {"from": "5", "years": "20", "requires": "any"}})
    assert jobs.new_jobs(folder) == 3
    copy = job("https://b.example/x/22222", "https://b.example/list")
    write(folder, "jobs.csv", job("https://a.example/jobs/11111"), copy)
    assert jobs.new_jobs(folder) == 1, "a copy on another site is not one more job"
    write(folder, "jobs.csv", *[job(f"https://a.example/jobs/{n + 10000}", **one) for n, one in enumerate(more)])
    storage.change_settings(folder, {"filters": {"from": "0", "years": "3", "exact": "yes", "requires": "no"}})
    assert jobs.new_jobs(folder) == 2


@pytest.mark.parametrize("problem, text", [("", "1 new job."), ("The last scan failed: no browser", "The last scan had a problem.")])
def test_a_scan_sends_an_alert(profiles, phone, run_loop, monkeypatch, problem, text):
    folder = profiles / "folder-bob"
    storage.change_settings(folder, {"alerts": "jobs-test"})

    def scan(folder):
        if not problem:
            write(folder, "jobs.csv", job("https://a.example/jobs/11111"))
        return problem

    monkeypatch.setattr(scans, "run_scan", scan)
    scans.asked.append(folder)
    run_loop(scans, scans.run_scans)
    wait_for(lambda: phone)
    assert phone[0]["message"].startswith(text)


# ---------- pausing and deleting a profile ----------


def test_a_paused_person_is_logged_out_and_nothing_runs(profiles, client):
    ann, bob = client(), client()
    assert ann.login("ann") and bob.login("bob")
    assert json.loads(bob.post("/pause-profile", {"name": "cat", "on": True}).body)["error"] == "Only the owner can do that."
    assert json.loads(ann.post("/pause-profile", {"name": "ann", "on": True}).body)["error"], "the owner stays"
    scans.asked.append(profiles / "folder-bob")
    assert json.loads(ann.post("/pause-profile", {"name": "bob", "on": True}).body) == {"error": ""}
    assert bob.get("/data").status == 403 and not client().login("bob") and scans.asked == []
    worked = []
    storage.for_everyone(worked.append)
    assert profiles / "folder-bob" not in worked and len(worked) == 2
    assert ann.data()["paused"] == ["bob"] and ann.data("?profile=bob")["name"] == "bob"
    ann.post("/pause-profile", {"name": "bob", "on": False})
    assert client().login("bob")


def test_a_profile_is_deleted_only_when_sure_and_after_a_backup(profiles, client):
    folder = profiles / "folder-bob"
    write(folder, "jobs.csv", job("https://a.example/jobs/11111"))
    ann = client()
    assert ann.login("ann")

    def delete(again="bob"):
        return json.loads(ann.post("/delete-profile", {"name": "bob", "again": again}).body)["error"]

    assert delete() == "Pause this profile first."
    ann.post("/pause-profile", {"name": "bob", "on": True})
    assert delete("bo") == "Type the username to confirm." and folder.exists()
    applying.apply_threads.add(folder)
    assert "still running" in delete() and folder.exists()
    applying.apply_threads.clear()
    assert delete() == "" and not folder.exists()
    assert list(storage.users()) == ["ann", "cat"] and not client().login("bob")
    with zipfile.ZipFile(next((profiles.parent / "backups").glob("*.zip"))) as copy:
        assert "folder-bob/jobs.csv" in copy.namelist()
