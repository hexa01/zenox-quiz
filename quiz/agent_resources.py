"""What the agent API may read and change (django-agent-content, served at /api/agent/).

An organiser's assistant (Claude through agent-content-mcp) uses an API key to set
up programmes, partners, quizzes and questions. The key acts as a staff account, so
this is organiser access: the answer key is readable here, as it is in the admin.

What is kept out on purpose:
- check-in secrets and codes (AGENTS.md rule 9): never listed below;
- students: no accounts, emails or passwords; results carry display names only;
- anything public by accident: a new programme is hidden and a new quiz is a draft
  until `show` or `publish` is called, so those steps can be approved one by one;
- scores: once a student has started a quiz, questions cannot be added and choices
  and points cannot change here; corrections after that are made in the admin.
  Wording and timing stay editable, as they are in the admin.
"""

import json

from django.core.exceptions import ValidationError
from django.db.models import Q

from agent_content import Action, Relation, Resource, Upload, register

from .models import (
    Attempt, Choice, Partner, Question, Quiz, SignupSource, Workshop, WorkshopPartner,
    checked_in_counts, clear_leaderboard_cache, display_tenths,
)
from .templatetags.quiz_extras import display_name

PICTURE = Upload(accept=["image/png", "image/jpeg", "image/webp"], max_bytes=2_000_000)


# ---- programmes (workshops and events) ----

def _show(programme, data):
    programme.is_active = True
    programme.save()
    return programme


def _hide(programme, data):
    programme.is_active = False
    programme.is_featured = False
    programme.save()
    return programme


def _feature(programme, data):
    if not programme.is_active:
        raise ValidationError("Show the programme first: a hidden one cannot be featured.")
    programme.is_featured = True
    programme.save()  # takes the others off the home page
    return programme


def _unfeature(programme, data):
    programme.is_featured = False
    programme.save()
    return programme


def _programme_quizzes(programme):
    return [
        {"id": quiz.pk, "title": quiz.title, "day": quiz.day, "status": quiz.status}
        for quiz in programme.quizzes.all()
    ]


def _programme_partners(programme):
    return [
        {"id": link.pk, "partner": link.partner.name, "role": link.role, "order": link.order}
        for link in programme.partner_links.select_related("partner")
    ]


def _signups(programme):
    return SignupSource.objects.filter(workshop=programme, user__is_staff=False).count()


register(Resource(
    Workshop,
    name="programmes",
    singular="programme",
    description="Workshops and events (an event is a programme with kind=event: it has a venue, "
                "cover picture and partners). New ones are hidden from students until `show` is "
                "called. Dates are Nepal dates. Descriptions are plain text.",
    lookup="slug",
    fields=[
        "name", "slug", "kind", "description", "starts_on", "ends_on", "venue", "website",
        "partnership", "checkin_mode", "activities_need_checkin",
        "one_activity_per_student",
    ],
    read_only=["is_active", "is_featured"],
    computed={
        "url": lambda programme: programme.get_absolute_url(),
        "quizzes": _programme_quizzes,
        "partners": _programme_partners,
        "students_signed_up_here": _signups,
        "checked_in_today": lambda programme: checked_in_counts([programme])[programme.pk],
    },
    list_fields=["slug", "name", "kind", "starts_on", "is_active", "is_featured"],
    create=True,
    defaults={"is_active": False},
    # The slug is in the printed check-in QR code and in every shared link.
    locked_fields=["slug", "kind"],
    locked_if=lambda programme: programme.is_active,
    filters=["kind", "is_active"],
    search=lambda programmes, text: programmes.filter(
        Q(name__icontains=text) | Q(slug__icontains=text)
    ),
    actions={
        "show": Action(_show, "Make the programme visible to students."),
        "hide": Action(_hide, "Hide the programme from students (also stops featuring it)."),
        "feature": Action(_feature, "Put the programme in the panel at the top of the home page. "
                                    "Only one is featured: the previous one is replaced."),
        "unfeature": Action(_unfeature, "Take the programme off the top of the home page."),
    },
    uploads={"cover": PICTURE},
))


# ---- partners ----

