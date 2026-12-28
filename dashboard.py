"""Local dashboard website: `python main.py --serve` then open http://localhost:8000.

Serves dashboard/index.html plus a small JSON API built from state.json. GitHub Actions commits state.json
to the repo, so the server fetches it every few minutes and reads it straight from the fetched branch:
your working copy is never touched, and local edits don't get in the way.
"""
import json
import os
import re
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ats

ROOT = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(ROOT, "dashboard", "index.html")
PULL_EVERY = 5 * 60  # seconds
RUN_MINUTES = (7, 37)  # keep in sync with the cron schedule in .github/workflows/scraper.yml
WEEK = 7 * 86400

sync = {"pulled_at": None, "error": None}
sync_lock = threading.Lock()


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=60)


def repo():
    remote = git("config", "--get", "remote.origin.url").stdout.strip()
    return re.sub(r"^.*github\.com[:/]|\.git$", "", remote)


def pull():
    """Fetch the latest state.json committed by GitHub Actions."""
    with sync_lock:
        result = git("fetch", "--quiet")
        if result.returncode == 0:
            sync.update(pulled_at=time.time(), error=None)
        else:
            lines = [l.strip() for l in result.stderr.splitlines() if l.strip() and not l.startswith("hint:")]
            sync["error"] = lines[0] if lines else "git pull failed"
            print(f"git pull failed: {result.stderr.strip()}")


def _pull_loop():
    while True:
        time.sleep(PULL_EVERY)
        pull()


def _status(entry):
    if entry.get("error"):
        return "not_found"
    if not entry.get("board"):
        return "pending"
    if entry.get("failures"):
        return "failing"
    return "ok"


def _dedupe(jobs):
    """Keep the newest entry per role, in case a role was announced twice (e.g. it was re-posted)."""
    seen, out = set(), []
    for j in jobs:
        if (j["company"], j["id"]) not in seen:
            seen.add((j["company"], j["id"]))
            out.append(j)
    return out


def _fetched_file(path):
    """A file's contents on the fetched upstream branch (e.g. origin/master), or None."""
    result = git("show", f"@{{u}}:{path}")
    return result.stdout if result.returncode == 0 else None


def build_data():
    """Everything the page shows, derived from companies.txt + state.json (as last fetched from GitHub)."""
    from main import load_companies, load_state, key, parse_line  # main imports this module: import lazily

    os.chdir(ROOT)
    state_text, companies_text = _fetched_file("state.json"), _fetched_file("companies.txt")
    state = load_state()  # local copy: fallback when there's no upstream yet
    if state_text:
        state = {"companies": {}, **json.loads(state_text)}
    company_list = ([c for c in map(parse_line, companies_text.splitlines()) if c]
                    if companies_text is not None else load_companies())
    now = time.time()
    companies = []
    for name, _ in company_list:
        entry = state["companies"].get(key(name), {})
        board = entry.get("board")
        jobs = entry.get("jobs")
        new_dates = [j["first_seen"] for j in jobs or [] if j.get("first_seen")]
        companies.append({
            "name": name,
            "status": _status(entry),
            "error": entry.get("error"),
            "failures": entry.get("failures", 0),
            "source": ats.ATS_NAMES.get(board["ats"], board["ats"]) if board else None,
            "board_url": ats.board_url(board) if board else None,
            "checked_at": entry.get("checked_at"),
            "open": len(jobs) if jobs is not None else None,
            "new_week": sum(1 for t in new_dates if now - t < WEEK) if jobs is not None else None,
            "latest_new": max(new_dates) if new_dates else None,
            "jobs": [{k: j.get(k) for k in ("title", "location", "url", "first_seen")} for j in jobs or []],
        })
    return {
        "now": now,
        "repo": repo(),
        "last_run": state.get("last_run"),
        "run_minutes": RUN_MINUTES,
        "pulled_at": sync["pulled_at"],
        "pull_error": sync["error"],
        "companies": companies,
        "recent": _dedupe(sorted(state.get("recent", []), key=lambda j: j["found_at"], reverse=True)),
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, content_type, status=200):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            with open(PAGE, "rb") as f:
                self._send(f.read(), "text/html; charset=utf-8")
        elif path == "/api/data":
            self._send(json.dumps(build_data()), "application/json")
        else:
            self._send("not found", "text/plain", 404)

    def do_POST(self):
        if self.path == "/api/sync":
            pull()
            self._send(json.dumps(build_data()), "application/json")
        else:
            self._send("not found", "text/plain", 404)

    def log_message(self, *args):
        pass  # keep the terminal quiet


def serve(port=8000, open_browser=True):
    print("Pulling latest data from GitHub...")
    pull()
    if sync["error"]:
        print(f"  (showing local data: {sync['error']})")
    for candidate in range(port, port + 20):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", candidate), Handler)
            break
        except OSError:
            continue
    else:
        raise SystemExit(f"No free port between {port} and {port + 19}")
    url = f"http://localhost:{server.server_port}"
    print(f"Dashboard running at {url}  (Ctrl+C to stop)")
    threading.Thread(target=_pull_loop, daemon=True).start()
    if open_browser:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
