"""Fills in the application form of one job. It only uses answers it was given, and stops when something needs the person."""

import re
import time
from urllib.parse import unquote_plus, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from jobscanner.scanner import CLOSED, READ_DETAIL, STATES, US_NAMES, first_line, in_frames, is_private, shows_title

# Every reason a job was not submitted, and what the person can do next.
REASONS = {
    "CAPTCHA required": "CAPTCHA required, please apply manually.",
    "Login or account required": "Open the job, log in there and apply by hand.",
    "Missing details": "Fill in the missing details. The job then goes on by itself.",
    "Waiting for your consent or answer": "Answer the questions. The job then goes on by itself.",
    "Resume upload failed": "Try again, or open the job and apply by hand.",
    "Form field could not be filled": "Open the job and apply by hand.",
    "Job closed or expired": "Nothing to do. You can mark the job as Closed.",
    "Site blocked the tool": "Open the job and apply by hand.",
    "Already applied": "Nothing to do. You can mark the job as Applied.",
    "Website error or timeout": "Try again later, or open the job and apply by hand.",
    "Stopped by user": "Click Retry when you want to apply after all.",
    "Test mode, not submitted": "Look at the screenshot. To apply for real, turn test mode off and apply again.",
    "Unknown": "Look at the message and the screenshot, then open the job and apply by hand.",
}
NEEDS_YOU = {"CAPTCHA required", "Login or account required", "Site blocked the tool"}

UNSAFE = "http://"  # anyone on the way can read what is sent to such an address
APPLY = re.compile(
    r"(quick |easy )?apply( now| here| today| online)?( (for|to) ((this|the) )?(job|position|role|opening))?( now)?|start (your |my )?application|"
    r"apply manually|(continue|apply) (as a |as )?guest|(continue|apply) without (an account|signing in|logging in)|i['’]?m interested",
    re.I,
)
NEXT = re.compile(r"next( step| page)?|continue|proceed|save (and|&) (continue|next)|continue to [\w ]+|review( (my |your )?application)?", re.I)
STEPS = re.compile(r"\b(?:step|page)\s*(\d+)\s*(?:of|/)\s*(\d+)", re.I)
SUBMIT = re.compile(
    r"submit( (my |your |the |this )?(job )?application)?( now)?|(quick )?apply( now)?( (for|to) ((this|the) )?(job|position|role|opening))?|"
    r"send( (my |your )?application)?|finish( application)?|complete( (my |your )?application)?|submit (and|&) [\w ]+",
    re.I,
)
NO_COOKIES = re.compile(r"(reject|decline|refuse|deny)( all)?( cookies)?|(use )?(only )?(strictly )?(necessary|essential)( cookies)?( only)?", re.I)
HUMAN_CHECK = re.compile(
    r"captcha|confirm (that )?you(['’]re| are) (a )?human|verify (that )?you are (a )?human|just a moment|security check|not a robot", re.I
)
REFUSED = re.compile(r"access denied|unusual traffic|you have been blocked|request (was )?blocked", re.I)
NEEDS_LOGIN = re.compile(r"(log|sign) ?in (or \w+ [\w ]{0,30})?to (apply|continue)|create an account to (apply|continue)|must (log|sign) ?in", re.I)
CONFIRMED = re.compile(
    r"thank(s| you) for (applying|your application|submitting)|application (has been |was |is )?(successfully )?(submitted|received|sent|complete)\b|"
    r"(we have|we['’]ve) (successfully )?received your application|you (have )?successfully applied|your application was sent",
    re.I,
)
ALREADY = re.compile(r"you(['’]ve| have)? already (applied|submitted)|already applied (for|to) this", re.I)
UPLOAD_ERROR = re.compile(
    r"(upload|file|resume|attachment)[^.\n]{0,40}(fail|error|too large|not supported|invalid|could ?n[o']t)|(failed|unable|could not|couldn['’]t) to? ?upload",
    re.I,
)

# Requests that only count clicks. They do not mean that the form was sent.
STATISTICS = re.compile(
    r"google-analytics|googletagmanager|doubleclick|googleadservices|analytics\.google|facebook\.com/tr|segment\.(io|com)|hotjar|clarity\.ms|sentry\.io|"
    r"datadoghq|nr-data\.net|newrelic|mixpanel|amplitude|fullstory|ads\.linkedin|bat\.bing|heapanalytics|"
    r"/(analytics|collect|track|tracking|telemetry|beacon|pixel|metrics|rum)\b",
    re.I,
)

RESUME = re.compile(r"\b(resume|résumé|cv|curriculum)\b", re.I)
OTHER_FILE = re.compile(r"cover|letter|photo|picture|transcript|portfolio|certificat|licen[cs]e|other|additional", re.I)
CHOICES = "[role=option], novo-option, .novo-select-list li"
CONSENT = re.compile(
    r"\b(agree|consent|certify|acknowledge|attest|declare|accept|privacy|terms|gdpr|sms|text messages?|opt[- ]?in|authorize|true and|signature|understand)\b",
    re.I,
)
ABOUT_JOB = re.compile(r"\b(why|interest(s|ed)?|motivat\w+|cover letter|this (job|role|position|company)|our (company|team)|with us|join us)\b", re.I)
LEAVE_EMPTY = re.compile(r"leave (this )?(field )?(blank|empty)|(do|should) not (fill|put|enter|write)", re.I)

