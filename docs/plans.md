# Zenox Quiz: plan

Working plan for the Zenox Academy workshop quiz site. Update it when scope changes; move finished items to "Done" rather than deleting them.

## Goal

A branded quiz site Zenox Academy can run at any workshop: students sign up, take a short timed quiz at the end of each session, and see a leaderboard ranked by score with the fastest submission breaking ties. Organisers manage everything from an admin backend. First use: the 3-day Practical Generative AI Workshop (1 hour per day, quiz in the last few minutes).

## Decisions

| Decision | Choice | Why |
|---|---|---|
| Backend | Django 5.2, server-rendered templates | Requested. Admin comes for free, no separate frontend build. |
| Database | Postgres in Docker Compose; SQLite only as a zero-config local fallback | ~100 students submit within seconds of each other. |
| Accounts | Email + password, one account per email, works across workshops | Lowest friction in a classroom. |
| Ranking | Score, then time taken. Equal score and equal time share a rank and the next rank is skipped (1, 1, 3) | "Who submitted in less time" decides ties, never beats a higher score; a true tie is shown as a tie. |
| Quiz entry | Optional entry window per quiz: opens when the session starts, lasts the minutes set in the admin, separate from the quiz's own opening time | Students who arrive late can sign up but can't take that day's quiz. |
| Admin theme | django-unfold (the one added dependency) | Requested. Gives a usable organiser dashboard, sidebar and actions without custom admin code. |
| Password hashing | scrypt (N=2^14, r=8, p=1), queued per worker | A whole class logging in at once stays responsive; older hashes upgrade on login. |
| Answer key | Hidden from everyone but staff until the quiz closes, then public | A student who finishes early must not be able to pass answers on. |
| Timing | Server clock only. Deadline = min(start + time limit, quiz close) | Device clocks can't be trusted; closing the tab must not stop the clock. |
| Abandoned attempts | Auto-submitted at the deadline with whatever was autosaved | Nobody is left off the leaderboard because of a dropped connection. |
| Question type | Single-correct multiple choice | Enough for a 4-minute quiz; keeps grading unambiguous. |
| Reuse | `Workshop` owns its quizzes and its leaderboard | Same deployment serves later workshops. |
| Events | An event is a `Workshop` with `kind="event"` (plus venue, last day, official site, cover, partnership text and partners), not a second model | Quizzes, entry windows, attempts and leaderboards work for events with no new code, and the fairness rules cover them unchanged. Games can later hang off the same record. |
| Partners | `Partner` (name, logo, site, short text) linked to a programme through `WorkshopPartner` with a role and an order | One partner can appear on many events without retyping it. A partner in use cannot be deleted by accident. |
| Uploaded pictures | Plain file uploads (PNG, JPG, WebP, 2 MB, no SVG) kept in a `media` Docker volume and served by the app at `/media/` | No new dependency (no Pillow). A handful of small logos does not need nginx or object storage yet. Backups must include the volume. |
| Home page | One active workshop alone keeps its page as home; otherwise a hub: featured programme, live quizzes, events, workshops. One programme is featured from the admin | The site now carries events as well as workshops, and the organiser picks what leads. |
| Attendance | `Attendance`: one row per student, programme and day, from a check-in, from entering or starting a quiz, or added by an organiser. Staff never counted | The owner wants to know who came to each event; quizzes already prove presence, the stall needs its own way. |
| Check-in | Per-programme mode: off, open (button), printed QR, changing QR on a screen. Scanning is the check-in: a logged-in student is recorded by the scan itself (a GET, on purpose: the code is the permission, it is idempotent and only helps the visitor); a logged-out visitor gets a 15-minute session pass and is recorded on return from login or signup | "Scan at the stall = attendance registered", with no extra button. A printed code is a link that can be forwarded, so the changing code exists for when that matters. |
| Changing code | HMAC of a per-programme secret and the time window; `CHECKIN_ROTATE_SECONDS` (default 60) per window, accepted for its own window and the next (60 to 120 s) | 30 seconds was too fast for the stall. Nothing to store, and "New check-in code" kills every old code at once. |
| Activities need check-in | Per-programme switch `activities_need_checkin` (off by default, needs a check-in mode). When on, a student must have today's `Attendance` row to enter or start a quiz; `quiz_start` and `quiz_enter` refuse and send them to the programme page. Pages, prizes and leaderboards stay visible to everyone. An attempt that exists can always be finished. A quiz no longer counts as attendance for such a programme | The owner wants one visit to the stall per day to unlock that day's activities. Locking only the start keeps the event page useful as an advert, and keeps the fairness rules untouched: the lock is an extra refusal, never a new way in. |
| One activity per student | Per-programme switch `one_activity_per_student` (off by default). When on, a student with an attempt in one quiz of the programme cannot start or enter another; `quiz_start` and `quiz_enter` refuse (after the check-in lock, before the entry rules). Pages show `played_other` | Two scholarship quizzes at the AWS stall (DevOps cohort, AI/ML microdegree): a student picks one. A switch on the programme so other events keep "play everything". |
| QR images | `segno` (pure Python, no dependencies of its own), rendered as inline SVG on staff pages only | The second added dependency. A QR encoder is not something to hand-roll, and segno needs no Pillow and writes no files. |
| Agent API | `django-agent-content` at `/api/agent/`, used from Claude Code through `agent-content-mcp`. `quiz/agent_resources.py` lists what it may touch: programmes, partners, quizzes, questions. API keys act as the staff account `agent-bot` (no password). No deletes; new programmes are hidden and new quizzes are drafts until `show` or `publish`; no students, emails or check-in secrets; choices, points and a quiz's programme are fixed once a student has started | The third added dependency. The organiser wants to run events by talking to Claude. The package is the organiser's own, small and pure Django, and it reuses ModelForms, Django permissions and the admin history, so validation and the record of changes match the admin. Not taken: a hand-written API (more code to keep safe for the same result) and giving an assistant the admin password (it could delete, see students and could not be revoked on its own). |
| Agent API over HTTP | HTTPS is required when `DEBUG` is off; `AGENT_API_ALLOW_HTTP=1` lifts that for a laptop reached as `http://localhost` | The key travels in a header. The server already sets `DJANGO_TRUST_PROXY=1`, which is how HTTPS behind nginx is recognised. |
| Question sets | Two settings per quiz: shuffle, and questions per student (a random set from a larger pool). The set is fixed at Start and stored on the attempt; the choice order is worked out from the attempt, not stored | A stall quiz is open all day and students play one after another, so the same questions in the same order get passed along. Per quiz, off by default, so classroom quizzes are unchanged. No difficulty levels: the pool is written at an even level instead. |
| Phone number | Asked for at signup, required by the form, optional in the database; stored in `StudentProfile`, one row per student, unique | Django's user table cannot take a column without replacing the user model, which is a risky change on a live site. The plan is to move to our own user model after the AWS event, with a rehearsal on a copy of the live database, copy the phones across and drop this table. |
| Email code at signup | Optional (`SIGNUP_EMAIL_CODE`, off by default): a 6-digit code by email before the account is created. Codes and rate limits in Redis; mail through Gmail SMTP | Fake and mistyped emails. Behind a switch so a mail problem on the day cannot block signups. Redis (one container, the `redis` client) because the limits have to be shared by every worker and survive cleared cookies; it is used for nothing else, so an outage only touches code signups. |
| Forgot password | `/password-reset/`: a 6-digit code by email, then a new password, on one page in two steps like signup. Codes in the same Redis cache under their own keys; the page never says whether an email has an account; staff accounts are excluded. Works with `SIGNUP_EMAIL_CODE` on or off | Students forget passwords at a stall and an organiser should not have to reset each one. A code rather than a link, so it is the same machinery, limits and tests as the signup code and needs no new dependency. |
| Mail limits | Per inbox: 3 codes an hour for signup and 3 for reset, and 6 a day for both together (`MAIL_CODES_PER_EMAIL_DAY`). Per network and per day for the whole site, shared by both | One free Gmail account sends 500 mails a day; one person must not be able to use that up. |
| Theme | zenoxacademy.com tokens: orange gradient, navy, Poppins / Inter / Space Grotesk, light default with dark toggle | Brand consistency. |

