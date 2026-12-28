"""Job Monitor: notify a Telegram group when tracked companies post new positions.

Companies are listed by name in companies.txt (or added from Telegram with /add); the job board
for each one is detected automatically and cached in state.json.

    python main.py                  # one monitoring run (what GitHub Actions does)
    python main.py --check "Wiz"    # test detection for a company locally, no Telegram, no state change
    python main.py --serve          # open the dashboard website at http://localhost:8000
"""
import html
import json
import os
import re
import sys
import time

import requests

import ats
import dashboard

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
COMPANIES_FILE = "companies.txt"
STATE_FILE = "state.json"
FAILURE_ALERT_THRESHOLD = 3  # consecutive failed runs before warning in Telegram
RETRY_UNRESOLVED_AFTER = 24 * 3600  # seconds before re-trying detection for a company that wasn't found
RECENT_DAYS = 30  # how long new roles stay in the dashboard's "recently posted" log

HELP = (
    "🤖 <b>Job Monitor</b>\n\n"
    "➕ /add Wiz – start tracking a company\n"
    "🔗 /add Wiz https://… – use a specific careers page\n"
    "➖ /remove Wiz – stop tracking\n"
    "📋 /list – see what's tracked"
)
MAX_MESSAGE = 3800  # Telegram's limit is 4096 characters


# ---------------------------------------------------------------- telegram

def telegram(method, **payload):
    if not TELEGRAM_TOKEN:
        return None
    for _ in range(3):
        resp = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}", json=payload, timeout=30)
        data = resp.json()
        if resp.status_code == 429:  # rate limited: Telegram tells us how long to wait
            time.sleep(data.get("parameters", {}).get("retry_after", 5) + 1)
            continue
        if not data.get("ok"):
            print(f"Telegram {method} failed: {data}")
        return data
    return None


def notify(text):
    """Send an HTML-formatted message to the group (escape user/web text with esc())."""
    print(html.unescape(re.sub(r"<[^>]+>", "", text)), end="\n\n")
    if TELEGRAM_TOKEN and CHAT_ID:
        telegram("sendMessage", chat_id=CHAT_ID, text=text, parse_mode="HTML", disable_web_page_preview=True)
        time.sleep(1)  # stay under Telegram's group rate limit (20 msgs/min)


def esc(text):
    return html.escape(str(text or ""), quote=True)


def job_link(job):
    return f'<a href="{esc(job["url"])}">{esc(job["title"])}</a>'


def has_location(job):
    return job.get("location") and job["location"] != "N/A"


def notify_new_jobs(company, jobs):
    """One message per company: a single role gets its own card, several are listed together."""
    if len(jobs) == 1:
        job = jobs[0]
        notify(f"🆕 <b>{esc(company)}</b>\n{job_link(job)}" + (f"\n📍 {esc(job['location'])}" if has_location(job) else ""))
        return
    header = f"🆕 <b>{esc(company)}</b> · {len(jobs)} new roles"
    message = header
    for job in jobs:
        line = f"\n• {job_link(job)}" + (f" · 📍 {esc(job['location'])}" if has_location(job) else "")
        if len(message) + len(line) > MAX_MESSAGE:
            notify(message)
            message = header + " (cont.)"
        message += line
    notify(message)


# ---------------------------------------------------------------- companies file

def parse_line(line):
    """'Name' or 'Name | https://careers-link' -> (name, url or None)."""
    line = re.sub(r"(^|\s)#.*$", "", line).strip()  # comments; a '#' inside a URL is kept
    if not line:
        return None
    if "|" in line:
        name, url = (p.strip() for p in line.split("|", 1))
        return name, url or None
    m = re.match(r"(.+?)\s+(https?://\S+)$", line)
    return (m.group(1).strip(), m.group(2)) if m else (line, None)


def load_companies():
    if not os.path.exists(COMPANIES_FILE):
        return []
    with open(COMPANIES_FILE) as f:
        return [c for c in map(parse_line, f) if c]


def key(name):
    return name.strip().lower()


