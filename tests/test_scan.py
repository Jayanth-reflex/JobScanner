"""A whole scan of a made-up career site that exists only on this computer."""

import csv
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import launch_offline
from playwright.sync_api import Error

from jobscanner import scanner

TEXT = "<p>Responsibilities: monitor. Requirements: 3+ years of experience. Skills: SIEM.</p>" + "<p>We work on interesting things with a kind team.</p>" * 12
DATA = """<script type="application/ld+json">{"@type": "JobPosting", "title": "x", "datePosted": "2026-1-5T10:00",
"baseSalary": {"currency": "USD", "value": {"minValue": 100000, "maxValue": 120000, "unitText": "YEAR"}}}</script>"""
TITLES = {"100001": "Security Analyst", "100002": "Senior Security Analyst", "100003": "Chef", "100004": "Security Analyst II"}
LISTS = {"/careers": ["100001", "100003"], "/careers?page=2": ["100002", "100004"], "/small": ["100001", "100002"]}


class CareerPages(BaseHTTPRequestHandler):
    def do_GET(self):
        job = self.path.rpartition("/")[2]
        code = 200
        if self.path in LISTS:
            items = "".join(f"<li><a href=/jobs/{n}>{TITLES[n]}</a> <span class=location>Dallas, TX</span></li>" for n in LISTS[self.path])
            pager = "" if self.path == "/small" else "<div class=pagination><a href='/careers?page=2'>2</a></div>"
            page = f"<title>Careers</title><ul>{items}</ul>{pager}"
        elif job in self.server.closed:
            code, page = 404, "gone"
        else:
            page = f"<title>{TITLES.get(job, '')}</title><h1>{TITLES.get(job, '')}</h1>{DATA}{TEXT}<button>Apply now</button>"
        content = page.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        pass


@pytest.fixture
def career_site(tmp_path, monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), CareerPages)
    server.closed = set()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    (tmp_path / "jobs.txt").write_text("security analyst\n")
    (tmp_path / "links.txt").write_text(f"http://127.0.0.1:{server.server_port}/careers\n")
    monkeypatch.setattr(scanner, "is_private", lambda url: False)
    monkeypatch.setattr(scanner, "launch", launch_offline)
    monkeypatch.setattr(scanner, "CHECK_GAP", 0)
    monkeypatch.setattr(scanner, "PAGE_GAP", 0)
    yield server
    server.shutdown()
    server.server_close()


def saved(folder, name="jobs.csv"):
    with open(folder / name, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def test_a_scan_reads_all_pages_and_drops_closed_jobs(career_site, tmp_path):
    scanner.scan("US")
    assert {(j["job title"], j["status"], j["years"]) for j in saved(tmp_path)} == {
        ("Security Analyst", "NEW", "3"),
        ("Senior Security Analyst", "NEW", "3"),
        ("Security Analyst II", "NEW", "3"),
    }
    assert {(j["posted"], j["pay"]) for j in saved(tmp_path)} == {("2026-01-05", "$100,000 - $120,000 a year")}
    career_site.closed.add("100002")
    scanner.scan("US")
    assert {(j["job title"], j["status"]) for j in saved(tmp_path)} == {("Security Analyst", "SEEN"), ("Security Analyst II", "SEEN")}


def test_a_scan_whose_browser_does_not_start_keeps_the_jobs(career_site, tmp_path, monkeypatch):
    (tmp_path / "links.txt").write_text(f"http://127.0.0.1:{career_site.server_port}/small\n")
    scanner.scan("US")
    before = {j["direct link"] for j in saved(tmp_path)}

    def broken(playwright):
        raise Error("Executable doesn't exist")

    monkeypatch.setattr(scanner, "launch", broken)
    with pytest.raises(RuntimeError, match="Executable"):  # the dashboard shows it
        scanner.scan("US")
    assert {j["direct link"] for j in saved(tmp_path)} == before != set()
    assert "Executable" in saved(tmp_path, "failed.csv")[0]["reason"]
