"""Job link scanner. See README.md for how to run it."""

import argparse
import csv
import functools
import ipaddress
import logging
import os
import re
import signal
import socket
import socketserver
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

HERE = Path(__file__).parent.parent
JOB_FIELDS = [
    "status",
    "matched title",
    "company",
    "job title",
    "location",
    "direct link",
    "source link",
    "date checked",
    "years",
    "requires",
    "sponsorship",
    "posted",
    "pay",
]
FAILED_FIELDS = ["source link", "job link", "reason"]
MAX_PAGES = 1000
CHECK_GAP = 6  # seconds between job pages, so sites don't answer "too many requests"
PAGE_GAP = 2  # seconds between pages of a list
SITE_MINUTES = 15  # longest time to read one site's list
SITES_AT_ONCE = 4
KEEP_SCANS = 20  # in scanner.log
log = logging.getLogger("scanner")

STATES = dict(
    zip(
        "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
        "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split(),
        "Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|District of Columbia|Florida|"
        "Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|"
        "Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|"
        "New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|"
        "South Dakota|Tennessee|Texas|Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming".split("|"),
        strict=True,
    )
)
US_NAMES = {"us", "usa", "u.s.", "u.s.a.", "united states", "united states of america"}
# "Dallas, TX", "TX - Dallas" or "Dallas TX"
STATE_CODE = r"(?:(?:^|[,\-(/|]\s*)|[a-z] (?=[A-Z]{2}\s*(?:[-,(/|]|$)))(%s)\b" % "|".join(STATES)
US_PATTERN = re.compile(r"\bUSA?\b|\bU\.S\.|\bUnited States\b|\b(?i:%s)\b|" % "|".join(STATES.values()) + STATE_CODE)

# Cities whose country code or name is also a US state: "Berlin, DE" is Germany and "Wilmington, DE" is Delaware.
ABROAD = {
    "CA": r"Toronto|Vancouver|Montr[eé]al|Ottawa|Calgary|Edmonton|Mississauga|Winnipeg|Waterloo|Kitchener|Qu[eé]bec|British Columbia|Alberta|Halifax|"
    r"Markham|Brampton|Burnaby",
    "DE": r"Berlin|Munich|M[uü]nchen|Hamburg|Frankfurt|Cologne|K[oö]ln|Stuttgart|D[uü]sseldorf|Leipzig|Dresden|Hannover|Bonn|Karlsruhe|Mannheim|N[uü]rnberg",
    "IN": r"India|Pune|Hyderabad|Bangalore|Bengaluru|Chennai|Mumbai|Noida|Gurgaon|Gurugram|Delhi|Kolkata|Ahmedabad|Jaipur|Kochi|Coimbatore|Indore|"
    r"Thiruvananthapuram|Chandigarh|Karnataka|Maharashtra|Telangana|Tamil Nadu",
    "IL": r"Tel[ -]Aviv|Jerusalem|Haifa|Herzliya|Petah? Ti[kq]va|Ra['’]?anana|Netanya|Be['’]?er Sheva|Ramat Gan",
    "GA|Georgia": r"Tbilisi|Batumi|Kutaisi|Libreville",
    "MA": r"Casablanca|Rabat|Marrakes[ch]h?|Tang(?:ier|er)s?|Agadir",
    "CO": r"Bogot[aá]|Medell[ií]n|Barranquilla|Cartagena",
    "AR": r"Buenos Aires|Rosario|Mendoza",
    "ID": r"Jakarta|Bandung|Surabaya|Bali",
    "PA": r"Ciudad de Panam[aá]|Panam[aá] City",
}
STATE = "US|" + "|".join(STATES)
# "Perth, WA, Australia": a region code that is also a US state, and then the name of a country
COUNTRIES = (
    "Argentina|Australia|Austria|Belgium|Brazil|Brasil|Bulgaria|Canada|Chile|China|Colombia|Costa Rica|Croatia|Czech Republic|Czechia|Denmark|Egypt|"
    "Estonia|Finland|France|Germany|Greece|Hungary|India|Indonesia|Ireland|Israel|Italy|Italia|Japan|Kenya|Latvia|Lithuania|Malaysia|Mexico|M[eé]xico|"
    "Morocco|Netherlands|New Zealand|Nigeria|Norway|Pakistan|Panama|Peru|Philippines|Poland|Portugal|Romania|Saudi Arabia|Serbia|Singapore|Slovakia|"
    "Slovenia|South Africa|South Korea|Spain|Sweden|Switzerland|Taiwan|Thailand|Tunisia|Turkey|Ukraine|United Arab Emirates|UAE|United Kingdom|UK|"
    "Uruguay|Vietnam"
)
ABROAD = re.compile(
    "|".join(rf"\b(?:{cities})\b(?:,\s*(?!(?:{STATE})\b)[\w .'-]+)?[,\s(-]+(?:{code})\b|^(?:{code})\s*[-,]\s*(?:{cities})\b" for code, cities in ABROAD.items())
    # "Regina, SK, CA": a region that is not a US state, and then a country
    + rf"|[\w .'-]+,\s*(?!(?:{STATE})\b)[A-Z]{{2}},\s*(?:CA|DE|IN|IL|GA|MA|CO|AR|ID|PA)\s*(?=$|[;|])"
    + rf"|[\w .'-]+,\s*(?:{STATE})\s*[,-]\s*(?:{COUNTRIES})\b",
    re.I,
)

# Staffing sites with US jobs often list jobs here too, sometimes as only "Pune,".
INDIA = re.compile(r"\b(India|Pune|Hyderabad|Bangalore|Bengaluru|Chennai|Mumbai|Noida|Gurgaon|Gurugram|Delhi|Kolkata)\b", re.I)

BLOCKED = re.compile(
    r"captcha|security check|confirm (that )?you(['’]re| are) (a )?human|verify (that )?you are (a )?human|access denied|unusual traffic|just a moment|"
    r"request blocked|are you a robot|checking your browser",
    re.I,
)
CLOSED = re.compile(
    r"no longer (accepting|available|open|active|posted)|"
    r"(job|position|role|posting|requisition|vacancy)( posting)? (has been|has|is|was)( now)? "
    r"(filled|closed|expired|removed)|applications? (are|is|have|has)( now)? closed",
    re.I,
)
TEMPORARY = re.compile(r"^(?:page looks broken: )?error (429|5\d\d)|^Page\.|^site blocked|timeout|net::", re.I)
DESCRIPTION = re.compile(
    r"responsibilit|qualification|requirement|description|skills|experience|duties|"
    r"what you|about the (role|job)",
    re.I,
)
# What the address of a job page usually has in it. Only used to notice a page where no job list loaded.
JOB_LINK = re.compile(r"(job|position|opening|vacanc|career|requisition|posting|opportunit)[^?#]*/[^/?#]*\w|\d{4,}", re.I)
ACCOUNT_LINK = re.compile(r"log-?in|sign-?(in|up)|register", re.I)
LISTING_PATH = re.compile(
    r"^(careers?|jobs?|all-jobs|openings|open-positions|positions|vacancies|search|"
    r"job-?search|search-?(jobs|results)|hotjobs|home|index(\.\w+)?|en|en-us)$",
    re.I,
)

