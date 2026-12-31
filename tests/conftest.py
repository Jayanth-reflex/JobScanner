"""Shared tools. Every test gets its own temporary profiles folder, made-up people, and web pages that exist only on this computer."""

import contextlib
import http.client
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

import pytest
from playwright.sync_api import sync_playwright

PROJECT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT))

from jobscanner import accounts, alerts, applying, job_resumes, scanner, scans, server, storage  # noqa: E402
from jobscanner import apply as apply_module  # noqa: E402

PASSWORDS = {"ann": "ann-password-1", "bob": "bob-password-1", "cat": "cat-password-1"}  # ann is the owner
MEMORY = (
    storage.cache,
    accounts.sessions,
    accounts.wrong,
    accounts.waiting,
    storage.reported,
    scans.stopped,
    scans.asked,
    job_resumes.problems,
    applying.now_applying,
    applying.live,
    applying.watching,
    applying.stopped,
    applying.apply_threads,
    applying.last_applied,
)


@pytest.fixture(scope="session")
def people():
    """The content of users.json. Made once, because each hash takes a moment."""
    made = {}
    for i, (name, password) in enumerate(PASSWORDS.items()):
        salt = f"{i + 1:02}" * 16
        made[name] = {"name": name, "folder": f"folder-{name}", "owner": name == "ann", "salt": salt, "password": accounts.hashed(password, salt)}
    return made


@pytest.fixture(autouse=True)
def profiles(tmp_path, monkeypatch, people):
    """Points the dashboard at a temporary folder, so that no test can reach the real profiles."""
    folder = tmp_path / "profiles"
    folder.mkdir()
    monkeypatch.setattr(storage, "PROFILES", folder)
    monkeypatch.setattr(storage, "USERS", folder / "users.json")
    monkeypatch.setattr(scanner, "HERE", tmp_path)
    monkeypatch.setattr(alerts, "SERVER", "http://127.0.0.1:9")  # no test sends a real alert
    for kept in MEMORY:
        kept.clear()
    for person in people.values():
        (folder / person["folder"]).mkdir()
    storage.save(storage.USERS, json.dumps(people))
    return folder


