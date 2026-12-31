# Job scanner

Scans career pages for your job roles and shows direct links to the matching jobs. It runs on one Windows 10 or 11 PC. Other laptops and phones open it through a web link.

## Install

1. On the GitHub page of this project choose "Code" and "Download ZIP", or use `git clone`. Put the folder in a place where it can stay, such as `C:\JobScanner`. Do not start the files from inside the zip.
2. Double-click `install.bat`. If Windows warns about an unknown app, choose "More info" and "Run anyway".
3. It installs Python if needed and a browser for reading job pages. Then it asks for the first username and password. That person is the owner, who can see and change every profile. After that you can add more people.
4. Double-click "Job scanner" on the desktop. It opens in its own window. Log in, add links and job roles under "Scan settings", then click "Scan now".

A minimised window called "Job scanner - keep this window open" runs the scans. Closing it stops everything.

## Web link with Tailscale

1. Start the job scanner.
2. Double-click `web-link-on.bat`. It installs Tailscale if needed, and asks you to sign in and approve Funnel the first time.
3. The window shows the link, such as `https://your-pc.your-network.ts.net`. Open it in any browser, also on a phone, and log in. The other device needs no Tailscale.

The link comes back after a restart, as long as the job scanner runs. `web-link-off.bat` turns it off. Each PC has its own link.

The PC must stay on and awake. Set sleep to "Never" in Windows under Settings > System > Power.

## People and passwords

- Only people with a profile can log in. There is no sign-up. The owner adds a person with "Add profile" in the "Profile" menu, also from a phone. `add-profile.bat` does the same on this PC, and gives someone a new password if they forgot it.
- The owner can pause a profile in the same window: that person cannot log in, and no scans or applications run. A paused profile can be deleted. A backup is made first, so the backups keep the data for up to 14 more days.
- Passwords need at least 10 characters and are stored hashed. After 5 wrong passwords a username is locked for 15 minutes, on the web link only for the address that guessed. An address is locked after 10 wrong passwords, and a username on the web link after 20 from all addresses together.
- Everyone sees only their own profile. Only the owner can choose another one, in the "Profile" menu. My details, resumes for auto-apply and saved answers are never shown to anyone else on the page, also not to the owner.
- A login ends after 24 hours, when the password changes, and when the job scanner restarts. Log out on a device that other people use.
- The login protects the page, not the files. Anyone who can use this Windows account can open the `profiles` folder.

## Safety of phones and laptops

- The other device only opens a web page. Nothing is installed on it, and the page cannot use its files, camera, microphone or location. It only gets a file when you click to download one, and only sends a file that you choose.
- Job pages are read on the PC in a separate browser that has no downloads and cannot open addresses in your home network.
- Links to jobs lead to other websites. The job scanner cannot check how safe those are.
- Keep Windows and the browsers up to date. No program can promise that nothing ever goes wrong.

## Move your data from another PC

Close the job scanner on both PCs. Copy the `profiles` folder from the old PC into this folder. The old usernames and passwords then work here too. Do this before `install.bat`, or replace the `profiles` folder that it made.

## Backups

- Each day the job scanner copies the `profiles` folder to a zip file in `backups`, and keeps the last 14. They hold personal data like the folder itself. The copies are on the same disk, so also copy them somewhere else now and then.
- To put one back: close the job scanner, rename `profiles` to `profiles-old`, make a new `profiles` folder and extract the zip file into it. Then start the job scanner.
- If one file is damaged, the job scanner uses its own copy (`.bak`). If that is damaged too, the page says which file to put back.

## Auto-apply

- Fill in "My details" in the profile menu first. Then turn on jobs, open "Selected jobs", add the resumes and click "Apply".
- Test mode is on at first for each person: the form is filled in and a screenshot is kept, but nothing is submitted. The resume is attached to the form, so some job sites receive the file already. "Auto-apply" in the profile menu turns test mode off and on.
- Questions without a saved answer are asked under "Not applied". Nothing is guessed. Sites with a CAPTCHA or a login say "Needs you" and have to be done by hand.
- While jobs are applied to, a small live window shows the form being filled. Only you see your own. "Close" hides it.
- Details are never filled in on a page without encryption (http).
- "Stop applying" cancels everything that is not submitted yet.
- A job that the site confirms leaves "Selected jobs" by itself and moves to the "Applied" tab.
- After each sent application, a small picture of the page after sending is shown in the "Applied" tab. It opens once and is then deleted. If nobody opens it, it is deleted after the next scan or after 24 hours. If the folder is in OneDrive, its recycle bin can keep deleted files for a while.

