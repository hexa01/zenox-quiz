"""Callbacks for the organiser admin theme (the UNFOLD block in config/settings.py)."""

from django.db.models import Count, Q
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone

from .models import Attempt, Question, Quiz, Workshop, checked_in_counts, entry_counts
from .staff_views import question_problem


def site_icon(request):
    return static("quiz/zenox-mark.png")


def favicon(request):
    return static("quiz/favicon.png")


def live_badge(request):
    """Sidebar badge on "Quizzes": how many are open to students right now."""
    now = timezone.now()
    opened = Quiz.objects.filter(
        is_published=True, workshop__is_active=True, opens_at__lte=now
    ).only("opens_at", "open_minutes")
    n = sum(1 for quiz in opened if now < quiz.closes_at)
    return f"{n} live" if n else None


def _kind_is_open(kind):
    """Sidebar highlight for "Events" / "Workshops": both link to the same list,
    filtered by kind, so the theme cannot tell them apart from the address alone."""

    def active(request):
        match = request.resolver_match
        if match is None or not (match.url_name or "").startswith("quiz_workshop_"):
            return False
        chosen = request.GET.get("kind__exact")
        if chosen:
            return chosen == kind
        object_id = match.kwargs.get("object_id")
        if object_id is None:
            return kind == Workshop.WORKSHOP  # the unfiltered list, or "add"
        try:
            found = Workshop.objects.filter(pk=object_id).values_list("kind", flat=True).first()
        except (ValueError, TypeError):
            found = None
        return (found or Workshop.WORKSHOP) == kind

    return active


def navigation(request):
    """Sidebar, in the order an organiser works."""

    def item(title, icon, url_name, query="", **extra):
        link = reverse(url_name) + (f"?{query}" if query else "")
        return {"title": title, "icon": icon, "link": link, **extra}

    return [
        {
            "items": [
                item("Today", "today", "admin:index"),
            ],
        },
        {
            "title": "Set up",
            "separator": True,
            "items": [
                item(
                    "Events", "event", "admin:quiz_workshop_changelist",
                    query="kind__exact=event", active=_kind_is_open(Workshop.EVENT),
                ),
                item(
                    "Workshops", "school", "admin:quiz_workshop_changelist",
                    query="kind__exact=workshop", active=_kind_is_open(Workshop.WORKSHOP),
                ),
                item("Partners", "handshake", "admin:quiz_partner_changelist"),
                item(
                    "Quizzes",
                    "quiz",
                    "admin:quiz_quiz_changelist",
                    badge="quiz.admin_site.live_badge",
                    badge_variant="success",
                ),
                item("Questions", "checklist", "admin:quiz_question_changelist"),
            ],
        },
        {
            "title": "Results and people",
            "separator": True,
            "items": [
                item("Attendance", "event_available", "admin:quiz_attendance_changelist"),
                item("Quiz entries", "how_to_reg", "admin:quiz_quizentry_changelist"),
                item("Results (attempts)", "leaderboard", "admin:quiz_attempt_changelist"),
                item("Students", "group", "admin:auth_user_changelist"),
            ],
        },
        {
            "separator": True,
            "items": [
                item("Assistant keys", "key", "admin:agent_content_apikey_changelist"),
                {
                    "title": "Student site",
                    "icon": "open_in_new",
                    "link": reverse("home"),
                    "link_attrs": {"target": "_blank", "rel": "noopener"},
                },
            ],
        },
    ]


STATUS_ORDER = {"live": 0, "upcoming": 1, "draft": 2, "closed": 3}