## Done

- Signup, login, logout (email + password, one account per email)
- Workshops: each owns its quizzes and standings; "Duplicate workshop" starts a new one from an old one
- Quiz lifecycle: draft, upcoming, live, closed, driven by `opens_at` + `open_minutes`
- Per-student timer, autosave on every answer with a visible "not saved" state, auto-submit at zero
- Per-quiz live leaderboard and workshop-wide standings
- Answer key with explanations and "how the class answered" percentages after close
- Admin: workshops, quizzes, questions, attempts, users; bulk question import; regrade; "Publish and open now"; "Delete all attempts" with confirmation
- Starter questions for the three GenAI workshop days (Day 1 follows the slide deck's quick quiz)
- Zenox-themed UI, light and dark, mobile menu, accessibility pass
- One-command Docker Compose deployment on Postgres, configured from `.env`
- Quiz entry window: entry opens at session start for a set number of minutes, separate from the quiz time; late students can sign up but not take that quiz; organisers can add a latecomer
- Shared ranks on every board and export (1, 1, 3)
- Workshops index when more than one workshop is active
- In-app submit confirmation with the unanswered count
- Admin on django-unfold: "Today" dashboard, Open/Close now, Open/Close entry now, pre-flight check, import with a preview step, CSV exports, move quiz dates
- Demo data: `seed_demo` (five workshops with students and results), removed with `seed_demo --clear`
- 404 and 500 pages
- Test suite (512 tests) and a load test: 100 and 200 simultaneous students with no errors

- Events (branch `events`, on trial, not deployed): Events and Workshops in the navbar, events list with cover thumbnails, event page with partners and "About our partnership", activities grouped by day, featured programme on the home page, partners and uploads in the admin, `seed_event_aws` for AWS Student Community Day Pokhara 2026

- Attendance and check-in (branch `events`, on trial, not deployed): attendance list with CSV export, four check-in modes, printable and changing QR pages in the admin, "N checked in today" on the dashboard

- Password fields: an eye button shows or hides the password; a new password (signup, reset) is typed twice, checked in the browser only (`app.js`), the second field is never sent
- One activity per student (branch `events`, on trial, not deployed): the setting on the programme form and in the agent API, the server gate, `played_other` in the page contexts, `quiz/tests/test_one_quiz.py`
- Activities need check-in (branch `events`, on trial, not deployed): the setting on the programme form, the server gate on starting and entering, `locked` in the page contexts, pre-flight and "Open now" lines, "Check-in required" on the dashboard, `quiz/tests/test_activity_gate.py`

- Agent API (branch `events`, built, not deployed to the server): `/api/agent/` with programmes, partners, quizzes and questions, the show, hide, feature, publish and set-choices actions, cover and logo uploads, `manage.py agent_key` to make, list and revoke keys, the keys in the admin under Agent content, `AGENT_API_ALLOW_HTTP` for a laptop

- Question sets (branch `events`, built, not deployed): `Quiz.shuffle`, `Quiz.questions_per_student`, the set drawn at Start, take, autosave, submit, grading and review over the student's own set, pre-flight notes, "Not in their set" in the CSV, both settings in the admin and the agent API, `quiz/tests/test_question_sets.py`

- Signup phone number and email code (branch `events`, built, not deployed): `StudentProfile`, the phone in the admin, `quiz/signup_codes.py`, the code step on the signup page, the `redis` service, `quiz/tests/test_signup_codes.py`
- Forgot password and the per-inbox daily mail cap (branch `events`, built, not deployed): `quiz/reset_views.py`, `quiz/reset_codes.py`, `quiz/emails.py` (all mail wording), the link on the log-in page, `MAIL_CODES_PER_EMAIL_DAY`, `quiz/tests/test_password_reset.py`

## Known limits

- Gmail SMTP sends 500 mails a day and may slow down a burst, such as a class of 100 signing up in the same minute. Sending from the academy's own domain through a mail service would lift that.
- Forgot password sends no mail to an address without an account, so that request answers faster than a real one; the page text is the same. Staff accounts reset with `manage.py changepassword`. There is no "change password" page for a logged-in student yet.
- The email code does not stop one person signing up with several real addresses.

- With a question pool, the settings are not locked once students have started: changing them mid-quiz leaves earlier students with a different number of questions on the same leaderboard.
- Shuffling does not hide the order the choices were written in from a student who reads the page source (the choice ids give it away). Vary where the correct choice is written.

- The agent API is not on the server yet. There it needs the new dependency installed (a rebuild), its migration, `DJANGO_TRUST_PROXY=1` and a key made with `agent_key`.

- Check-in has only been exercised by the test suite: the event page block and the admin QR pages have not been looked at in a browser, the changing-code screen's script has not been run, and no phone has scanned a code yet. Try it on the stall's device before the day.
- A printed QR code is a link: anyone who is sent it can check in on the day. Use the changing code when that matters.

- The events pages are functional but not yet designed or looked at in a browser; uploads have not been tried in Docker.
- Uploaded pictures are not resized: a large cover is sent as uploaded (2 MB limit).

- A whole class signing up in the same second waits several seconds each, because password hashing is CPU-bound. Spread over a minute it is under half a second. Have students sign up at the start of the session, not at quiz time.
- Checked in headless Chrome only. Not yet tried on real phones, Safari, or with a screen reader.
- Fonts load from Google Fonts and fall back to system fonts if the network blocks them.
- The HTTPS / public tunnel settings are documented but have not been exercised.

## Next (tune after the first session)

- Shuffle question and choice order per student
- Presenter view: full-screen leaderboard for the projector
- Optional join code so only people in the room can sign up
- Multi-answer and short-text question types
- Welcome mail after signup: the wording is written (`WELCOME_SUBJECT`, `WELCOME_BODY` in `quiz/emails.py`) but nothing sends it yet
- Change password for a logged-in student (forgot password by email is done)
- Days 2 and 3: replace the starter questions with ones from the final slide decks
- Custom session labels instead of "Day N"
- Games as a second kind of activity, shown inside an event when linked to one and under a public "Games" page otherwise
- Prizes shown on events and quizzes

## Running a session

The organiser checklist is in `README.md`, section "Running a quiz in class".
