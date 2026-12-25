#!/usr/bin/env python3
"""Load test: N students take a live quiz at the same time.

Standard library only. Each simulated student does what a real one does:

    GET  /signup/                 (gets the CSRF cookie)
    POST /signup/                 (unique email: load-<run>-<i>@example.com, and a unique phone)
    GET  /quiz/<id>/
    POST /quiz/<id>/enter/        (only when the quiz has an entry window that is open)
    POST /quiz/<id>/start/
    GET  /quiz/<id>/take/         (question and choice ids are read from the page)
    POST /quiz/<id>/save/         (once per question, with a random think time)
    POST /quiz/<id>/submit/
    GET  /quiz/<id>/leaderboard/  (a few polls, like the page does on its own)

Usage:

    python scripts/loadtest.py http://localhost:8000                # 100 students
    python scripts/loadtest.py http://localhost:8000 -n 200
    python scripts/loadtest.py http://localhost:8000 --sync-submit  # everyone submits in the same instant

A quiz must be live (open) when you run it. The quiz is found automatically;
pass --quiz <id> to choose one.

Exit code: 0 = clean, 1 = a 5xx response or connection error happened,
2 = the flow failed some other way (unexpected status, no live quiz...).

Afterwards remove the fake students so they don't stay on the leaderboard:

    docker compose exec web python manage.py cleanup_loadtest
"""
import argparse
import http.client
import json
import random
import re
import secrets
import sys
import threading
import time
import zlib
from collections import Counter, defaultdict
from urllib.parse import urlencode, urlsplit

# The messages the site shows when a quiz's entry window keeps a student out.
ENTRY_OVER = "Entry for this quiz is over."
ENTRY_NOT_OPEN = "Entry hasn't opened yet."

RADIO_RE = re.compile(r"<input\b[^>]*>", re.I)
ATTR_RE = re.compile(r'([\w-]+)\s*=\s*"([^"]*)"')


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.latency = defaultdict(list)  # step -> [ms]
        self.errors = Counter()  # (step, what) -> n
        self.order = []

    def record(self, step, ms, error=None):
        with self.lock:
            if step not in self.latency:
                self.order.append(step)
            self.latency[step].append(ms)
            if error:
                self.errors[(step, error)] += 1

    def fail(self, step, what):
        with self.lock:
            if step not in self.latency:
                self.order.append(step)
                self.latency[step]  # make the row exist
            self.errors[(step, what)] += 1


class FlowError(Exception):
    pass