class Client:
    """A browser without a page: sends requests to the dashboard and keeps the login cookie."""

    def __init__(self, port):
        self.port, self.cookie = port, ""
        self.home = f"http://127.0.0.1:{port}"

    def ask(self, method, path, body=None, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        headers = {"Origin": self.home, "Cookie": self.cookie, **headers}
        connection.request(method, path, body, {k: v for k, v in headers.items() if v is not None})
        answer = connection.getresponse()
        answer.body = answer.read()
        connection.close()
        return answer

    def get(self, path):
        return self.ask("GET", path)

    def post(self, path, body, **headers):
        return self.ask("POST", path, json.dumps(body), **headers)

    def login(self, name, password=None):
        """Returns whether the login worked."""
        answer = self.ask("POST", "/login", urlencode({"username": name, "password": password or PASSWORDS[name]}))
        if answer.status == 303:
            self.cookie = answer.getheader("Set-Cookie").split(";")[0]
        return answer.status == 303

    def data(self, query=""):
        return json.loads(self.get("/data" + query).body)


@pytest.fixture
def ports(monkeypatch):
    """Runs the dashboard on two free ports: the one for this PC, and the one for the web link."""
    servers = [server.Server(("127.0.0.1", 0), server.Handler) for _ in range(2)]
    pc, web = (one.server_port for one in servers)
    monkeypatch.setattr(server, "PORT", pc)
    monkeypatch.setattr(server, "WEB_PORT", web)
    for one in servers:
        threading.Thread(target=one.serve_forever, daemon=True).start()
    yield pc, web
    for one in servers:
        one.shutdown()
        one.server_close()


@pytest.fixture
def client(ports):
    return lambda port=None: Client(port or ports[0])


# ---------- made-up job sites ----------

TITLE = "Security Analyst"
FIELDS = """<label>First name *<input name=first required></label><label>Last name *<input name=last required></label>
<label>Email *<input type=email name=email required></label><label>Resume *<input type=file name=resume></label>"""


def job(body):
    return f"<!doctype html><title>{TITLE}</title><h1>{TITLE}</h1><p>Responsibilities, requirements and skills.</p>{body}"


def form(extra="", button="Submit application"):
    # Each click on the button is counted, also when nothing is sent.
    return job(f"""<form method=post enctype=multipart/form-data action=/sent>{FIELDS}{extra}
        <button onclick="navigator.sendBeacon('/clicked')">{button}</button></form>""")


PAGES = {
    "plain": form(),
    "continue": form(button="Continue"),  # one page, and the button sends it although it does not say so
    "last-step": form("<p>Step 2 of 2</p>", button="Continue"),
    "pages": job(f"""<form method=post enctype=multipart/form-data action=/sent>
        <div id=one>{FIELDS}</div><div id=two hidden><label>City<input name=city></label></div>
        <button type=button id=next onclick="one.hidden=true;two.hidden=false;next.hidden=true;send.hidden=false">Continue</button>
        <button id=send hidden onclick="navigator.sendBeacon('/clicked')">Submit</button></form>"""),  # here "Continue" only opens the next page
    "steps": job(f"""<p>Step <b id=n>1</b> of 2</p><form method=post enctype=multipart/form-data action=/sent>
        <div id=one>{FIELDS}</div><div id=two hidden><label>City<input name=city></label></div>
        <button type=button id=next onclick="one.hidden=true;two.hidden=false;n.textContent=2;next.hidden=true;send.hidden=false">Next</button>
        <button id=send hidden onclick="navigator.sendBeacon('/clicked')">Submit</button></form>"""),
    "next": form(button="Next"),  # one page, and the button sends it although it does not say so
    "save": form(button="Save and continue"),
    "intro": job(f"""<p>Thank you for applying to Example Inc.</p><p>Step <b id=n>1</b> of 2</p><form method=post enctype=multipart/form-data action=/sent>
        <div id=one>{FIELDS}</div><div id=two hidden><label>City<input name=city></label></div>
        <button type=button id=next onclick="one.hidden=true;two.hidden=false;n.textContent=2;next.hidden=true;send.hidden=false">Next</button>
        <button id=send hidden onclick="navigator.sendBeacon('/clicked')">Submit</button></form>"""),  # thanks before anything was sent
    "late-thanks": job(f"""<p id=t hidden>Thank you for applying. One more page.</p><form method=post enctype=multipart/form-data action=/sent>
        <div id=one>{FIELDS}</div><div id=two hidden><label>Visa type *<input name=visa required></label></div>
        <button type=button id=next onclick="t.hidden=false;one.hidden=true;two.hidden=false;next.hidden=true;send.hidden=false">Next</button>
        <button id=send hidden onclick="navigator.sendBeacon('/clicked')">Submit</button></form>"""),
    "refused": job(f"""<form onsubmit="event.preventDefault();fetch('/analytics/collect',{{method:'POST',body:'click'}});e.setAttribute('aria-invalid','true')">
        {FIELDS.replace("name=email", "name=email id=e")}<button onclick="navigator.sendBeacon('/clicked')">Submit application</button></form>"""),
    "maybe-sent": job(f"""<form onsubmit="event.preventDefault();fetch('/track',{{method:'POST',body:e.value}});e.setAttribute('aria-invalid','true')">
        {FIELDS.replace("name=email", "name=email id=e")}<button>Submit application</button></form>"""),  # what was typed went out
    "captcha": form("<iframe title=reCAPTCHA src='/recaptcha/api2/anchor?size=normal' width=304 height=78></iframe>"),
    "login": job("<a href=/login-page>Apply now</a>"),
    "question": form("<label>Why do you want this job? *<textarea name=why required></textarea></label>"),
}


class FakeSite(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), FakePages)
        self.opened, self.clicks, self.sent = [], 0, []

    def link(self, name, host="127.0.0.1"):
        return f"http://{host}:{self.server_port}/jobs/{name}"


