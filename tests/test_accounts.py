"""Part 1.2 to 1.5: passwords, other websites, and who can see what."""

import json
import re

import pytest
from conftest import PASSWORDS, PROJECT

from jobscanner import accounts, applying, jobs, scanner, storage

# Every address of the dashboard. test_every_address_is_in_these_lists fails when a new one is missing here.
READ = ["/data", "/resume", "/made.docx", "/made.pdf", "/live", "/apply-file", "/own-resume", "/lists.csv"]
CHANGE = [
    "/list",
    "/mark",
    "/select",
    "/welcome",
    "/dismiss",
    "/read-again",
    "/one-resume",
    "/make-resume",
    "/settings",
    "/password",
    "/add-profile",
    "/scan",
    "/stop-scan",
    "/track",
    "/alerts",
    "/pause-profile",
    "/delete-profile",
]
CHANGE_APPLY = [
    "/apply-start",
    "/apply-stop",
    "/apply-test",
    "/apply-details",
    "/apply-answer",
    "/apply-seen",
    "/apply-forget",
    "/apply-resume",
    "/apply-default",
    "/apply-delete",
]
OPEN_TO_ALL = ["/", "/login", "/logout", "/resume-to-word.html"]  # no data of a profile in them

LINK = "https://example.com/jobs/12345"
JOB = jobs.job_id({"direct link": LINK})
UPLOAD = "0011223344556677"
# One body that has what each address needs, so that nothing is refused only because something is missing.
BODY = {
    "file": "links.txt",
    "add": "https://intruder.example/jobs",
    "remove": "",
    "link": LINK,
    "state": "Closed",
    "on": True,
    "job": JOB,
    "text": "Intruder",
    "template": "classic",
    "hours": 4,
    "filters": {},
    "old": PASSWORDS["ann"],
    "new": "intruder-password",
    "name": "intruder",
    "password": "intruder-password",
    "test": False,
    "jobs": [{"link": LINK, "resume": UPLOAD}],
    **dict.fromkeys(applying.TEXT_DETAILS, "intruder"),
    "experience": [],
    "education": [],
    "answers": [],
    "key": "why",
    "content": "JVBERi0xLjQ=",
    "id": UPLOAD,
    "note": "intruder",
    "follow_up": "",
    "again": "intruder",
}


def fill(folder, name):
    """Gives a person one job, and private texts that name them."""
    row = {**dict.fromkeys(scanner.JOB_FIELDS, ""), "status": "NEW", "company": f"public-{name}", "job title": "Security Analyst", "direct link": LINK}
    text = ",".join(row) + "\n" + ",".join(row.values()) + "\n"
    for file in ("jobs.csv", "selected.csv"):
        (folder / file).write_text(text, encoding="utf-8")
    (folder / "resumes").mkdir()
    (folder / "resumes" / f"{JOB}-job.txt").write_text(f"public-{name}")
    (folder / "resumes" / f"{JOB}-made.json").write_text(
        json.dumps({"text": f"public-{name}", "template": "classic", "name": f"public-{name}", "date": "2026-01-01 10:00"})
    )
    (folder / "resumes" / f"{JOB}-made.pdf").write_bytes(f"%PDF public-{name}".encode())
    (folder / "resumes" / f"{JOB}-made.docx").write_bytes(f"PK public-{name}".encode())
    secret = f"secret-{name}"
    apply = folder / "apply"
    (apply / JOB).mkdir(parents=True)
    (apply / JOB / "before.png").write_bytes(secret.encode())
    (apply / f"{UPLOAD}.pdf").write_bytes(f"%PDF {secret}".encode())
    (apply / "details.json").write_text(json.dumps({"first_name": secret}))
    (apply / "answers.json").write_text(json.dumps({"why": {"question": "Why?", "answer": secret}}))
    (apply / "settings.json").write_text(json.dumps({"test": True, "default": "", "resumes": [{"id": UPLOAD, "name": secret, "file": f"{secret}.pdf"}]}))
    (apply / "applications.json").write_text(
        json.dumps(
            {
                "run": {},
                "jobs": {
                    JOB: {
                        "row": row,
                        "resume": UPLOAD,
                        "test": True,
                        "run": "",
                        "status": "Tested",
                        "reason": "",
                        "detail": secret,
                        "time": "2026-01-01 10:00",
                        "clicked": False,
                        "questions": [],
                        "sent": {},
                        "files": ["before.png"],
                    }
                },
            }
        )
    )


@pytest.fixture
def filled(profiles):
    for name in PASSWORDS:
        fill(profiles / f"folder-{name}", name)
    return profiles


def files(folder):
    """Every file of a folder with its content, to see whether anything changed."""
    return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


# ---------- passwords ----------