class Browser:
    """One student's browser: a keep-alive connection plus a cookie jar."""

    def __init__(self, base, timeout, stats):
        u = urlsplit(base)
        self.https = u.scheme == "https"
        self.host = u.hostname
        self.port = u.port or (443 if self.https else 80)
        self.origin = f"{u.scheme}://{u.netloc}"
        self.prefix = u.path.rstrip("/")
        self.timeout = timeout
        self.stats = stats
        self.cookies = {}
        self.conn = None

    def _connect(self):
        cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        self.conn = cls(self.host, self.port, timeout=self.timeout)

    def close(self):
        if self.conn:
            self.conn.close()
            self.conn = None

    def _once(self, method, path, body, headers):
        self.conn.request(method, self.prefix + path, body=body, headers=headers)
        resp = self.conn.getresponse()
        data = resp.read()
        for raw in resp.msg.get_all("Set-Cookie") or []:
            name, _, value = raw.split(";", 1)[0].strip().partition("=")
            if value and "max-age=0" not in raw.lower():
                self.cookies[name] = value
            else:
                self.cookies.pop(name, None)
        if (resp.getheader("Connection") or "").lower() == "close":
            self.close()
        return resp.status, resp.getheader("Location"), data.decode("utf-8", "replace")

    def request(self, step, method, path, form=None, json_body=None, expect=(200,)):
        """One HTTP request, timed and recorded under `step`. No redirect following."""
        headers = {"User-Agent": "zenox-loadtest", "Accept": "*/*"}
        body = None
        if form is not None:
            body = urlencode(form)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif json_body is not None:
            body = json.dumps(json_body)
            headers["Content-Type"] = "application/json"
        if method == "POST":
            headers["X-CSRFToken"] = self.cookies.get("csrftoken", "")
            headers["Origin"] = self.origin
            headers["Referer"] = self.origin + "/"
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())

        start = time.perf_counter()
        try:
            reused = self.conn is not None
            if not reused:
                self._connect()
            try:
                status, location, text = self._once(method, path, body, headers)
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
                # The server closed an idle keep-alive connection: a browser
                # quietly reconnects and retries, so do the same (once).
                if not reused:
                    raise
                self.close()
                self._connect()
                status, location, text = self._once(method, path, body, headers)
        except Exception as exc:  # connection refused, timeout, reset...
            self.close()
            ms = (time.perf_counter() - start) * 1000
            self.stats.record(step, ms, error=f"connection: {type(exc).__name__}")
            raise FlowError(f"{step}: {type(exc).__name__}: {exc}") from exc
        ms = (time.perf_counter() - start) * 1000
        if status in expect:
            self.stats.record(step, ms)
        else:
            self.stats.record(step, ms, error=f"HTTP {status}")
            raise FlowError(f"{step}: HTTP {status} (expected {expect})")
        return status, location, text

    def local_path(self, location):
        u = urlsplit(location)
        path = u.path
        if self.prefix and path.startswith(self.prefix):
            path = path[len(self.prefix):]
        return path + ("?" + u.query if u.query else "")


def phone_for(run, label):
    """A mobile number the signup form accepts (10 digits starting 96, 97 or 98).

    Each run tag gets its own block of 10,000 numbers and each student one number
    in it (the probe takes 0000), so no two students of a run share a phone.
    """
    block = zlib.crc32(str(run).encode()) % 30000
    index = int(label) % 10000 if label.isdigit() else 0
    return str(9_600_000_000 + block * 10000 + index)


def signup(browser, run, label, name):
    browser.request("GET signup", "GET", "/signup/")
    email = f"load-{run}-{label}@example.com"
    form = {
        "full_name": name, "email": email, "phone": phone_for(run, label),
        "password": f"pw-{run}-{label}", "next": "",
    }
    _, location, text = browser.request(
        "POST signup",
        "POST",
        "/signup/",
        form=form,
        expect=(302, 200),
    )
    if not location:  # 200 = the form came back with an error
        browser.stats.fail("POST signup", "form rejected")
        raise FlowError("POST signup: form was rejected (page re-rendered)")
    browser.request("GET home (after signup)", "GET", browser.local_path(location))


def parse_questions(html):
    """{question_id: [choice_id, ...]} from the radio inputs on the take page."""
    questions = defaultdict(list)
    for tag in RADIO_RE.findall(html):
        attrs = dict(ATTR_RE.findall(tag))
        if attrs.get("type") == "radio" and attrs.get("name", "").startswith("q_"):
            try:
                questions[int(attrs["name"][2:])].append(int(attrs["value"]))
            except (KeyError, ValueError):
                continue
    return questions


def find_live_quiz(base, run, timeout):
    """Sign up one probe student and look for a quiz page with a Start button."""
    stats = Stats()
    b = Browser(base, timeout, stats)
    try:
        signup(b, run, "probe", f"Load {run} probe")
        _, _, home = b.request("probe", "GET", "/")
        ids = list(dict.fromkeys(int(i) for i in re.findall(r"/quiz/(\d+)/", home)))
        for quiz_id in ids:
            _, _, page = b.request("probe", "GET", f"/quiz/{quiz_id}/")
            if f"/quiz/{quiz_id}/start/" in page or f"/quiz/{quiz_id}/enter/" in page:
                return quiz_id
    finally:
        b.close()
    return None