# Shared by the page scripts below. HREF gives the address the browser resolved from the page or iframe.
JS_HELPERS = r"""
const HREF = a => /^https?:/.test(a.href) && !/^#(?!!?\/)/.test(a.getAttribute('href') || '') ? a.href : null;
const VISIBLE = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
const PAGER = '[class*=pagin i],[class*=pager i],[class*=paging i],[class*=page-num i],[aria-label*=pagin i]';
// Some sites use such a name for the block that holds the whole list, so a real pager must also be short.
const IN_PAGER = e => { const p = e.closest(PAGER); return !!p && (p.innerText || '').length < 300; };
const GENERIC = /^((apply|view|read|see|learn|show|more|details?|open|click|save|share|new|job|jobs|description|now|here|to|of|for|this|the|position|role)\b\W*)+$/i;
const LINES = t => (t || '').split(/[\n\t]+/).map(s => s.trim()).filter(Boolean);
const TITLE = t => LINES(t).find(s => /[a-z]{2}/i.test(s) && !GENERIC.test(s) && s.length < 200);
"""

# Reads every link in one frame, with the job title and location shown next to it.
READ_JOBS = (
    "() => {"
    + JS_HELPERS
    + r"""
const PLACE = /\b(remote|hybrid|[A-Z][a-z]+,\s*[A-Z]{2}|USA?|United States|India)\b/;
const out = [];
for (const a of document.querySelectorAll('a[href]')) {
  const href = HREF(a);
  if (!href || IN_PAGER(a)) continue;
  const heading = e => { const h = e.querySelector('h1,h2,h3,h4,h5,h6'); return h && TITLE(h.innerText); };
  let title = heading(a) || TITLE(a.innerText);
  const own = !!title;
  // Climb while the block still belongs to this one link.
  let box = a;
  while (box.parentElement && box.parentElement !== document.body) {
    const up = box.parentElement;
    if ([...up.querySelectorAll('a[href]')].some(x => HREF(x) && x.href !== href)) break;
    box = up;
    if (!title) title = heading(box) || TITLE(box.innerText);
    if (box.tagName === 'TR' || box.tagName === 'LI') break;
  }
  if (!title) continue;
  let location = '';
  if (box.tagName === 'TR') {
    const table = box.closest('table');
    const head = [...table.rows].find(r => /location|city|state|country/i.test(r.innerText));
    if (head && head !== box) location = [...head.cells]
      .map((c, i) => /location|city|state|country/i.test(c.innerText) && box.cells[i] ? box.cells[i].innerText.trim() : '')
      .filter(Boolean).join(', ');
  }
  if (!location) {
    const found = box.querySelectorAll('[class*=location i],[data-automation*=location i],[itemprop=jobLocation]');
    location = [...found].map(e => (e.innerText || '').trim()).find(Boolean) || '';
  }
  if (!location) location = LINES(box.innerText).find(s => s !== title && s.length < 80 && PLACE.test(s)) || '';
  out.push({href, title, own, location: location.replace(/\s+/g, ' ').replace(/^locations?:\s*/i, '')});
}
return out;
}"""
)

# Finds job titles that have no link and only open on click.
READ_CLICK_JOBS = (
    "() => {"
    + JS_HELPERS
    + r"""
const out = [];
for (const e of document.querySelectorAll('body *')) {
  const text = (e.innerText || '').trim();
  if (e.children.length || text.length < 3 || text.length > 150 || !VISIBLE(e) || IN_PAGER(e)) continue;
  const a = e.closest('a');
  if (a && HREF(a)) continue;
  if (!a && !e.closest('button,[role=button],[role=link],[onclick]') && getComputedStyle(e).cursor !== 'pointer') continue;
  out.push(text);
}
return out;
}"""
)

CLICK_JOB = (
    "([title, nth]) => {"
    + JS_HELPERS
    + r"""
const found = [...document.querySelectorAll('body *')].filter(e =>
  !e.children.length && (e.innerText || '').trim() === title && VISIBLE(e) && !(e.closest('a') && HREF(e.closest('a'))));
if (!found[nth]) return false;
found[nth].click();
return true;
}"""
)

# Clicks "Load more", "Next" or the next page number. Returns a key for the control it clicked, or null.
CLICK_NEXT = (
    "([page, skip]) => {"
    + JS_HELPERS
    + r"""
const MORE = /^(load more( .{1,20})?|(show|view|see) more( (jobs|results|positions|openings|roles))?|more (jobs|results|positions|openings))$/i;
const BARE = /^(show|view|see) more$/i;  // also used for "read more" links, so it needs extra checks
const NEXT = /^(next( page| results)?|go to next page)?\s*[›»>→]*$/i;
const found = [];
const controls = [...document.querySelectorAll('a,button,[role=button],input[type=button],input[type=submit]')];
const spans = [...document.querySelectorAll('span,div')].filter(e => !e.children.length && /^load more/i.test((e.innerText || '').trim())
  && getComputedStyle(e).cursor === 'pointer' && !e.closest('a,button,[role=button]'));
const bare = controls.filter(e => VISIBLE(e) && BARE.test((e.innerText || '').trim())).length;
for (const e of [...controls, ...spans]) {
  if (!VISIBLE(e) || e.disabled || e.closest('[aria-disabled=true],.disabled,[class*=carousel i],[class*=slick i],[class*=swiper i],[class*=slider i]')) continue;
  const text = LINES(e.innerText || e.value);
  if (text.some(t => /^(\.{2,}|…)$/.test(t))) continue;  // "..." only shows more page numbers
  const names = [...text, (e.getAttribute('aria-label') || '').trim(), (e.title || '').trim()].filter(Boolean);
  const leaves = e.tagName === 'A' && HREF(e);
  let rank = -1;
  if (names.some(n => MORE.test(n) && !(BARE.test(n) && (leaves || bare > 1)))) rank = 0;
  else if (e.rel === 'next' || names.some(n => NEXT.test(n))) rank = names.every(n => /^(»|>>)$/.test(n)) ? 3 : 1;  // » can mean "last page"
  else if (names.some(n => n.toLowerCase().replace(/^page /, '') === String(page)) && (IN_PAGER(e) || /Page\$/.test(e.getAttribute('href') || ''))) rank = 2;
  if (rank < 0) continue;
  const key = [rank, IN_PAGER(e) ? 'pager' : '', e.tagName, e.className, e.getAttribute('href'), text].join('|');
  if (!skip.includes(key)) found.push([rank, key, e]);
}
found.sort((x, y) => x[0] - y[0]);
if (!found.length) return null;
found[0][2].click();
return found[0][1];
}"""
)