register(Resource(
    Partner,
    lookup="id",
    description="Organisations shown on event pages. Upload a logo only when the organisation "
                "has agreed to it.",
    fields=["name", "url", "description"],
    list_fields=["id", "name", "url"],
    create=True,
    search=lambda partners, text: partners.filter(name__icontains=text),
    uploads={"logo": PICTURE},
))

register(Resource(
    WorkshopPartner,
    name="programme_partners",
    singular="programme_partner",
    lookup="id",
    description="Puts a partner on a programme's page, with its role there (Organiser, Sponsor, "
                "Community partner). Removing a partner from a programme is done in the admin.",
    fields=["workshop", "partner", "role", "order"],
    relations={"workshop": Relation("slug"), "partner": Relation("name")},
    list_fields=["id", "workshop", "partner", "role", "order"],
    create=True,
    filters=["workshop__slug"],
))


# ---- quizzes ----

def _question_problems(quiz):
    problems = []
    questions = list(quiz.questions.prefetch_related("choices"))
    if not questions:
        problems.append("The quiz has no questions.")
    for number, question in enumerate(questions, start=1):
        choices = list(question.choices.all())
        if len(choices) < 2:
            problems.append(f"Question {number} needs at least two choices.")
        elif not any(choice.is_correct for choice in choices):
            problems.append(f"Question {number} has no correct choice.")
    return problems


def _publish(quiz, data):
    problems = _question_problems(quiz)
    if problems:
        raise ValidationError(problems)
    quiz.is_published = True
    quiz.full_clean()
    quiz.save()
    return quiz


def _unpublish(quiz, data):
    if _has_attempts(quiz):
        raise ValidationError("Students have already started this quiz, so it stays published.")
    quiz.is_published = False
    quiz.save()
    return quiz


def _has_attempts(quiz):
    return Attempt.objects.filter(quiz=quiz).exists()


def _quiz_questions(quiz):
    return [{"id": question.pk, "order": question.order, "text": question.text}
            for question in quiz.questions.all()]


def _leaderboard(quiz):
    """The top ten, ranked by the same code as the public board (names, never emails)."""
    from .views import ranked_attempts  # views imports models; keep this import late

    return [
        {
            "rank": attempt.rank,
            "name": display_name(attempt.user),
            "score": attempt.score,
            "out_of": attempt.max_score,
            "seconds": display_tenths(attempt.duration_ms) / 10,
        }
        for attempt in ranked_attempts(quiz, limit=10, fresh=True)
    ]


def _choices(question):
    return [{"text": choice.text, "is_correct": choice.is_correct}
            for choice in question.choices.all()]


STARTED = (
    "Students have already started this quiz, so its questions and choices cannot change "
    "here. Use the admin for a correction."
)


def _clean_choices(data):
    """[(text, is_correct)] from the `choices` parameter, or a ValidationError an agent can act on."""
    rows = data.get("choices")
    if isinstance(rows, str):
        try:
            rows = json.loads(rows)
        except ValueError:
            rows = None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValidationError('Send choices as a list: [{"text": "...", "is_correct": true}, ...].')
    cleaned = []
    for row in rows:
        text = str(row.get("text") or "").strip()
        if not text:
            raise ValidationError("Every choice needs a text.")
        if len(text) > 500:
            raise ValidationError("A choice can be at most 500 characters.")
        cleaned.append((text, row.get("is_correct") is True))
    if len(cleaned) < 2:
        raise ValidationError("A question needs at least two choices.")
    if sum(correct for _, correct in cleaned) != 1:
        raise ValidationError("Mark exactly one choice as correct (is_correct: true).")
    return cleaned


def _save_choices(question, cleaned):
    question.choices.all().delete()
    for text, correct in cleaned:  # created in order: choices are shown by id
        Choice.objects.create(question=question, text=text, is_correct=correct)
    clear_leaderboard_cache(question.quiz)


def _set_choices(question, data):
    """Replace a question's choices. Refused once a student has started the quiz: their
    answers point at these rows and their scores were counted from them."""
    if _has_attempts(question.quiz):
        raise ValidationError(STARTED)
    _save_choices(question, _clean_choices(data))
    return question


