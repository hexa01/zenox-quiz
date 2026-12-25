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

**The AWS Student Community Day event:** `docker compose exec web python manage.py seed_event_aws` creates the event page and its two partners and features it on the home page. It has no quizzes: add them in the admin. Running it again changes nothing. `seed_final --only` hides other workshops but leaves events alone.

### Attendance and check-in

Every event and workshop keeps an attendance list: one row per student per day. A student is on it when they check in, when they enter or start one of its quizzes, or when you add them by hand. Staff accounts are never counted.

For a stall at an event:

1. **Set the mode.** Open the event in the admin and choose "Check-in" under "Check-in and attendance":
   - **Off**: no check-in. Taking part in a quiz still counts.
   - **Open**: any logged-in student can press "Check in" on the event page, from anywhere. Nothing to scan.
   - **Printed QR code**: students scan a code you print. The link in it can be forwarded, so use it when that does not matter much.
   - **Changing QR code on a screen**: students scan a code on a device at the stall. It changes every minute, so a photo or a forwarded link stops working.
2. **Get the code.** Press **Check-in QR** on the event (also on "Today"). For a printed code, press **Print** and put the page up at the stall. For a changing code, leave that page open on a phone, tablet or laptop at the stall, logged in and awake; **Full screen** hides the rest. It shows how many have checked in today, and "Reconnecting" if it loses the network.
3. **Students scan it** with their phone camera. A logged-in student is checked in straight away. Anyone else is asked to log in or sign up and is checked in when they finish (within 15 minutes of the scan). There is no button to press.
4. **See who attended:** **Attendance** in the sidebar, filtered by event, day or how they were recorded. Tick rows and choose "Download attendance (CSV)", or use **More → Download attendance (CSV)** on the event for all of it. To add a student who was there but could not scan, use "Add" on the Attendance list.

Check-in only works on the days of the event (first day to last day) and while it is active. An event of several days needs a scan each day. If a printed code has been passed around, **More → New check-in code** replaces it; print it again, because the old posters stop working. "Duplicate" gives the copy its own code.