READ_DETAIL = (
    "() => {"
    + JS_HELPERS
    + r"""
const post = {};
const visit = x => {
  if (Array.isArray(x)) return x.forEach(visit);
  if (!x || typeof x !== 'object') return;
  if ([].concat(x['@type']).includes('JobPosting')) {
    const org = x.hiringOrganization;
    post.company = typeof org === 'string' ? org : (org || {}).name || '';
    post.location = [].concat(x.jobLocation || []).map(l => {
      const a = l.address || {};
      return typeof a === 'string' ? a : [a.addressLocality, a.addressRegion, (a.addressCountry || {}).name || a.addressCountry].filter(Boolean).join(', ');
    }).join('; ');
    const d = String(x.datePosted || '').match(/^(\d{4})-?(\d{1,2})-?(\d{1,2})/);
    post.posted = d ? [d[1], d[2].padStart(2, 0), d[3].padStart(2, 0)].join('-') : '';
    const pay = x.baseSalary || {}, value = typeof pay.value === 'object' ? pay.value || {} : {minValue: pay.value};
    post.pay = [value.minValue || value.value, value.maxValue, value.unitText || pay.unitText, pay.currency || value.currency].map(v => String(v ?? ''));
  }
  visit(x['@graph']);
};
for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
  try { visit(JSON.parse(s.textContent)); } catch (e) {}
  // Read the closing date from the raw text, because some sites write broken JSON or dates like 2025-7-9.
  const d = /JobPosting/.test(s.textContent) && s.textContent.match(/"validThrough"\s*:\s*"(\d{4})-?(\d{1,2})-?(\d{1,2})/);
  // One extra day, because the date often has no time or time zone.
  if (d && Date.UTC(d[1], d[2] - 1, +d[3] + 2) < Date.now()) post.closed = d.slice(1).join('-');
}
const site = document.querySelector('meta[property="og:site_name"]');
const plain = [];  // text that is not part of a link
const walk = document.createTreeWalker(document.body || document, NodeFilter.SHOW_TEXT);
while (walk.nextNode()) {
  const t = walk.currentNode, e = t.parentElement;
  if (t.data.trim() && e && !e.closest('a,script,style,noscript') && VISIBLE(e)) plain.push(t.data.trim());
}
// The job text without the choices of drop-down lists, such as every clearance level in an application form.
const lists = [...document.querySelectorAll('select')].map(s => [s, s.style.display]);
for (const [s] of lists) s.style.display = 'none';
const jobText = document.body ? document.body.innerText : '';
for (const [s, old] of lists) s.style.display = old;
// The job text also without the menus and footer of the site.
const menus = [...document.querySelectorAll('select,nav,footer,[role=navigation],[role=contentinfo],body > header')].map(m => [m, m.style.display]);
for (const [m] of menus) m.style.display = 'none';
const mainText = document.body ? document.body.innerText : '';
for (const [m, old] of menus) m.style.display = old;
const APPLY = /\bapply\b(?!\s+(filter|search))|submit (your )?application|i'?m interested/i;
return {
  headings: [document.title, ...[...document.querySelectorAll('h1,h2,h3,h4')].filter(VISIBLE).map(h => h.innerText)],
  text: document.body ? document.body.innerText : '',
  plain,
  jobText,
  mainText,
  apply: [...document.querySelectorAll('a,button,[role=button],input[type=button],input[type=submit]')]
    .some(e => VISIBLE(e) && APPLY.test(e.innerText || e.value || e.getAttribute('aria-label') || ''))
    || !!document.querySelector('form input[type=file]'),
  password: [...document.querySelectorAll('input[type=password]')].some(VISIBLE),
  company: post.company || (site ? site.content : ''),
  location: post.location || '',
  closed: post.closed || '',
  posted: post.posted || '',
  pay: post.pay || '',
};
}"""
)


# ---------- stopping ----------

stop_requested = False


def request_stop(signum, frame):
    global stop_requested
    if stop_requested:
        raise KeyboardInterrupt
    stop_requested = True
    print("\nStopping. Finishing the current step, then closing the browser...", flush=True)


def check_stop():
    if stop_requested:
        raise KeyboardInterrupt


