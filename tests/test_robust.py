"""What happens when a file is damaged, a scan gets stuck, or a result cannot be saved."""

import contextlib
import json
import threading
import time
import zipfile

import pytest

from jobscanner import accounts, applying, backup, job_resumes, scans, storage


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


def damage(file):
    file.write_text('{"hours": 4, "la')
    storage.cache.clear()


# ---------- damaged files ----------


@pytest.mark.parametrize("content", ['{"hours": 4, "la', "", "\0\0\0"])
def test_a_damaged_or_empty_file_is_read_from_its_copy(profiles, content):
    folder = profiles / "folder-bob"
    storage.change_settings(folder, {"hours": 8})
    (folder / "settings.json").write_text(content)
    storage.cache.clear()
    assert storage.settings(folder)["hours"] == 8


def test_a_file_without_a_good_copy_is_not_taken_for_an_empty_one(profiles, client):
    bob, ann = client(), client()
    assert bob.login("bob") and ann.login("ann")
    (profiles / "folder-bob" / "apply").mkdir()
    damage(profiles / "folder-bob" / "apply" / "applications.json")
    with pytest.raises(storage.Damaged):
        storage.applications(profiles / "folder-bob")
    answer = bob.get("/data")
    assert answer.status == 500 and "applications.json" in json.loads(answer.body)["error"]
    assert ann.get("/data").status == 200


def test_a_damaged_file_of_one_person_does_not_stop_the_others(profiles, monkeypatch, run_loop):
    done = []
    monkeypatch.setattr(scans, "run_scan", lambda folder: done.append(("scan", folder.name)) or "")
    monkeypatch.setattr(applying, "settle", lambda folder, *rest: storage.applications(folder) and done.append(("apply", folder.name)))
    monkeypatch.setattr(job_resumes, "open_jobs", lambda folder, name: storage.settings(folder) and done.append(("description", folder.name)) or [])
    for name in ("ann", "bob"):
        folder = profiles / f"folder-{name}"
        (folder / "jobs.txt").write_text("analyst\n")
        (folder / "links.txt").write_text("https://example.com/jobs\n")
        storage.change_settings(folder, {"hours": 4})
    (profiles / "folder-ann" / "settings.json.bak").unlink()
    (profiles / "folder-ann" / "apply").mkdir()
    damage(profiles / "folder-ann" / "settings.json")
    damage(profiles / "folder-ann" / "apply" / "applications.json")
    for module, loop in ((scans, scans.run_scans), (applying, applying.run_applications), (job_resumes, job_resumes.read_descriptions)):
        run_loop(module, loop)
    wait_for(lambda: {("scan", "folder-bob"), ("apply", "folder-bob"), ("description", "folder-bob")} <= set(done))
    assert "folder-ann" not in {name for _, name in done}


# ---------- backups ----------


def test_the_daily_backup_can_be_put_back(profiles, tmp_path):
    (profiles / "folder-bob" / "links.txt").write_text("https://example.com/jobs\n")
    (profiles / "folder-bob" / "scanner.log").write_text("long")
    old = tmp_path / "backups"
    old.mkdir()
    for day in range(1, 16):
        (old / f"profiles-2020-01-{day:02}.zip").write_bytes(b"")
    backup.back_up()
    copies = sorted(old.iterdir())
    assert len(copies) == backup.KEEP and copies[0].name == "profiles-2020-01-03.zip"
    with zipfile.ZipFile(copies[-1]) as copy:
        copy.extractall(tmp_path / "restored")
    assert (tmp_path / "restored" / "users.json").read_bytes() == storage.USERS.read_bytes()
    assert (tmp_path / "restored" / "folder-bob" / "links.txt").exists()
    assert not (tmp_path / "restored" / "folder-bob" / "scanner.log").exists()


# ---------- scans ----------


@pytest.fixture
def fake_scanner(tmp_path, monkeypatch):
    """Runs this code instead of the scanner."""

    def use(code):
        (tmp_path / "scanner.py").write_text(code)

    monkeypatch.setattr(scans, "HERE", tmp_path)
    return use


def test_a_failed_scan_says_why(profiles, fake_scanner):
    fake_scanner("import sys; print('starting', file=sys.stderr); raise SystemExit('Another copy of the scanner is already running.')")
    assert scans.run_scan(profiles / "folder-bob") == "The last scan failed: Another copy of the scanner is already running."
    fake_scanner("import sys; print('all is well', file=sys.stderr)")
    assert scans.run_scan(profiles / "folder-bob") == ""