## Phone alerts

Alerts are off until you turn them on under "Phone alerts" in the "Profile" menu. They tell you about new jobs that fit your filters, a scan with a problem, and an application that needs you. The messages go through the free app and service [ntfy](https://ntfy.sh). They only say how many, such as "3 new jobs", never which job, company or person. Each person has a long secret topic name, and whoever knows it can read the messages.

## Good to know

- "Scan settings" has the links, job roles, bad links and schedule. Each job role is a bubble, and its ✕ removes it.
- Do not run two copies on one PC at the same time, because both use ports 8765 and 8766.
- One scan runs at a time. A second person's scan waits for the first.
- All words of a role must be in the job title. Words on a line that starts with `-`, such as `-security guard`, are ignored.
- The location is always the US. It also matches US states, such as "Dallas, TX".
- Jobs that show no location or no years are kept. The list starts with 0 to under 5 years and no citizenship or clearance, until you change those filters. "Under 5 years" shows every job below 5, "Only 5 years" shows just the jobs that ask for exactly 5. The bar changes the number.
- The round button next to a job keeps it under "Selected jobs". Click it again to take the job out.
- The ✕ next to a job means "Not interested". Later scans do not show it again. "Put back" in the "Not interested" list under the results brings it back.
- A job that stands on two of your sites is shown once. The ⋯ has the link to the other site.
- "Track" in the "Applied" tab keeps what happened after applying: Interview, Offer or Rejected, a note, and a day to follow up.
- "Download my jobs for Excel" in the "Profile" menu saves all your lists as one table.
- The posting date and the pay are shown when the job page states them.
- The ⋯ next to a job has "Applied", "Closed" and more about the job. "Scan details" at the bottom has the numbers of each scan.
- "Selected jobs" shows the full description of each job, with a button to copy it. "Make with the converter" turns resume text into Word and PDF, and "Upload resume" takes a file you already have. The switch at the top chooses one resume for all jobs or one for each job.
- "Stop scan" ends your running scan and keeps the jobs found so far. A scan that shows no progress for 30 minutes is ended by itself. The top of the page says when the last scan failed, and why. `profiles\dashboard.log` has the details.
- "Bad links" lists every link that failed, with the reason. Blocked sites and sites that need a login are listed there.

## Update an older copy

Close the job scanner and keep the `profiles` folder. Copy the new files over the old ones, including the whole `jobscanner` folder, then double-click `install.bat`. It keeps the profiles. In versions without a `jobscanner` folder, `apply.py`, `resumes.py` and `resume-to-word.html` were next to `start.bat`. You can delete those three.

## Remove it

Run `web-link-off.bat`, close the job scanner, then delete this folder (with `profiles` and `backups` in it), `%LOCALAPPDATA%\JobScanner`, and the "Job scanner" shortcuts on the desktop and in the Startup folder (`shell:startup`).

## For developers

It needs Python 3.12 or newer. The only package needed to run is Playwright. The dashboard also starts on macOS, but the `.bat` files and the web link setup are only for Windows.

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python -m playwright install chromium
```

| Task | Command |
| --- | --- |
| Add a person | `python add_profile.py` |
| Start the dashboard at http://127.0.0.1:8765 | `python dashboard.py` (`--quiet` opens no window) |
| Scan once without the dashboard | `python scanner.py --location US --once --folder <folder with jobs.txt and links.txt>` |
| Tests | `python -m pytest -n 4` |
| Lint and format | `ruff check .` and `ruff format .` |

Without `--once` the scanner repeats every 240 minutes; `--gap-minutes` changes that. It writes `jobs.csv`, `failed.csv` and `scanner.log` to the folder.

The tests use temporary profiles and a made-up job site on this computer. They never open a real job site.

[INDEX.md](INDEX.md) says what each file is for.

Everything personal is in the `profiles` folder, which git ignores. Never commit it.
