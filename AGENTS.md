# Agent guide: Zenox Quiz

Instructions for AI coding agents (and new developers) working in this repository. Deployment and organiser how-to live in `README.md`; scope and roadmap live in `docs/plans.md`.

## What this is

A quiz site for Zenox Academy workshops and events. Students sign up, take a short timed multiple-choice quiz at the end of a session, and see a leaderboard ranked by score, with the faster submission breaking ties. A quiz can have an entry window, so only students who were in the room when the session started can take it. Organisers run everything from the Django admin (django-unfold theme). One deployment serves many workshops and events. An event is a `Workshop` with `kind="event"`: it adds a cover picture, venue, partners and its own pages under `/events/`; quizzes, entry and leaderboards are the same code.

Stack: Django 5.2, django-unfold for the admin, server-rendered templates, plain CSS and JS (no build step), Postgres in Docker, gunicorn, whitenoise.

## Layout

| Path | What it holds |
|---|---|
| `config/settings.py` | All configuration, read from environment variables |
| `quiz/models.py` | `Workshop` (workshops and events), `Partner`, `WorkshopPartner`, `Quiz`, `Question`, `Choice`, `Attempt`, `Answer`, `QuizEntry`; timing, entry, grading and ranking rules; upload validators |
| `quiz/views.py` | Student pages (home hub, events, workshops, quiz flow), autosave and submit endpoints, leaderboards, staff bulk import |
| `config/urls.py` | Admin, the app's URLs, and `/media/` (uploaded pictures, served by the app) |
| `quiz/admin.py` | Organiser backend and its actions (unfold `ModelAdmin` classes) |
| `quiz/admin_site.py` | Admin dashboard and sidebar navigation |
| `quiz/staff_views.py`, `quiz/exports.py` | Staff-only pages (pre-flight check, bulk import) and CSV exports |
| `quiz/views.py` (`checkin`, `_checkin_state`, `_finish_checkin`), `quiz/templates/admin/quiz/checkin_qr.html`, `quiz/tests/test_checkin.py` | Attendance and QR check-in: `Attendance`, `Workshop.checkin_mode` / `checkin_secret`, `mark_attended`; the QR pages live in `staff_views.py` |
| `quiz/agent_resources.py`, `quiz/management/commands/agent_key.py` | The agent API at `/api/agent/` (django-agent-content): what an organiser's assistant may read and change, and the command that makes, lists and revokes its keys (they act as the staff account `agent-bot`) |
| `quiz/signup_codes.py`, `quiz/forms.py` (`SignupForm`, `create_student`, `email_taken`) | Signup: the phone number (`StudentProfile`, `normalize_phone` in `models.py`) and the optional email code (`SIGNUP_EMAIL_CODE`), whose codes and rate limits live in the `signup` cache (Redis in Docker) |
| `quiz/reset_views.py`, `quiz/reset_codes.py`, `quiz/forms.py` (`user_for_email`, `ResetEmailForm`, `NewPasswordForm`), `templates/registration/password_reset.html` | Forgot password at `/password-reset/`: an email code, then a new password. Its codes live in the same `signup` cache under their own keys |
| `quiz/emails.py` | The wording of every mail the site sends (signup code, reset code; the welcome mail is written but not sent) |
| `quiz/hashers.py` | Password hasher that queues hashing so a signup rush can't starve other requests |
| `quiz/forms.py` | Signup, login, and the bulk-import parser |
| `quiz/templates/`, `quiz/static/quiz/` | Templates, `app.css`, `app.js`, logo assets |
| `quiz/management/commands/` | `seed_workshop`, `seed_final` (the real GenAI workshop), `seed_event_aws` (the AWS Student Community Day event; not run at start-up), `seed_demo`, `ensure_admin`, `wait_for_db`, `cleanup_loadtest`, `agent_key` (API keys for the agent API) |
| `quiz/tests/` | The test suite: `base.py` holds the shared fixtures and clock helpers, `test_core.py` the core rules, and one `test_*.py` per feature (`test_events.py` covers events, partners, the hub and uploads) |
| `media/` | Uploaded pictures (git-ignored; the `media` volume in Docker) |
| `scripts/loadtest.py` | Simulates N students taking a live quiz |
| `Dockerfile`, `docker-compose.yml`, `docker/entrypoint.sh`, `gunicorn.conf.py` | Deployment |

## Commands

```bash
# deploy / run (Postgres + app, configured by .env)
docker compose up -d --build
docker compose logs -f web

# local development (SQLite fallback when no database env vars are set)
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python manage.py migrate
.venv/bin/python manage.py runserver

# tests: run before finishing any change
.venv/bin/python manage.py test quiz

# load test against a running site with a live quiz, then remove the fake students
python3 scripts/loadtest.py http://localhost:8000 -n 100
docker compose exec web python manage.py cleanup_loadtest
```

## Rules that must not be broken

