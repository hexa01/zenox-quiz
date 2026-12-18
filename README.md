# Zenox Academy quiz

Timed quizzes with live leaderboards for classroom workshops. Students sign up
with name + email, take the quiz that is open, and watch the leaderboard.
Organisers manage everything in the admin pages.

It runs as two Docker containers: the website (Django + gunicorn) and a
Postgres database. One command starts both.

---

## 1. Start it (one command)

You need Docker with the Compose plugin (`docker compose version` should print a version).

```bash
cd zenox-quiz
cp .env.example .env        # first time only, then fill in the 2 required values (see below)
docker compose up -d --build
```

Wait about 30 seconds, then open <http://localhost:8000>.

The first start creates the database and (if `SEED_WORKSHOP=1`) the Practical
Generative AI Workshop with its three daily quizzes: entry opens at `SEED_START`
each day (8 PM unless you change it) and stays open for 30 minutes, and the quiz opens in the last six minutes of the hour with a 4-minute
timer. With `SEED_DEMO=1` the demo workshops are loaded too, hidden from students.
Later starts leave all of this alone, so changes made in the admin are kept.

Then create your admin login:

```bash
docker compose exec web python manage.py createsuperuser
```

### Running a quiz in class

Open the admin. The first page, "Today", shows every active workshop and its quizzes.

1. **Start of the session:** press **Open entry now** on today's quiz. Students press "Enter quiz". Entry closes by itself after "Entry open for (minutes)", or press **Close entry now**. Only students who entered can take the quiz. To let a latecomer in, add them under **Quiz entries**.
2. **Before quiz time:** open the quiz and check that "Ready for class?" is green.
3. **Quiz time:** press **Open now**. It closes by itself after "Open for (minutes)"; **Close now** ends it early. Put **Leaderboard** on the projector. It updates by itself.
4. **Afterwards:** open **Answers** and walk through the explanations. To fix a wrong answer key, switch the correct choice on the quiz page and save; scores update by themselves. **More → Download results (CSV)** opens in Excel.
5. **Retake for one student:** Results (attempts) → open theirs → Delete. After a trial run: **More → Delete all attempts** (entries are kept; **Clear entries** removes those).
6. **Next batch:** Workshop → **More → Duplicate**, pick the first quiz date, rename it and switch on "Active".

Entry time and quiz time are separate settings. A quiz with "Entry opens at" left empty has no entry step, and anyone can start it while it is open. A student who signs up after entry closed can still log in, follow the leaderboard and enter the next quiz. All times are Nepal time.

**How the leaderboard ranks:** higher score first; on the same score the shorter time is ahead; the same score and the same time share a place, and the next place is skipped (1, 1, 3).

**The real GenAI workshop:** `docker compose exec web python manage.py seed_final --only` sets up its three days (8 PM by default, or `--start 19:00`; entry opens at the session start for 30 minutes, or `--entry-minutes 20`; the quiz opens in the last six minutes of the hour) and hides every other workshop from students. Nothing is deleted; switch a hidden workshop back on with "Active" in the admin. It refuses to run again once students have results.

**Demo data:** `docker compose exec web python manage.py seed_demo` adds five demo workshops with students and results so you can look around. `seed_demo --clear` removes them again. Demo students cannot log in; add `--with-login` on a private test copy to get a demo student you can log in as. Clear them before a real session.

### The `.env` file

All settings and secrets live in `.env` (never commit or share it). Three values are required;
Compose refuses to start with a clear message if one is missing.

| Setting | What it is |
|---|---|
| `DJANGO_SECRET_KEY` | Long random string. Generate: `python3 -c "import secrets; print(secrets.token_urlsafe(50))"` |
| `POSTGRES_PASSWORD` | Database password, letters and digits. Generate: `python3 -c "import secrets; print(secrets.token_hex(24))"` |
| `DJANGO_SUPERUSER_USERNAME`, `DJANGO_SUPERUSER_PASSWORD` | Optional. Fill in to have the admin login created on first start instead of running `createsuperuser` |
| `HOST_PORT` | Port students connect to (default `8000`) |
| `HOST_BIND` | `0.0.0.0` = open to everyone (default); `127.0.0.1` = only this machine, when nginx is in front |
| `SEED_WORKSHOP` | `1` = set up the GenAI workshop and its quizzes on the first start |
| `SEED_START` | Session start time each day, Nepal time (empty = `20:00`) |
| `SEED_DEMO` | `1` = also load the demo workshops, hidden from students |

The other settings are explained inside `.env.example`.

Do not change `POSTGRES_PASSWORD` after the first start: the database keeps the
password it was created with. (To really change it, see "Reset" below.)