# The whole question must match, so "Email" is filled but "Email of your manager" is asked.
DETAILS = [
    (key, re.compile(pattern, re.I))
    for key, pattern in (
        ("first_name", r"(legal )?(first|given) name( legal)?"),
        ("last_name", r"(legal )?(last|family) name( legal)?|surname"),
        ("name", r"(your )?(full |legal |candidate |applicant )?name|first (and|&) last name|full legal name"),
        ("email", r"(your |primary )?e ?mail( address)?|confirm (your )?e ?mail( address)?"),
        ("phone", r"(your |primary |mobile |cell |contact |home )?(phone|telephone|mobile|cell)( ?(number|phone))?( number)?"),
        ("street", r"(street |home |mailing )?address( line)?( 1)?|street"),
        ("city", r"(current )?city|town"),
        ("state", r"(current )?state( province)?( region)?|province"),
        ("zip", r"zip( ?code)?|postal ?code|zip( code)? postal( code)?|zip or postal code"),
        ("country", r"country( of residence)?( region)?"),
        ("location", r"(your |current )?location( city)?|city (and|&)? ?state|where are you (currently )?(located|based)"),
        ("linkedin", r"(your )?linked ?in( profile)?( url| link)?( url)?"),
        ("github", r"(your )?git ?hub( profile)?( url| link)?"),
        ("website", r"(your )?(personal )?(web ?site|portfolio)( url| link)?( portfolio)?"),
        ("company", r"(current|most recent|present|current or most recent) (company|employer)( name)?"),
        ("title", r"(current|most recent|present|current or most recent) (job )?(title|position|role)"),
        ("years", r"(total )?(number of )?years of (total |work |professional |relevant work )?experience"),
        ("skills", r"(key |your |technical )?skills"),
        ("notice", r"(what is your )?notice period( days)?"),
        ("current_pay", r"(what is your )?current (annual )?(salary|pay|compensation|ctc)"),
        (
            "expected_pay",
            r"(what (is|are) your )?(expected|desired) (annual |base )?(salary|pay|compensation|ctc)( expectations?)?|(what are your )?(salary|compensation) expectations?",
        ),
        (
            "authorized",
            r"are you (currently )?(legally )?(authorized|eligible|able) to work (lawfully )?in the (united states|us|u s|usa)( of america)?"
            r"( for any employer)?|work authorization",
        ),
        (
            "sponsorship",
            r"(will|do) you (now or in the future |now or in future |currently |ever )?(require|need) (visa )?sponsorship( for (an )?employment visa status)?"
            r"( now or in the future)?( to work in the (united states|us|usa|u s))?( now or in the future)?( e g h 1b( visa( status)?)?)?",
        ),
    )
]
# The nth time one of these is asked, the nth job or school is meant.
LISTS = [
    ("experience", "company", r"company|employer|company name|employer name"),
    ("experience", "title", r"job title|position title"),
    ("experience", "what", r"(job|role) description|responsibilities"),
    ("education", "school", r"(school|university|college|institution)( name)?|school or university"),
    ("education", "degree", r"degree( type)?|level of education|highest (level of )?(degree|education)( completed)?"),
    ("education", "field", r"(field of study|major|discipline|area of study)"),
]
LISTS = [(group, key, re.compile(pattern, re.I)) for group, key, pattern in LISTS]

