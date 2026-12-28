"""Applicant-tracking-system (ATS) support: fetching jobs and auto-detecting a company's board.

A "board" is a small dict that identifies where a company's jobs live, e.g.
    {"ats": "greenhouse", "id": "wizinc"}
    {"ats": "workday", "host": "nvidia.wd5.myworkdayjobs.com", "tenant": "nvidia", "site": "NVIDIAExternalCareerSite"}
    {"ats": "page", "url": "https://example.com/careers"}   # company's own careers page, no ATS behind it
"""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests

TIMEOUT = 20
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; JobMonitor/2.0)"}
RENDER_TIMEOUT = 30  # seconds to load a page in the headless browser
WORKDAY_MAX_PAGES = 5  # Workday lists newest first; 5 pages x 20 = the 100 newest postings

session = requests.Session()
session.headers.update(HEADERS)


def _request(method, url, **kwargs):
    """HTTP request that backs off and retries when the server rate-limits us or hiccups."""
    for attempt in range(4):
        resp = session.request(method, url, timeout=TIMEOUT, **kwargs)
        if resp.status_code not in (429, 502, 503, 504) or attempt == 3:
            resp.raise_for_status()
            return resp
        retry_after = resp.headers.get("Retry-After", "")
        time.sleep(min(int(retry_after), 30) if retry_after.isdigit() else 2 ** (attempt + 1))


# Company websites (Cloudflare, Wix, ...) often block unknown bots, so HTML pages are fetched as a browser.
PAGE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _get_page(url):
    return _request("GET", url, headers=PAGE_HEADERS)


def render_available():
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


def render_page(url):
    """Load a page in headless Chromium, like a visitor would, so jobs added by JavaScript show up.

    Returns {"url": final_url, "frames": [(frame_url, html), ...], "requests": [every URL the page loaded]},
    or None if Playwright isn't installed. Embedded iframes (job widgets) are included as their own frames.
    """
    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ImportError:
        return None
    loaded = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page(user_agent=PAGE_HEADERS["User-Agent"], locale="en-US")
            page.on("request", lambda r: loaded.append(r.url))
            try:
                resp = page.goto(url, wait_until="domcontentloaded", timeout=RENDER_TIMEOUT * 1000)
            except PlaywrightError as e:
                raise requests.ConnectionError(f"browser couldn't load {url}: {str(e).splitlines()[0]}") from e
            if resp and resp.status >= 400:
                raise requests.HTTPError(f"{resp.status} error loading {url} in the browser")
            for wait in (15000, 5000):
                try:
                    page.wait_for_load_state("networkidle", timeout=wait)
                except PlaywrightError:
                    pass
                for _ in range(4):  # scroll down: some pages load their job list lazily
                    page.mouse.wheel(0, 4000)
                    page.wait_for_timeout(500)
            frames = []
            for frame in page.frames:
                try:
                    frames.append((frame.url, frame.content()))
                except PlaywrightError:
                    continue
            return {"url": page.url, "frames": frames, "requests": loaded}
        finally:
            browser.close()


def _get_json(url, **kwargs):
    return _request("GET", url, **kwargs).json()


def _job(job_id, title, location, url):
    return {"id": str(job_id), "title": (title or "").strip(), "location": location or "N/A", "url": url}


# ---------------------------------------------------------------- fetchers

def fetch_greenhouse(board):
    data = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{board['id']}/jobs")
    return [_job(j["id"], j["title"], (j.get("location") or {}).get("name"), j["absolute_url"])
            for j in data.get("jobs", [])]


def fetch_lever(board):
    data = _get_json(f"https://api.lever.co/v0/postings/{board['id']}", params={"mode": "json"})
    return [_job(j["id"], j["text"], (j.get("categories") or {}).get("location"), j["hostedUrl"]) for j in data]


def fetch_ashby(board):
    data = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{board['id']}")
    return [_job(j["id"], j["title"], j.get("location"), j["jobUrl"]) for j in data.get("jobs", [])]


def fetch_workable(board):
    data = _get_json(f"https://apply.workable.com/api/v1/widget/accounts/{board['id']}")
    return [_job(j["shortcode"], j["title"], ", ".join(filter(None, [j.get("city"), j.get("country")])), j["url"])
            for j in data.get("jobs", [])]


