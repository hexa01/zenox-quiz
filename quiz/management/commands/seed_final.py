"""Set up the real Practical Generative AI Workshop: three days, one quiz a day.

    python manage.py seed_final                        # 8 PM today, tomorrow and the day after; entry until 8:30 PM
    python manage.py seed_final --only                 # ...and hide every other workshop from students (events stay)
    python manage.py seed_final --date 2026-12-18 --start 15:00 --entry-minutes 15

Each day: entry opens when the session starts and stays open for --entry-minutes;
the quiz opens in the last minutes of the one-hour session. Every time can still be
changed in /admin/, or ignored in class by pressing "Open entry now" and "Open now".

    python manage.py seed_final --if-empty --demo --only   # what the server runs at start-up

Running it again replaces the workshop's quizzes and questions. It refuses to do
that once students have taken a quiz, unless --reset is given (which deletes
those results). Students' accounts are never touched.
"""
from datetime import date as date_cls
from datetime import datetime, timedelta

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from quiz.models import Attempt, Choice, Question, Quiz, QuizEntry, Workshop

from .seed_workshop import DAY_1, DAY_2, DAY_3, OPEN_MINUTES, TIME_LIMIT_MINUTES

SLUG = "genai-workshop"
NAME = "Practical Generative AI Workshop"
DESCRIPTION = (
    "Three days, one hour a day: LLM applications, RAG, and agentic AI with tool calling. "
    "Each session ends with a short quiz."
)
SESSION_MINUTES = 60
# The real schedule: 8 PM each day, entry until 8:30 PM.
DEFAULT_START = "20:00"
DEFAULT_ENTRY_MINUTES = 30
DAYS = [
    (1, "LLM applications", DAY_1),
    (2, "RAG: answers from your documents", DAY_2),
    (3, "Agentic AI and tool calling", DAY_3),
]


class Command(BaseCommand):
    help = "Create the real GenAI workshop with its three daily quizzes."

    def add_arguments(self, parser):
        parser.add_argument("--date", help="Day 1 date, YYYY-MM-DD (default: today).")
        parser.add_argument(
            "--start", default=DEFAULT_START,
            help=f"Session start time each day, HH:MM, Nepal time (default {DEFAULT_START}).",
        )
        parser.add_argument(
            "--entry-minutes", type=int, default=DEFAULT_ENTRY_MINUTES,
            help=f"How long entry stays open from the session start (default {DEFAULT_ENTRY_MINUTES}). 0 = no entry step.",
        )
        parser.add_argument(
            "--only", action="store_true",
            help="Hide every other workshop (demo ones included) from students. Events are "
            "left as they are. Nothing is deleted.",
        )
        parser.add_argument(
            "--if-empty", action="store_true",
            help="Do nothing when the site already has quizzes, demo ones aside (used at server start-up).",
        )
        parser.add_argument(
            "--demo", action="store_true",
            help="Also load the demo workshops (seed_demo). With --only they start hidden.",
        )
        parser.add_argument(
            "--reset", action="store_true",
            help="Replace the quizzes even if students have results (deletes those results).",
        )

    @transaction.atomic
    def handle(self, *args, date, start, entry_minutes, only, reset, if_empty, demo, **options):
        now = timezone.localtime()
        try:
            day1 = date_cls.fromisoformat(date) if date else now.date()
        except ValueError:
            raise CommandError("--date must look like 2026-12-18.")
        try:
            start_time = datetime.strptime(start or DEFAULT_START, "%H:%M").time()
        except ValueError:
            raise CommandError("--start must look like 20:00.")
        if entry_minutes < 0 or entry_minutes >= SESSION_MINUTES - OPEN_MINUTES:
            raise CommandError("--entry-minutes must be between 0 and 53.")

        # Start-up runs this on every restart. Once the site has quizzes of its own
        # (demo ones aside) it must change nothing: the organiser may have renamed the
        # workshop's address, or replaced it with their own, and --only would hide that.
        if if_empty and Quiz.objects.exclude(workshop__slug__startswith="demo-").exists():
            self.stdout.write("The site already has quizzes: left unchanged.")
            return
        # An event counts as the site being in use even before it has a quiz:
        # start-up must not add this workshop beside an event set up in the admin.
        if if_empty and Workshop.objects.filter(kind=Workshop.EVENT).exists():
            self.stdout.write("The site already has an event: left unchanged.")
            return
        workshop, _ = Workshop.objects.get_or_create(slug=SLUG, defaults={"name": NAME})
        n_attempts = Attempt.objects.filter(quiz__workshop=workshop).count()
        n_entries = QuizEntry.objects.filter(quiz__workshop=workshop).count()
        if (n_attempts or n_entries) and not reset:
            raise CommandError(
                f"This workshop already has {n_attempts} results and {n_entries} entries. "
                "Change times and questions in /admin/ instead, or pass --reset to delete them."
            )
        workshop.name = NAME
        workshop.description = DESCRIPTION
        workshop.starts_on = day1
        workshop.is_active = True
        workshop.save()
        workshop.quizzes.all().delete()

        tz = timezone.get_current_timezone()
        for offset, (day, title, items) in enumerate(DAYS):
            session = datetime.combine(day1 + timedelta(days=offset), start_time, tzinfo=tz)
            opens_at = session + timedelta(minutes=SESSION_MINUTES - OPEN_MINUTES)
            quiz = Quiz(
                workshop=workshop, title=title, day=day, opens_at=opens_at,
                open_minutes=OPEN_MINUTES, time_limit_minutes=TIME_LIMIT_MINUTES, is_published=True,
                entry_opens_at=session if entry_minutes else None,
                entry_minutes=entry_minutes or 15,
            )
            quiz.full_clean()
            quiz.save()
            for order, (text, choices, explanation) in enumerate(items, start=1):
                question = Question.objects.create(quiz=quiz, text=text, explanation=explanation, order=order)
                # Rotate so the correct answer isn't always first.
                shift = order % len(choices)
                rotated = [(c, i == 0) for i, c in enumerate(choices)]
                rotated = rotated[-shift:] + rotated[:-shift] if shift else rotated
                Choice.objects.bulk_create(
                    Choice(question=question, text=c, is_correct=ok) for c, ok in rotated
                )
            entry = (
                f"entry {session:%H:%M} to {session + timedelta(minutes=entry_minutes):%H:%M}, "
                if entry_minutes else "no entry step, "
            )
            self.stdout.write(
                f"Day {day} ({session:%a %d %b}): {title}, {len(items)} questions, {entry}"
                f"quiz {opens_at:%H:%M} to {opens_at + timedelta(minutes=OPEN_MINUTES):%H:%M}"
            )

        if demo:
            call_command("seed_demo", stdout=self.stdout)
        if only:
            # Other workshops only. Events are separate pages and stay as they are.
            hidden = Workshop.objects.exclude(pk=workshop.pk).filter(
                is_active=True, kind=Workshop.WORKSHOP
            )
            names = list(hidden.values_list("name", flat=True))
            hidden.update(is_active=False)
            if names:
                self.stdout.write("Hidden from students (still in the admin): " + ", ".join(names))
        self.stdout.write(self.style.SUCCESS(f"{NAME} is ready at /w/{SLUG}/"))
