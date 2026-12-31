"""Part 1.6 to 1.8: when an application is sent, and when it is not."""

import json

import pytest

from jobscanner import apply, applying, jobs


@pytest.mark.parametrize("page", ["plain", "continue", "next", "save", "steps", "last-step", "pages", "intro"])
def test_test_mode_never_clicks_submit(applicant, site, page):
    link = site.link(page)
    applicant.select(link)
    applicant.start(link)
    assert applicant.result(link)["status"] == "Tested"
    assert applicant.result(link)["sent"]["First name"] == "Test", "the form was filled in"
    assert (site.clicks, site.sent) == (0, [])


@pytest.mark.parametrize("page", ["plain", "steps", "pages"])
def test_the_same_pages_are_sent_once_when_test_mode_is_off(applicant, site, page):
    """Shows that the made-up pages can be sent, so the tests that expect nothing sent mean something."""
    link = site.link(page)
    applicant.select(link)
    applicant.test_mode(False)
    applicant.start(link)
    assert applicant.result(link)["status"] == "Applied"
    assert (site.clicks, len(site.sent)) == (1, 1)
    assert "test@example.com" in site.sent[0]


def test_a_form_the_site_refused_can_be_tried_again(applicant, site):
    """The site only counts the click with its statistics, and marks a field as wrong."""
    link = site.link("refused")
    applicant.select(link)
    applicant.test_mode(False)
    applicant.start(link)
    result = applicant.result(link)
    assert (result["status"], result["reason"], result["clicked"]) == ("Failed", "Form field could not be filled", False)


def test_a_form_whose_answers_went_out_is_not_tried_again(applicant, site):
    link = site.link("maybe-sent")
    applicant.select(link)
    applicant.test_mode(False)
    applicant.start(link)
    assert applicant.result(link)["status"] == "Unconfirmed"


def test_thanks_on_the_first_page_is_not_a_confirmation(applicant, site):
    link = site.link("intro")
    applicant.select(link)
    applicant.test_mode(False)
    applicant.start(link)
    assert (site.clicks, len(site.sent)) == (1, 1), "the form was really sent, not only its first page"


def test_thanks_on_the_next_page_is_not_a_confirmation(applicant, site):
    link = site.link("late-thanks")
    applicant.select(link)
    applicant.test_mode(False)
    applicant.start(link)
    assert applicant.result(link)["status"] == "Waiting for answer"
    assert site.sent == []


def test_test_mode_turned_on_while_the_job_waits(applicant, site):
    link = site.link("plain")
    applicant.select(link)
    applicant.test_mode(False)
    assert applicant.queue(link) == ""
    applicant.test_mode(True)
    applying.apply_queue(applicant.folder)
    assert applicant.result(link)["status"] == "Tested"
    assert (site.clicks, site.sent) == (0, [])


def test_a_job_that_was_applied_to_is_not_applied_to_again(applicant, site):
    link, again = site.link("plain/12345"), site.link("plain/12345?utm_source=mail")
    applicant.select(link)
    applicant.test_mode(False)
    applicant.start(link)
    assert len(site.sent) == 1
    applicant.start(link)
    applicant.select(again)  # the same job, found again with another link
    applicant.queue(again)
    applying.apply_queue(applicant.folder)
    assert len(site.sent) == 1


def test_a_job_marked_applied_by_hand_is_not_applied_to(applicant, site):
    link = site.link("plain")
    applicant.select(link)
    applicant.test_mode(False)
    applicant.client.post("/mark", {"link": link, "state": "Applied"})
    applicant.client.post("/select", {"link": link, "on": True})
    applicant.queue(link)
    applying.apply_queue(applicant.folder)
    assert (site.opened, site.sent) == ([], [])


def while_filling(monkeypatch, action):
    """Runs the action once, when the tool opens the form."""
    real, waiting = applying.apply, [action]

    def wrapped(browser, job, person, answers, resume, test, note, *rest):
        def noted(text):
            note(text)
            if waiting:
                waiting.pop()()

        return real(browser, job, person, answers, resume, test, noted, *rest)

    monkeypatch.setattr(applying, "apply", wrapped)


# The button that sends the form is called "Submit application" on one page and "Continue" on the other.
@pytest.mark.parametrize("page", ["plain", "continue"])
def test_a_job_marked_applied_while_the_form_is_filled_is_not_sent(applicant, site, monkeypatch, page):
    link = site.link(page)
    applicant.select(link)
    applicant.test_mode(False)
    while_filling(monkeypatch, lambda: jobs.mark(applicant.folder, link, "Applied"))
    applicant.start(link)
    assert (site.clicks, site.sent) == (0, [])


@pytest.mark.parametrize("page", ["plain", "continue"])
def test_test_mode_turned_on_while_the_form_is_filled(applicant, site, monkeypatch, page):
    link = site.link(page)
    applicant.select(link)
    applicant.test_mode(False)
    while_filling(monkeypatch, lambda: applicant.test_mode(True))
    applicant.start(link)
    assert (site.clicks, site.sent) == (0, [])


def test_a_job_is_not_applied_to_again_after_a_crash_on_continue(applicant, site, monkeypatch):
    """The program stops after the click on "Continue", before it saw the answer of the site."""
    link = site.link("continue")
    applicant.select(link)
    applicant.test_mode(False)

    def crash(self, form, old):
        raise RuntimeError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(apply.Application, "confirmed", crash)
        applicant.start(link)
    assert applicant.result(link)["status"] == "Unconfirmed"
    applicant.queue(link)
    applying.apply_queue(applicant.folder)
    assert len(site.sent) == 1


def test_stop_works_right_after_continue(applicant, site, monkeypatch):
    link = site.link("pages")
    applicant.select(link)
    applicant.test_mode(False)
    real = apply.Application.click

    def click(self, frame, button):
        real(self, frame, button)
        assert json.loads(applicant.client.post("/apply-stop", {}).body) == {"error": ""}

    monkeypatch.setattr(apply.Application, "click", click)
    applicant.start(link)
    assert applicant.result(link)["reason"] == "Stopped by user"
    assert (site.clicks, site.sent) == (0, [])


@pytest.mark.parametrize(
    "page, status, reason",
    [
        ("captcha", "Needs you", "CAPTCHA required"),
        ("login", "Needs you", "Login or account required"),
        ("question", "Waiting for answer", "Waiting for your consent or answer"),
    ],
)
def test_auto_apply_stops_when_it_needs_the_person(applicant, site, page, status, reason):
    link = site.link(page)
    applicant.select(link)
    applicant.test_mode(False)
    applicant.start(link)
    result = applicant.result(link)
    assert (result["status"], result["reason"]) == (status, reason)
    assert (site.clicks, site.sent) == (0, [])


def test_an_answered_question_lets_the_job_go_on(applicant, site):
    link = site.link("question")
    applicant.select(link)
    applicant.test_mode(False)
    applicant.start(link)
    waiting = applicant.result(link)
    assert [q["question"] for q in waiting["questions"]] == ["Why do you want this job?"]
    answer = {"job": waiting["id"], "answers": [{"answer": "Because of the team.", "all": False}]}
    assert json.loads(applicant.client.post("/apply-answer", answer).body) == {"error": ""}
    applying.apply_queue(applicant.folder)
    assert applicant.result(link)["status"] == "Applied"
    assert len(site.sent) == 1 and "Because of the team." in site.sent[0]