def add_company(name, url):
    lines = open(COMPANIES_FILE).read().splitlines() if os.path.exists(COMPANIES_FILE) else []
    lines = [l for l in lines if not (parse_line(l) and key(parse_line(l)[0]) == key(name))]
    lines.append(f"{name} | {url}" if url else name)
    with open(COMPANIES_FILE, "w") as f:
        f.write("\n".join(lines) + "\n")


def remove_company(name):
    lines = open(COMPANIES_FILE).read().splitlines() if os.path.exists(COMPANIES_FILE) else []
    kept = [l for l in lines if not (parse_line(l) and key(parse_line(l)[0]) == key(name))]
    with open(COMPANIES_FILE, "w") as f:
        f.write("\n".join(kept) + "\n")
    return len(kept) != len(lines)


# ---------------------------------------------------------------- state

def load_state():
    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state = json.load(f)
    state.setdefault("telegram_offset", 0)
    state.setdefault("companies", {})  # key -> {name, url, board, error, seen, jobs, failures, checked_at}
    state.setdefault("recent", [])  # new roles announced in the last RECENT_DAYS days
    return state


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)
        f.write("\n")


# ---------------------------------------------------------------- telegram commands

def process_commands(state):
    """Apply /add, /remove, /list messages sent to the group since the last run."""
    if not (TELEGRAM_TOKEN and CHAT_ID):
        return
    data = telegram("getUpdates", offset=state["telegram_offset"], timeout=0, allowed_updates=["message"])
    for update in (data or {}).get("result", []):
        state["telegram_offset"] = update["update_id"] + 1
        msg = update.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != str(CHAT_ID):
            continue  # only accept commands from our own group
        text = (msg.get("text") or "").strip()
        m = re.match(r"^/(\w+)(?:@\w+)?\s*(.*)$", text, re.S)
        if not m:
            continue
        command, arg = m.group(1).lower(), m.group(2).strip()

        if command == "add" and arg:
            name, url = parse_line(arg)
            add_company(name, url)
            state["companies"].pop(key(name), None)  # force fresh detection
            print(f"Telegram: add {name} {url or ''}")
        elif command == "remove" and arg:
            removed = remove_company(arg)
            state["companies"].pop(key(arg), None)
            notify(f"🗑 Removed <b>{esc(arg)}</b>" if removed else f"🤷 <b>{esc(arg)}</b> isn't on the list")
        elif command == "list":
            lines = []
            for name, url in load_companies():
                entry = state["companies"].get(key(name), {})
                if entry.get("error"):
                    lines.append(f"❌ {esc(name)} · not found")
                elif entry.get("board"):
                    roles = f" · {len(entry['jobs'])} roles" if entry.get("jobs") is not None else ""
                    lines.append(f"✅ {esc(name)}{roles}")
                else:
                    lines.append(f"⏳ {esc(name)} · setting up")
            notify(f"📋 <b>Tracking {len(lines)} companies</b>\n\n" + "\n".join(lines) if lines
                   else "📋 No companies yet. Add one with /add")
        elif command in ("help", "start", "add", "remove"):
            notify(HELP)


# ---------------------------------------------------------------- monitoring

def resolve_new(state, companies):
    """Detect boards for companies that are new, changed in companies.txt, or not found for a day."""
    for name, url in companies:
        entry = state["companies"].get(key(name))
        retry = bool(entry) and "error" in entry and time.time() - entry.get("error_at", 0) > RETRY_UNRESOLVED_AFTER
        if entry and entry.get("url") == url and not retry:
            continue
        print(f"Resolving {name} ...")
        entry = {"name": name, "url": url, "seen": [], "failures": 0}
        state["companies"][key(name)] = entry
        try:
            board, count = ats.resolve(name, url)
            entry["board"] = board
            entry["seeding"] = True
            source = ats.ATS_NAMES.get(board["ats"], board["ats"])
            notify(f"✅ Now tracking <b>{esc(name)}</b>\n"
                   f'💼 {count} open roles · <a href="{esc(ats.board_url(board))}">{esc(source)}</a>'
                   + (("\n👀 No roles are listed on this page right now, even when opened in a browser. New roles "
                       "will be announced when they appear. If you can see roles there, send the link of the page "
                       "that lists them." if board.get("render") else
                       "\n⚠️ No roles are visible on this page right now. If it does list roles, it probably loads "
                       "them with JavaScript and new ones can't be seen: send the link of the job board behind "
                       "it (e.g. a Comeet or Greenhouse link) instead.")
                      if count == 0 and board.get("mode") == "titles" else ""))
        except Exception as e:  # noqa: BLE001 - report any failure to the user rather than crash the run
            entry["error"], entry["error_at"] = str(e), time.time()
            if retry:
                print(f"{name}: still not found: {e}")  # already reported once, don't repeat daily
            else:
                notify(f"❌ Couldn't find <b>{esc(name)}</b>'s careers page\n"
                       f"👉 Send the link: /add {esc(name)} https://…")