def _add_question(quiz, data):
    """Add one question with its choices. Refused once a student has started the quiz:
    a new question would raise everyone's "out of" total after the fact."""
    if _has_attempts(quiz):
        raise ValidationError(STARTED)
    text = str(data.get("text") or "").strip()
    if not text:
        raise ValidationError("The question needs a text.")
    points = data.get("points", 1)
    if isinstance(points, str) and points.strip().isdigit():
        points = int(points)  # MCP sends action parameters as text
    if points in (None, ""):
        points = 1
    if isinstance(points, bool) or not isinstance(points, int):
        raise ValidationError("points must be a whole number.")
    if points < 1:
        raise ValidationError("points must be at least 1.")
    cleaned = _clean_choices(data)
    last = quiz.questions.order_by("-order").values_list("order", flat=True).first() or 0
    question = Question.objects.create(
        quiz=quiz, text=text, explanation=str(data.get("explanation") or "").strip(),
        points=points, order=last + 1,
    )
    _save_choices(question, cleaned)
    return quiz


CHOICES_PARAM = (
    'JSON list with exactly one correct choice, e.g. [{"text": "Paris", "is_correct": true}, '
    '{"text": "Rome", "is_correct": false}]'
)



register(Resource(
    Quiz,
    lookup="id",
    description="A timed multiple-choice quiz inside a programme. New quizzes are drafts until "
                "`publish` is called. Times are ISO date-times; give the +05:45 offset for Nepal "
                "time. opens_at is when it goes live; it closes open_minutes later. Set "
                "entry_opens_at only when students must enter at the start of the session. "
                "open_minutes is how long the quiz can be started; time_limit_minutes is each "
                "student's own timer from their Start. For a quiz students take one after "
                "another (a stall), set shuffle and questions_per_student (for example 10) and "
                "add more questions than that: each student gets a random set, fixed at Start.",
    fields=[
        "workshop", "title", "description", "day", "opens_at", "open_minutes",
        "time_limit_minutes", "entry_opens_at", "entry_minutes",
        "shuffle", "questions_per_student",
    ],
    read_only=["is_published"],
    relations={"workshop": Relation("slug")},
    computed={
        "status": lambda quiz: quiz.status,
        "closes_at": lambda quiz: quiz.closes_at,
        "questions": _quiz_questions,
        "students_started": lambda quiz: Attempt.objects.filter(
            quiz=quiz, user__is_staff=False).count(),
        "students_submitted": lambda quiz: Attempt.objects.filter(
            quiz=quiz, user__is_staff=False, submitted_at__isnull=False).count(),
        "top_ten": _leaderboard,
    },
    list_fields=["id", "workshop", "title", "day", "opens_at", "is_published"],
    create=True,
    defaults={"is_published": False},
    # Moving a quiz that students have taken would move their results to another leaderboard.
    locked_fields=["workshop"],
    locked_if=_has_attempts,
    filters=["workshop__slug", "is_published"],
    search=lambda quizzes, text: quizzes.filter(title__icontains=text),
    actions={
        "publish": Action(_publish, "Make the quiz visible to students. Refused while a question "
                                    "is missing choices or a correct answer."),
        "unpublish": Action(_unpublish, "Turn the quiz back into a draft. Refused once a student "
                                        "has started it."),
        "add_question": Action(
            _add_question,
            "Add one question with its choices to the end of the quiz. Refused once a student "
            "has started the quiz.",
            {"text": "The question.", "choices": CHOICES_PARAM,
             "explanation": "Optional. Shown with the answers after the quiz closes.",
             "points": "Optional whole number, default 1."},
        ),
    },
))


# ---- questions and their choices ----

register(Resource(
    Question,
    lookup="id",
    description="One question of a quiz. Questions are added with the quiz's `add_question`; "
                "here they are read and corrected. `explanation` is shown to students with the "
                "answers after the quiz closes.",
    fields=["text", "explanation", "points", "order"],
    read_only=["quiz"],
    computed={"choices": _choices},
    list_fields=["id", "quiz", "order", "text"],
    # Scores were counted from these.
    locked_fields=["points"],
    locked_if=lambda question: _has_attempts(question.quiz),
    filters=["quiz"],
    actions={
        "set_choices": Action(
            _set_choices,
            "Replace the question's choices, in the order given. Exactly one must be correct. "
            "Refused once a student has started the quiz.",
            {"choices": CHOICES_PARAM},
        ),
    },
))

# Not registered on purpose: students, attempts, answers, entries, attendance rows.
