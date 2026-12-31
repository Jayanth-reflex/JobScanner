"""Bugs that are still open. Each test fails today. When a bug is fixed its test passes, strict makes that an error, and the xfail mark must go."""

import json

import pytest
from conftest import FIELDS, PAGES, form, job

from jobscanner.scanner import location_matches, matched_titles, requirements


def bug(reason):
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason)


# ---------- auto-apply ----------


@bug("The first 'Step 1 of 2' on the page counts, also when the page lists all its steps, so test mode clicks a last button named Continue")
def test_test_mode_on_the_last_page_of_a_site_that_lists_all_steps(applicant, site, monkeypatch):
    monkeypatch.setitem(PAGES, "all-steps", form("<ol><li>Step 1 of 2: Account</li><li>Step 2 of 2: Details</li></ol>", button="Continue"))
    link = site.link("all-steps")
    applicant.select(link)
    applicant.start(link)
    assert (site.clicks, site.sent) == (0, [])


@bug("A form with only a name and a phone number is not seen as a form, so its button 'Apply now' is clicked as if it opened one")
def test_test_mode_on_a_short_form(applicant, site, monkeypatch):
    fields = "<label>Full name<input name=name></label><label>Phone<input type=tel name=phone></label>"
    page = f"<form method=post action=/sent>{fields}<button onclick=\"navigator.sendBeacon('/clicked')\">Apply now</button></form>"
    monkeypatch.setitem(PAGES, "short", job(page))
    link = site.link("short")
    applicant.select(link)
    applicant.start(link)
    assert (site.clicks, site.sent) == (0, [])


@bug("After a last button named Continue, a form that stays on the screen counts as not sent, although the answers went out")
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


# ---------- who can change what ----------


@bug("Saving a resume with the converter also deletes the uploaded resume of that person, which the owner may not touch")
def test_the_owner_cannot_delete_an_uploaded_resume(client, profiles, monkeypatch):
    monkeypatch.setattr("jobscanner.server.convert_resume", lambda *args: None)  # no browser needed here
    bob, ann = client(), client()
    assert bob.login("bob") and ann.login("ann")
    upload = {"name": "", "file": "resume.pdf", "content": "JVBERi0xLjQ=", "job": "all"}
    assert json.loads(bob.post("/apply-resume", upload).body) == {"error": ""}
    ann.post("/make-resume?profile=bob", {"job": "all", "text": "Test Person", "template": "classic"})
    assert [r["file"] for r in bob.data()["apply"]["own"]] == ["resume.pdf"]


# ---------- filters ----------


@bug("An age is read as years of experience, so the job is hidden")
@pytest.mark.parametrize("text", ["Must be at least 18 years of age.", "Minimum age: 18 years"])
def test_an_age_is_not_experience(text):
    assert requirements(text)[0] == ""


@bug("'not require' is not known as a no, so the job is hidden")
@pytest.mark.parametrize("text", ["This role does not require a security clearance.", "We do not require US citizenship."])
def test_a_job_that_does_not_require_it(text):
    assert requirements(text)[1] == ""


@bug("A short sentence with 'preferred' counts as a heading, so what is required after it is ignored")
@pytest.mark.parametrize(
    "text, found",
    [
        ("CISSP preferred.\n5 years of experience required.", ("5", "")),
        ("CISSP preferred. Must be a US citizen.", ("", "US citizenship")),
        ("CISSP is a plus.\nMust hold an active Secret clearance.", ("", "security clearance")),
    ],
)
def test_a_requirement_after_a_preferred_sentence(text, found):
    assert requirements(text) == found


@bug("A region code that is also a US state is enough, although another country is named")
@pytest.mark.parametrize("place", ["Perth, WA, Australia", "Florianopolis, SC, Brazil", "Milan, MI, Italy"])
def test_another_country_with_a_us_state_code(place):
    assert not location_matches(place, "US")


@bug("State names are only known as 'Texas', so 'TEXAS' is dropped")
@pytest.mark.parametrize("place", ["DALLAS, TEXAS", "NEW YORK, NEW YORK"])
def test_a_state_name_in_capitals(place):
    assert location_matches(place, "US")


@bug("'cybersecurity' in a title fits the role 'cyber security', but not the other way round")
def test_a_role_written_as_one_word():
    assert matched_titles("Cyber Security Analyst", ["Cybersecurity Analyst"]) == ["Cybersecurity Analyst"]