def check_jobs(state, companies):
    for name, _ in companies:
        entry = state["companies"].get(key(name), {})
        board = entry.get("board")
        if not board:
            continue
        try:
            jobs = ats.fetch_jobs(board)
        except Exception as e:  # noqa: BLE001
            entry["failures"] = entry.get("failures", 0) + 1
            print(f"{name}: fetch failed ({entry['failures']}x): {e}")
            if entry["failures"] == FAILURE_ALERT_THRESHOLD:
                notify(f"⚠️ <b>{esc(name)}</b>'s careers page isn't responding\n"
                       f"👉 If it moved: /add {esc(name)} https://…")
            continue
        if entry.get("failures", 0) >= FAILURE_ALERT_THRESHOLD:
            notify(f"✅ <b>{esc(name)}</b> is back online")
        entry["failures"] = 0
        now = time.time()
        entry["checked_at"] = now

        seen = set(entry.get("seen", []))
        new_jobs = [j for j in jobs if j["id"] not in seen]
        # First run for a company: remember its existing jobs without spamming the group.
        seeding = entry.pop("seeding", False)
        if seeding:
            print(f"{name}: {len(jobs)} jobs, recorded as already seen")
        else:
            if new_jobs:
                notify_new_jobs(name, new_jobs)
            state["recent"] += [{**job, "company": name, "found_at": now} for job in new_jobs]
            print(f"{name}: {len(jobs)} jobs, {len(new_jobs)} new")
        entry["seen"] = sorted(seen | {j["id"] for j in jobs})

        # Snapshot of currently open roles for the dashboard; first_seen is None for roles open before tracking.
        first_seen = {j["id"]: j.get("first_seen") for j in entry.get("jobs", [])}
        new_ids = set() if seeding else {j["id"] for j in new_jobs}
        entry["jobs"] = [{**j, "first_seen": now if j["id"] in new_ids else first_seen.get(j["id"])} for j in jobs]


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--check":
        name, url = parse_line(sys.argv[2])
        board, count = ats.resolve(name, url)
        print(f"{name}: {board['ats']} {ats.board_url(board)} ({count} open roles)\n{json.dumps(board)}")
        for job in ats.fetch_jobs(board)[:5]:
            print(f"  - {job['title']} | {job['location']} | {job['url']}")
        return

    if sys.argv[1:2] == ["--serve"]:
        dashboard.serve(int(sys.argv[2]) if len(sys.argv) > 2 else 8000)
        return

    if not (TELEGRAM_TOKEN and CHAT_ID):
        print("TELEGRAM_TOKEN / CHAT_ID not set: printing notifications instead of sending them.\n")

    state = load_state()
    process_commands(state)
    save_state(state)  # don't re-process commands if a later step crashes

    companies = load_companies()
    current = {key(n) for n, _ in companies}
    state["companies"] = {k: v for k, v in state["companies"].items() if k in current}

    resolve_new(state, companies)
    check_jobs(state, companies)
    state["recent"] = [j for j in state["recent"] if time.time() - j["found_at"] < RECENT_DAYS * 86400]
    state["last_run"] = time.time()
    save_state(state)


if __name__ == "__main__":
    main()
