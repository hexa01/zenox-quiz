# Agent guide: Zenox Quiz

Instructions for AI coding agents (and new developers) working in this repository. Deployment and organiser how-to live in `README.md`; scope and roadmap live in `docs/plans.md`.

## What this is

A quiz site for Zenox Academy workshops. Students sign up, take a short timed multiple-choice quiz at the end of a session, and see a leaderboard ranked by score, with the faster submission breaking ties. A quiz can have an entry window, so only students who were in the room when the session started can take it. Organisers run everything from the Django admin (django-unfold theme). One deployment serves many workshops.

Stack: Django 5.2, django-unfold for the admin, server-rendered templates, plain CSS and JS (no build step), Postgres in Docker, gunicorn, whitenoise.

## Layout

| Path | What it holds |
|---|---|
| `config/settings.py` | All configuration, read from environment variables |
| `quiz/models.py` | `Workshop`, `Quiz`, `Question`, `Choice`, `Attempt`, `Answer`, `QuizEntry`; timing, entry, grading and ranking rules |
| `quiz/views.py` | Student pages, autosave and submit endpoints, leaderboards, staff bulk import |
| `quiz/admin.py` | Organiser backend and its actions (unfold `ModelAdmin` classes) |
| `quiz/admin_site.py` | Admin dashboard and sidebar navigation |
| `quiz/staff_views.py`, `quiz/exports.py` | Staff-only pages (pre-flight check, bulk import) and CSV exports |
| `quiz/hashers.py` | Password hasher that queues hashing so a signup rush can't starve other requests |
| `quiz/forms.py` | Signup, login, and the bulk-import parser |
| `quiz/templates/`, `quiz/static/quiz/` | Templates, `app.css`, `app.js`, logo assets |
| `quiz/management/commands/` | `seed_workshop`, `seed_final` (the real GenAI workshop), `seed_demo`, `ensure_admin`, `wait_for_db`, `cleanup_loadtest` |
| `quiz/tests.py`, `quiz/test_*.py` | The test suite |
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
6. **Leaderboards belong to a workshop.** Standings never mix quizzes from different workshops.
7. **No email addresses on public pages.** Show the student's name, or the part of the email before `@`.
8. **Entry closes for good.** When a quiz has `entry_opens_at`, a student can start it only if they entered between then and `entry_minutes` later (a `QuizEntry` row). Signing up late is allowed; taking that quiz is not. `quiz_start` is the gate. Entry time and quiz opening time are separate settings. Staff are exempt, and an organiser can add a late student by hand in the admin.

## Conventions

- **Configuration** comes from environment variables in `config/settings.py`. Add new ones to `.env.example` and the table in `README.md`. Never commit `.env`.
- **JS and templates share a contract.** `app.js` depends on the ids `quiz-form`, `progress-bar`, `answered-count`, `theme-toggle`, the attributes `data-countdown`, `data-on-zero`, `data-low-at`, `data-live`, `data-total`, `data-save-url`, and radio names `q_<question id>`. Rename them in both places or not at all.
- **Leaderboard rows are cached** per worker for `LEADERBOARD_CACHE_SECONDS`. Anything that changes scores must call `clear_leaderboard_cache`.
- **Model changes need a migration** that works on both Postgres and SQLite.
- **No workshop-specific text in templates.** Names and descriptions come from the `Workshop` record.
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
