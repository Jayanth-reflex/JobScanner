"""The web server of the dashboard: who may ask for what, and the answers."""

import base64
import gzip
import hashlib
import json
import os
import re
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote

from playwright.sync_api import Error as PlaywrightError

from jobscanner import job_resumes, scans, storage
from jobscanner.accounts import (
    THIS_PC,
    add_profile,
    another_person,
    change_password,
    delete_profile,
    first_welcome,
    log_in,
    pause_profile,
    sessions,
    start_session,
    who,
)
from jobscanner.alerts import turn_alerts
from jobscanner.applying import (
    FILE_START,
    LIST_DETAILS,
    TEXT_DETAILS,
    apply_threads,
    drop_picture,
    drop_upload,
    go_on,
    live,
    now_applying,
    resume_choices,
    start_applying,
    stop_applying,
    watching,
)
from jobscanner.backup import back_up
from jobscanner.job_resumes import convert_resume, description_file, keep_sent, made, made_text, problems, resume_of
from jobscanner.jobs import APPLIED, change_list, dismiss, find_job, job_id, mark, open_jobs, track
from jobscanner.page_data import apply_data, data, lists_csv
from jobscanner.scans import HOURS, asked, missing, stop_scan
from jobscanner.storage import WEB, Damaged, applications, apply_settings, change_application, change_settings, load, log, read, report, save_lock, store, users

PORT = 8765  # for this PC
WEB_PORT = 8766  # only the web link leads here