These are the fairness and timing guarantees. Each has tests; a change that breaks one is a bug even if it looks like an improvement.

1. **The answer key stays hidden while a quiz is live.** `Choice.is_correct` and `Question.explanation` reach non-staff users only after the quiz has closed. That covers the take page, the autosave response, the review page and the leaderboards.
2. **The server clock decides everything.** A student's deadline is `min(started_at + time limit, quiz close)`. Recorded time never exceeds the deadline. Browser countdowns are display only and are offset to the server time sent in `data-now`.
3. **One attempt per student per quiz.** Once submitted it cannot change. `Attempt.finalize()` takes a row lock; the first finalize wins.
4. **Abandoned attempts are finalized with what was autosaved**, after the deadline plus `SUBMIT_GRACE_SECONDS`.
5. **Ranking is score, then time taken.** Students with the same score and the same displayed time (tenths of a second) share a rank, and the next rank is skipped: 1, 1, 3. Use `views.ranked_attempts` and `views.workshop_standings`; don't rank in templates. Staff accounts never appear on leaderboards.
6. **Leaderboards belong to a workshop.** Standings never mix quizzes from different workshops. An event is a workshop, so this covers events too.
7. **No email addresses or phone numbers on public pages.** Show the student's name, or the part of the email before `@`. A phone number (`StudentProfile.phone`) is shown only in the admin; it is not in the agent API.
8. **Entry closes for good.** When a quiz has `entry_opens_at`, a student can start it only if they entered between then and `entry_minutes` later (a `QuizEntry` row). Signing up late is allowed; taking that quiz is not. `quiz_start` is the gate. Entry time and quiz opening time are separate settings. Staff are exempt, and an organiser can add a late student by hand in the admin.
9. **Check-in codes and secrets never appear on public pages, and staff are never counted.** `Workshop.checkin_secret` and the codes made from it (`current_code`) are shown only on the staff QR page and its JSON endpoint: never on a student page, in a redirect a student is left on, or in a CSV. The scan address drops the code before the student lands on the programme page. Attendance goes through `mark_attended`, which skips staff; counts filter out staff too. Scanning records attendance by GET on purpose (the code is the permission and the result is idempotent); a logged-out scan only leaves a session pass. Recording attendance must never stop a quiz from starting (`views._took_part` swallows its errors).
10. **When a programme needs check-in, starting or entering a quiz requires today's attendance.** With `Workshop.activities_need_checkin` on, `quiz_start` (through `_start_refusal`, the one gate to an `Attempt`) and `quiz_enter` refuse a student with no `Attendance` row for that programme today (`Workshop.is_locked_for`), create nothing, and send them to the programme page with `views.CHECKIN_REQUIRED`. It is an extra refusal checked before the entry rules, never a way around them or around rules 1 to 8. Attendance is per day: yesterday's check-in does not unlock today. Existing attempts are never locked out: take, autosave, submit and review do not ask. Viewing is never locked (programme page, quiz page, leaderboards); templates only reflect the `locked` context value, the views are the protection. Staff are exempt. With the setting on, `_took_part` does not mark attendance: the check-in is the attendance.

## Conventions