def fetch_recruitee(board):
    data = _get_json(f"https://{board['id']}.recruitee.com/api/offers/")
    return [_job(j["id"], j["title"], j.get("location"), j["careers_url"]) for j in data.get("offers", [])]


def fetch_smartrecruiters(board):
    jobs, offset = [], 0
    while True:
        data = _get_json(f"https://api.smartrecruiters.com/v1/companies/{board['id']}/postings",
                         params={"limit": 100, "offset": offset})
        for j in data.get("content", []):
            loc = j.get("location") or {}
            jobs.append(_job(j["id"], j["name"], ", ".join(filter(None, [loc.get("city"), loc.get("country")])),
                             f"https://jobs.smartrecruiters.com/{board['id']}/{j['id']}"))
        offset += 100
        if offset >= data.get("totalFound", 0):
            return jobs


def fetch_comeet(board):
    data = _get_json(f"https://www.comeet.co/careers-api/2.0/company/{board['uid']}/positions",
                     params={"token": board["token"]})
    return [_job(j["uid"], j["name"], (j.get("location") or {}).get("name"),
                 j.get("url_active_page") or j.get("url_comeet_hosted_page")) for j in data]


def fetch_workday(board):
    api = f"https://{board['host']}/wday/cxs/{board['tenant']}/{board['site']}/jobs"
    jobs = []
    for page in range(WORKDAY_MAX_PAGES):
        resp = _request("POST", api, json={"appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": ""})
        postings = resp.json().get("jobPostings", [])
        for j in postings:
            path = j["externalPath"]
            jobs.append(_job(path, j["title"], j.get("locationsText"), f"https://{board['host']}/{board['site']}{path}"))
        if len(postings) < 20:
            break
    return jobs


class _LinkParser(HTMLParser):
    """Collects (href, text) for every <a> tag."""

    def __init__(self):
        super().__init__()
        self.links, self._href, self._text, self._skip = [], None, [], 0

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href, self._text = dict(attrs).get("href"), []
        elif tag in ("style", "script", "svg"):
            self._skip += 1

    def handle_data(self, data):
        if self._href is not None and not self._skip:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag in ("style", "script", "svg"):
            self._skip = max(0, self._skip - 1)
        elif tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join(" ".join(self._text).split())))
            self._href = None


def page_links(html, base_url):
    parser = _LinkParser()
    parser.feed(html)
    links = []
    for href, text in parser.links:
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        links.append((urljoin(base_url, href).split("#")[0], text))
    return links


JOB_PATH_RE = re.compile(r"/(jobs?|positions?|openings?|vacanc(y|ies)|roles?|careers?)/[^/]+", re.I)
NOT_A_JOB_RE = re.compile(r"/(category|tag|department|team|location|page|blog|news|benefits|culture|life)/|"
                          r"\.(pdf|png|jpe?g|svg)$", re.I)


def _same_site(a, b):
    host = lambda u: urlparse(u).netloc.lower().removeprefix("www.")
    return host(a) == host(b)


def job_links_on_page(html, page_url):
    """Links on a company's own careers page that look like individual job postings."""
    page_path = urlparse(page_url).path.rstrip("/")
    jobs = {}
    for url, text in page_links(html, page_url):
        path = urlparse(url).path.rstrip("/")
        if (_same_site(url, page_url) and path != page_path and JOB_PATH_RE.search(path)
                and not NOT_A_JOB_RE.search(url) and len(path) > len(page_path)):
            title = text or path.rsplit("/", 1)[-1].replace("-", " ").title()
            jobs.setdefault(url.split("?")[0], _job(url.split("?")[0], title, None, url))
    return list(jobs.values())


JOB_TITLE_RE = re.compile(
    r"\b(engineers?|developers?|scientists?|researchers?|technicians?|analysts?|specialists?|managers?|directors?|"
    r"designers?|architects?|interns?|internship|student|lead|leader|head of|vp|vice president|officers?|"
    r"coordinators?|associates?|operators?|administrators?|accountants?|controller|counsel|lawyer|paralegal|"
    r"recruiters?|representatives?|executives?|consultants?|chemists?|biologists?|microbiologists?|"
    r"biotechnologists?|planners?|buyers?|supervisors?|assistants?|advisors?|writers?|editors?|"
    r"product owner|devops|sre|qa|tester|programmer|marketer|bookkeeper|auditor|economist|statistician|"
    r"nutritionist|food technologist|formulator|machinist|mechanic|electrician|welder|foreman|"
    r"storekeeper|warehouse|logistics|procurement|receptionist|secretary|expert|partner manager)\b", re.I)
