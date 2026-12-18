# CLAUDE.md

Project instructions are shared with other coding agents and live in one place:

@AGENTS.md

## Claude Code specifics

- **Design skills** are installed in `.claude/skills/`. Use them for any UI work instead of working from memory:
  - `ui-ux-pro-max`: searchable UX, accessibility and styling guidance. Run its `scripts/search.py` with a short query and a `--domain`.
  - `web-design-guidelines`: review templates and CSS against the bundled rules in `references/command.md`.
  Their output is advice. The brand tokens and the design section of `AGENTS.md` win when they disagree.
- **Plan and scope** are in `docs/plans.md`. Update it when a decision changes or an item ships.
- **Verify before reporting.** Run `.venv/bin/python manage.py test quiz` after backend changes, and take headless-Chrome screenshots after UI changes.
- **Secrets** are in `.env`, which is git-ignored. Don't print its values or copy them into other files.
- **The running site** is the Docker Compose stack. Rebuild with `docker compose up -d --build` to see code changes there; it keeps its data in the `pgdata` volume.