- **Configuration** comes from environment variables in `config/settings.py`. Add new ones to `.env.example` and the table in `README.md`. Never commit `.env`.
- **JS and templates share a contract.** `app.js` depends on the ids `quiz-form`, `progress-bar`, `answered-count`, `theme-toggle`, the attributes `data-countdown`, `data-on-zero`, `data-low-at`, `data-live`, `data-total`, `data-save-url`, and radio names `q_<question id>`. Rename them in both places or not at all.
- **Dependencies** beyond Django and django-unfold: `segno` for QR codes (pure Python), used only by `staff_views.qr_svg`; `redis` (the client for Django's built-in Redis cache, used only by the `signup` cache); `django-agent-content` for the agent API, mounted at `/api/agent/` in `config/urls.py` and configured by the `AGENT_CONTENT_*` settings.
- **The agent API is organiser access.** A key acts as the staff account `agent-bot`, so the answer key is readable there, as in the admin. Anything added to `quiz/agent_resources.py` must keep rules 1 to 10: no check-in secrets or codes, no student accounts or emails (display names only), no way to add questions or change choices, points or the programme after a student has started a quiz (questions are added only through the guarded `add_question` action; wording and timing stay editable, as in the admin), and the public steps (`show`, `feature`, `publish`) stay separate actions with new records hidden or draft by default. Nothing is deleted through it. Its tests live in `quiz/tests/test_agent_api.py`.
- **One activity per student.** With `Workshop.one_activity_per_student` on, a student who has an `Attempt` in one quiz of that programme cannot start or enter another (`views._played_other`, `_one_quiz_refusal`; `quiz_start` re-checks under a lock on the student's row). Like rule 10 it is only an extra refusal, checked after the check-in lock and before the entry rules: existing attempts are never locked out, viewing is never locked, staff are exempt, and templates only reflect `played_other`. Until a student has chosen, the programme page shows a navy panel for every quiz that is equally next (`featured_items`), so it does not push the first one. Tests: `quiz/tests/test_one_quiz.py`.
- **Question sets.** `Quiz.shuffle` and `Quiz.questions_per_student` give each student their own questions and order. The set is drawn once, in `quiz_start`, and stored on the attempt (`Attempt.question_ids`, `Attempt.choices_shuffled`); an empty list means "the whole quiz as written", which is every attempt made before the settings existed. Read a student's questions with `Attempt.questions()` and `Attempt.choices_of()`, never `quiz.questions` directly, on any page that shows one student's quiz. `_store_answer` refuses a question outside the set and `Attempt.grade()` counts score and maximum over the set. Rules 1 to 5 apply unchanged. Tests: `quiz/tests/test_question_sets.py`.
- **Signup.** `forms.create_student` is the one place a student account is made by the site. With `SIGNUP_EMAIL_CODE` on, nothing is written to the database until `signup_codes.check` accepts the code: the details wait in the `signup` cache with the password already hashed and the code stored as a keyed hash, and the session holds only the token of its own waiting signup. The code never goes into a response, the session or a log line. Rate limits are counted in that cache, never in the session. Every `signup_codes` function raises `Unavailable` when the cache is down, and the view shows a message instead of a 500. A user may have no `profile` row (older accounts, `createsuperuser`, the admin): read it with `getattr(user, "profile", None)`. Tests: `quiz/tests/test_signup_codes.py`.
- **Forgot password.** `reset_codes` reuses the signup-code helpers, settings and cache with its own key prefix (`reset:`) and session key (`reset_pending`), so a reset code and a signup code are never interchangeable. The page must never reveal whether an email has an account: limits are counted before the account is looked up, an unknown email gets the same code page with a waiting marker that no code can match, and no message, status or redirect may differ. Staff, superuser, inactive and passwordless accounts (`agent-bot`) are treated as "no account". The mail goes to the address stored on the account, never the typed one. The per-network, per-day and per-inbox-per-day (`MAIL_CODES_PER_EMAIL_DAY`, `signup_codes.inbox_day_key`) counters are shared with signup: one Gmail quota. Mail wording lives only in `quiz/emails.py`. Tests: `quiz/tests/test_password_reset.py`.
- **Leaderboard rows are cached** per worker for `LEADERBOARD_CACHE_SECONDS`. Anything that changes scores must call `clear_leaderboard_cache`.
- **Model changes need a migration** that works on both Postgres and SQLite.
- **No workshop-specific text in templates.** Names and descriptions come from the `Workshop` record.
- **An event is a `Workshop` with `kind="event"`, not a second model.** Link to a programme with `get_absolute_url()` (`/events/<slug>/` or `/w/<slug>/`; each redirects to the other when the kind does not match). Lists use the dicts built by `views._workshops_context` (`workshops`, `events`, `featured_programme`).
- **Home page.** One active workshop and nothing else: its own page. Anything more, or any active event: the hub. `is_featured` puts one programme in the panel at the top; `Workshop.save()` keeps it to one.
- **Uploads are plain `FileField`s** (no Pillow): PNG, JPG or WebP, at most 2 MB, checked by `models.IMAGE_VALIDATORS`. No SVG. Files live in `MEDIA_ROOT` and are served at `/media/`. Tests that upload use `override_settings(MEDIA_ROOT=<temp dir>)`.
- **Text typed in the admin is plain text.** Render descriptions and the partnership text with `linebreaks`, never `|safe`.
- **No new dependencies or build tooling** without a reason written into `docs/plans.md`.
- **Admin UI uses what django-unfold provides** (its `ModelAdmin`, actions, display decorators, filters, dashboard callback). Don't add custom admin CSS frameworks or hand-built admin pages where an unfold feature exists.
- **Demo data** comes from `manage.py seed_demo` and is removed with `seed_demo --clear`. Never mix it into a real session's database without telling the organiser.

## Design

The look follows zenoxacademy.com. Tokens are CSS variables at the top of `quiz/static/quiz/app.css`.

- Colour: orange `#ffd24c` / `#fdb323` / `#f08819`, navy `#1a3a6b` (`#0d203b` in dark), neutral white and near-black. Light theme by default, dark via `data-theme` on `<html>`.
- Type: Poppins for headings, Inter for body, Space Grotesk for numbers, clocks and scores.
- Signature: the cut top-right and bottom-left corner from the Zenox "Z" mark, used on the navy panel and the top-three rank badges. Keep everything else quiet.
- Copy: plain, sentence case. A button says what it does and keeps that name through the flow.
- Floor: text contrast 4.5:1 in both themes, 44px touch targets, visible keyboard focus, no horizontal scroll at 360px, reduced motion respected, state never shown by colour alone.

Check UI changes with screenshots at phone and desktop widths in both themes.