def pause(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        check_stop()
        time.sleep(0.5)


# ---------- matching ----------


def words(text):
    return re.findall(r"[a-z0-9+#]+", text.lower())


def title_matches(job_title, wanted):
    """All words of wanted are in job_title. "cybersecurity" and "cyber security" count as the same."""
    title, need = words(job_title), words(wanted)
    have = set(title) | {first + second for first, second in zip(title, title[1:], strict=False)}
    for first, second in zip(need, need[1:], strict=False):
        if first + second in have:
            have |= {first, second}
    return all(w in have for w in need)


def matched_titles(job_title, lines):
    """The lines of jobs.txt that fit this job. Words on a line that starts with "-" are ignored in the job title."""
    for line in lines:
        if line.startswith("-"):
            job_title = re.sub(r"\b" + r"\W+".join(words(line)) + r"s?\b", " ", job_title, flags=re.I)
    return [t for t in lines if not t.startswith("-") and title_matches(job_title, t)]


def location_matches(job_location, wanted):
    """A job that shows no location, or only says remote, is kept. So is "Charlotte,", where the state is missing."""
    if not re.sub(r"\b(100(?=%)|remote|hybrid|onsite|on-site|rm)\b|\W", "", job_location, flags=re.I):
        return True
    if wanted.lower() in US_NAMES:
        no_state = job_location.strip().endswith(",") and not INDIA.search(job_location)
        return no_state or bool(US_PATTERN.search(ABROAD.sub("", job_location)))
    return bool(re.search(r"\b" + re.escape(wanted) + r"\b", job_location, re.I))


def squash(text):
    return re.sub(r"[\W_]+", "", text.lower())


def addresses(host):
    """The addresses behind a name, or none if one of them is inside this computer or its home network, which no job page has."""
    found = {ipaddress.ip_address(address[0].split("%")[0]) for *_, address in socket.getaddrinfo(host, None)}
    found = {getattr(ip, "ipv4_mapped", None) or ip for ip in found}
    safe = all(ip.is_global for ip in found) and not host.lower().rstrip(".").endswith(".ts.net")
    return sorted(map(str, found), key=lambda ip: ":" in ip) if safe else []  # the old kind of address first, it works everywhere


def is_private(url):
    try:
        return not addresses(urlsplit(url).hostname)
    except (OSError, UnicodeError):
        return False  # the browser will report that the site does not exist


class Gate(socketserver.StreamRequestHandler):
    """Every connection of the browser goes through here, also of a redirect or a frame. Only public addresses are let through."""

    timeout, rbufsize = 30, 0

    def handle(self):
        method, target, version = self.rfile.readline(65537).decode("latin1").split()
        headers = []
        while (line := self.rfile.readline(65537)) not in (b"\r\n", b"\n", b""):
            if not re.match(rb"(proxy-)?connection:", line, re.I):
                headers.append(line)
        url = urlsplit("//" + target if method == "CONNECT" else target)
        for address in addresses(url.hostname):
            try:
                site = socket.create_connection((address, url.port or 80), 10)
                break
            except OSError:
                pass
        else:
            return self.wfile.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        with site:
            site.settimeout(None)
            self.connection.settimeout(None)
            if method == "CONNECT":
                self.wfile.write(b"HTTP/1.1 200 OK\r\n\r\n")
            else:
                path = (url.path or "/") + ("?" + url.query if url.query else "")
                site.sendall(f"{method} {path} {version}\r\n".encode("latin1") + b"".join(headers) + b"Connection: close\r\n\r\n")
            threading.Thread(target=self.copy, args=(self.connection.recv, site), daemon=True).start()
            self.copy(site.recv, self.connection)

    def copy(self, read, to):
        try:
            while data := read(65536):
                to.sendall(data)
            to.shutdown(socket.SHUT_WR)
        except OSError:  # one side is gone
            pass


class GateServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 128

    def handle_error(self, *args):  # a name that does not exist, or a page that was closed. The browser reports it.
        pass


@functools.cache
def gate():
    """Starts the gate once, on a free port that only this computer can reach."""
    server = GateServer(("127.0.0.1", 0), Gate)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


def launch(playwright):
    """The browser for every page. On Windows it runs in a sandbox, so a bad page cannot reach the files of this computer."""
    return playwright.chromium.launch(handle_sigint=False, chromium_sandbox=os.name == "nt", proxy={"server": gate(), "bypass": "<-loopback>"})


def link_key(url):
    """Used only to compare links. The saved link is never changed."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if not re.match(r"utm_|__h|gh_src|gclid|fbclid", k)]
    fragment = parts.fragment if "/" in parts.fragment else ""
    return "|".join([parts.netloc.lower(), parts.path.rstrip("/"), urlencode(query), fragment])


NUMBERS = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen".split()
YEARS = re.compile(
    r"(?<![\d.$])(\d{1,2})\s*\+?(?:\s*(?:-|–|—|to)\s*\d{1,2})?\s*\+?\s*(?:or more |plus )?(?:years?|yrs?)\b(?!\W+(?:degree|college|contract|old|program|of\W+age|(?:or|and)\W+older))",
    re.I,
)
USED_FOR = re.compile(
    r"(?<!within )(?<!next )(?<!last )(?<!past )(?<!every )(?<!first )(?<![\d.$])\b\d{1,2}\s*(?:years?|yrs?)\W+(?:in|with|working|as)\b"
    r"(?!\W+(?:a row|total|length|advance|business|college|school|the (?:future|past|company|us)|us|our)\b)",
    re.I,
)  # "2 years in a SOC"
OPTIONAL = re.compile(r"prefer|nice to have|desired|desirable|bonus|\bplus\b(?! years)|\bpluses\b|a big plus|ideally", re.I)
NEEDED = re.compile(r"requir|qualif|must have|minimum|basic|responsib|what you|skills|benefits|about", re.I)
COMPANY_AGE = re.compile(r"we have|we've|has been|founded|in business|serving|history|for (over|more than|nearly)", re.I)
CITIZEN = re.compile(r"\b(US|USA|United States|American)\W+citizen|citizenship\W+(is |are )?(required|needed|must)|must be (a )?citizen|\bUSC only", re.I)
NOT_ONLY_CITIZEN = re.compile(
    r"regardless|without regard|discriminat|citizenship status|green card|permanent resident|\bGC\b|\bEAD\b|H-?1B|"
    r"not (be )?(required|needed)|no citizenship|or authorized|citizenship and immigration|(not|n['’]t) require\b(?:(?!requir|must)[^.;]){0,40}citizen|\bnon\W?citizen",
    re.I,
)
CLEARANCE = re.compile(
    r"\b(security|secret|government|federal|DoD|DoE|active|public trust|level|obtain\w*( and maintain)?( an?)?)\W+clearance|"
    r"clearance\W+(is |level )?(required|needed)|clearance(\W+level)?\s*:|\bTS clearance|"
    r"\b(obtain|maintain|hold|possess|current|active(?! directory))\b[^.;]{0,40}\b(?-i:Secret|SECRET)\b(?! (key|manage|server|stor|scan))|"
    r"\bTS\W?SCI|top secret|\bpolygraph|\bpublic trust\b|\b[LQ] clearance",
    re.I,
)
US_PERSON = re.compile(
    r"\b(must be|to be|only|qualify|eligible)\W+(\w+\W+){0,2}US persons?\b|\bUS persons?\b[^.;]{0,40}\b(ITAR|EAR|only|required|status)\b", re.I
)
NO_CLEARANCE = re.compile(
    r"(not|n['’]t) require\b(?:(?!requir|must)[^.;]){0,40}clearance|\bRACF\b|\bACF2\b|not (be )?(required|needed)|no (security |active )?clearance|clearance\W+(level\W+)?(none|n/a|not?\b)",
    re.I,
)


def requirements(text):
    """(years of experience, what else is required) as the job text states them. Things it only prefers do not count."""
    text = text.replace("\xa0", " ")
    text = re.sub(r"\n[ \t]*security clearance[ \t*]*(?=\n)", "", text, flags=re.I)  # the name of an empty form field
    text = re.sub(r"(clearance(?: level)?[ \t]*:)\s*\n\s*(?!.*:[ \t]*(?:\n|$))", r"\1 ", text, flags=re.I)  # its value is on the next line
    text = re.sub(r"clearance(?: level)?[ \t]*:[ \t]*(?=\n)", "", text, flags=re.I)
    text = re.sub(r"\bU\.\s?S\.(\s?A\.)?", "US", text)
    text = re.sub(
        r"\b(%s)\b(\s*\(\d+\))?(?=\W{0,3}(?:or more |plus |to \w+ )?(?:years|yrs))" % "|".join(NUMBERS),
        lambda m: str(NUMBERS.index(m.group(1).lower())),
        text,
        flags=re.I,
    )
    text = re.sub(
        r"\b(1[2-9]|[2-9]\d)(?=\+?\W{0,2}months?\b[^.;\n]{0,40}\bexperience)(\+?)\W{0,2}months?",
        lambda m: f"{int(m.group(1)) // 12}{m.group(2)} years",
        text,
        flags=re.I,
    )
    text = re.sub(r"\((\d+)\+?\)(?=\s*(?:or more |plus )?(?:years|yrs))", r"\1", text)
    years, needs, optional_part = [], set(), False
    for line in re.split(r"\n+|(?<=[.;!?])\s+", text):
        line = line.strip()
        if re.match(r"experience desired", line, re.I):  # one site puts its required years under this heading
            optional_part = False
            line = line[18:]
        elif line.endswith("."):  # a sentence, so what it prefers is only in this line
            optional_part = optional_part and not NEEDED.search(line)
        elif len(line) < 60 and not YEARS.search(line):  # may be the heading of a part
            optional_part = bool(OPTIONAL.search(line)) or (optional_part and not NEEDED.search(line))
        if OPTIONAL.search(line) or optional_part:
            continue
        found, end = [], 0
        for m in YEARS.finditer(line):
            n, between, end = int(m.group(1)), line[end : m.start()], m.end()
            if n > 20 or re.search(r"\bage\b[^.;]{0,20}$", line[: m.start()], re.I):
                continue
            if found and re.search(r"\bor\b[^,;]{0,40}$", between, re.I):
                n = min(n, found.pop())  # "4 years with a degree, or 8 years without" asks for 4
            found.append(n)
        if found and not COMPANY_AGE.search(line) and (re.search(r"experience|\bexp\b|\d\s*\+|minimum|at least", line, re.I) or USED_FOR.search(line)):
            years.append(max(found))
        if CITIZEN.search(line) and not NOT_ONLY_CITIZEN.search(line):
            needs.add("US citizenship")
        if US_PERSON.search(line) and "US citizenship" not in needs:
            needs.add("US person status")
        if CLEARANCE.search(line) and not NO_CLEARANCE.search(line):
            needs.add("security clearance")
    return str(max(years)) if years else "", "; ".join(sorted(needs))


VISA = re.compile(r"\bvisas?\b|\bH-?1-?B|immigration|work (authori[sz]ation|permit)|employment", re.I)
SPONSOR = re.compile(r"\bsponsor(s|ed|ing|ships?)?\b", re.I)
NO_SPONSOR = re.compile(r"\b(no|not|non|without|unable|cannot|can't|won't|don't|doesn't|isn't|aren't|never|neither|nor|unavailable|ineligible)\b", re.I)
CANNOT_SPONSOR = re.compile(r"\b(cannot|can't|not|unable to|won't|don't|doesn't)\W+(\w+\W+){0,2}sponsor\b", re.I)
OFFERS = re.compile(
    r"\b(we|will|can|may|do|does|able|willing|open|happy|company|employer|client)\b[^?]{0,60}\bsponsor(s|ing)?\b|"
    r"sponsorship\W+(is |are |may be |can be |will be )?(available|offered|provided|possible|considered|yes)\b|"
    r"\b(offers?|offering|provides?|providing|available|eligible)\b[^?]{0,40}\bsponsorship",
    re.I,
)
TAKES_H1B = re.compile(r"H-?1-?B\b[^.?]{0,40}\b(welcome|accepted|considered|transfers?|ok|okay)\b", re.I)
ASKS = re.compile(r"\?|\b(do|will|would|are) you\b|\bI (will|do|am|require)\b", re.I)


def sponsorship(text):
    """Yes, No or Not stated: whether the job text says that the company sponsors a visa. One "no" counts more than a "yes"."""
    text = text.replace("\xa0", " ").replace("’", "'")
    text = re.sub(r"(sponsor\w*[^\n]{0,30}:)\s*\n\s*", r"\1 ", text, flags=re.I)  # its value is on the next line
    said = set()
    for line in re.split(r"\n+|(?<=[.;!?])\s+", text):
        if ASKS.search(line) or re.search(r"clearance|(executive|leadership|project|business) sponsor", line, re.I):
            continue
        about = SPONSOR.search(line) and (VISA.search(line) or re.search("sponsorship", line, re.I))
        if (about or re.search(r"\bH-?1(-?B\b| visa)", line, re.I)) and NO_SPONSOR.search(line) or CANNOT_SPONSOR.search(line):
            said.add("No")
        elif about and OFFERS.search(line) or TAKES_H1B.search(line):
            said.add("Yes")
    return "No" if "No" in said else "Yes" if said else "Not stated"


PAY = re.compile(
    r"\$\s?(\d[\d,]*(?:\.\d+)?)\s?(k\b)?(\s*(?:-|–|—|to|and)\s*\$?\s?\d[\d,]*(?:\.\d+)?\s?(?:k\b)?)?(?:\s*USD)?"
    r"(\s*(?:(?:per|an?|/)\s*(?:hour|hr|year|yr|annum)\b|hourly|annually|yearly))?",
    re.I,
)
NOT_PAY = re.compile(r"revenue|sales|budget|assets|fund|valu|insur|coverage|401|reimburs|million|billion", re.I)


def pay_of(said, text):
    """The pay as the job page states it for search engines, or else in its text. Empty when it is not clear."""
    if said and said[3].upper() in ("USD", ""):
        try:
            amounts = [f"${float(n):,.2f}".removesuffix(".00") for n in dict.fromkeys(said[:2]) if n and float(n) > 1]
        except ValueError:
            amounts = []
        unit = {"HOUR": " an hour", "YEAR": " a year"}.get(said[2].upper().removesuffix("LY"))
        if amounts and unit:
            return " - ".join(amounts) + unit
    for line in text.splitlines():
        if NOT_PAY.search(line) or not re.search(r"salary|pay\b|compensation|\brate|\bbase\b|hour|\bhr\b|year|annual", line, re.I):
            continue
        for m in PAY.finditer(line):
            amount = float(m[1].replace(",", "")) * (1000 if m[2] or re.search(r"\dk\b", m[3] or "", re.I) else 1)
            hourly = re.search("hour|hr", m[4] or "", re.I)
            if (m[3] or m[4]) and (10 <= amount <= 500 if hourly else 15000 <= amount <= 2000000):
                return re.sub(r"\s+", " ", m[0]).strip()
    return ""


def job_keys(row):
    """Two ways to know a job again: its link, and company|title|job number, which still fits if the site changes the link."""
    link = link_key(row["direct link"])
    numbers = re.findall(r"\d{5,}", link.partition("|")[2])  # all of them, because the longest can be the number of the company
    return {link, "|".join([squash(row["company"]), squash(row["job title"]), "-".join(numbers) or link])}


# ---------- finding jobs ----------

BOARDS = {
    "greenhouse": re.compile(r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?(?:[^\"'\s]*&)?for=)?([\w-]+)"),
    "lever": re.compile(r"jobs\.lever\.co/([\w.-]+)"),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)"),
    "workday": re.compile(r"\b([\w-]+\.wd\d+\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?(?!wday/)[\w-]+)"),
}
BOARD_API = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{}/jobs",
    "lever": "https://api.lever.co/v0/postings/{}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{}",
}


def find_board(text):
    """The single job board named in text, or None."""
    found = {(kind, name) for kind, pattern in BOARDS.items() for name in pattern.findall(text) if name != "embed"}
    return found.pop() if len(found) == 1 else None


def read_board(context, board):
    kind, name = board
    if kind == "workday":
        return read_workday(context, name)
    response = context.request.get(BOARD_API[kind].format(name), timeout=30000)
    if not response.ok:
        raise RuntimeError(f"{kind} API answered {response.status} for {name}")
    data = response.json()
    if kind == "greenhouse":
        return [
            {"href": j["absolute_url"], "title": j["title"], "location": (j.get("location") or {}).get("name") or "", "company": j.get("company_name") or name}
            for j in data["jobs"]
        ]
    if kind == "lever":
        return [
            {
                "href": j["hostedUrl"],
                "title": j["text"],
                "company": name,
                "location": ", ".join(filter(None, [(j.get("categories") or {}).get("location"), j.get("country")])),
            }
            for j in data
        ]
    return [
        {
            "href": j["jobUrl"],
            "title": j["title"],
            "company": name,
            "location": ", ".join(filter(None, [j.get("location"), ((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry")])),
        }
        for j in data["jobs"]
        if j.get("isListed", True)
    ]


def read_workday(context, name):
    """Asks the same address as the list on the page itself, which gives 20 jobs at a time."""
    host, site = name.split("/")[0], name.split("/")[-1]
    jobs, deadline = {}, time.monotonic() + SITE_MINUTES * 60
    while time.monotonic() < deadline:
        ask = {"appliedFacets": {}, "limit": 20, "offset": len(jobs), "searchText": ""}
        response = context.request.post(f"https://{host}/wday/cxs/{host.split('.')[0]}/{site}/jobs", data=ask, timeout=30000)
        if not response.ok:
            raise RuntimeError(f"workday answered {response.status} for {site}")
        found = {j["externalPath"]: j for j in response.json()["jobPostings"] if j.get("externalPath")}
        if not found.keys() - jobs.keys():
            break
        jobs.update(found)
        pause(PAGE_GAP)
    return [
        {
            "href": f"https://{name}{path}",
            "title": j["title"],
            "location": "" if re.fullmatch(r"\d+ Locations", j.get("locationsText") or "") else j.get("locationsText") or "",  # the job page names them
        }
        for path, j in jobs.items()
    ]


def in_frames(page, script, arg=None):
    """Run script in the page and every iframe. Frames that are loading or gone are skipped."""
    results = []
    for frame in page.frames:
        try:
            results.append((frame, frame.evaluate(script, arg)))
        except PlaywrightError as error:
            if re.search(r"(Type|Reference|Syntax)Error", str(error)):
                raise  # a mistake in the script, not a loading frame
    return results


def read_jobs(page):
    return [job for _, jobs in in_frames(page, READ_JOBS) for job in jobs]


def page_items(page):
    """Links and click-only titles on the page, to tell whether a new page of jobs has loaded."""
    return {job["href"] for job in read_jobs(page)} | {t for _, texts in in_frames(page, READ_CLICK_JOBS) for t in texts}


def open_listing(page, url):
    response = page.goto(url, wait_until="domcontentloaded", timeout=60000)
    if response and response.status >= 400:
        raise RuntimeError(
            f"site answered with error {response.status}"
            + (" (blocked or needs a login)" if response.status in (401, 403) else "")
            + (" (too many requests)" if response.status == 429 else "")
        )
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except PlaywrightError:
        pass  # chat widgets can keep the network busy forever
    count = -1
    for _ in range(15):
        check_stop()
        now = len(page_items(page))
        if now and now == count:
            return
        count = now
        page.wait_for_timeout(1000)


def shows_title(frames, title):
    """The title is in a heading, or in a short text of its own that is not a link to another job."""
    wanted = squash(title.rstrip(". …"))
    for d in frames:
        if any(wanted in squash(h) for h in d["headings"]):
            return True
        if any(wanted in squash(t) and len(t) < len(title) + 40 for t in d["plain"]):
            return True
    return False


def place_on_page(frames, title):
    """The location a job page shows after a "Location" label, or as "City, State" just below the title."""
    for d in frames:
        texts = d["plain"]
        for i, t in enumerate(texts):
            label = re.match(r"(?:job )?location\s*:?\s*(.*)$", t, re.I)
            if label and len(t) < 80:
                return label.group(1) or " ".join(texts[i + 1 : i + 2])[:80]
            if squash(title) in squash(t) and len(t) < len(title) + 40:
                for near in texts[i + 1 : i + 6]:
                    if re.fullmatch(r"[A-Z][A-Za-z .'-]{2,30},[A-Za-z ]{0,25}", near):
                        return near.strip()
    return ""


def wait_until_loaded(page, items, seen):
    """A stray link can change before the jobs do. Wait until several links are new and the list has stopped changing."""
    for _ in range(20):
        check_stop()
        now = items(page) - seen
        page.wait_for_timeout(300)
        if len(now) > 2 and items(page) - seen == now:
            break


def go_to_next_page(page, page_no, seen, skip):
    """Click to page_no and wait for jobs not in seen. Returns "new", "same" or "end"."""
    # Lists whose jobs have no links are compared by their titles instead.
    items = page_items if not any(s.startswith("http") for s in seen) else lambda p: {job["href"] for job in read_jobs(p)}
    while True:
        clicked = None
        # The button can be missing for a moment while the list reloads. Wait longer on a list that had one.
        for _ in range(40 if page_no > 2 else 12):
            check_stop()
            for frame in page.frames:
                try:
                    clicked = clicked or frame.evaluate(CLICK_NEXT, [page_no, skip])
                except PlaywrightError:
                    pass
            if clicked:
                break
            # No button. Some lists load more when scrolled to the end.
            in_frames(page, "() => window.scrollTo(0, document.documentElement.scrollHeight)")
            page.wait_for_timeout(250)
            if items(page) - seen:
                wait_until_loaded(page, items, seen)
                return "new"
        for _ in range(40 if clicked else 0):
            check_stop()
            page.wait_for_timeout(250)
            if items(page) - seen:
                wait_until_loaded(page, items, seen)
                return "new"
        if not clicked:
            return "end"
        if page_no > 2:
            return "same"
        skip.append(clicked)  # the first click did nothing, so it was not the list's button


def read_site(context, source, titles, fail):
    """All jobs on a page, following "Load more", page numbers and iframes."""
    board = find_board(source)
    if board:
        try:
            return read_board(context, board)
        except Exception as error:
            check_stop()
            log.warning("  %s. Reading the page instead.", error)

    page = context.new_page()
    errors = set()  # refused background requests, which can leave the list empty or short
    page.on(
        "response",
        lambda x: (
            errors.add(x.status)
            if (x.status == 429 or x.status >= 500) and x.request.resource_type in ("xhr", "fetch") and urlsplit(x.url).netloc == urlsplit(page.url).netloc
            else None
        ),
    )
    try:
        open_listing(page, source)
        urls = (
            " ".join(f.url for f in page.frames)
            + " "
            + " ".join(
                u for _, found in in_frames(page, "() => [...document.querySelectorAll('a[href],script[src]')].map(e => e.href || e.src)") for u in found
            )
        )
        found = find_board(urls)
        if found and found != board:
            try:
                return read_board(context, found)
            except Exception as error:
                log.warning("  %s. Reading the page instead.", error)

        jobs, click_jobs, seen, skip, misses = {}, [], set(), [], 0
        first, before, turned = page_items(page), [], time.monotonic()
        deadline = turned + SITE_MINUTES * 60
        for page_no in range(1, MAX_PAGES + 1):
            found = read_jobs(page)
            for job in found:
                if job["href"] not in jobs or (job["own"] and not jobs[job["href"]]["own"]):
                    jobs[job["href"]] = job
            linked = {squash(job["title"]) for job in found}
            on_page = [t for _, texts in in_frames(page, READ_CLICK_JOBS) for t in texts if squash(t) not in linked and matched_titles(t, titles)]
            items = page_items(page)
            grows = page_no > 1 and first <= items  # "Load more" keeps the earlier jobs on the page
            for i, title in enumerate(on_page):
                if not grows or i >= len(before):
                    click_jobs.append((page_no, title, on_page[:i].count(title)))
            before = on_page
            if page_no % 25 == 0:
                log.info("  page %d, %d links so far: %s", page_no, len(jobs), source)
            seen |= items
            pause(turned + (CHECK_GAP if 429 in errors else PAGE_GAP) - time.monotonic())
            turned = time.monotonic()
            if time.monotonic() > deadline:
                fail(source, "", f"stopped after {SITE_MINUTES} minutes at page {page_no}, later pages were not read")
                break
            state = go_to_next_page(page, page_no + 1, seen, skip)
            misses = misses + 1 if state == "same" else 0
            if misses == 3:
                fail(source, "", f"list stopped loading new jobs after page {page_no - 2}, later pages may be missing")
            if state == "end" and page_no == 1 and any(k.startswith("0|") or "|pager|" in k for k in skip):
                fail(source, "", "the button for more jobs did not load any, later pages may be missing")
            if state == "end" or misses == 3:
                break
        else:
            fail(source, "", f"stopped after {MAX_PAGES} pages")
        log.info("  read %d page(s), %d links: %s", page_no, len(jobs), source)
        if errors:
            fail(source, "", f"part of the page answered with error {sorted(errors)}, some jobs may be missing")

        if not click_jobs and not any(matched_titles(j["title"], titles) for j in jobs.values()):
            details = [d for _, d in in_frames(page, READ_DETAIL)]
            text = "\n".join(d["text"] for d in details)
            if len(text) < 3000 and BLOCKED.search(text):
                raise RuntimeError("site blocked the scanner")
            links = [urlsplit(u)._replace(scheme="", netloc="").geturl() for u in jobs if not is_listing(u, source)]
            if not any(JOB_LINK.search(u) and not ACCOUNT_LINK.search(u) for u in links):
                if any(d["password"] for d in details):
                    raise RuntimeError("needs a login")
                raise RuntimeError("no job list found on the page")
    finally:
        page.close()

    result = list(jobs.values())
    for page_no, title, nth in click_jobs:
        try:
            result.append({"href": click_for_url(context, source, page_no, title, nth), "title": title, "location": ""})
        except (PlaywrightError, RuntimeError) as error:
            fail(source, "", f'"{title}" has no link: {first_line(error)}')
    return result


def click_for_url(context, source, page_no, title, nth):
    """Open the list again, click the job and return the address the browser went to."""
    page = context.new_page()
    opened = []
    try:
        open_listing(page, source)
        seen, skip = page_items(page), []
        for number in range(2, page_no + 1):
            go_to_next_page(page, number, seen, skip)
            seen |= page_items(page)
        before = page.url
        page.on("popup", opened.append)
        if not any(done for _, done in in_frames(page, CLICK_JOB, [title, nth])):
            raise RuntimeError("could not find it again to click it")
        for _ in range(40):
            check_stop()
            page.wait_for_timeout(250)
            url = opened[0].url if opened else page.url
            if url not in (before, "about:blank", ""):
                return url
        raise RuntimeError("clicking it did not open a new address")
    finally:
        for popup in opened:
            popup.close()
        page.close()


# ---------- checking one job link ----------


def check_job(browser, job, source):
    """Open the link in a fresh session. Returns (reason it failed or None, details)."""
    if is_listing(job["href"], source):
        return "link is a home or listing page", None
    if is_private(job["href"]):
        return "link leads to a private network", None
    context = browser.new_context(accept_downloads=False)
    try:
        page = context.new_page()
        broken = []  # the site's own style files that did not load, which leaves the page unreadable
        page.on(
            "response",
            lambda r: r.status >= 400 and r.request.resource_type == "stylesheet" and urlsplit(r.url).netloc == urlsplit(page.url).netloc and broken.append(r),
        )
        response = page.goto(job["href"], wait_until="domcontentloaded", timeout=60000)
        if response and response.status >= 400:
            return f"error {response.status}" + (" (too many requests)" if response.status == 429 else ""), None
        reason = info = None
        for _ in range(30):  # up to 15 seconds for the page to finish loading
            check_stop()
            page.wait_for_timeout(500)
            frames = [d for _, d in in_frames(page, READ_DETAIL)]
            text = "\n".join(d["text"] for d in frames)
            info = {k: next((d[k] for d in frames if d[k]), "") for k in ("company", "location", "posted")}
            if is_listing(page.url, source):
                reason = "redirected to a home or listing page"
            elif not shows_title(frames, job["title"]):
                reason = "page does not show the same job title"
                if any(d["password"] for d in frames):
                    reason = "needs a login"
                elif BLOCKED.search(text):
                    reason = "site blocked the scanner"
            elif CLOSED.search(text):
                return f'job is closed: "{CLOSED.search(text).group(0)}"', info
            elif len(text) < 500 or len({m.group(0).lower() for m in DESCRIPTION.finditer(text)}) < 2:
                reason = "no job description found"
            elif not any(d["apply"] for d in frames):
                reason = "no Apply button or form found"
            elif any(d["closed"] for d in frames):
                return "job closed on " + next(d["closed"] for d in frames if d["closed"]), info
            else:
                page.wait_for_timeout(2000)  # style files can load last
                if broken:
                    return f"page looks broken: error {broken[0].status} for its style file {broken[0].url}", info
                info["location"] = info["location"] or place_on_page(frames, job["title"])
                job_text = job["title"] + "\n" + "\n".join(d["jobText"] for d in frames)
                (info["years"], info["requires"]), info["sponsorship"] = requirements(job_text), sponsorship(job_text)
                info["pay"] = pay_of(next((d["pay"] for d in frames if d["pay"]), None), job_text)
                texts = ["\n".join(d[k] for d in frames) for k in ("mainText", "jobText")]
                info["text"] = re.sub(r"[^\S\n]+", " ", re.sub(r"\n\s*\n+", "\n\n", texts[len(texts[0]) < 500])).strip()
                info["location"] = re.sub(r"\[address\w+\],?\s*", "", info["location"])  # an unfilled template on some pages
                return None, info
        return reason, info
    except PlaywrightError as error:
        return first_line(error), None
    finally:
        context.close()


def is_listing(url, source):
    if link_key(url) == link_key(source):
        return True
    parts = urlsplit(url)
    last = parts.path.rstrip("/").rsplit("/", 1)[-1]
    has_id = re.search(r"\d{3,}", parts.query + parts.fragment)
    return (not last or bool(LISTING_PATH.match(last))) and not has_id


def first_line(error):
    return str(error).strip().splitlines()[0]


# ---------- files ----------


def read_lines(name):
    lines = [s.strip() for s in (HERE / name).read_text(encoding="utf-8-sig").splitlines()]
    return list(dict.fromkeys(s for s in lines if s))


def write_csv(name, fields, rows):
    """Write to a temporary file first, so a stop never leaves half a file."""
    temp = HERE / (name + ".tmp")
    with open(temp, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fields)
        writer.writeheader()
        writer.writerows(rows)
    try:
        os.replace(temp, HERE / name)
    except PermissionError:
        log.warning("%s is open in another program. Results are in %s until you close it.", name, temp.name)


def load_jobs(name="jobs.csv"):
    path = HERE / name
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        return {link_key(row["direct link"]): row for row in csv.DictReader(f)}


# ---------- one scan ----------


def scan(location):
    titles, sources = read_lines("jobs.txt"), read_lines("links.txt")
    seen_file = HERE / "seen_links.txt"
    seen = {link_key(u) for u in read_lines("seen_links.txt")} if seen_file.exists() else set()
    # Rows from the last scan stay in jobs.csv until this scan ends, so a stop halfway loses nothing.
    previous = load_jobs()
    rows = {key: {**row, "status": "SEEN"} for key, row in previous.items()}
    if rows:
        write_csv("jobs.csv", JOB_FIELDS, rows.values())
    # A job is NEW only if no earlier scan found it and it is not marked in applied.csv.
    known_file = HERE / "seen_jobs.txt"
    seen |= set(read_lines("seen_jobs.txt")) if known_file.exists() else set()
    for row in load_jobs("applied.csv").values():
        seen |= job_keys(row)
    earlier = set().union(*(job_keys(row) for row in previous.values())) - seen
    seen |= earlier
    with open(known_file, "a", encoding="utf-8") as f:
        f.writelines(key + "\n" for key in sorted(earlier))
    failures, confirmed, checked = [], {}, {}  # checked: link key -> reason it failed, or None
    lock = threading.Lock()  # sites are read at the same time and share the lists above

    def fail(source, link, reason):
        check_stop()  # errors caused by stopping are not failures of the site
        log.info("  failed: %s %s", link or source, reason)
        with lock:
            failures.append({"source link": source, "job link": link, "reason": reason})
            write_csv("failed.csv", FAILED_FIELDS, failures)

    def scan_site(browser, source):
        log.info("Reading %s", source)
        context = browser.new_context(accept_downloads=False)
        try:
            jobs = read_site(context, source, titles, fail)
        except Exception as error:
            fail(source, "", first_line(error))
            jobs = []
        finally:
            context.close()

        for job in jobs:
            check_stop()
            matched = matched_titles(job["title"], titles)
            key = link_key(job["href"])
            if not matched or not location_matches(job["location"], location):
                continue
            with lock:
                if key in checked:
                    continue
                checked[key] = "not checked yet"
            pause(CHECK_GAP)
            reason, info = check_job(browser, job, source)
            if reason and reason.startswith("error 429"):
                pause(60)  # the site asked us to slow down
                reason, info = check_job(browser, job, source)
            checked[key] = reason
            if reason:
                fail(source, job["href"], reason)
                continue
            place = job["location"] or info["location"]
            if not location_matches(place, location):
                checked[key] = f'location on the job page is "{place}"'
                fail(source, job["href"], checked[key])
                continue
            row = {
                "status": "",
                "matched title": "; ".join(matched),
                "company": job.get("company") or info["company"] or urlsplit(job["href"]).netloc.removeprefix("www."),
                "job title": job["title"],
                "location": place,
                "direct link": job["href"],
                "source link": source,
                "date checked": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "years": info["years"],
                "requires": info["requires"],
                "sponsorship": info["sponsorship"],
                "posted": info["posted"],
                "pay": info["pay"],
            }
            for text in ("company", "job title", "location"):  # Excel would run a text that starts like a formula
                row[text] = row[text].lstrip("=+-@\t\r\n ")
            row["status"] = "SEEN" if job_keys(row) & seen else "NEW"
            with lock:
                confirmed[key] = rows[key] = row
                write_csv("jobs.csv", JOB_FIELDS, rows.values())
                if key not in seen:
                    with open(seen_file, "a", encoding="utf-8") as f:
                        f.write(job["href"] + "\n")
                with open(known_file, "a", encoding="utf-8") as f:
                    f.writelines(k + "\n" for k in sorted(job_keys(row) - seen))
            log.info("  %s: %s | %s | %s", row["status"], row["job title"], row["location"], row["direct link"])

        # Jobs from the last scan that this scan did not confirm. Drop them only if they are really gone.
        for key, row in previous.items():
            link = row["direct link"]
            matched = matched_titles(row["job title"], titles)
            if row["source link"] != source or key in confirmed or not matched or not location_matches(row["location"], location):
                continue
            row = {**row, "status": "SEEN", "matched title": "; ".join(matched)}
            if key not in checked:
                pause(CHECK_GAP)
                checked[key], _ = check_job(browser, {"href": link, "title": row["job title"]}, source)
                if checked[key]:
                    fail(source, link, checked[key])
                else:
                    fail(source, link, "job is open but was missing from the list, which may not have loaded fully")
                    row["date checked"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            if not checked[key] or TEMPORARY.search(checked[key]):
                confirmed[key] = row
                log.info("  kept from the last scan: %s", link)

    def worker(source):
        check_stop()
        if is_private(source):
            return fail(source, "", "link leads to a private network")
        with sync_playwright() as playwright:
            browser = launch(playwright)
            try:
                scan_site(browser, source)
            finally:
                browser.close()

    write_csv("failed.csv", FAILED_FIELDS, [])
    with ThreadPoolExecutor(SITES_AT_ONCE) as pool:
        tasks = {pool.submit(worker, source): source for source in sources}
        while wait(tasks, timeout=0.5).not_done:  # a short wait lets Ctrl+C through
            pass
    check_stop()
    for task, source in tasks.items():
        if task.exception():
            fail(source, "", first_line(task.exception()))
            for key, row in previous.items():  # the scan of this site broke off, so its unchecked jobs may still be open
                if row["source link"] == source and key not in confirmed and checked.get(key, "not checked yet") == "not checked yet":
                    confirmed[key] = {**row, "status": "SEEN"}

    write_csv("jobs.csv", JOB_FIELDS, confirmed.values())
    found = list(confirmed.values())
    log.info("Jobs found for each title:")
    for title in (t for t in titles if not t.startswith("-")):
        log.info("  %4d  %s", sum(title in r["matched title"].split("; ") for r in found), title)
    log.info("Jobs found for each source link:")
    for source in sources:
        log.info("  %4d  %s", sum(r["source link"] == source for r in found), source)
    log.info("Total: %d jobs (%d new), %d failures. See jobs.csv and failed.csv.", len(found), sum(r["status"] == "NEW" for r in found), len(failures))
    if tasks and all(task.exception() for task in tasks):
        raise RuntimeError(first_line(next(iter(tasks)).exception()))  # nothing was read, so this is not only a problem of one site


# ---------- schedule ----------


def shorten_log(path):
    """Keeps the last scans in the log, because the dashboard reads the whole file."""
    if path.exists():
        text = path.read_text(encoding="utf-8", errors="replace")
        starts = [m.start() for m in re.finditer(r"^\S+ Scan started$", text, re.M)]
        if len(starts) >= KEEP_SCANS:
            path.write_text(text[starts[1 - KEEP_SCANS] :], encoding="utf-8")


def main():
    global HERE
    parser = argparse.ArgumentParser(description="Find direct links to matching jobs.")
    parser.add_argument("--location", required=True, help='for example "Hyderabad" or "US"')
    parser.add_argument("--gap-minutes", type=float, default=240, help="minutes from one scan start to the next (default 240)")
    parser.add_argument("--folder", type=Path, default=HERE, help="folder with jobs.txt and links.txt (default: this one)")
    parser.add_argument("--once", action="store_true", help="stop after one scan")
    args = parser.parse_args()
    HERE = args.folder

    lock = socket.socket()  # held until this program ends, so a second copy cannot scan at the same time
    try:
        lock.bind(("127.0.0.1", 47653))
    except OSError:
        raise SystemExit("Another copy of the scanner is already running.") from None

    shorten_log(HERE / "scanner.log")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(), logging.FileHandler(HERE / "scanner.log", encoding="utf-8")],
    )
    signal.signal(signal.SIGINT, request_stop)
    clock = "%Y-%m-%d %H:%M:%S"
    try:
        while True:
            started, problem = datetime.now(), ""
            log.info("Scan started")
            try:
                scan(args.location)
            except Exception as error:
                check_stop()
                problem = first_line(error) or type(error).__name__
                log.exception("Scan failed. Trying again at the next scheduled time.")
            if args.once:
                log.info("Last scan: %s", started.strftime(clock))
                raise SystemExit(problem or None)  # the dashboard shows this
            next_scan = max(started + timedelta(minutes=args.gap_minutes), datetime.now())
            log.info("Last scan: %s  Next scan: %s  (Ctrl+C to stop)", started.strftime(clock), next_scan.strftime(clock))
            while datetime.now() < next_scan:
                check_stop()
                time.sleep(0.5)
    except KeyboardInterrupt:
        log.info("Stopped. Browser closed. Results so far are in jobs.csv and failed.csv.")


if __name__ == "__main__":
    main()