READ_FORM = r"""([mark, first, submit]) => {
  const text = e => (e ? e.innerText || e.textContent || '' : '').replace(/\s+/g, ' ').trim();
  const shown = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 1 && r.height > 1 && r.right > 0 && r.bottom + scrollY > 0 && s.visibility !== 'hidden' && s.display !== 'none' && (e.checkVisibility ? e.checkVisibility() : true); };
  const byIds = (e, name) => (e.getAttribute(name) || '').split(/\s+/).filter(Boolean).map(id => text(document.getElementById(id))).join(' ').trim();
  const labelText = l => { const copy = l.cloneNode(true);  // without the choices and typed text of a field inside the label
    copy.querySelectorAll('select, textarea, button, script, style, [role=listbox]').forEach(x => x.remove()); return text(copy); };
  const ownLabel = e => byIds(e, 'aria-labelledby') || [...(e.labels || [])].map(labelText).filter(Boolean).join(' ') || e.getAttribute('aria-label') || '';
  const legend = e => { const box = e.closest('fieldset, [role=radiogroup], [role=group]');
    return box ? byIds(box, 'aria-labelledby') || text(box.querySelector('legend')) || box.getAttribute('aria-label') || '' : ''; };
  const before = (e, until) => {  // the text in front of the field, when it has no label of its own
    for (let box = e.parentElement, i = 0; box && box !== until && i < 5; box = box.parentElement, i++) {
      const range = document.createRange(); range.setStart(box, 0); range.setEndBefore(e);
      const t = range.toString().replace(/\s+/g, ' ').trim();
      if (t) return t.slice(-300);
    }
    return '';
  };
  const controls = [...document.querySelectorAll('input, select, textarea, [role=combobox], [role=radio], [role=checkbox], button[aria-haspopup=listbox], novo-select > [type=button]')].filter(e => {
    if (['hidden', 'submit', 'button', 'image', 'reset', 'search'].includes(e.type) && e.tagName === 'INPUT' || e.disabled) return false;
    if (e.closest('header, footer, nav, [role=search]') || e.getAttribute('aria-hidden') === 'true' && e.type !== 'file') return false;
    if (e.tagName !== 'INPUT' && e.getAttribute('role') === 'combobox' && e.querySelector('input')) return false;
    if (e.type === 'file') return !e.parentElement || [e, e.parentElement, e.parentElement.parentElement].some(x => x && shown(x));
    return shown(e) || ['radio', 'checkbox'].includes(e.type) && [...(e.labels || [])].some(shown);
  });
  const forms = new Map();
  for (const e of controls) { const f = e.closest('form'); forms.set(f, [...(forms.get(f) || []), e]); }
  let best = null, top = 0;
  for (const [form, list] of forms) {
    const names = list.map(e => [ownLabel(e), e.name, e.id, e.type, e.placeholder].join(' ').toLowerCase());
    const has = p => names.some(n => p.test(n));
    if (has(/password/)) continue;
    const score = (has(/resume|\bcv\b|\bfile\b/) ? 5 : 0) + (has(/mail/) ? 2 : 0) + (has(/name/) ? 2 : 0) + (has(/phone|mobile/) ? 2 : 0) + (list.some(e => e.tagName === 'TEXTAREA') ? 2 : 0);
    const alert = /job alert|newsletter|subscribe/i.test(text(form)) && score < 5;
    const value = first ? (score >= 4 && !alert ? score * 100 + list.length : 0) : alert || list.length === 1 && has(/mail|search/) ? 0 : list.length;
    if (value > top) { top = value; best = form; }
  }
  const captcha = [...document.querySelectorAll('iframe')].some(f => /recaptcha|hcaptcha|challenges\.cloudflare|turnstile|arkoselabs|funcaptcha|captcha-delivery|geo\.captcha/i.test(f.src + ' ' + f.title)
      && !/size=invisible/.test(f.src) && !f.closest('.grecaptcha-badge') && shown(f) && f.getBoundingClientRect().height > 40 && getComputedStyle(f).opacity !== '0')
    || [...document.querySelectorAll('.cf-turnstile, .g-recaptcha, .h-captcha')].some(e => e.dataset.size !== 'invisible' && shown(e) && e.getBoundingClientRect().height > 40)
    || [...document.querySelectorAll('img, input')].some(e => /captcha/i.test([e.id, e.name, e.alt, e.src].join(' ')) && e.type !== 'hidden' && shown(e));
  const all = [...document.querySelectorAll('a, button, input[type=submit], input[type=button], [role=button]')].filter(shown), off = e => e.disabled || e.getAttribute('aria-disabled') === 'true';
  const label = e => (text(e) || e.value || e.getAttribute('aria-label') || '').trim();
  // Some sites have the Submit button after the form, or one application made of several forms with one button after them.
  const sends = new RegExp('^(' + submit + ')$', 'i'), follows = (e, f) => !!(f.compareDocumentPosition(e) & 4), sending = f => all.some(e => (e.form === f || f.contains(e)) && sends.test(label(e)));
  const own = best && !sending(best) && all.find(e => !e.href && !e.form && !e.closest('form, header, nav') && sends.test(label(e)) && follows(e, best) && (!e.closest('footer') || e.closest('footer').parentElement !== document.body && e.closest('footer').parentElement.contains(best)));
  let mine = forms.get(best) || [];
  if (own) {
    let around = own; while (!around.contains(best)) around = around.parentElement;
    mine = [...forms].filter(([f]) => f === best || f && around.contains(f) && follows(own, f) && !sending(f) && !f.querySelector('input[type=password]')).flatMap(([, list]) => list);
  }
  const id = e => { const old = e.getAttribute('data-' + mark); if (old) return old; const key = mark + (++window[mark + 'n'] || (window[mark + 'n'] = 1)); e.setAttribute('data-' + mark, key); return key; };
  const buttons = all.filter(e => !off(e)).map(e => ({id: id(e), text: label(e).slice(0, 80), href: e.href || '', inForm: top > 0 && (best ? e === own || e.form === best || best.contains(e) : !e.closest('form')), after: !!mine.length && follows(e, mine[0])}));
  const page = {captcha, buttons, off: all.filter(off).map(e => label(e).slice(0, 80)), text: document.body ? document.body.innerText.slice(0, 200000) : '', password: [...document.querySelectorAll('input[type=password]')].some(shown), form: top, fields: []};
  if (!top) return page;
  const done = new Set();
  for (const e of mine) {
    if (done.has(e)) continue;
    const role = e.getAttribute('role'), type = role === 'radio' || role === 'checkbox' ? role : e.type, own = ownLabel(e);
    const f = {id: id(e), type, max: e.maxLength > 0 ? e.maxLength : 0, accept: e.accept || '', invalid: e.getAttribute('aria-invalid') === 'true', options: []};
    f.required = e.required || e.getAttribute('aria-required') === 'true';
    if (type === 'radio' || type === 'checkbox') {
      const box = e.closest('fieldset, [role=radiogroup], [role=group]');
      const group = mine.filter(x => (x.getAttribute('role') === type || x.type === type) && (e.name ? x.name === e.name : box && box.contains(x)));
      const list = group.length ? group : [e];
      list.forEach(x => done.add(x));
      const name = x => ownLabel(x) || text(x) || text(x.parentElement) || x.value;
      f.kind = type === 'radio' ? 'one' : list.length > 1 ? 'many' : 'box';
      f.options = list.map(x => ({id: id(x), text: name(x), on: x.tagName === 'INPUT' ? x.checked : x.getAttribute('aria-checked') === 'true'}));
      f.required = f.required || list.some(x => x.required) || !!box && box.getAttribute('aria-required') === 'true';
      const around = legend(e) || (f.kind === 'box' ? '' : before(list[0].closest('label') || list[0], e.closest('form')));
      f.label = f.kind === 'box' ? [around, name(e)].filter(Boolean).join(' ') : around || name(e);
      f.value = f.options.filter(o => o.on).map(o => o.text).join('; ');
    } else {
      f.label = own || text(e.closest('novo-control')?.querySelector('label')) || before(e, e.closest('form')) || e.placeholder || e.name || '';
      if (type !== 'file' && legend(e) && /^(yes|no|other|please specify)$/i.test(f.label)) f.label = legend(e) + ' ' + f.label;
      if (e.tagName === 'SELECT') {
        f.kind = e.multiple ? 'many' : 'one'; f.select = true;
        f.options = [...e.options].filter(o => o.value !== '' && !o.disabled && !/^(select|choose|please select|--)/i.test(o.text.trim())).map(o => ({text: o.text.trim(), on: o.selected}));
        f.value = f.options.filter(o => o.on).map(o => o.text).join('; ');
      } else if (role === 'combobox' || e.getAttribute('aria-haspopup') === 'listbox' || e.closest('novo-select')) {
        f.kind = 'combo'; f.typed = e.tagName === 'INPUT';
        const box = e.closest('[class*=control i], [class*=select i]') || e;
        f.value = (e.value || text(box)).replace(/^(select|choose)\b.*/i, '');
        f.required = f.required || !!e.closest('novo-control .required');
      } else if (type === 'file') { f.kind = 'file'; f.value = e.files.length ? e.files[0].name : ''; f.around = [e.name, e.id, legend(e), before(e, e.closest('form'))].join(' '); }
      else { f.kind = 'text'; f.long = e.tagName === 'TEXTAREA'; f.value = e.value; }
    }
    f.required = f.required || /\*\s*$|^\s*\*|\*\s*:|\(required\)/i.test(f.label);
    page.fields.push(f);
  }
  page.errors = [...document.querySelectorAll('[role=alert], [class*=error i], [class*=invalid i]')].filter(shown).map(text).filter(t => t && t.length < 300).slice(0, 5);
  return page;
}"""