def today(now=None):
    """Everything the landing page shows, in a fixed number of queries.

    Active workshops and events (each has .is_event, for its label, and with
    check-in on, .checkin_on and .n_checked_in for today) with their
    quizzes; each quiz carries its status, question
    count, problems that would stop it opening, and how many students have
    started and submitted (staff test runs are not counted).
    """
    now = now or timezone.now()
    workshops = list(Workshop.objects.filter(is_active=True))
    hidden = Workshop.objects.filter(is_active=False).count()
    by_id = {w.pk: w for w in workshops}
    quizzes = list(Quiz.objects.filter(workshop__in=by_id).order_by("day", "opens_at", "id"))
    ids = [q.pk for q in quizzes]

    n_questions, n_broken = {}, {}
    for quiz_id, n_choices, n_correct in (
        Question.objects.filter(quiz__in=ids)
        .annotate(
            n_choices=Count("choices"),
            n_correct=Count("choices", filter=Q(choices__is_correct=True)),
        )
        .values_list("quiz_id", "n_choices", "n_correct")
    ):
        n_questions[quiz_id] = n_questions.get(quiz_id, 0) + 1
        if question_problem(n_choices, n_correct):
            n_broken[quiz_id] = n_broken.get(quiz_id, 0) + 1

    counts = {
        row["quiz_id"]: row
        for row in Attempt.objects.filter(quiz__in=ids, user__is_staff=False)
        .order_by()
        .values("quiz_id")
        .annotate(started=Count("id"), submitted=Count("submitted_at"))
    }

    entered = entry_counts(ids)

    # "N checked in today", for the programmes that take check-ins: one query, or none.
    checking = [w for w in workshops if w.checkin_mode != Workshop.CHECKIN_OFF]
    checked_in = checked_in_counts(checking) if checking else {}

    for w in workshops:
        w.quiz_rows = []
        w.checkin_on = w.pk in checked_in
        w.n_checked_in = checked_in.get(w.pk, 0)
    live, entering = [], []
    for quiz in quizzes:
        quiz.workshop = by_id[quiz.workshop_id]
        count = counts.get(quiz.pk, {})
        quiz.n_questions = n_questions.get(quiz.pk, 0)
        quiz.n_broken = n_broken.get(quiz.pk, 0)
        quiz.n_started = count.get("started", 0)
        quiz.n_submitted = count.get("submitted", 0)
        quiz.n_working = quiz.n_started - quiz.n_submitted
        quiz.state = quiz.status
        quiz.entry_state = quiz.entry_status
        if quiz.entry_state == "open" and quiz.state == "draft":
            # Students cannot see an unpublished quiz, so nobody can enter it yet.
            quiz.entry_state = "hidden"
        quiz.n_entered = entered.get(quiz.pk, 0)
        if quiz.entry_state == "open" and quiz.state != "closed":
            left = max(1, round((quiz.entry_closes_at - now).total_seconds() / 60))
            quiz.entry_left = f"{left} min"
            entering.append(quiz)
        quiz.can_open = quiz.n_questions > 0 and quiz.n_broken == 0
        quiz.is_next = False
        if quiz.state == "live":
            left = max(1, round((quiz.closes_at - now).total_seconds() / 60))
            quiz.time_left = f"{left} min" if left < 90 else f"{left // 60} h {left % 60} min"
            live.append(quiz)
        quiz.workshop.quiz_rows.append(quiz)

    def workshop_key(w):
        states = [q.state for q in w.quiz_rows]
        upcoming = [q.opens_at for q in w.quiz_rows if q.state == "upcoming"]
        if "live" in states or any(q in entering for q in w.quiz_rows):
            return (0, 0)
        if upcoming:
            return (1, min(upcoming).timestamp())
        return (2, -w.starts_on.toordinal())

    workshops.sort(key=workshop_key)
    # The quiz an organiser most likely wants next gets the one highlighted button.
    for w in workshops:
        waiting = [q for q in w.quiz_rows if q.state in ("upcoming", "draft") and q.can_open]
        if waiting and not any(q.state == "live" for q in w.quiz_rows):
            min(waiting, key=lambda q: (q.opens_at, q.pk)).is_next = True
    return {
        "workshops": workshops,
        "live": live,
        "entering": entering,
        "hidden": hidden,
        "now": now,
    }


def dashboard(request, context):
    context["today"] = today()
    context["title"] = "Today"
    return context
