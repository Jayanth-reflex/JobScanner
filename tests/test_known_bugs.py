"""Bugs that were found on 2026-12-28 and 2026-12-31 and are fixed now."""

import json
import re

import pytest
from conftest import FIELDS, PAGES, PROJECT, form, job
from playwright.sync_api import Error as PlaywrightError

from jobscanner import accounts, scanner, storage
from jobscanner.scanner import requirements


def test_a_name_that_leads_to_this_computer_is_blocked(scanner_page, site, private_name):
    try:
        scanner_page.goto(site.link("plain", private_name))
    except PlaywrightError:
        pass  # refused, as it should be
    assert site.opened == []


def test_a_redirect_to_this_computer_is_blocked(scanner_page, site, private_name):
    target = site.link("plain", private_name)
    scanner_page.route("https://public.example/", lambda route: route.fulfill(status=302, headers={"Location": target}))
    try:
        scanner_page.goto("https://public.example/")
    except PlaywrightError:
        pass
    assert site.opened == []


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]", "[::ffff:127.0.0.1]"])
def test_this_computer_is_blocked_by_its_usual_names(scanner_page, site, host):
    try:
        scanner_page.goto(site.link("plain", host))
    except PlaywrightError:
        pass
    assert site.opened == []
    assert scanner.is_private(site.link("plain", host)), "also when the made-up site does not listen there"


def test_other_pages_and_forms_still_work(scanner_page, site, monkeypatch):
    """The same browser, when the address counts as public."""
    monkeypatch.setattr(scanner, "addresses", lambda host: ["127.0.0.1"])
    scanner_page.goto(site.link("plain", "jobs.example") + "?a=1&b=2")
    assert scanner_page.title() == "Security Analyst"
    for name in ("first", "last"):
        scanner_page.fill(f"[name={name}]", "Test")
    scanner_page.fill("[name=email]", "test@example.com")
    scanner_page.click("button")
    scanner_page.get_by_text("Thank you for applying").wait_for()
    assert "/jobs/plain?a=1&b=2" in site.opened and "test@example.com" in site.sent[0]


def test_a_new_profile_needs_a_password_of_10_characters():
    assert accounts.add_profile("dave", "abcdefghi")
    assert "dave" not in storage.users()
    assert accounts.add_profile("dave", "abcdefghij") is None


def test_the_welcome_window_shows_once_and_only_with_its_setting(profiles, client):
    storage.change_settings(profiles / "folder-bob", {"welcome": ["Hello", "Bob"]})
    ann, bob = client(), client()
    assert ann.login("ann") and bob.login("bob")
    answers = [
        json.loads(ask.body)["show"]
        for ask in (ann.post("/welcome", {}), ann.post("/welcome?profile=bob", {}), bob.post("/welcome", {}), bob.post("/welcome", {}))
    ]
    assert answers == [[], [], ["Hello", "Bob"], []]


def test_years_without_the_word_experience():
    assert requirements("2 years in a SOC environment")[0] == "2"


def test_the_playwright_version_is_pinned():
    assert re.search(r"^playwright\s*==\s*\d", (PROJECT / "requirements.txt").read_text(encoding="utf-8"), re.M)


# ---------- auto-apply ----------


def test_test_mode_on_the_last_page_of_a_site_that_lists_all_steps(applicant, site, monkeypatch):
    monkeypatch.setitem(PAGES, "all-steps", form("<ol><li>Step 1 of 2: Account</li><li>Step 2 of 2: Details</li></ol>", button="Continue"))
    link = site.link("all-steps")
    applicant.select(link)
    applicant.start(link)
    assert (site.clicks, site.sent) == (0, [])


def test_test_mode_on_a_short_form(applicant, site, monkeypatch):
    fields = "<label>Full name<input name=name></label><label>Phone<input type=tel name=phone></label>"
    page = f"<form method=post action=/sent>{fields}<button onclick=\"navigator.sendBeacon('/clicked')\">Apply now</button></form>"
    monkeypatch.setitem(PAGES, "short", job(page))
    link = site.link("short")
    applicant.select(link)
    applicant.start(link)
    assert (site.clicks, site.sent) == (0, [])


def test_a_form_sent_by_continue_is_not_sent_twice(applicant, site, monkeypatch):
    page = f"""<form onsubmit="event.preventDefault();fetch('/sent',{{method:'POST',body:e.value}})">
        {FIELDS.replace("name=email", "name=email id=e")}<button>Continue</button></form>"""
    monkeypatch.setitem(PAGES, "stays", job(page))
    link = site.link("stays")
    applicant.select(link)
    applicant.test_mode(False)
    applicant.start(link)
    if len(site.sent) != 1:
        pytest.fail("the made-up page must send the form once")  # not the bug, so this is a real failure
    applicant.start(link)
    assert len(site.sent) == 1