class Halt(Exception):
    """The application stops here, before anything was submitted."""

    def __init__(self, reason, detail="", questions=()):
        super().__init__(reason)
        self.reason, self.detail, self.questions = reason, detail, list(questions)


def plain(text):
    """A question without stars, punctuation and capitals."""
    text = re.sub(r"\((required|optional)\)|\*", " ", text, flags=re.I)
    text = re.sub(r"\b(required|optional)\s*$", " ", text.strip(), flags=re.I)
    return " ".join(re.findall(r"[^\W_]+|&", text.lower().replace("’", "'").replace("'", "")))


def shown_label(text):
    return re.sub(r"\s*\*\s*:?\s*$|\s*\((required)\)\s*$|^\s*\*\s*", "", text, flags=re.I).strip()[:1500] or "A field without a name"


def detail(person, key):
    """One detail of the person, or an empty text."""
    p, jobs = person, person.get("experience") or []
    if key == "name":
        return f"{p['first_name']} {p['last_name']}" if p.get("first_name") and p.get("last_name") else ""
    if key == "location":
        return f"{p['city']}, {p['state']}" if p.get("city") and p.get("state") else ""
    if key in ("company", "title"):  # the current job is the first one without an end
        return next((j.get(key, "") for j in jobs if not j.get("to") or j["to"].strip().lower() in ("present", "now")), "")
    return p.get(key) or next((e[key] for group in ("experience", "education") for e in p.get(group) or [] if e.get(key)), "")


