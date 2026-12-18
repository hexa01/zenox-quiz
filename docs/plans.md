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
- Test suite (331 tests) and a load test: 100 and 200 simultaneous students with no errors

## Known limits

- A whole class signing up in the same second waits several seconds each, because password hashing is CPU-bound. Spread over a minute it is under half a second. Have students sign up at the start of the session, not at quiz time.
- Checked in headless Chrome only. Not yet tried on real phones, Safari, or with a screen reader.
- Fonts load from Google Fonts and fall back to system fonts if the network blocks them.
- The HTTPS / public tunnel settings are documented but have not been exercised.

## Next (tune after the first session)

- Shuffle question and choice order per student
- Presenter view: full-screen leaderboard for the projector
- Optional join code so only people in the room can sign up
- Multi-answer and short-text question types
- Password reset by email (currently an organiser resets it in the admin)
- Days 2 and 3: replace the starter questions with ones from the final slide decks
- Custom session labels instead of "Day N"

## Running a session

The organiser checklist is in `README.md`, section "Running a quiz in class".
