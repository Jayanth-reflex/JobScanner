"""Bugs that are still open. Each test fails today. When a bug is fixed its test passes, strict makes that an error, and the xfail mark must go."""

import json

import pytest

from jobscanner.scanner import location_matches, matched_titles, requirements


def bug(reason):
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason)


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