class Application:
    """One job. person: the details, answers: saved answers, resume: list of files (PDF and Word), note: tells what happens now,
    check: raises Halt when the person clicked Stop, claim: called right before the form is sent,
    watch: takes a function that makes a small picture, and returns whether somebody is watching."""

    def __init__(self, job, person, answers, resume, test, note, check, claim, watch=lambda take: False):
        self.job, self.person, self.answers, self.resume, self.test = job, person, answers, resume, test
        self.note, self.claim, self.watch, self.shown = note, claim, watch, 0
        self.check = lambda: (check(), self.show())
        self.sent, self.clicked, self.uploaded, self.tried = {}, False, False, set()
        self.page = None

    # ---------- pages and buttons ----------

    def look(self, first=False):
        """The frame with the application form, or the page itself, and what is on it. Later pages can have questions only, so there any form counts."""
        frames = [(frame, d) for frame, d in in_frames(self.page, READ_FORM, ["aa", True, SUBMIT.pattern]) if d]
        if not first and not any(d["form"] for _, d in frames):
            frames = [(frame, d) for frame, d in in_frames(self.page, READ_FORM, ["aa", False, SUBMIT.pattern]) if d]
        if not frames:
            raise Halt("Website error or timeout", "The page could not be read.")
        frame, form = max(frames, key=lambda f: f[1]["form"])
        form["captcha"] = any(d["captcha"] for _, d in frames)
        form["password"] = any(d["password"] for _, d in frames)
        form["all_text"] = "\n".join(d["text"] for _, d in frames)
        form["all_buttons"] = [(f, b) for f, d in frames for b in d["buttons"]]
        return frame, form

    def at(self, frame, key):
        return frame.locator(f'[data-aa="{key}"]').first

    def look_out(self, form):
        """Stops for everything that only the person can do."""
        if form["captcha"]:
            raise Halt("CAPTCHA required", REASONS["CAPTCHA required"])
        if ALREADY.search(form["all_text"]):
            raise Halt("Already applied", f'The site says: "{ALREADY.search(form["all_text"]).group(0)}"')
        if form["password"] and not form["form"]:
            raise Halt("Login or account required", "The site wants you to log in or make an account.")

    def open(self, browser):
        self.context = browser.new_context(accept_downloads=False)
        self.context.set_default_timeout(15000)
        self.page = self.context.new_page()
        self.note("Opening the job page")
        link = self.job["direct link"]
        if is_private(link):
            raise Halt("Unknown", "The link leads to a private network.")
        response = self.page.goto(link, wait_until="domcontentloaded", timeout=60000)
        code = response.status if response else 200
        if code in (404, 410):
            raise Halt("Job closed or expired", f"The page is gone (error {code}).")
        if code in (401, 403, 429):
            raise Halt("Site blocked the tool", f"The site answered with error {code}.")
        if code >= 400:
            raise Halt("Website error or timeout", f"The site answered with error {code}.")

    def find_form(self):
        """Waits for the page, checks that it is this job, and clicks Apply until the form is there."""
        clicked, right_job = 0, False
        until = time.time() + 20
        while True:
            self.check()
            self.page.wait_for_timeout(700)
            if is_private(self.page.url):
                raise Halt("Unknown", "The Apply button leads to a private network.")
            _, form = self.look(True)
            text = form["all_text"]
            right_job = right_job or shows_title([d for _, d in in_frames(self.page, READ_DETAIL)], self.job["job title"])
            if right_job and not clicked and CLOSED.search(text):
                raise Halt("Job closed or expired", f'The page says: "{CLOSED.search(text).group(0)}"')
            if form["form"] and right_job:
                self.look_out(form)
                return
            button = (
                next(
                    (
                        (f, b)
                        for f, b in form["all_buttons"]
                        if APPLY.fullmatch(b["text"]) and (b["id"], self.page.url) not in self.tried and not b["href"].startswith("mailto:")
                    ),
                    None,
                )
                if right_job
                else None
            )
            if button and clicked < 4:
                self.look_out({**form, "form": True})
                clicked += 1
                self.tried.add((button[1]["id"], self.page.url))
                self.note("Opening the application form")
                pages = len(self.context.pages)
                for other in form["all_buttons"]:
                    if NO_COOKIES.fullmatch(other[1]["text"]):
                        self.click(*other)
                        break
                self.click(*button)
                self.page.wait_for_timeout(1500)
                if len(self.context.pages) > pages:
                    self.page = self.context.pages[-1]
                    self.page.wait_for_load_state("domcontentloaded")
                until = time.time() + 20
            elif time.time() > until:
                break
        self.look_out(form)
        if NEEDS_LOGIN.search(text):
            raise Halt("Login or account required", f'The site says: "{NEEDS_LOGIN.search(text).group(0)}"')
        if HUMAN_CHECK.search(text):
            raise Halt("CAPTCHA required", REASONS["CAPTCHA required"])
        if REFUSED.search(text):
            raise Halt("Site blocked the tool", f'The site says: "{REFUSED.search(text).group(0)}"')
        if CLOSED.search(text):
            raise Halt("Job closed or expired", f'The page says: "{CLOSED.search(text).group(0)}"')
        if not right_job:
            raise Halt("Job closed or expired", "The link no longer shows this job.")
        if any(b["href"].startswith("mailto:") and re.search("apply", b["text"], re.I) for _, b in form["all_buttons"]):
            raise Halt("Unknown", "This job wants the application by email.")
        raise Halt("Unknown", "No application form was found on the page.")

    def click(self, frame, button):
        try:
            self.at(frame, button["id"]).click()
        except PlaywrightTimeout as error:
            raise Halt("Website error or timeout", f'The button "{button["text"]}" could not be clicked.') from error

    # ---------- answers ----------

    def scope(self, question, kind):
        """Consent, and questions about this one company, are not reused for another company."""
        if kind == "box" or CONSENT.search(question) or ABOUT_JOB.search(question):
            return (self.job["company"] or urlsplit(self.job["direct link"]).netloc).lower()
        return ""

    def keys(self, field):
        question = plain(field["label"])
        options = "|".join(sorted(plain(o["text"]) for o in field["options"])) if len(field["options"]) < 60 and field["kind"] != "combo" else ""
        key = question + (" [" + options + "]" if options and field["kind"] != "box" else "")
        scope = self.scope(field["label"], field["kind"])
        return key, f"{key} @{scope}" if scope else key

    def answer(self, field, nth):
        """Returns (answer, name of the detail in the profile). The answer is None when the person must give it."""
        general, own = self.keys(field)
        for key in (own, general):
            if key in self.answers:
                return self.answers[key]["answer"], ""
        question = plain(field["label"])
        for group, key, pattern in LISTS:
            if pattern.fullmatch(question):
                place = nth.get((group, key), 0)
                nth[group, key] = place + 1
                entries = self.person.get(group) or []
                return (entries[place].get(key) or None if place < len(entries) else None), key
        name = next((key for key, pattern in DETAILS if pattern.fullmatch(question)), "")
        if field["kind"] == "box":
            return None, ""
        if name == "authorized" and "are you" not in question:
            name = "authorization"  # the kind of permission, not Yes or No
        value = detail(self.person, name) if name else ""
        if name == "phone" and field["type"] == "number":
            value = re.sub(r"^1(?=\d{10}$)", "", re.sub(r"\D", "", value))
        elif value and field["type"] == "number":
            numbers = re.findall(r"\d[\d,]*(?:\.\d+)?", value)
            value = numbers[0].replace(",", "") if len(numbers) == 1 else ""
        return value or None, name

    def same(self, option, answer, name):
        """Whether this choice says exactly what the answer says."""
        a, b = plain(option), plain(answer)
        if a == b:
            return True
        full = {k.lower(): v.lower() for k, v in STATES.items()}
        if name == "state":
            return full.get(a, a) == full.get(b, b)
        if name == "country":
            return bool({option.strip().lower(), a} & US_NAMES and {answer.strip().lower(), b} & US_NAMES)
        if name == "location":
            city, state = plain(self.person.get("city", "")), plain(self.person.get("state", ""))
            rest = plain(option.replace(self.person.get("city", ""), "", 1))
            country = " ".join(w for w in rest.split() if w not in ("united", "states", "usa", "us", "of", "america"))
            return a.startswith(city) and full.get(country, country) == full.get(state, state)
        return False

    def question(self, field, name):
        general, own = self.keys(field)
        return {
            "key": own,
            "general": general if own != general else "",
            "question": shown_label(field["label"]),
            "detail": name,
            "kind": {"combo": "one" if field["options"] else "text"}.get(field["kind"], field["kind"]),
            "options": [o["text"] for o in field["options"]],
            "long": field.get("long", False),
            "max": field["max"],
            "type": field["type"] if field["type"] in ("date", "month", "number", "email", "tel", "url") else "text",
        }

    # ---------- filling ----------

    def fill_page(self):
        """Fills everything on this page. Questions without an answer are collected, so the person is asked once for the page."""
        if self.page.url.startswith(UNSAFE):
            raise Halt("Unknown", "This site is not encrypted (http), so your details were not filled in. Please apply manually only if you trust it.")
        self.upload()
        filled, questions, files = set(), [], []
        for _ in range(4):  # an answer can make new fields appear
            frame, form = self.look()
            self.look_out(form)
            nth, new = {}, False
            questions, files = [], []
            for field in form["fields"]:
                self.check()
                if LEAVE_EMPTY.search(field["label"]):
                    continue
                if field["kind"] == "file":
                    if field["required"] and not field["value"]:
                        files.append(shown_label(field["label"]))
                    continue
                answer, name = self.answer(field, nth)
                if field["id"] in filled:
                    continue
                if field["kind"] == "combo" and answer is None and field["required"]:
                    self.read_choices(frame, field)
                    answer, name = self.answer(field, {}) if field["options"] else (answer, name)
                if answer is None or answer == "":
                    if field["kind"] in ("box", "many") and field["value"] and not field["required"]:
                        self.untick(frame, field)  # the site ticked it, the person did not
                    elif field["required"]:
                        questions.append(self.question(field, name))
                    continue
                self.note(f"Filling: {shown_label(field['label'])[:60]}")
                kept = self.put(frame, field, answer, name)
                self.show(600 if self.test else 1)  # a test goes slower while somebody watches
                if kept:
                    filled.add(field["id"])
                    new = True
                    self.sent[shown_label(field["label"])] = answer if isinstance(answer, str) else "; ".join(answer)
                elif field["required"]:
                    questions.append(self.question(field, name))
            if not new:
                break
            self.page.wait_for_timeout(500)
        if files:
            raise Halt("Missing details", "The form wants another file: " + ", ".join(files) + ". Please apply manually.")
        if questions:
            known = [q for q in questions if q["detail"]]
            if len(known) == len(questions):
                raise Halt("Missing details", ", ".join(q["question"] for q in questions), questions)
            raise Halt("Waiting for your consent or answer", " / ".join(q["question"] for q in questions if not q["detail"]), questions)

    def upload(self):
        frame, form = self.look()
        fields = [f for f in form["fields"] if f["kind"] == "file"]
        places = [f for f in fields if RESUME.search(re.sub(r"[_-]", " ", f["label"] + " " + f["around"])) and not OTHER_FILE.search(f["label"])]
        if not places and len(fields) == 1 and not OTHER_FILE.search(fields[0]["label"] + " " + fields[0]["around"]):
            places = fields
        if not places or self.uploaded:
            return
        field = places[0]
        accept = field["accept"].lower()
        kinds = [k.strip() for k in accept.split(",")]
        file = next(
            (
                f
                for f in self.resume
                if not accept
                or "*" in accept
                or f.suffix.lower() in kinds
                or {".pdf": "application/pdf", ".docx": "wordprocessingml", ".doc": "application/msword"}[f.suffix.lower()] in accept
            ),
            None,
        )
        if not file:
            raise Halt("Resume upload failed", f"The site only takes these files: {field['accept']}")
        self.note("Uploading the resume")
        try:
            self.at(frame, field["id"]).set_input_files(file)
        except PlaywrightError as error:
            raise Halt("Resume upload failed", first_line(error)) from error
        self.page.wait_for_timeout(3000)  # some sites read the resume and fill in fields themselves
        after = self.look()[1]
        bad = [t for t in after.get("errors", []) if UPLOAD_ERROR.search(t)]
        if bad:
            raise Halt("Resume upload failed", f'The site says: "{bad[0]}"')
        if after["form"] and not any(f["value"] for f in after["fields"] if f["kind"] == "file") and file.name[:12].lower() not in after["all_text"].lower():
            raise Halt("Resume upload failed", "The site did not take the file.")
        self.uploaded = True
        self.sent["Resume"] = file.name

    def read_choices(self, frame, field):
        """Opens a list that is not a normal dropdown, to see its choices."""
        try:
            self.at(frame, field["id"]).click()
            self.page.wait_for_timeout(700)
            field["options"] = [
                {"text": t}
                for t in dict.fromkeys(
                    frame.evaluate(
                        """() => [...document.querySelectorAll('CHOICES')].filter(e => e.offsetParent)
                .map(e => e.innerText.replace(/\\s+/g, ' ').trim()).filter(Boolean).slice(0, 300)""".replace("CHOICES", CHOICES)
                    )
                )
            ]
            self.close_list(frame, field)
        except PlaywrightError:
            pass

    def close_list(self, frame, field):
        spot = self.at(frame, field["id"])
        spot.blur() if field.get("typed") else spot.click()

    def put(self, frame, field, answer, name):
        """Fills one field and checks that the site kept it. Returns False when none of the choices is this answer."""
        spot = self.at(frame, field["id"])
        try:
            if field["kind"] == "text":
                phone = field["type"] == "tel" or name == "phone"
                short = re.sub(r"\D", "", answer)
                ways = [short[1:], answer] if phone and re.fullmatch(r"1\d{10}", short) else [answer]  # most US forms want 10 digits, without the +1
                if date := re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", answer):  # some calendars only take the other way of writing a date
                    ways.append(f"{date[3]}-{int(date[1]):02}-{int(date[2]):02}")
                ways = [w for w in ways if not field["max"] or len(w) <= field["max"]]
                if not ways:
                    raise Halt("Form field could not be filled", f"{shown_label(field['label'])}: the answer is longer than {field['max']} characters.")
                tidy = (lambda t: re.sub(r"\D", "", t)[-10:]) if phone else (lambda t: re.sub(r"\s+", " ", t).strip())
                for way, typed in [(w, False) for w in ways] + [(ways[0], True)]:
                    spot.fill("" if typed else way)
                    if typed:  # some fields only take real key presses, and some phone fields keep their own "+1"
                        spot.press("End")
                        spot.press_sequentially(way)
                    spot.blur()
                    good = tidy(spot.input_value()) == tidy(way)
                    if good and spot.get_attribute("aria-invalid") != "true":
                        break
                if not good and not name:
                    again = self.question(field, name)
                    again["question"] += f' (The site did not keep "{answer[:60]}". Try a date, such as 01/15/2027.)'
                    raise Halt("Waiting for your consent or answer", again["question"], [again])
            elif field["kind"] == "combo":
                return self.put_combo(frame, field, answer, name)
            elif field["kind"] == "box":
                if answer != "Yes":
                    if field["required"]:
                        raise Halt(
                            "Waiting for your consent or answer",
                            f"You did not agree to: {shown_label(field['label'])}. The site needs it. Please apply manually, or remove this saved answer.",
                        )
                    self.untick(frame, field)
                    return True
                good = self.tick(frame, field["options"][0])
            else:
                wanted = [answer] if isinstance(answer, str) else answer
                found = [next((o for o in field["options"] if self.same(o["text"], w, name)), None) for w in wanted]
                if None in found or not found:
                    return False
                if field.get("select"):
                    spot.select_option(label=[o["text"] for o in found])
                    good = spot.evaluate("e => [...e.selectedOptions].map(o => o.text.trim())") == [o["text"] for o in found]
                else:
                    good = all(self.tick(frame, o) for o in found)
                    for other in field["options"]:
                        if field["kind"] == "many" and other["on"] and other not in found:
                            self.at(frame, other["id"]).uncheck(force=True)
        except PlaywrightError as error:
            raise Halt("Form field could not be filled", f"{shown_label(field['label'])} ({first_line(error)})") from error
        if not good:
            raise Halt("Form field could not be filled", shown_label(field["label"]))
        return True

    ON = "e => e.tagName === 'INPUT' ? e.checked : e.getAttribute('aria-checked') === 'true'"

    def tick(self, frame, option):
        spot = self.at(frame, option["id"])
        if not spot.evaluate(self.ON):
            if spot.is_visible():
                spot.click(force=True)
            else:
                spot.evaluate("e => e.labels[0].click()")
        return spot.evaluate(self.ON)

    def untick(self, frame, field):
        for option in field["options"]:
            spot = self.at(frame, option["id"])
            if spot.evaluate(self.ON):
                spot.evaluate("e => e.click()")

    def put_combo(self, frame, field, answer, name):
        spot = self.at(frame, field["id"])
        spot.click()
        if field.get("typed"):
            spot.fill(self.person.get("city", answer) if name == "location" else answer)
        choices = frame.locator(f":is({CHOICES}):visible")
        for _ in range(8):
            self.page.wait_for_timeout(500)
            texts = [re.sub(r"\s+", " ", t).strip() for t in choices.all_inner_texts()]
            place = next((i for i, t in enumerate(texts) if self.same(t, answer, name)), None)
            if place is not None:
                choices.nth(place).click()
                self.page.wait_for_timeout(300)
                now = spot.evaluate("e => (e.value || '') + ' ' + ((e.closest('[class*=control i], [class*=select i]') || e.parentElement).innerText || '')")
                if plain(texts[place]) not in plain(now):
                    raise Halt("Form field could not be filled", shown_label(field["label"]))
                return True
        field["options"] = [{"text": t} for t in dict.fromkeys(texts) if t]
        if field.get("typed"):
            spot.fill("")
        self.close_list(frame, field)
        return False

    # ---------- sending ----------

    def picture(self):
        try:
            return self.page.screenshot(full_page=True, timeout=20000)
        except PlaywrightError:
            return b""

    def small_picture(self):
        """What the screen shows after sending, as a small file."""
        try:
            self.page.get_by_text(CONFIRMED).first.scroll_into_view_if_needed(timeout=1000)
        except PlaywrightError:  # no such text, or it is in a frame
            pass
        try:
            return self.page.screenshot(type="jpeg", quality=50, timeout=20000)
        except PlaywrightError:
            return b""

    def show(self, pause=0):
        """Updates the live window, if it is open."""
        if self.page and (pause or time.time() - self.shown > 0.5):
            self.shown = time.time()
            try:
                if self.watch(lambda: self.page.screenshot(type="jpeg", quality=60, timeout=3000)) and pause:
                    self.page.wait_for_timeout(pause)
            except PlaywrightError:  # the next page is loading
                pass

    def run(self, browser):
        """Returns (result, detail). Results: Applied, Unconfirmed. Everything else is a Halt."""
        self.open(browser)
        self.find_form()
        for _ in range(12):
            self.fill_page()
            frame, form = self.look()
            self.look_out(form)
            buttons = [b for b in form["buttons"] if b["inForm"]]
            send = next((b for b in sorted(buttons, key=lambda b: not b["after"]) if SUBMIT.fullmatch(b["text"])), None)
            following = next((b for b in buttons if NEXT.fullmatch(b["text"])), None)
            self.before = self.picture()
            if send:
                if not self.uploaded:
                    raise Halt("Resume upload failed", "The form has no place for the resume that the tool can use.")
                if self.test:
                    raise Halt("Test mode, not submitted", "The form was filled in up to the Submit button.")
                return self.send(frame, send, form)
            if not following:
                stuck = next((t for t in form["off"] if SUBMIT.fullmatch(t) or NEXT.fullmatch(t)), "")
                if stuck:
                    raise Halt("Form field could not be filled", f'The button "{stuck}" stays off, so the site still misses something.')
                raise Halt("Unknown", "No Next or Submit button was found below the form.")
            steps = {(int(m[1]), int(m[2])) for m in STEPS.finditer(form["all_text"])}
            # Without one clear step count, any such button can also send the form. Some pages list all their steps.
            can_send = len(steps) != 1 or any(now >= last for now, last in steps)
            if self.test and can_send:
                raise Halt(
                    "Test mode, not submitted",
                    f'The page was filled in. The test stops at "{following["text"]}", because that button could send the application.',
                )
            if can_send:
                self.claim()
                self.clicked = True
            else:
                self.check()
            old, before = [f["id"] for f in form["fields"]], form["all_text"]
            self.note("Going to the next page of the form")
            requests = self.requests()
            self.click(frame, following)
            for _ in range(30):
                self.page.wait_for_timeout(500)
                form = self.look()[1]
                more = form["form"] and any(b["inForm"] and (SUBMIT.fullmatch(b["text"]) or NEXT.fullmatch(b["text"])) for b in form["buttons"])
                if can_send and not more and self.confirmed(form, before):
                    return "Applied", self.confirmed(form, before)
                if form["form"] and [f["id"] for f in form["fields"]] != old:
                    if can_send:  # it was only the next page
                        self.claim(False)
                        self.clicked = False
                    break
            else:
                if can_send and requests:
                    return "Unconfirmed", f'"{following["text"]}" was clicked and something was sent, but the site shows no confirmation.'
                self.clicked = False
                self.look_out(form)
                wrong = [shown_label(f["label"]) for f in form["fields"] if f["invalid"]] or form.get("errors")
                if form["form"]:
                    raise Halt(
                        "Form field could not be filled",
                        ("The site does not accept: " + ", ".join(wrong)) if wrong else "The site stays on the same page of the form.",
                    )
                self.clicked = True
                return "Unconfirmed", "The form is gone after the Next button, but the site shows no confirmation."
        raise Halt("Unknown", "The form has more than 12 pages.")

    def confirmed(self, form, old):
        """What the site says after sending. Text that was there before does not count."""
        found = next((m.group(0) for m in CONFIRMED.finditer(form["all_text"]) if m.group(0) not in old), "")
        return f'The site says: "{found}"' if found else ""

    def only_statistics(self, request):
        """The request goes to a click counter and has none of the answers in it."""
        body = unquote_plus((request.post_data_buffer or b"").decode("utf-8", "replace"))
        counts = request.resource_type == "ping" or STATISTICS.search(request.url)
        return bool(counts) and not any(len(answer) > 3 and answer in body for answer in self.sent.values())

    def requests(self):
        """A list that gets the address of every request from now on that can have sent the form."""
        found = []
        self.context.on(
            "request",
            lambda r: (r.method not in ("GET", "HEAD", "OPTIONS") or r.is_navigation_request()) and not self.only_statistics(r) and found.append(r.url),
        )
        return found

    def send(self, frame, button, form):
        old, requests = form["all_text"], self.requests()
        self.claim()  # from here on the job counts as possibly submitted
        self.clicked = True
        self.note("Submitting")
        try:
            self.click(frame, button)
        except Halt as halt:
            if requests:
                return "Unconfirmed", halt.detail
            self.clicked = False
            raise
        human_check = False
        for i in range(60):
            self.page.wait_for_timeout(500)
            self.show()
            try:
                now = self.look()[1]
            except (Halt, PlaywrightError):  # the next page is loading
                continue
            if self.confirmed(now, old):
                return "Applied", self.confirmed(now, old)
            human_check = human_check or now["captcha"]
            wrong = [shown_label(f["label"]) for f in now["fields"] if f["invalid"]] or [t for t in now.get("errors", []) if t not in form.get("errors", [])]
            if not requests and i > 5 and (wrong or human_check):  # the site itself held the form back
                self.clicked = False
                if human_check:
                    raise Halt("CAPTCHA required", REASONS["CAPTCHA required"])
                raise Halt("Form field could not be filled", "The site does not accept: " + ", ".join(wrong))
        return "Unconfirmed", "The site asked for a CAPTCHA after Submit." if human_check else "Submit was clicked, but the site shows no confirmation."


