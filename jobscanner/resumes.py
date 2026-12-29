"""Reads the description of a job, and makes the Word file and PDF of a resume with the converter page."""

import base64

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from jobscanner.scanner import check_job, first_line, launch


def read_description(link, title, source):
    """Returns (job description, error message). One of them is empty."""
    try:
        with sync_playwright() as playwright:
            browser = launch(playwright)
            try:
                reason, info = check_job(browser, {"href": link, "title": title}, source)
            finally:
                browser.close()
    except PlaywrightError as error:
        return "", first_line(error)
    return ("", reason) if reason else (info["text"], "")


CONVERT = """async ([text, look]) => {
  await store('readonly', s => s.get('template')).catch(() => 0);  // the page's own start is done after this
  input.value = text; update(); useTemplate(look);
  const bytes = new Uint8Array(await zip(docxFiles(resume.blocks, template)).arrayBuffer());
  return [fileName(resume), btoa(Array.from(bytes, b => String.fromCharCode(b)).join(''))];
}"""


def convert(page_file, text, look):
    """Runs the converter page. Returns (file name without its ending, Word file, PDF file)."""
    with sync_playwright() as playwright:
        browser = launch(playwright)
        try:
            page = browser.new_page()
            page.goto(page_file.as_uri())
            name, word = page.evaluate(CONVERT, [text, look])
            return name, base64.b64decode(word), page.pdf(prefer_css_page_size=True, print_background=True)
        finally:
            browser.close()