def student(i, args, stats, gates, submitted):
    rng = random.Random(f"{args.run}-{i}")
    b = Browser(args.base_url, args.timeout, stats)
    q = args.quiz
    try:
        gates["go"].wait()
        if args.ramp:
            time.sleep(args.ramp * i / max(args.students, 1))

        signup(b, args.run, f"{i:03d}", f"Load {args.run} {i:03d}")
        _, _, page = b.request("GET quiz page", "GET", f"/quiz/{q}/")
        if f"/quiz/{q}/enter/" in page:  # the quiz has an entry window and it is open
            b.request("POST enter", "POST", f"/quiz/{q}/enter/", form={}, expect=(302,))
        _, location, _ = b.request("POST start", "POST", f"/quiz/{q}/start/", form={}, expect=(302,))
        if not location or not location.rstrip("/").endswith("/take"):
            # Sent back to the quiz page: read the reason it gives.
            why = "quiz not open"
            if location:
                _, _, back = b.request("GET quiz page", "GET", b.local_path(location), expect=(200, 302))
                if ENTRY_OVER in back or ENTRY_NOT_OPEN in back.replace("&#x27;", "'"):
                    why = "entry window closed"
            stats.fail("POST start", why)
            if why == "entry window closed":
                raise FlowError(
                    "POST start: refused, this quiz's entry window is not open and new "
                    "students cannot enter it (set a new entry time in /admin/, or clear it)"
                )
            raise FlowError(f"POST start: redirected to {location} (is the quiz live?)")
        _, _, take = b.request("GET take", "GET", b.local_path(location))
        questions = parse_questions(take)
        if not questions:
            stats.fail("GET take", "no questions on page")
            raise FlowError("GET take: no questions found on the page")

        picks = {}
        for question_id, choices in questions.items():
            time.sleep(rng.uniform(args.think_min, args.think_max))
            picks[question_id] = rng.choice(choices)
            b.request(
                "POST save (autosave)",
                "POST",
                f"/quiz/{q}/save/",
                json_body={"question": str(question_id), "choice": str(picks[question_id])},
            )

        if args.sync_submit:  # the timer ran out for everybody at once
            try:
                gates["submit"].wait(timeout=args.timeout * 4)
            except threading.BrokenBarrierError:
                pass
        form = {f"q_{k}": v for k, v in picks.items()}
        _, location, _ = b.request("POST submit", "POST", f"/quiz/{q}/submit/", form=form, expect=(302,))
        _, _, review = b.request("GET review", "GET", b.local_path(location), expect=(200, 302))
        with stats.lock:
            submitted.append(i)

        for _ in range(args.polls):
            b.request("GET leaderboard (poll)", "GET", f"/quiz/{q}/leaderboard/")
            time.sleep(args.poll_interval)
    except FlowError as exc:
        if args.verbose:
            print(f"  student {i:03d}: {exc}", file=sys.stderr)
        if args.sync_submit:
            gates["submit"].abort()  # don't leave the others waiting for this one
    finally:
        b.close()


