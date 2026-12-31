# Index

What each folder and key file is for. Setup and usage are in [README.md](README.md).

## Root

| Path | Purpose |
| --- | --- |
| [dashboard.py](dashboard.py) | Entry point of the dashboard. `start.bat` runs it. |
| [scanner.py](scanner.py) | Entry point of a scan. The dashboard starts it for each scan. |
| [add_profile.py](add_profile.py) | Entry point for adding a person or giving a new password. |
| [install.bat](install.bat) | Installs Python packages and the browser, makes the first profile and the shortcuts. |
| [start.bat](start.bat) | Starts the dashboard. The desktop shortcut leads here. |
| [add-profile.bat](add-profile.bat) | Runs `add_profile.py` with the installed Python. |
| [web-link-on.bat](web-link-on.bat), [web-link-off.bat](web-link-off.bat) | Turn the Tailscale web link on and off. |
| [requirements.txt](requirements.txt) | Packages needed to run. |
| [requirements-dev.txt](requirements-dev.txt) | Adds the packages for tests and lint. |
| [pyproject.toml](pyproject.toml) | Settings of pytest and ruff. |
| [.github/workflows/tests.yml](.github/workflows/tests.yml) | Runs all checks on Linux and Windows for every pull request. |
| [.gitignore](.gitignore), [.gitattributes](.gitattributes) | Keep personal data out of git, and the line endings right. |

## jobscanner/

| Path | Purpose |
| --- | --- |
| [dashboard.py](jobscanner/dashboard.py) | Starts both web servers and the background threads, and opens the window. |
| [server.py](jobscanner/server.py) | Web server: login check, addresses, and the security headers. |
| [page_data.py](jobscanner/page_data.py) | Collects what the page shows for one profile. |
| [storage.py](jobscanner/storage.py) | Reads and safely writes the files of the profiles. |
| [alerts.py](jobscanner/alerts.py) | Messages to a phone through ntfy, for people who turned them on. |
| [backup.py](jobscanner/backup.py) | The daily copy of all profiles. |
| [accounts.py](jobscanner/accounts.py) | Passwords, logins, lockout, and adding, pausing and deleting profiles. |
| [jobs.py](jobscanner/jobs.py) | Links, roles, and the open, selected, applied and dismissed jobs. |
| [scans.py](jobscanner/scans.py) | Decides whose scan runs when, and starts it. |
| [scanner.py](jobscanner/scanner.py) | The scan itself: reads job sites, matches titles, checks each link. Also has the browser that blocks private addresses. |
| [job_resumes.py](jobscanner/job_resumes.py) | Job descriptions and the resume files made for jobs. |
| [resumes.py](jobscanner/resumes.py) | Uses the browser to read a description and to make Word and PDF files. |
| [applying.py](jobscanner/applying.py) | The auto-apply queue: test mode, stopping, results. |
| [apply.py](jobscanner/apply.py) | Fills in one application form in the browser. |
| [add_profile.py](jobscanner/add_profile.py) | Asks for a username and password in the command window. |

## jobscanner/web/

| Path | Purpose |
| --- | --- |
| [dashboard.html](jobscanner/web/dashboard.html) | The dashboard page with its styles and script. |
| [login.html](jobscanner/web/login.html) | The login page. |
| [colors.css](jobscanner/web/colors.css) | Light and dark colors, shared by all pages. |
| [resume-to-word.html](jobscanner/web/resume-to-word.html) | Turns resume text into Word and PDF. |
| [in-job.html](jobscanner/web/in-job.html) | Added to the converter when it is opened for a job. |

## tests/

| Path | Purpose |
| --- | --- |
| [conftest.py](tests/conftest.py) | Temporary profiles, made-up people and a made-up job site. |
| [test_accounts.py](tests/test_accounts.py) | Passwords, other websites, and who can see what. |
| [test_apply.py](tests/test_apply.py) | When an application is sent, and when it is not. |
| [test_filters.py](tests/test_filters.py) | Which jobs the scanner keeps. |
| [test_scan.py](tests/test_scan.py) | A whole scan of a made-up career site. |
| [test_daily.py](tests/test_daily.py) | Pay, copies of a job, Excel list, tracking, alerts, and pausing a profile. |
| [test_robust.py](tests/test_robust.py) | Damaged files, backups, stuck scans and logins. |
| [test_known_bugs.py](tests/test_known_bugs.py) | Bugs that were fixed and must stay fixed. |
| [test_open_bugs.py](tests/test_open_bugs.py) | Bugs that are still open, each as an expected failure. |

## Made while running, never in git

| Path | Purpose |
| --- | --- |
| `profiles/users.json` | Who can log in, with hashed passwords. |
| `profiles/dashboard.log` | Logins, scans, backups and errors. No passwords. |
| `backups/` | One zip file of `profiles/` for each day, the last 14. |
| `profiles/<folder>/` | One person: `links.txt`, `jobs.txt`, `settings.json`, result lists (`.csv`), seen jobs and `scanner.log`. |
| `profiles/<folder>/resumes/` | Job descriptions and the resumes made for them. |
| `profiles/<folder>/apply/` | Details, saved answers, uploaded resumes and applications. Only that person can see it on the page. |