NOT_A_TITLE_RE = re.compile(r"\b(we|our|you|your|us|i|my|apply|submit|send|read more|learn more|view|see all|"
                            r"privacy|cookies?|terms|copyright|all rights)\b|[.!?:]$|@|©", re.I)
BLOCK_TAGS = {"a", "p", "div", "li", "ul", "ol", "td", "th", "tr", "table", "section", "article", "header",
              "footer", "nav", "button", "h1", "h2", "h3", "h4", "h5", "h6", "br", "dt", "dd", "label", "option"}


class _TextBlockParser(HTMLParser):
    """Splits a page into short text blocks (one per heading, list item, link, div, ...) with the enclosing link."""

    def __init__(self):
        super().__init__()
        self.blocks, self._text, self._hrefs, self._skip = [], [], [], 0

    def _flush(self):
        text = " ".join(" ".join(self._text).split())
        if text:
            self.blocks.append((text, next((h for h in reversed(self._hrefs) if h), None)))
        self._text = []

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "svg", "noscript", "template"):
            self._skip += 1
        elif tag in BLOCK_TAGS:
            self._flush()
            if tag == "a":
                self._hrefs.append(dict(attrs).get("href"))

    def handle_endtag(self, tag):
        if tag in ("style", "script", "svg", "noscript", "template"):
            self._skip = max(0, self._skip - 1)
        elif tag in BLOCK_TAGS:
            self._flush()
            if tag == "a" and self._hrefs:
                self._hrefs.pop()

    def handle_data(self, data):
        if not self._skip:
            self._text.append(data)


def _looks_like_job_title(text):
    words = text.split()
    return (2 <= len(text) <= 90 and 1 <= len(words) <= 10 and JOB_TITLE_RE.search(text)
            and not NOT_A_TITLE_RE.search(text))


def job_titles_on_page(html, page_url):
    """Job titles on a custom careers page that lists roles as text (headings, cards, list items), with or
    without links to per-job pages. Used for careers pages the user added explicitly."""
    parser = _TextBlockParser()
    parser.feed(html)
    parser.close()
    jobs = {}
    for text, href in parser.blocks:
        if not _looks_like_job_title(text):
            continue
        url = page_url
        if href and not href.startswith(("#", "mailto:", "tel:", "javascript:")):
            url = urljoin(page_url, href).split("#")[0]
        job_id = "title:" + " ".join(text.lower().split())
        jobs.setdefault(job_id, _job(job_id, text, None, url))
    return list(jobs.values())


def _rendered_jobs(rendered, titles):
    """Jobs on a browser-rendered page, including iframes (each frame's links resolve against its own URL)."""
    jobs = {}
    for frame_url, html in rendered["frames"]:
        base = frame_url if frame_url.startswith("http") else rendered["url"]
        found = job_titles_on_page(html, base) if titles else job_links_on_page(html, base)
        for job in found:
            jobs.setdefault(job["id"], job)
    return list(jobs.values())


def fetch_page(board):
    if board.get("render"):
        rendered = render_page(board["url"])
        if rendered is None:
            raise RuntimeError("this careers page loads its jobs with JavaScript and needs a browser: "
                               "install Playwright (see README)")
        return _rendered_jobs(rendered, titles=board.get("mode") == "titles")
    html = _get_page(board["url"]).text
    if board.get("mode") == "titles":
        return job_titles_on_page(html, board["url"])
    return job_links_on_page(html, board["url"])


ATS_NAMES = {
    "greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby", "workable": "Workable",
    "recruitee": "Recruitee", "smartrecruiters": "SmartRecruiters", "comeet": "Comeet",
    "workday": "Workday", "page": "Careers page",
}

FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "workable": fetch_workable,
    "recruitee": fetch_recruitee,
    "smartrecruiters": fetch_smartrecruiters,
    "comeet": fetch_comeet,
    "workday": fetch_workday,
    "page": fetch_page,
}


def fetch_jobs(board):
    return FETCHERS[board["ats"]](board)