**Activities need check-in.** Tick this under "Check-in and attendance" (it needs a check-in mode other than Off) when students should come to the stall before they play. Everyone can still open the event page and see its activities, prizes and leaderboards, but a student can only enter or start a quiz after checking in that day; until then they are told "Check in at the Zenox stall to play." One check-in unlocks every activity of that day, and an event of several days needs one each day. A quiz a student has already started can always be finished, also after midnight or if you switch the setting on halfway. With the setting on, taking a quiz no longer puts a student on the attendance list by itself: the check-in does. Staff accounts are never locked. The quiz page ("Ready for class?") and "Open now" show how many have checked in today, and warn you when nobody could check in (check-in is off, or today is not one of the event's days), because then nobody could start. "Today" marks such events with "Check-in required". To let in a student who cannot scan, add them on the Attendance list.

**One activity per student.** Tick this under "Activities" on the event or workshop when each activity has its own prize and a student has to choose one (for example two scholarship quizzes at a stall). A student who has started one activity there cannot start another: the others show "You played … Each student can play one activity here." Everyone can still see every quiz and leaderboard, and the quiz a student chose can always be finished. It is off unless you tick it, so other programmes let students play everything. Staff accounts are not limited. Say what the prize is in each quiz's Description: it shows under the quiz title.

### Signup: phone number and email code

**Phone number.** The signup form asks for a mobile number (10 digits; `+977`, spaces and dashes are fine). One account per number. It is shown only in the admin, on the student's page and in the Students list, where you can also search by it. Students from before this was added have none, and accounts you make in the admin do not need one.

**Email code (optional).** With `SIGNUP_EMAIL_CODE=1` in `.env`, signing up takes one more step, so every account has an email address that really works:

1. The student fills in the form and presses Sign up. Nothing is created yet.
2. The details lock, and a 6-digit code goes to their email. They can press "Change details" to fix a typo, or "Send a new code" after a minute.
3. They type the code and press Sign up. Now the account exists.

Set it up once:

- Turn on 2-Step Verification for the Gmail account, create an "App password" under Google Account → Security, and put the account and that password in `.env` as `EMAIL_HOST_USER` and `EMAIL_HOST_PASSWORD`. The normal Gmail password does not work.
- Set `SIGNUP_EMAIL_CODE=1` and run `docker compose up -d`.

Things to know:

- **If mail misbehaves on the day**, set `SIGNUP_EMAIL_CODE=0` and run `docker compose up -d`. Signup works as before, without the code step.
- **A free Gmail account sends 500 mails a day**, shared with the mail you write from it by hand, and Google blocks it for a day beyond that. The site stops at 450 codes a day. A separate Gmail account for the codes keeps your own inbox out of it.
- **Limits:** a new code once a minute, 3 an hour per email, 6 a day per email (signup and password-reset codes counted together, `MAIL_CODES_PER_EMAIL_DAY`), 200 an hour per Wi-Fi network (a whole class shares one), 450 a day for the whole site. Two wrong codes are free; after that there is a 15-second wait between tries, and after 10 tries the student needs a new code. A student who hits a limit is told to ask a Zenox team member: make their account in the admin under Students → Add.
- **Codes live in Redis** (the `redis` container) for 10 minutes and are never written to the database. If Redis is down, only signups that need a code are affected; with the setting at `0` it is not used at all.
- **Accounts made in the admin skip the code**, and logging in never asks for one.
- **The wording of every mail** is in `quiz/emails.py`, as plain text at the top of the file.

**Forgot password.** The log-in page has a "Forgot your password?" link to `/password-reset/`. The student types their email, gets a 6-digit code by mail, and types the code with a new password; that logs them in and logs the account out everywhere else. It works whether `SIGNUP_EMAIL_CODE` is on or off, but it needs the Gmail account above (and Redis in Docker) to send the code. The page always says "If there is an account for that email, we have sent it a 6-digit code", so nobody can use it to find out who has an account; a student who gets no mail has probably typed another address than the one they signed up with. The code rules and limits are those of the signup code, and the mails count against the same daily totals. Staff and admin accounts cannot be reset this way: use `docker compose exec web python manage.py changepassword <email>`. A student who is stuck can also be given a new password in the admin, on their page under Students.

### A quiz that runs all day (a stall)

In class everyone takes the quiz at the same moment, so they all get the same questions. At a stall students play one after another, so set the quiz up differently. Open the quiz in the admin:

- **Open for:** the whole day, for example 420 minutes. This is how long the quiz can be started.
- **Time limit per student:** short, for example 3 minutes for 10 questions. Each student's clock starts when they press Start and runs on the server. They get one attempt.
- **Questions each student gets** (a section of its own):
  - **Shuffle questions and choices:** each student gets their own order.
  - **Questions per student:** a number, for example 10. Add more questions than that, for example 30, and each student gets a random 10.

A student's questions are fixed when they press Start: a refresh or coming back shows the same ones. Their score is out of their own questions, and after the quiz closes they review their own questions. The leaderboard is unchanged: score, then time.

Three things to keep it fair:

- **Give every question the same points.** With a pool, students get different questions; the pre-flight check warns when the points differ.
- **Choose the settings before the first student starts.** A student who has started keeps what they had, so changing the number mid-day puts students with different totals on one leaderboard.
- **Do not always write the correct choice first.** Shuffling changes the order on screen, but a curious student can still work out the order the choices were written in.

Leave both settings as they are and the quiz behaves as before.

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
| `DJANGO_MEDIA_ROOT` | Optional. Folder for pictures uploaded in the admin (event covers, partner logos). Not needed with Docker, which keeps them in the `media` volume |
| `SEED_WORKSHOP` | `1` = set up the GenAI workshop and its quizzes on the first start |
| `SEED_START` | Session start time each day, Nepal time (empty = `20:00`) |
| `SEED_DEMO` | `1` = also load the demo workshops, hidden from students |
| `CHECKIN_ROTATE_SECONDS` | Check-in with a changing QR code: seconds one code stays on the screen (default `60`, at least `10`). A scanned code keeps working for one more window |
| `AGENT_API_ALLOW_HTTP` | `1` = the agent API (`/api/agent/`) also answers over plain `http://`. Only for a laptop reached as `http://localhost`; keep `0` (default) on a server. See "Manage the site with Claude" in section 2 |
| `SIGNUP_EMAIL_CODE` | `1` = students confirm a 6-digit code sent to their email before the account is created. `0` (default) = no code step. |
| `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` | The mail account that sends the codes (for Gmail, an App password). Empty = mails are printed to the log. `EMAIL_HOST` and `EMAIL_PORT` default to Gmail. |
| `SIGNUP_CODES_PER_EMAIL_HOUR`, `SIGNUP_CODES_PER_NETWORK_HOUR`, `SIGNUP_CODES_PER_DAY` | Limits on codes (signup and password reset): 3, 200 and 450 by default. |
| `MAIL_CODES_PER_EMAIL_DAY` | Code mails to one inbox in a day, signup and password reset together: 6 by default. |
| `REDIS_URL` | Where signup codes are kept. Docker sets it to the `redis` container; leave it out otherwise. |

The other settings are explained inside `.env.example`.

Do not change `POSTGRES_PASSWORD` after the first start: the database keeps the
password it was created with. (To really change it, see "Reset" below.)

---

## 2. Admin

- Address: `http://localhost:8000/admin/`
- Login: the account you made with `createsuperuser` (or the `DJANGO_SUPERUSER_*` values, if you set them in `.env`)

What you do there:

- **Workshops**: one per course run. Each has its own quizzes and standings. "Duplicate workshop" copies quizzes and questions for the next batch.
- **Events**: the same thing with Kind set to "Event". An event has its own page under `/events/` with a cover picture, venue, link to the official site, partners and an "About our partnership" text, then its quizzes and leaderboard. Fill these in under "Event details" on the event's page.
- **Partners**: organisations with a logo, website and short description. Create them here, then attach them to an event on the event's page with a role (Organiser, Sponsor...). Pictures are PNG, JPG or WebP, at most 2 MB.
- **Featured on the home page**: tick it on a workshop or event (or use **More → Feature on home page**) to show it in the panel at the top of the home page. Only one is featured at a time.
- **Quizzes**: title, day, when it opens, how long it stays open, time limit per student. Tick a quiz and choose the action **Publish and open now** to start it immediately. "Bulk import questions" on a quiz lets you paste questions in.
- **Attempts**: delete a student's attempt to let them retake. Quiz action "Delete all attempts" resets a quiz.
- **Users**: students. Reset a forgotten password or delete an account here.

**Change the admin password**: log in to the admin and use "Change password" (top right), or:

```bash
docker compose exec web python manage.py changepassword admin
```

Editing `DJANGO_SUPERUSER_PASSWORD` in `.env` later does not change an existing account.

### Manage the site with Claude (agent API)

The site has a small API at `/api/agent/` that lets an assistant such as Claude Code set up events, workshops, partners, quizzes and questions for you. It works with an API key instead of the admin password, and it can do less than the admin can.

**1. Make a key.** On the machine that runs the site:

```bash
docker compose exec web python manage.py agent_key --label "Claude Code, laptop"
```

The key (it starts with `ac_`) is printed once, so copy it then. Add `--days 30` for a key that stops working after 30 days. The key acts as the staff account `agent-bot`, which has no password, so nobody can log in as it and it never shows up among students.

**2. Connect Claude Code.** On your own computer, in the project folder ([uv](https://docs.astral.sh/uv/) must be installed):

```bash
claude mcp add agent-content \
  -e AGENT_CONTENT_URL=https://quiz.example.com/api/agent/ \
  -e AGENT_CONTENT_KEY=ac_your_key \
  -- uvx agent-content-mcp
```

Use your site's address and your key. Then start Claude Code there; `claude mcp list` shows whether it connected. The key is kept in your Claude Code configuration, not in this repository. Don't paste it into `.env` or any file here.

On the server the API only answers over HTTPS, so `DJANGO_TRUST_PROXY=1` must be set when nginx or a tunnel is in front (see section 3). Without it every request is refused with "HTTPS is required".

**On a laptop without HTTPS:** set `AGENT_API_ALLOW_HTTP=1` in `.env`, run `docker compose up -d`, and use `http://localhost:8000/api/agent/` as the address. Claude's side only accepts plain `http://` for `localhost`. Leave the setting at `0` on a server.

**What Claude can do:**

- **Programmes** (workshops and events): list, read, create and edit them, upload a cover picture, show or hide them, feature one on the home page or take it off, and set the check-in mode and "Activities need check-in".
- **Partners:** list, read, create and edit them, upload a logo, and put a partner on a programme with a role and an order.
- **Quizzes:** list, read, create and edit them (title, day, opening time, time limit, entry window), publish or unpublish them.
- **Questions:** add a question with its choices to a quiz, list and read them, fix the wording, and replace the choices.
- **Read results:** how many students signed up, checked in today, started and submitted, and a quiz's top ten.

**What it cannot do:**

- **Delete anything.** The API has no delete. Deleting a quiz, an attempt or a partner link stays in the admin.
- **Make something public by accident.** A new programme is hidden and a new quiz is a draft until Claude calls "show" or "publish", which are separate steps. Publishing is refused while a question is missing choices or a correct answer.
- **See students.** No accounts, emails or passwords. Results carry display names only, as on the public leaderboard.
- **See check-in codes.** The check-in secret and the codes made from it are not in the API. The QR pages stay in the admin.
- **Change what scores were counted from.** Once a student has started a quiz, questions cannot be added, and its choices, the points of its questions and the programme it belongs to cannot be changed through the API; it cannot be unpublished either. Use the admin for a correction. Wording and times can still be edited, as in the admin.
- **Rename a visible programme's address.** The slug and kind of a programme are fixed while it is shown to students, because the slug is in shared links and the printed check-in code.

Claude can read the answer key, as you can in the admin. That is what lets it write and check questions.

Every change is recorded in the admin history under `agent-bot`, so you can see what was done. Requests are limited to 120 a minute per key. Pictures follow the same rule as in the admin: PNG, JPG or WebP, at most 2 MB.

**Ask before public steps (optional).** Claude Code can ask you each time before it runs a given tool. List the tools under `permissions.ask` in the project's `.claude/settings.json`:

```json
{ "permissions": { "ask": [
  "mcp__agent-content__publish_quiz",
  "mcp__agent-content__show_programme",
  "mcp__agent-content__feature_programme"
] } }
```

**Revoke a key.** Keys are stored hashed, so a lost key cannot be read back; make a new one and revoke the old one.

```bash
docker compose exec web python manage.py agent_key --list
docker compose exec web python manage.py agent_key --revoke ac_Ab12cd    # the first characters of the key
docker compose exec web python manage.py agent_key --revoke all
```

Keys can also be seen (label, last used, expiry) and revoked in the admin under **Assistant keys** in the sidebar. A revoked key stops working at once.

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

With nginx already on the server: copy `deploy/nginx-events.zenoxacademy.com.conf` into nginx (the steps are at the top of that file), set `HOST_BIND=127.0.0.1` and a free `HOST_PORT`, and use the settings below with your domain.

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

### Updating a server that is already running

```bash
cd /path/to/zenox-quiz
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' | gzip > backup-$(date +%F-%H%M).sql.gz
git pull
nano .env                        # add any new settings (compare with .env.example)
docker compose up -d --build     # rebuilds, starts new services (Redis), applies migrations
docker compose ps                # db, redis and web should be "healthy"
docker compose logs --tail 50 web
```

Settings a server needs behind nginx or Cloudflare: `DJANGO_ALLOWED_HOSTS` (the domain), `DJANGO_CSRF_TRUSTED_ORIGINS` (`https://` plus the domain; without it every form answers 403), `DJANGO_TRUST_PROXY=1`. For the signup and password-reset codes: `SIGNUP_EMAIL_CODE=1`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`. The password reset sends mail whether or not `SIGNUP_EMAIL_CODE` is on, so set the two `EMAIL_` values on any public server.

Changing the domain: see the note at the top of `deploy/nginx-events.zenoxacademy.com.conf`.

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

The database backup does not include uploaded pictures (event covers and partner
logos). Those are files in the `media` volume, so back that up as well whenever
pictures have been added or changed:

```bash
# backup the uploaded pictures
docker compose exec -T web tar -czf - -C /app media > backups/media-$(date +%F-%H%M).tar.gz

# restore them (after the stack is up)
docker compose exec -T web tar -xzf - -C /app < backups/media-2026-12-26-1500.tar.gz
```

Without them the site still works; events and partners just show a placeholder
until the pictures are uploaded again in the admin.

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