def test_a_silent_scan_is_ended(profiles, fake_scanner, monkeypatch):
    fake_scanner("import time; time.sleep(60)")
    monkeypatch.setattr(scans, "SILENT", 1)
    assert "stuck" in scans.run_scan(profiles / "folder-bob")


def test_stop_scan_ends_only_the_own_scan(profiles, client, fake_scanner, run_loop):
    fake_scanner("import time; time.sleep(60)")
    folder = profiles / "folder-bob"
    (folder / "jobs.txt").write_text("analyst\n")
    (folder / "links.txt").write_text("https://example.com/jobs\n")
    bob, cat = client(), client()
    assert bob.login("bob") and cat.login("cat")
    bob.post("/scan", {})
    run_loop(scans, scans.run_scans)
    wait_for(lambda: bob.data()["state"] == "scanning")
    cat.post("/stop-scan", {})
    time.sleep(1)
    assert bob.data()["state"] == "scanning"
    bob.post("/stop-scan", {})
    wait_for(lambda: bob.data()["state"] == "stopped")
    assert bob.data()["problem"] == "The last scan was stopped."


# ---------- applying ----------


def test_a_result_that_cannot_be_saved_does_not_block_or_cancel_anything(applicant, site, monkeypatch):
    first, second = site.link("plain/111111111"), site.link("plain/222222222")
    applicant.select(first, second)
    applicant.queue(first)
    real = applying.finish

    def held(*args):
        applicant.client.post("/apply-stop", {})
        raise PermissionError("OneDrive holds the file")

    monkeypatch.setattr(applying, "finish", held)
    applying.apply_queue(applicant.folder)
    monkeypatch.setattr(applying, "finish", real)
    applying.look_for_jobs(applicant.folder)
    assert applicant.result(first)["status"] == "Failed", "it can be tried again"
    applicant.start(second)
    assert applicant.result(second)["status"] == "Tested", "the old Stop does not count for this job"


# ---------- logins ----------


def test_a_new_password_ends_the_old_logins(profiles, client):
    here, there = client(), client()
    assert here.login("bob") and there.login("bob")
    assert json.loads(here.post("/password", {"old": "bob-password-1", "new": "bob-password-2"}).body) == {"error": ""}
    assert (here.get("/data").status, there.get("/data").status) == (200, 403)
    people = storage.users()  # what add-profile.bat does in its own window
    people["bob"]["salt"] = "99" * 16
    storage.save(storage.USERS, json.dumps(people))
    assert here.get("/data").status == 403


def guess(client, port, name, address, password="wrong-password"):
    asks = client(port)
    body = f"username={name}&password={password}"
    return asks.ask("POST", "/login", body, **{"X-Forwarded-For": address}).status == 303


def test_a_stranger_cannot_lock_somebody_out_of_the_web_link(client, ports):
    for _ in range(6):
        assert not guess(client, ports[1], "bob", "203.0.113.5")
    assert not guess(client, ports[1], "bob", "203.0.113.5", "bob-password-1"), "this address is locked for bob"
    assert guess(client, ports[1], "bob", "198.51.100.7", "bob-password-1"), "bob himself is not"


def test_guesses_are_limited_for_one_address_and_for_one_name(client, ports, monkeypatch):
    monkeypatch.setattr(accounts, "hashed", lambda password, salt: password)
    for i in range(10):
        assert not guess(client, ports[1], f"name{i}", "203.0.113.5")
    assert "Too many" in (accounts.log_in("cat", "x", "203.0.113.5") or "")
    for i in range(20):
        assert not guess(client, ports[1], "ann", f"198.51.100.{i}")
    assert "Too many" in (accounts.log_in("ann", "x", "192.0.2.1") or "")
    assert "Too many" not in accounts.log_in("ann", "x", accounts.THIS_PC), "this PC is never locked from the web"


def test_typed_names_and_passwords_are_not_logged(client, caplog):
    with caplog.at_level("INFO", "dashboard"):
        client().login("my-secret-password", "other-secret")
        assert client().login("bob")
    assert "Login: bob" in caplog.text and "secret" not in caplog.text