def board_url(board):
    """Human-facing link to the board, for Telegram messages."""
    ats = board["ats"]
    if ats == "greenhouse":
        return f"https://job-boards.greenhouse.io/{board['id']}"
    if ats == "lever":
        return f"https://jobs.lever.co/{board['id']}"
    if ats == "ashby":
        return f"https://jobs.ashbyhq.com/{board['id']}"
    if ats == "workable":
        return f"https://apply.workable.com/{board['id']}"
    if ats == "recruitee":
        return f"https://{board['id']}.recruitee.com"
    if ats == "smartrecruiters":
        return f"https://jobs.smartrecruiters.com/{board['id']}"
    if ats == "comeet":
        return board.get("page") or f"https://www.comeet.com/jobs/{board['uid']}"
    if ats == "workday":
        return f"https://{board['host']}/{board['site']}"
    if ats == "page":
        return board["url"]
    return ""


# ---------------------------------------------------------------- detection from a URL

URL_PATTERNS = [
    ("greenhouse", re.compile(r"greenhouse\.io/embed/job_board(?:/js)?\?for=([A-Za-z0-9_-]+)")),
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([A-Za-z0-9_-]+)")),
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)")),
    ("lever", re.compile(r"api\.lever\.co/v0/postings/([A-Za-z0-9_.-]+)")),
    ("ashby", re.compile(r"api\.ashbyhq\.com/posting-api/job-board/([A-Za-z0-9_.%-]+)")),
    ("workable", re.compile(r"apply\.workable\.com/api/v\d/(?:widget/)?accounts/([A-Za-z0-9_-]+)")),
    ("smartrecruiters", re.compile(r"api\.smartrecruiters\.com/v1/companies/([A-Za-z0-9_-]+)")),
    ("lever", re.compile(r"jobs\.lever\.co/([A-Za-z0-9_.-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)")),
    ("workable", re.compile(r"apply\.workable\.com/([A-Za-z0-9_-]+)")),
    ("recruitee", re.compile(r"([A-Za-z0-9-]+)\.recruitee\.com")),
    ("smartrecruiters", re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9_-]+)")),
]
COMEET_RE = re.compile(r"comeet\.(?:com|co)/jobs/([A-Za-z0-9_.-]+)/([0-9A-Fa-f]{2}\.[0-9A-Fa-f]{3})")
WORKDAY_RE = re.compile(r"([A-Za-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)")
COMEET_API_RE = re.compile(r"comeet\.co/careers-api/2\.0/company/([0-9A-Fa-f]{2}\.[0-9A-Fa-f]{3})/positions"
                           r"[^\s\"'<>]*?[?&]token=([A-Za-z0-9]+)")
# Comeet's embedded careers widget: COMEET.init({"token": "...", "company-uid": "XX.XXX", ...})
COMEET_EMBED_UID_RE = re.compile(r"""["']?company[-_]?uid["']?\s*[:=]\s*["']([0-9A-Fa-f]{2}\.[0-9A-Fa-f]{3})["']""", re.I)
COMEET_TOKEN_RES = [
    re.compile(r"""["']?token["']?\s*[:=]\s*["']([A-Za-z0-9]{16,})["']"""),
    re.compile(r"[?&]token=([A-Za-z0-9]{16,})"),
]


def _comeet_board(match, text_with_token=""):
    slug, uid = match.group(1), match.group(2).upper()
    page = f"https://www.comeet.com/jobs/{slug}/{uid}"
    token = None
    for source in (text_with_token, None):
        if source is None:
            source = _get_page(page).text
        for regex in COMEET_TOKEN_RES:
            m = regex.search(source)
            if m:
                token = m.group(1)
                break
        if token:
            break
    if not token:
        raise LookupError(f"found Comeet board {page} but could not read its API token. "
                          f"Add it manually: <name> | {page}?token=<TOKEN>")
    return {"ats": "comeet", "uid": uid, "token": token, "page": page}


def _comeet_embed_board(text, page_url=None):
    """A Comeet widget embedded in a company's own careers page (no comeet.com link on the page)."""
    for m in COMEET_EMBED_UID_RE.finditer(text):
        nearby = text[max(0, m.start() - 1500):m.end() + 1500]  # the token sits in the same init call
        for regex in COMEET_TOKEN_RES:
            t = regex.search(nearby)
            if not t:
                continue
            board = {"ats": "comeet", "uid": m.group(1).upper(), "token": t.group(1), "page": page_url}
            try:
                fetch_comeet(board)
            except (requests.RequestException, ValueError, KeyError, TypeError):
                continue
            return board
    return None