class Handler(BaseHTTPRequestHandler):
    timeout = 30
    server_version, sys_version = "Job scanner", ""  # not which Python this is

    def start(self):
        """Works out who asks. The login cookie decides whose data is used. Only the owner can ask for another profile."""
        self.host = self.headers.get("Host", "")
        self.on_this_pc = self.server.server_port == PORT
        # Tailscale writes here who asks over the web link, and replaces what a visitor puts there.
        self.address = THIS_PC if self.on_this_pc else self.headers.get("X-Forwarded-For", "").rpartition(",")[2].strip()
        cookies = dict(c.split("=", 1) for c in self.headers.get("Cookie", "").split("; ") if "=" in c)
        self.token = cookies.get("login", "")
        self.user = who(self.token)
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
        seen = users().values() if me["owner"] else []
        return {"me": me["name"], "people": [p["name"] for p in seen], "paused": [p["name"] for p in seen if p.get("paused")]}

    def do_GET(self):
        self.guarded(self.get)

    def do_POST(self):
        self.guarded(self.post)

    def guarded(self, work):
        """A damaged file is shown on the page, instead of an answer that never comes."""
        try:
            work()
        except Damaged as error:
            report("Page", error)
            self.reply(json.dumps({"added": 0, "error": str(error)}), "application/json", status=500)

    def get(self):
        if not self.start():
            self.send_error(403)
        elif self.path == "/":
            self.reply(PAGE.replace("THEME", THEME, 1).replace("COLORS", COLORS, 1)) if self.user else self.login_page()
        elif self.path == "/data":
            self.reply_data(
                json.dumps(
                    {
                        **data(self.profile),
                        **self.people(),
                        "apply": apply_data(storage.PROFILES / users()[self.profile]["folder"]) if self.profile == self.user else None,
                    }
                )
            ) if self.user else self.send_error(403)
        elif self.path == "/resume-to-word.html":
            self.reply(
                read(WEB / "resume-to-word.html").replace("</body>", IN_JOB.replace("COLORS", COLORS) + "</body>"), frame="SAMEORIGIN"
            ) if self.user else self.send_error(403)
        elif self.path in ("/resume", "/made.docx", "/made.pdf"):
            self.send_resume() if self.user else self.send_error(403)
        elif self.path == "/lists.csv":
            self.reply(lists_csv(storage.PROFILES / users()[self.profile]["folder"]), "text/csv", "job-scanner.csv") if self.user else self.send_error(403)
        elif self.path == "/live" and self.user and self.profile == self.user:
            folder = storage.PROFILES / users()[self.user]["folder"]
            watching[folder] = time.time()
            self.reply(json.dumps({"title": "", "picture": "", **live.get(folder, {}), "now": now_applying.get(folder, "")}), "application/json")
        elif self.path in ("/apply-file", "/own-resume"):
            self.send_apply_file() if self.user and self.profile == self.user else self.send_error(403)
        else:
            self.send_error(404)

    def send_apply_file(self):
        """A screenshot or resume kept with an application, or one of the person's own resumes."""
        folder = storage.PROFILES / users()[self.profile]["folder"]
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
        folder = storage.PROFILES / users()[self.profile]["folder"]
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

    def post(self):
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
            error = log_in(name, form.get("password", ""), self.address)
            if error:
                return self.login_page(error)
            return self.go_home(start_session(name.lower()))
        if not self.user:
            return self.send_error(403)
        if self.path == "/logout":
            sessions.pop(self.token, None)
            return self.go_home("")
        folder = storage.PROFILES / users()[self.profile]["folder"]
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
        if self.path == "/track":
            state, note, follow_up = ask["state"], ask["note"], ask["follow_up"]
            if state not in APPLIED or not isinstance(note, str) or len(note) > 2000 or not re.fullmatch(r"(\d{4}-\d\d-\d\d)?", follow_up):
                raise ValueError
            return {"error": "" if track(folder, ask["link"], state, note.strip(), follow_up) else "This job is no longer in the list."}
        if self.path == "/alerts":
            if not isinstance(ask["on"], bool):
                raise ValueError
            return {"error": turn_alerts(folder, ask["on"]) if self.profile == self.user else "Only this person can do that."}
        if self.path == "/select":
            return {"error": "" if mark(folder, ask["link"], "Selected" if ask["on"] else "", "selected.csv") else "This job is no longer in the list."}
        if self.path == "/welcome":
            return {"show": first_welcome(folder) if self.profile == self.user else []}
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
            if self.profile != self.user:  # the owner must not delete a file that this person uploaded
                return {"error": ""}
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
            return {"error": change_password(self.user, ask["old"], ask["new"], self.token, self.address) or ""}
        if self.path == "/add-profile":
            return {
                "error": (add_profile(ask["name"].strip(), ask["password"]) or "")
                if users()[self.user]["owner"] and self.profile == self.user
                else "Only the owner can do that."
            }
        if self.path in ("/pause-profile", "/delete-profile"):
            if not users()[self.user]["owner"] or self.profile != self.user:
                return {"error": "Only the owner can do that."}
            return {"error": self.change_person(ask)}
        if self.path == "/scan":
            with save_lock:
                if missing(folder):
                    return {"error": "First add " + ", ".join(missing(folder)) + "."}
                if folder not in asked and scans.scanning != folder:
                    asked.append(folder)
            return {"error": ""}
        if self.path == "/stop-scan":
            stop_scan(folder)
            return {"error": ""}
        raise ValueError

    def change_person(self, ask):
        """Pauses or deletes a profile. Returns an error message, or an empty text."""
        person = another_person(ask["name"])
        if not person:
            return "This profile does not exist, or it is an owner."
        folder = storage.PROFILES / person["folder"]
        if self.path == "/pause-profile":
            if not isinstance(ask["on"], bool):
                raise ValueError
            pause_profile(ask["name"], ask["on"])
            if ask["on"]:
                stop_scan(folder)
                stop_applying(folder)
            return ""
        if not person.get("paused"):
            return "Pause this profile first."
        if ask["again"].strip().lower() != ask["name"].lower():
            return "Type the username to confirm."
        if folder == scans.scanning or folder in apply_threads or job_resumes.working and job_resumes.working[0] == folder:
            return "Something is still running for this profile. Try again in a minute."
        back_up(again=True)
        return delete_profile(ask["name"])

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

    def reply_data(self, text):
        """The page asks every 5 seconds, so it only gets the data again when something changed."""
        tag = f'"{hashlib.sha256(text.encode()).hexdigest()[:32]}"'
        if self.headers.get("If-None-Match") != tag:
            return self.reply(text, "application/json", tag=tag)
        self.send_response(304)
        self.send_header("ETag", tag)
        self.end_headers()

    def reply(self, body, kind="text/html", file="", frame="DENY", status=200, tag=""):
        body = body if file else body.encode("utf-8")
        small = not file and len(body) > 1000 and "gzip" in self.headers.get("Accept-Encoding", "")
        body = gzip.compress(body, 5) if small else body
        self.send_response(status)
        if small:
            self.send_header("Content-Encoding", "gzip")
        if tag:
            self.send_header("ETag", tag)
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
IN_JOB = (WEB / "in-job.html").read_text(encoding="utf-8")


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"  # on Windows this would let two dashboards share the port

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), ConnectionError | TimeoutError):  # the person closed the page
            log.exception("A request failed")


# The light or dark choice of this browser. Without a choice, the one of the device counts.
COLORS = (WEB / "colors.css").read_text(encoding="utf-8")
THEME = (
    "<script>document.documentElement.dataset.theme = localStorage.theme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');</script>"
)
LOGIN = (WEB / "login.html").read_text(encoding="utf-8")
PAGE = (WEB / "dashboard.html").read_text(encoding="utf-8")