---

## 2. Admin

- Address: `http://localhost:8000/admin/`
- Login: the account you made with `createsuperuser` (or the `DJANGO_SUPERUSER_*` values, if you set them in `.env`)

What you do there:

- **Workshops**: one per course run. Each has its own quizzes and standings. "Duplicate workshop" copies quizzes and questions for the next batch.
- **Quizzes**: title, day, when it opens, how long it stays open, time limit per student. Tick a quiz and choose the action **Publish and open now** to start it immediately. "Bulk import questions" on a quiz lets you paste questions in.
- **Attempts**: delete a student's attempt to let them retake. Quiz action "Delete all attempts" resets a quiz.
- **Users**: students. Reset a forgotten password or delete an account here.

**Change the admin password**: log in to the admin and use "Change password" (top right), or:

```bash
docker compose exec web python manage.py changepassword admin
```

Editing `DJANGO_SUPERUSER_PASSWORD` in `.env` later does not change an existing account.

---

## 3. How students reach it

### Same Wi-Fi (the usual classroom setup)

1. Connect the laptop running the quiz and the students to the same Wi-Fi.
2. Find the laptop's address:
   - Linux: `hostname -I` (first number, e.g. `192.168.1.131`)
   - macOS: `ipconfig getifaddr en0`
   - Windows: `ipconfig` and look for "IPv4 Address"
3. Students open `http://<that-address>:8000`, e.g. `http://192.168.1.131:8000`.

If it loads on the laptop but not on phones: the laptop's firewall is blocking
port 8000 (Ubuntu: `sudo ufw allow 8000/tcp`), or the Wi-Fi has "client
isolation" on (common on guest networks; use a phone hotspot or another network).

### On the public internet (students at home / on mobile data)

Simplest: a free Cloudflare quick tunnel. No domain or account needed.

1. In `.env` set:
   ```
   DJANGO_CSRF_TRUSTED_ORIGINS=https://*.trycloudflare.com
   DJANGO_TRUST_PROXY=1
   ```
   then `docker compose up -d` to apply.
2. Run and leave running:
   ```bash
   docker run --rm --network host cloudflare/cloudflared:latest tunnel --url http://localhost:8000
   ```
3. It prints an address like `https://random-words.trycloudflare.com`. Share that.
   The address changes every time you restart the tunnel.

With nginx already on the server: copy `deploy/nginx-lms.zenoxacademy.com.conf` into nginx (the steps are at the top of that file), set `HOST_BIND=127.0.0.1` and a free `HOST_PORT`, and use the settings below with your domain.

For something permanent: a small cloud server (any VPS with Docker), a domain
pointing at it, and a reverse proxy such as Caddy in front for HTTPS. Then set:

```
DJANGO_ALLOWED_HOSTS=quiz.example.com
DJANGO_CSRF_TRUSTED_ORIGINS=https://quiz.example.com
DJANGO_TRUST_PROXY=1
DJANGO_HTTPS_ONLY=1
```

`DJANGO_HTTPS_ONLY=1` makes login cookies https-only: turn it on only when nobody
uses a plain `http://` address any more, or logins stop working for them.
Without `DJANGO_CSRF_TRUSTED_ORIGINS`, forms on an https address fail with
"CSRF verification failed".

---

## 4. Everyday commands

Run these in the project folder.

| I want to... | Command |
|---|---|
| Start / apply `.env` changes | `docker compose up -d` |
| Stop (data is kept) | `docker compose down` |
| See if it is healthy | `docker compose ps` |
| Watch the logs | `docker compose logs -f web` (database: `docker compose logs -f db`) |
| Update after changing code | `docker compose up -d --build` |
| Create the starter quizzes | `docker compose exec web python manage.py seed_workshop` |

Database changes ("migrations") are applied automatically on every start.

### Backup and restore

```bash
# backup: one file with everything (students, quizzes, results)
mkdir -p backups
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' | gzip > backups/quiz-$(date +%F-%H%M).sql.gz

# restore into an EMPTY database (see "Reset" first, start only the database)
docker compose up -d db
gunzip -c backups/quiz-2026-12-18-1500.sql.gz | docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB"'
docker compose up -d
```

Take a backup after each day's quiz.

### Reset for a new workshop

Keep the students and old results, just add a new course: in the admin create a
new **Workshop** (or duplicate an old one) and mark the old one inactive. Nothing to do on the command line.

Wipe everything and start from zero (deletes all students, quizzes and results; back up first):

```bash
docker compose down -v
docker compose up -d --build
```

---

## 5. Capacity: 100+ students at once

The default configuration is sized for a full class signing up, answering
(every click is autosaved) and submitting in the same moment:

- gunicorn `gthread` workers: one process per CPU core (min 2, max 8) x 16 threads
- Postgres with a connection pool per worker
- leaderboards (which every open tab re-fetches every 5 seconds) are computed at most once every 2 seconds per worker
- password hashing (the one slow step, on purpose) uses scrypt and is queued, so a signup rush cannot stall everyone else (`quiz/hashers.py` explains why)
- every request goes to the least busy worker (keep-alive is off in `gunicorn.conf.py`)

Measured results are in section 7. To change the sizing set `GUNICORN_WORKERS` /
`GUNICORN_THREADS` in `.env` (keep workers x threads under 190).

### Test it yourself

A quiz must be open. The script has no dependencies besides Python 3.

```bash
python3 scripts/loadtest.py http://localhost:8000               # 100 fake students
python3 scripts/loadtest.py http://localhost:8000 -n 200 --sync-submit
```

It prints response times per step and ends with `PASS` or `FAIL`. Then remove
the fake students (emails `load-...@example.com`) so they leave the leaderboard:

```bash
docker compose exec web python manage.py cleanup_loadtest
```

Don't run it during a real quiz.

---

## 6. Development

No-config local run (uses a SQLite file, `db.sqlite3`; this is only a
convenience for working on the code, not how the site is deployed):

```bash
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python manage.py migrate
.venv/bin/python manage.py createsuperuser
.venv/bin/python manage.py seed_workshop
.venv/bin/python manage.py runserver
.venv/bin/python manage.py test
```

The app uses Postgres whenever `DATABASE_URL` (or `POSTGRES_HOST`) is set, SQLite otherwise.

Files: `Dockerfile`, `docker-compose.yml`, `docker/entrypoint.sh` (wait for DB,
migrate, create admin, optional seed), `gunicorn.conf.py`, `config/settings.py`.

---

## 7. Load-test results

Measured on 18 Dec 2026 against the Docker stack (Postgres 17, gunicorn 8 workers x 16
threads) on an 8-core laptop with 7.5 GB RAM. The load generator ran on the same
laptop, so real numbers should be a little better. Times are milliseconds: p50 / p95 / max.

| Step | 100 students, all at once | 200 students, all at once | 200, everyone submits in the same instant | 100 arriving over 60 s, submitting in the same instant |
|---|---|---|---|---|
| Open signup page | 221 / 412 / 519 | 395 / 726 / 820 | 336 / 625 / 746 | 19 / 24 / 28 |
| Sign up | 5369 / 8978 / 9185 | 8421 / 18743 / 19392 | 8090 / 17105 / 17413 | 397 / 428 / 483 |
| Home page | 132 / 219 / 292 | 915 / 4208 / 4854 | 699 / 3958 / 5010 | 17 / 23 / 43 |
| Quiz page | 129 / 220 / 312 | 795 / 1089 / 1691 | 656 / 1190 / 1374 | 18 / 25 / 45 |
| Start | 88 / 152 / 265 | 550 / 784 / 1189 | 436 / 825 / 928 | 16 / 30 / 46 |
| Questions page | 147 / 263 / 322 | 652 / 1008 / 1599 | 520 / 962 / 1261 | 27 / 50 / 59 |
| Autosave an answer | 98 / 203 / 285 | 278 / 793 / 1987 | 198 / 450 / 724 | 24 / 46 / 119 |
| Submit | 161 / 447 / 569 | 1078 / 2184 / 3141 | 1369 / 2639 / 3029 | 1118 / 1343 / 1770 |
| Result page | 52 / 170 / 197 | 529 / 954 / 1510 | 1057 / 1435 / 1738 | 408 / 695 / 831 |
| Leaderboard poll | 79 / 191 / 319 | 841 / 2375 / 3350 | 1673 / 3344 / 3870 | 143 / 1115 / 1360 |
| **Errors** | **0** of 1600 requests | **0** of 3200 | **0** of 3200 | **0** of 1600 |

Every student finished and appeared on the leaderboard in all four runs; the
server logged no errors. Memory stayed under 500 MB for the app and 350 MB for the database.

How to read it:

- The slow number is **sign up when everybody presses the button in the same
  second**: 5 to 9 seconds for 100 students, up to 19 seconds for 200. That is
  the password hashing, which is CPU work the laptop does a few at a time. When
  students arrive over a minute (last column, the realistic case) signup takes
  under half a second. Tip: let students create accounts as they walk in, before the quiz opens.
- During the quiz itself (autosave, submit, leaderboard) 100 students is comfortable.
- 200 students works without errors but pages take 1 to 3 seconds at the peaks.
