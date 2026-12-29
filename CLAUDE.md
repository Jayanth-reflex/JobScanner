# CLAUDE.md

Guidance for Claude Code in this repository.

## Overview

Job scanner reads career pages, keeps the jobs that fit a person's roles, checks every link, and shows them in a dashboard with a login. It can also fill in application forms. It runs on one Windows PC. Other devices open it through a Tailscale web link.

## Tech stack

- Python 3.12 or newer, standard library web server (`http.server`), threads
- Playwright with Chromium, the only runtime dependency
- Plain HTML, CSS and JavaScript, without a build step
- Files instead of a database: JSON, CSV and text under `profiles/`
- pytest and ruff for development

## Structure

[INDEX.md](INDEX.md) lists every file. In short:

- Root: short entry points (`dashboard.py`, `scanner.py`, `add_profile.py`) and the Windows `.bat` files
- `jobscanner/`: all code. `storage` is the base, `jobs`, `accounts`, `job_resumes`, `applying` and `scans` build on it, `page_data` and `server` answer the page, `dashboard` starts everything
- `jobscanner/web/`: pages and styles
- `tests/`: pytest suite with made-up people and a made-up job site

The dashboard runs each scan as a separate process: `scanner.py --once --folder <profile folder>`.

## Commands

```bash
pip install -r requirements-dev.txt
python -m playwright install chromium
python add_profile.py            # first person is the owner
python dashboard.py              # http://127.0.0.1:8765
python -m pytest                 # all tests, about 3 minutes
python -m pytest tests/test_filters.py   # fast, no browser
ruff check . && ruff format --check .
python -m compileall -q dashboard.py scanner.py add_profile.py jobscanner tests   # the build check
```

## Conventions

- Lines up to 160 characters, formatted by ruff. Settings are in `pyproject.toml`.
- Small functions with plain names. Docstrings and comments are short, in simple English, and say why.
- Functions that can fail for a normal reason return an error message, or an empty value when all is well.
- Imports are absolute: `from jobscanner.jobs import mark`.
- Read values that change or that tests replace through their module: `storage.PROFILES`, `storage.USERS`, `scans.scanning`.
- Write profile files with `storage.save` or `storage.store`, and hold `save_lock` when reading and then changing them.
- Modules import only from the ones below them, so there are no import cycles.

## Working rules

- Never commit personal data: `profiles/`, resumes, results, logs, passwords, names of real people, or the address of the web link. Use made-up people in tests and examples.
- Keep the root entry points, the `.bat` names and the place of `profiles/`. Installed shortcuts depend on them.
- Keep `.bat` files with CRLF line endings.
- Keep the safety rules: test mode is on by default, no question is answered by guessing, no CAPTCHA or login is bypassed, and nothing is applied to twice.
- Keep the access rules: check on the server who may see what, and the `Origin` of every POST. A new address in `server.py` must be added to the lists in `tests/test_accounts.py`.
- The scanner's browser must not reach private addresses. Do not go around `launch` in `scanner.py`.
- Never create or guess job links. They come from the page or the job board's API.
- Tests must not open real job sites.
- Work on a branch with conventional commit messages, and open a pull request. Merge only when tests, lint and the build check pass. Never force-push to `main`.