class FakePages(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.opened.append(self.path)
        name = self.path.partition("?")[0].split("/")
        if name[1] == "login-page":
            self.answer(
                "<title>Sign in</title><form><label>Email<input name=email></label><label>Password<input type=password></label><button>Sign in</button></form>"
            )
        else:
            self.answer(PAGES.get(name[2], "") if name[1] == "jobs" else "a frame")

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode("latin1")
        if self.path == "/clicked":
            self.server.clicks += 1
        elif self.path == "/analytics/collect":
            pass
        else:
            self.server.sent.append(body)
        self.answer("<h1>Thank you for applying!</h1>")

    def answer(self, page):
        content = page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        pass


@pytest.fixture
def site():
    server = FakeSite()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


# ---------- applying ----------


class Applicant:
    """Bob, with details and a resume, who applies through the dashboard like on the page."""

    def __init__(self, client, folder, site):
        self.client, self.folder, self.site = client, folder, site

    def select(self, *links):
        rows = [{**dict.fromkeys(scanner.JOB_FIELDS, ""), "status": "NEW", "company": "Example Inc", "job title": TITLE, "direct link": link} for link in links]
        scanner.HERE = self.folder
        scanner.write_csv("jobs.csv", scanner.JOB_FIELDS, rows)
        storage.cache.clear()  # the dashboard waits a second before it reads a changed file again
        for link in links:
            assert json.loads(self.client.post("/select", {"link": link, "on": True}).body) == {"error": ""}

    def queue(self, link):
        """Clicks Apply for this job. Returns the error message of the dashboard, or an empty text."""
        apply_data = self.client.data()["apply"]
        job = {"link": link, "resume": apply_data["resumes"][0]["id"]}
        return json.loads(self.client.post("/apply-start", {"jobs": [job], "test": apply_data["test"]}).body)["error"]

    def start(self, link):
        """Clicks Apply and waits until the queue is empty."""
        assert self.queue(link) == ""
        applying.apply_queue(self.folder)

    def test_mode(self, on):
        assert json.loads(self.client.post("/apply-test", {"on": on}).body) == {"error": ""}

    def result(self, link):
        return next(a for a in self.client.data()["apply"]["jobs"] if a["link"] == link)


@pytest.fixture
def applicant(client, profiles, site, monkeypatch):
    # Only here: the made-up job site has no encryption and runs on this computer, which apply.py refuses otherwise.
    monkeypatch.setattr(apply_module, "UNSAFE", "none")
    monkeypatch.setattr(apply_module, "is_private", lambda url: False)
    monkeypatch.setattr(applying, "launch", launch_offline)
    monkeypatch.setattr(applying, "APPLY_PAUSE", 0)
    bob = client()
    assert bob.login("bob")
    details = {
        **dict.fromkeys(applying.TEXT_DETAILS, ""),
        "first_name": "Test",
        "last_name": "Person",
        "email": "test@example.com",
        "experience": [],
        "education": [],
    }
    assert json.loads(bob.post("/apply-details", details).body) == {"error": ""}
    resume = {"name": "Mine", "file": "resume.pdf", "content": "JVBERi0xLjQ="}  # "%PDF-1.4"
    assert json.loads(bob.post("/apply-resume", resume).body) == {"error": ""}
    return Applicant(bob, profiles / "folder-bob", site)


def launch_offline(playwright):
    """A browser that can only open 127.0.0.1, so no test can reach a real job site."""
    return playwright.chromium.launch(args=["--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"])


# ---------- private addresses ----------


@pytest.fixture
def private_name():
    """A normal looking name that leads to this computer."""
    for name in ("localtest.me", socket.gethostname()):
        try:
            if socket.gethostbyname(name) == "127.0.0.1":
                return name
        except OSError:
            pass
    pytest.skip("no name here resolves to 127.0.0.1, not even localtest.me")


@pytest.fixture
def scanner_page():
    """A page in the same browser that the scanner uses."""
    with sync_playwright() as playwright:
        browser = scanner.launch(playwright)
        yield browser.new_page()
        browser.close()


class Clock:
    """Stands in for the time module of the dashboard, and can be moved forward."""

    ahead = 0

    def time(self):
        return time.time() + self.ahead

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(accounts, "time", clock)
    return clock


# ---------- background loops ----------


def wait_for(what, seconds=10):
    end = time.time() + seconds
    while not what() and time.time() < end:
        time.sleep(0.05)
    assert what()


@pytest.fixture
def run_loop(monkeypatch):
    """Runs an endless loop of the dashboard, and ends it with the test, so that it never works on the profiles of the next test."""
    over, threads = threading.Event(), []

    class Time:
        time = staticmethod(time.time)

        @staticmethod
        def sleep(seconds):
            if over.wait(min(seconds, 0.2)):
                raise SystemExit

    def run(module, loop):
        monkeypatch.setattr(module, "time", Time)

        def until_over():
            with contextlib.suppress(SystemExit):
                loop()

        threads.append(threading.Thread(target=until_over, daemon=True))
        threads[-1].start()

    yield run
    over.set()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()