def pct(values, p):
    if not values:
        return 0.0
    values = sorted(values)
    k = min(len(values) - 1, max(0, round(p / 100 * (len(values) - 1))))
    return values[k]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("base_url", help="e.g. http://localhost:8000")
    ap.add_argument("-n", "--students", type=int, default=100)
    ap.add_argument("--quiz", type=int, help="quiz id (default: the live one, found automatically)")
    ap.add_argument("--run", default=secrets.token_hex(3), help="tag used in the fake emails/names")
    ap.add_argument("--think-min", type=float, default=0.2, help="min seconds between answers")
    ap.add_argument("--think-max", type=float, default=1.5, help="max seconds between answers")
    ap.add_argument("--ramp", type=float, default=0, help="spread the arrivals over this many seconds (default: all at once)")
    ap.add_argument("--sync-submit", action="store_true", help="everyone submits in the same instant (timer ran out)")
    ap.add_argument("--polls", type=int, default=3, help="leaderboard polls per student after submitting")
    ap.add_argument("--poll-interval", type=float, default=2.0)
    ap.add_argument("--timeout", type=float, default=30, help="per-request timeout in seconds")
    ap.add_argument("-v", "--verbose", action="store_true", help="print each failed student")
    args = ap.parse_args()
    args.base_url = args.base_url.rstrip("/")

    print(f"Target {args.base_url} | {args.students} students | run tag '{args.run}'")
    if args.quiz is None:
        try:
            args.quiz = find_live_quiz(args.base_url, args.run, args.timeout)
        except FlowError as exc:
            print(f"Could not reach the site: {exc}", file=sys.stderr)
            return 1
        if args.quiz is None:
            print("No live quiz found (none shows a Start button). Open one in /admin/ or pass --quiz.", file=sys.stderr)
            return 2
    print(f"Quiz id {args.quiz}")

    stats = Stats()
    submitted = []
    gates = {"go": threading.Event(), "submit": threading.Barrier(args.students)}
    threads = [
        threading.Thread(target=student, args=(i, args, stats, gates, submitted), daemon=True)
        for i in range(1, args.students + 1)
    ]
    for t in threads:
        t.start()
    wall_start = time.perf_counter()
    gates["go"].set()
    for t in threads:
        t.join()
    wall = time.perf_counter() - wall_start

    # Everyone who submitted should now be on the leaderboard.
    on_board = None
    try:
        time.sleep(3)  # let the short-lived leaderboard cache expire
        b = Browser(args.base_url, args.timeout, Stats())
        _, _, board = b.request("check", "GET", f"/quiz/{args.quiz}/leaderboard/")
        b.close()
        on_board = len(set(re.findall(rf"Load {re.escape(args.run)} (\d{{3}})", board)))
    except FlowError:
        pass

    total = sum(len(v) for v in stats.latency.values())
    print()
    print(f"{'step':<26}{'requests':>9}{'p50 ms':>9}{'p95 ms':>9}{'max ms':>9}{'errors':>8}")
    print("-" * 70)
    for step in stats.order:
        v = stats.latency[step]
        errs = sum(n for (s, _), n in stats.errors.items() if s == step)
        print(f"{step:<26}{len(v):>9}{pct(v, 50):>9.0f}{pct(v, 95):>9.0f}{max(v, default=0):>9.0f}{errs:>8}")
    print("-" * 70)
    everything = [ms for v in stats.latency.values() for ms in v]
    print(f"{'all requests':<26}{total:>9}{pct(everything, 50):>9.0f}{pct(everything, 95):>9.0f}{max(everything, default=0):>9.0f}{sum(stats.errors.values()):>8}")
    print()
    print(f"Wall time {wall:.1f}s | {total / wall:.0f} requests/s on average")
    print(f"Students who completed the whole flow: {len(submitted)}/{args.students}")
    if on_board is not None:
        print(f"Students on the leaderboard afterwards: {on_board}/{args.students}")

    server_side = 0
    other = 0
    if stats.errors:
        print("\nErrors:")
        for (step, what), n in sorted(stats.errors.items()):
            print(f"  {n:>5} x {what:<28} at {step}")
            m = re.match(r"HTTP (\d+)", what)
            if what.startswith("connection") or (m and int(m.group(1)) >= 500):
                server_side += n
            else:
                other += n
    print("\nRemove the fake students afterwards:  python manage.py cleanup_loadtest")
    if server_side:
        print(f"\nFAIL: {server_side} server errors / connection errors.")
        return 1
    if other or len(submitted) != args.students or (on_board is not None and on_board != args.students):
        print("\nFAIL: the flow did not complete for every student.")
        return 2
    print("\nPASS: no errors.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