def board_from_text(text, page_url=None):
    """Find an ATS board referenced in a URL or an HTML page. Returns a board dict or None."""
    m = WORKDAY_RE.search(text)
    if m:
        tenant, wd, site = m.groups()
        return {"ats": "workday", "host": f"{tenant}.{wd}.myworkdayjobs.com", "tenant": tenant, "site": site}
    m = COMEET_RE.search(text)
    if m:
        return _comeet_board(m, text)
    m = COMEET_API_RE.search(text)
    if m:
        return {"ats": "comeet", "uid": m.group(1).upper(), "token": m.group(2), "page": page_url}
    if page_url:
        board = _comeet_embed_board(text, page_url)
        if board:
            return board
    for ats, regex in URL_PATTERNS:
        for m in regex.finditer(text):
            if m.group(1).lower() not in {"embed", "api", "www", "jobs", "v1"}:
                return {"ats": ats, "id": m.group(1)}
    return None


CAREERS_LINK_RE = re.compile(r"career|jobs?\b|join|hiring|open.?(positions|roles)|work.?with.?us|vacanc", re.I)


def _careers_links(html, url):
    """Same-site links on a page that look like they lead to careers / open-positions pages."""
    found = []
    for link, text in page_links(html, url):
        if _same_site(link, url) and link.rstrip("/") != url.rstrip("/") and (
                CAREERS_LINK_RE.search(urlparse(link).path) or CAREERS_LINK_RE.search(text)):
            found.append(link)
    return list(dict.fromkeys(found))


def _board_mentioned(html, url):
    """The page names an ATS (e.g. '"source":"ashby"') without linking to it: try the site's domain as the slug."""
    domain = urlparse(url).netloc.lower().removeprefix("www.")
    slugs = list(dict.fromkeys([domain, domain.split(".")[0], domain.replace(".", "")]))
    text = html.lower()
    for ats in PROBE_ORDER:
        if ats not in text:
            continue
        for slug in slugs:
            result = _probe(ats, slug)
            if result and result[1] > 0:
                return result[0]
    return None


def board_from_url(url, depth=1, custom_page=False, render=False):
    """Resolve a URL: a direct ATS link, or a company page that links/embeds a job board.

    Follows careers-looking links up to `depth` levels (homepage -> careers -> open positions). If no ATS
    is behind it, falls back to watching the job links on the company's own careers page.
    With custom_page=True (a link the user sent), a page that lists roles some other way (titles without
    per-job links, cards, ...) is still tracked, by watching the job titles shown on it.
    With render=True (always for custom pages), a page with nothing in its plain HTML is also loaded in a
    headless browser, to catch job lists and job-board widgets that JavaScript adds.
    """
    board = board_from_text(url)
    if board:
        return board
    render = render or custom_page
    try:
        resp = _get_page(url)
        url, html = resp.url, resp.text
    except requests.RequestException:
        if not (render and render_available()):
            raise
        html = ""  # blocked for plain requests (e.g. bot protection): the browser may still get through
    if html:
        board = board_from_text(html, url)
        if board:
            return board
        board = _board_mentioned(html, url)
        if board:
            return board
        if job_links_on_page(html, url):
            return {"ats": "page", "url": url}
    rendered = render_page(url) if render else None
    if rendered:
        url = rendered["url"]
        board = board_from_text("\n".join(rendered["requests"] + [h for _, h in rendered["frames"]]), url)
        if board:
            return board
        if _rendered_jobs(rendered, titles=False):
            return {"ats": "page", "url": url, "render": True}
        if not html:
            html = rendered["frames"][0][1] if rendered["frames"] else ""
    if depth > 0:
        for link in _careers_links(html, url)[:6]:
            try:
                return board_from_url(link, depth - 1)
            except (LookupError, requests.RequestException):
                continue
    if custom_page:
        # The browser sees everything the plain HTML has plus what JavaScript adds, so prefer it when available.
        return {"ats": "page", "url": url, "mode": "titles", **({"render": True} if rendered else {})}
    raise LookupError(f"no job listings found on {url} (if the page loads jobs with JavaScript, "
                      f"open a job there and send the link of its 'all jobs' page)")


# ---------------------------------------------------------------- detection from a name