def apply(browser, job, person, answers, resume, test, note, check, claim, watch=lambda take: False):
    """Returns a dict: result (Applied, Unconfirmed or a reason), detail, questions, sent answers, clicked, before and after (screenshots)."""
    a = Application(job, person, answers, resume, test, note, check, claim, watch)
    a.context, a.before = None, b""
    questions = []
    try:
        try:
            result, detail = a.run(browser)
        except Halt as halt:
            result, detail, questions = halt.reason, halt.detail, halt.questions
            if a.clicked:
                result, detail = "Unconfirmed", "The form may have been sent, then: " + detail
        except PlaywrightError as error:
            timeout = isinstance(error, PlaywrightTimeout) or "net::" in str(error)
            result, detail = "Website error or timeout" if timeout else "Unknown", first_line(error)
            if a.clicked:
                result, detail = "Unconfirmed", "Submit was clicked, then: " + detail
        except Exception as error:
            result, detail = "Unconfirmed" if a.clicked else "Unknown", f"{type(error).__name__}: {error}"
        a.show(1)
        after = b"" if not a.page else a.small_picture() if a.clicked else a.picture()
        return {"result": result, "detail": detail, "questions": questions, "sent": a.sent, "clicked": a.clicked, "before": a.before, "after": after}
    finally:
        if a.context:
            a.context.close()