def test_passwords_are_only_stored_hashed(profiles, client):
    assert accounts.add_profile("dave", "dave-password-1") is None
    ann = client()
    assert ann.login("ann")
    assert json.loads(ann.post("/password", {"old": PASSWORDS["ann"], "new": "ann-password-2"}).body) == {"error": ""}
    everything = b"".join(files(profiles).values())
    for password in [*PASSWORDS.values(), "dave-password-1", "ann-password-2"]:
        assert password.encode() not in everything
    assert client().login("dave", "dave-password-1") and client().login("ann", "ann-password-2")


def test_the_same_password_gives_another_hash_for_another_person(profiles):
    accounts.add_profile("dave", "same-password")
    accounts.add_profile("erin", "same-password")
    people = json.loads(storage.USERS.read_text())
    assert people["dave"]["password"] != people["erin"]["password"]


def test_five_wrong_passwords_lock_the_name_for_15_minutes(client, clock):
    guest = client()
    for _ in range(5):
        assert not guest.login("bob", "wrong-password")
    assert not guest.login("bob"), "the right password must not work while the name is locked"
    assert client().login("cat"), "other people are not locked"
    clock.ahead = 14 * 60 + 50
    assert not guest.login("bob"), "still locked just before 15 minutes"
    clock.ahead = 15 * 60 + 10
    assert guest.login("bob"), "open again after 15 minutes"


def test_four_wrong_passwords_do_not_lock(client):
    guest = client()
    for _ in range(4):
        assert not guest.login("bob", "wrong-password")
    assert guest.login("bob")


# ---------- other websites ----------


def test_a_post_from_another_website_is_refused(filled, client, ports):
    ann = client()
    assert ann.login("ann")
    before = files(filled)
    for origin in ("https://evil.example", "null", None, f"http://127.0.0.1:{ports[1]}", f"{ann.home}.evil.example"):
        for path in ["/login", "/logout", *CHANGE, *CHANGE_APPLY]:
            assert ann.post(path, BODY, Origin=origin).status == 403, (origin, path)
    assert files(filled) == before
    assert ann.get("/data").status == 200, "still logged in"
    assert json.loads(ann.post("/select", {"link": LINK, "on": False}).body) == {"error": ""}, "the dashboard itself can still change things"


# ---------- who can see what ----------


def test_every_address_is_in_these_lists():
    source = (PROJECT / "jobscanner" / "server.py").read_text(encoding="utf-8")
    server = source[source.index("class Handler") : source.index("class Server")]
    found = {path for line in server.splitlines() if "self.path" in line for path in re.findall(r'"(/[\w.-]*)"', line)}
    assert found - {"/made", "/apply-"} == {*READ, *CHANGE, *CHANGE_APPLY, *OPEN_TO_ALL}


def test_a_normal_user_cannot_reach_another_person(filled, client, ports):
    before = files(filled)
    for port in ports:  # this PC and the web link
        bob, nobody = client(port), client(port)
        assert bob.login("bob")
        for other in ("ann", "cat"):
            for path in READ:
                answer = bob.get(f"{path}?profile={other}&job={JOB if path != '/own-resume' else UPLOAD}&file=before.png")
                assert answer.status == 403 and other.encode() not in answer.body, (path, other)
            for path in CHANGE + CHANGE_APPLY:
                assert bob.post(f"{path}?profile={other}", BODY).status == 403, (path, other)
        for path in READ:
            assert nobody.get(f"{path}?profile=ann&job={JOB}&file=before.png").status in (403, 404), path
        for path in CHANGE + CHANGE_APPLY:
            assert nobody.post(f"{path}?profile=ann", BODY).status == 403, path
    assert files(filled) == before


def test_a_normal_user_gets_only_their_own_data(filled, client):
    bob = client()
    assert bob.login("bob")
    for path in READ[:4] + READ[5:]:
        answer = bob.get(f"{path}?job={JOB if path != '/own-resume' else UPLOAD}&file=before.png")
        assert answer.status == 200 and b"-bob" in answer.body, path
        assert b"-ann" not in answer.body and b"-cat" not in answer.body, path
    assert bob.data()["people"] == [], "not even the names of the others"


def test_the_owner_can_switch_but_not_see_private_things(filled, client):
    ann = client()
    assert ann.login("ann")
    seen = ann.data("?profile=bob")
    assert seen["name"] == "bob" and seen["jobs"][0]["company"] == "public-bob"
    assert seen["apply"] is None and "secret-bob" not in json.dumps(seen)
    for path in ("/live", "/apply-file", "/own-resume"):
        answer = ann.get(f"{path}?profile=bob&job={JOB if path != '/own-resume' else UPLOAD}&file=before.png")
        assert answer.status in (403, 404) and b"secret" not in answer.body, path
    before = files(filled / "folder-bob")
    for path in CHANGE_APPLY:
        assert json.loads(ann.post(f"{path}?profile=bob", BODY).body)["error"], path
    assert files(filled / "folder-bob") == before
    assert json.loads(ann.post("/list?profile=bob", BODY).body)["added"] == 1, "the owner can change the links"
    assert "intruder.example" in (filled / "folder-bob" / "links.txt").read_text()