PROBE_ORDER = ["greenhouse", "lever", "ashby", "workable", "recruitee"]


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def slug_candidates(name):
    words = re.findall(r"[a-z0-9]+", name.lower())
    tlds = {"com", "io", "ai", "co", "il", "net", "org", "inc", "ltd"}
    core = [w for w in words if w not in tlds] or words
    joined, full = "".join(core), "".join(words)
    dotted = re.sub(r"[^a-z0-9.]", "", name.lower())  # e.g. Ashby's "monday.com"
    candidates = [full, joined, "-".join(core), "_".join(core), dotted]
    candidates += [joined + s for s in ("inc", "hq", "io", "ai", "careers", "jobs", "ltd", "com")]
    return list(dict.fromkeys(c for c in candidates if c))


def _probe(ats, slug):
    """Return (board, job_count, verified_name) if the slug exists on this ATS, else None."""
    board = {"ats": ats, "id": slug}
    try:
        jobs = fetch_jobs(board)
    except (requests.RequestException, ValueError, KeyError):
        return None
    name = None
    try:
        if ats == "greenhouse":
            name = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}").get("name")
        elif ats == "workable":
            name = _get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}").get("name")
    except (requests.RequestException, ValueError):
        pass
    return board, len(jobs), name


def detect_by_name(name):
    """Probe the public ATS APIs with guessed board slugs, then fall back to the company's website.

    Returns (board, job_count).
    """
    slugs = slug_candidates(name)
    # Workable/Recruitee rate-limit aggressively, so only try them with the plain name guesses.
    tasks = [(ats, slug) for i, slug in enumerate(slugs) for ats in PROBE_ORDER
             if i < 5 or ats in ("greenhouse", "lever", "ashby")]
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda t: _probe(*t), tasks))

    target = _norm(name)
    hits = []
    for (ats, slug), result in zip(tasks, results):
        if not result:
            continue
        board, count, board_name = result
        name_matches = bool(board_name) and (_norm(board_name).startswith(target) or target.startswith(_norm(board_name)))
        # Suffixed guesses like "wizinc" only count as trustworthy when the board's own name matches.
        trusted = name_matches or slugs.index(slug) < 5
        # Companies often leave a stale, near-empty board behind when they switch ATS: prefer the busy one.
        score = (count > 0, trusted, count, -slugs.index(slug), -PROBE_ORDER.index(ats))
        hits.append((score, board, count))
    hits.sort(key=lambda h: h[0], reverse=True)
    if hits and hits[0][0][:2] == (True, True):  # a trusted board with open jobs
        return hits[0][1], hits[0][2]

    # No convincing ATS board under the company's name: look on the company's own website instead.
    board = detect_by_website(name)
    if board:
        return board, len(fetch_jobs(board))
    if hits:
        return hits[0][1], hits[0][2]
    raise LookupError(f"couldn't find a job board or website for '{name}'. "
                      f"Send the careers page link: /add {name} https://...")


def website_candidates(name):
    """Likely homepages for a company name: 'monday.com' as-is, otherwise immunai.com / .io / .ai / ..."""
    words = re.findall(r"[a-z0-9-]+(?:\.[a-z]{2,})+", name.lower())
    if words:
        return [f"https://{words[0]}", f"https://www.{words[0]}"]
    core = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in {"inc", "ltd"}]
    bases = list(dict.fromkeys(["".join(core), "-".join(core)]))
    return [f"https://{b}.{tld}" for b in bases for tld in ("com", "io", "ai", "co", "co.il", "tech", "dev")]


def detect_by_website(name):
    """Find the company's website, check it's really theirs, and look for its careers page."""
    for site in website_candidates(name):
        try:
            resp = _get_page(site)
        except requests.RequestException:
            continue
        if _norm(name) not in _norm(resp.text[:300_000]):
            continue  # domain exists but doesn't mention the company: probably not theirs
        for i, page in enumerate([resp.url] + _careers_links(resp.text, resp.url)[:6]):
            try:
                # Also open the first two careers-looking pages in a browser if their HTML has no jobs.
                return board_from_url(page, depth=1, render=i in (1, 2))
            except (LookupError, requests.RequestException):
                continue
        raise LookupError(f"found {resp.url} but couldn't find its open positions. "
                          f"Send the careers page link: /add {name} https://...")
    return None


def resolve(name, url=None):
    """Resolve a company to a board. Returns (board, job_count)."""
    if url:
        board = board_from_url(url, custom_page=True)
        return board, len(fetch_jobs(board))
    return detect_by_name(name)
