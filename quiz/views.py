import json
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView
from django.db import IntegrityError, transaction
from django.core.cache import cache
from django.db.models import Count, Max, Q, Sum
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.csrf import csrf_failure as default_csrf_failure
from django.views.decorators.http import require_POST

from .context_processors import get_current_workshop
from .forms import EmailLoginForm, ImportQuestionsForm, SignupForm, parse_questions
from .models import (
    Answer,
    Attempt,
    Choice,
    Question,
    Quiz,
    QuizEntry,
    Workshop,
    assign_ranks,
    display_tenths,
    entered_cache_key,
    in_progress_cache_key,
    leaderboard_cache_key,
    standings_cache_key,
)

User = get_user_model()


def _visible_quiz(request, pk):
    """Published quizzes of active workshops for everyone; the rest only for staff (preview)."""
    quiz = get_object_or_404(Quiz.objects.select_related("workshop"), pk=pk)
    if not (quiz.is_published and quiz.workshop.is_active) and not request.user.is_staff:
        raise Http404
    return quiz


def _visible_workshop(request, slug):
    workshop = get_object_or_404(Workshop, slug=slug)
    if not workshop.is_active and not request.user.is_staff:
        raise Http404
    return workshop


def _my_attempt(request, quiz):
    if not request.user.is_authenticated:
        return None
    attempt = Attempt.objects.filter(user=request.user, quiz=quiz).first()
    if attempt:
        attempt.quiz = quiz
        attempt.user = request.user
    return attempt


ENTRY_NOT_OPEN = "Entry hasn't opened yet."
ENTRY_OVER = "Entry for this quiz is over."


def _entered_ids(user, quizzes, attempts=()):
    """Ids of the quizzes this user may take as far as entry goes: one query.

    A quiz counts as entered when the user has a QuizEntry for it, or already
    has an attempt (e.g. the entry window was added after they started).
    """
    if not user.is_authenticated:
        return set()
    need = [q.pk for q in quizzes if q.requires_entry]
    if not need:
        return set()
    ids = set(QuizEntry.objects.filter(user=user, quiz__in=need).values_list("quiz_id", flat=True))
    return ids | {a.quiz_id for a in attempts}


def _entry_info(user, quiz, entered_ids):
    """{"entered", "entry_state"} for one quiz, from Quiz.entry_state_for()."""
    entered = quiz.pk in entered_ids
    return {"entered": entered, "entry_state": quiz.entry_state_for(user, entered)}


def _n_entered(quiz):
    """Students (not staff) who entered this quiz; cached like the in-progress count."""
    if not quiz.requires_entry:
        return 0
    return _cached(
        entered_cache_key(quiz.pk),
        lambda: QuizEntry.objects.filter(quiz=quiz, user__is_staff=False).count(),
    )


def _enter(user, quiz):
    """Record that the user entered the quiz. Safe to call twice or from two requests."""
    try:
        with transaction.atomic():
            QuizEntry.objects.get_or_create(user=user, quiz=quiz)
    except IntegrityError:
        pass  # the other request created it
    cache.delete(entered_cache_key(quiz.pk))


def _locked_attempt(request, quiz):
    """The student's attempt, row-locked. Call inside transaction.atomic().

    Serialises autosave, submit and auto-finalize for one attempt, so an answer can
    never be written after the attempt was graded.
    """
    attempt = Attempt.objects.select_for_update().filter(user=request.user, quiz=quiz).first()
    if attempt:
        attempt.quiz = quiz
    return attempt


def _safe_next(request, url):
    """Only follow ?next= to a path on this site."""
    # A path ("/quiz/3/") or a full address of this site. Anything else, such as
    # a bare word, would be looked up by redirect() as a URL name and crash the page.
    if url and (url.startswith("/") or "://" in url) and url_has_allowed_host_and_scheme(
        url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return url
    return None


def _cached(key, build):
    """build() result, remembered for a couple of seconds in this process.

    Every open leaderboard tab polls every 5 seconds; this keeps a room full of
    them down to one set of queries per worker every LEADERBOARD_CACHE_SECONDS.
    Only data that is the same for every viewer goes in here (the "You" marker
    is added by the template from request.user).
    """
    ttl = settings.LEADERBOARD_CACHE_SECONDS
    if ttl <= 0:
        return build()
    value = cache.get(key)
    if value is None:
        value = build()
        cache.set(key, value, ttl)
    return value


def _set_attempt_rank(attempt, rank, tied):
    attempt.rank, attempt.tied = rank, tied


def ranked_attempts(quiz, limit=None, fresh=False):
    """A quiz's leaderboard: submitted, non-staff attempts, best first.

    Highest score first, then the shorter time. Every attempt carries `.rank`
    and `.tied`: students with the same score and the same time *as shown on
    the board* (tenths of a second, models.display_tenths) share a rank and the
    next rank skips: 1, 1, 3. Within a tie the earlier submit is listed first.

    Rows come from the short per-process cache unless fresh=True (exports).
    """

    def build():
        rows = list(
            Attempt.objects.filter(quiz=quiz, submitted_at__isnull=False, user__is_staff=False)
            .select_related("user")
            .order_by("-score", "duration_ms", "submitted_at", "user_id")
        )
        return assign_ranks(
            rows, lambda a: (a.score, display_tenths(a.duration_ms)), _set_attempt_rank
        )

    rows = build() if fresh else _cached(leaderboard_cache_key(quiz.pk), build)
    return rows[:limit] if limit else rows


_ranked = ranked_attempts


def _rank_of(attempt):
    """Leaderboard rank of a submitted attempt, None if it isn't ranked.

    The number of attempts strictly better, plus one: the same rule and the
    same idea of a tie as ranked_attempts(), so this always matches the board.
    Asked of the database rather than the cached rows, so a student who has just
    submitted always gets their place even from a worker whose cache is stale.
    """
    if attempt.submitted_at is None or attempt.user.is_staff:
        return None
    ranked = Attempt.objects.filter(
        quiz_id=attempt.quiz_id, submitted_at__isnull=False, user__is_staff=False
    )
    # "Shown a shorter time than mine": display_tenths(d) < mine  <=>  d < mine*100 - 50.
    faster_than = max(0, display_tenths(attempt.duration_ms) * 100 - 50)
    ahead = ranked.filter(
        Q(score__gt=attempt.score) | Q(score=attempt.score, duration_ms__lt=faster_than)
    ).count()
    return ahead + 1


def _rank_is_tied(attempt):
    """True when another ranked attempt has the same score and the same time as shown."""
    tenths = display_tenths(attempt.duration_ms)
    return (
        Attempt.objects.filter(
            quiz_id=attempt.quiz_id,
            submitted_at__isnull=False,
            user__is_staff=False,
            score=attempt.score,
            duration_ms__gte=max(0, tenths * 100 - 50),
            duration_ms__lt=tenths * 100 + 50,
        )
        .exclude(pk=attempt.pk)
        .exists()
    )


# ---------- auth ----------


class EmailLoginView(LoginView):
    authentication_form = EmailLoginForm
    redirect_authenticated_user = True


def signup(request):
    if request.user.is_authenticated:
        return redirect("home")
    form = SignupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            user = form.save()
        except IntegrityError:
            form.add_error("email", "An account with this email already exists. Log in instead.")
        else:
            login(request, user)
            return redirect(_safe_next(request, request.POST.get("next")) or "home")
    next_url = _safe_next(request, request.POST.get("next") or request.GET.get("next")) or ""
    return render(request, "registration/signup.html", {"form": form, "next": next_url})


def csrf_failure(request, reason=""):
    """A form was sent with an out-of-date security token (settings.CSRF_FAILURE_VIEW).

    The token only changes when somebody logs in, so this means the page was
    opened before a log-out/log-in in another tab. Nothing from the request is
    used. Instead of Django's bare "403 Forbidden" page, send the student back
    to the page they came from, which reloads it with a fresh token (answers
    that were autosaved are still there), and say what happened.
    """
    if request.path.startswith("/admin/"):
        return default_csrf_failure(request, reason=reason)
    if request.content_type == "application/json":
        return JsonResponse({"ok": False, "reload": True}, status=403)
    messages.error(
        request, "This page was out of date, so that wasn't sent. Please try again."
    )
    back = _safe_next(request, request.META.get("HTTP_REFERER"))
    return redirect(back or "home")


# ---------- student pages ----------


def _next_event(quiz):
    """For a quiz that hasn't opened: when its entry opens, if that is still ahead,
    otherwise when the quiz itself opens."""
    if quiz.entry_status == "upcoming":
        return min(quiz.entry_opens_at, quiz.opens_at)
    return quiz.opens_at


def _active_workshops():
    return list(Workshop.objects.filter(is_active=True))


def _workshop_page(request, workshop, active=None):
    """Home page for one workshop (None when no workshop exists yet)."""
    quizzes = []
    if workshop is not None:
        quizzes = list(
            Quiz.objects.filter(workshop=workshop, is_published=True).annotate(
                n_questions=Count("questions")
            )
        )
        for q in quizzes:
            q.workshop = workshop
    mine = {}
    if request.user.is_authenticated and quizzes:
        mine = {
            a.quiz_id: a
            for a in Attempt.objects.filter(user=request.user, quiz__in=[q.id for q in quizzes])
        }
    entered_ids = _entered_ids(request.user, quizzes, mine.values())
    entry = {q.id: _entry_info(request.user, q, entered_ids) for q in quizzes}
    days = [
        {
            "day": day,
            "label": f"Day {day}",
            "items": [
                {"quiz": q, "attempt": mine.get(q.id), **entry[q.id]}
                for q in quizzes
                if q.day == day
            ],
        }
        for day in sorted({q.day for q in quizzes})
    ]
    # The quiz to put front and centre: whatever is live; otherwise one whose entry
    # is open now; otherwise the next thing to happen (an entry or a quiz opening).
    live = [q for q in quizzes if q.status == "live"]
    waiting = [q for q in quizzes if q.status == "upcoming"]
    entering = sorted(
        (q for q in waiting if q.entry_status == "open"), key=lambda q: (q.entry_closes_at, q.id)
    )
    upcoming = sorted(waiting, key=lambda q: (_next_event(q), q.id))
    # A live quiz this student is too late for is shown only when there is
    # nothing they can still act on (a quiz they can take, or one they can enter).
    live_missed = [q for q in live if entry[q.id]["entry_state"] == "missed"]
    live_open = [q for q in live if q not in live_missed]
    featured = (live_open or entering or live_missed or upcoming or [None])[0]
    if active is None:
        active = _active_workshops()
    return render(
        request,
        "quiz/home.html",
        {
            "workshop": workshop,
            "other_workshops": [w for w in active if workshop is None or w.pk != workshop.pk],
            # True when "/" is the list of workshops rather than this page.
            "multiple_workshops": len(active) > 1,
            "days": days,
            "featured": featured,
            "featured_attempt": mine.get(featured.id) if featured else None,
            "featured_entry_state": entry[featured.id]["entry_state"] if featured else None,
            "any_closed": any(q.status == "closed" for q in quizzes),
        },
    )


_STATUS_ORDER = {"live": 0, "entry": 1, "upcoming": 2, "finished": 3, "empty": 4}


def _workshops_context(request, active):
    """Context of the workshops index: every active workshop and what is open now.

    A fixed number of queries however many workshops and quizzes there are.
    """
    now = timezone.now()
    by_id = {w.pk: w for w in active}
    per_workshop = {w.pk: [] for w in active}
    for quiz in Quiz.objects.filter(is_published=True, workshop__in=list(by_id)):
        quiz.workshop = by_id[quiz.workshop_id]
        per_workshop[quiz.workshop_id].append(quiz)

    cards, live_quizzes, entry_quizzes = [], [], []
    for workshop in active:
        quizzes = per_workshop[workshop.pk]
        live = sorted(
            (q for q in quizzes if q.opens_at <= now < q.closes_at),
            key=lambda q: (q.opens_at, q.id),
            reverse=True,
        )
        waiting = [q for q in quizzes if q.opens_at > now]
        entering = sorted(
            (q for q in waiting if q.entry_status == "open"),
            key=lambda q: (q.entry_closes_at, q.id),
        )
        upcoming = sorted(waiting, key=lambda q: (_next_event(q), q.id))
        if live:
            status, next_quiz = "live", live[0]
        elif entering:
            status, next_quiz = "entry", entering[0]
        elif upcoming:
            status, next_quiz = "upcoming", upcoming[0]
        else:
            status, next_quiz = ("finished" if quizzes else "empty"), None
        live_quizzes += live
        entry_quizzes += entering
        cards.append(
            {
                "workshop": workshop,
                "status": status,
                "n_quizzes": len(quizzes),
                "next_quiz": next_quiz,
            }
        )

    def order(card):
        quiz, workshop, when = card["next_quiz"], card["workshop"], 0
        if card["status"] == "live":
            when = -quiz.opens_at.timestamp()  # most recently opened first
        elif card["status"] == "entry":
            when = quiz.entry_closes_at.timestamp()  # entry closing soonest first
        elif card["status"] == "upcoming":
            when = _next_event(quiz).timestamp()  # soonest first
        # finished and empty: most recent start date first
        return (_STATUS_ORDER[card["status"]], when, -workshop.starts_on.toordinal(), -workshop.pk)

    cards.sort(key=order)
    live_quizzes.sort(key=lambda q: (q.opens_at, q.id), reverse=True)
    entry_quizzes.sort(key=lambda q: (q.entry_closes_at, q.id))
    mine = {}
    if request.user.is_authenticated and live_quizzes:
        mine = {
            a.quiz_id: a
            for a in Attempt.objects.filter(
                user=request.user, quiz__in=[q.id for q in live_quizzes]
            )
        }
    entered_ids = _entered_ids(request.user, live_quizzes + entry_quizzes, mine.values())
    items = []
    for quiz in live_quizzes:
        attempt = mine.get(quiz.id)
        if attempt:
            attempt.quiz, attempt.user = quiz, request.user
        items.append(
            {"quiz": quiz, "attempt": attempt, **_entry_info(request.user, quiz, entered_ids)}
        )
    return {
        "workshops": cards,
        "live_quizzes": items,
        "entry_quizzes": [
            {"quiz": quiz, **_entry_info(request.user, quiz, entered_ids)}
            for quiz in entry_quizzes
        ],
    }


def home(request):
    """One active workshop: its page. Several: the list of workshops."""
    active = _active_workshops()
    if len(active) > 1:
        return render(request, "quiz/workshops.html", _workshops_context(request, active))
    return _workshop_page(request, active[0] if active else None, active)


def workshop_detail(request, slug):
    return _workshop_page(request, _visible_workshop(request, slug))


def quiz_detail(request, pk):
    quiz = _visible_quiz(request, pk)
    quiz.finalize_expired()
    attempt = _my_attempt(request, quiz)
    entered_ids = _entered_ids(request.user, [quiz], [attempt] if attempt else [])
    return render(
        request,
        "quiz/quiz_detail.html",
        {
            "quiz": quiz,
            "attempt": attempt,
            **_entry_info(request.user, quiz, entered_ids),
            "n_entered": _n_entered(quiz),
            "n_questions": quiz.questions.count(),
            "top": _ranked(quiz, limit=5),
        },
    )


@login_required
def quiz_enter(request, pk):
    """Enter a quiz during its entry window. Entering is what lets a student start it later."""
    quiz = _visible_quiz(request, pk)
    if request.method == "POST" and quiz.requires_entry:
        status = quiz.entry_status
        if status == "open":
            _enter(request.user, quiz)
        elif not QuizEntry.objects.filter(user=request.user, quiz=quiz).exists():
            messages.error(request, ENTRY_NOT_OPEN if status == "upcoming" else ENTRY_OVER)
    return redirect("quiz_detail", pk=pk)


def _may_start(request, quiz):
    """Entry check for starting: True, or False after leaving a message.

    The only way to get an Attempt is quiz_start, so this is the one gate:
    take, autosave and submit all need an attempt that already exists.
    """
    if not quiz.requires_entry or request.user.is_staff:
        return True
    if QuizEntry.objects.filter(user=request.user, quiz=quiz).exists():
        return True
    if Attempt.objects.filter(user=request.user, quiz=quiz).exists():
        return True  # started before the entry window was put on the quiz
    status = quiz.entry_status
    if status == "open":
        _enter(request.user, quiz)  # entering and starting in one step
        return True
    messages.error(request, ENTRY_NOT_OPEN if status == "upcoming" else ENTRY_OVER)
    return False


@login_required
def quiz_start(request, pk):
    quiz = _visible_quiz(request, pk)
    if request.method != "POST":
        # Reached by GET after "log in to continue" (?next=): back to the Start button.
        return redirect("quiz_detail", pk=pk)
    if not quiz.is_live:
        messages.error(request, "This quiz isn't open right now.")
        return redirect("quiz_detail", pk=pk)
    if not quiz.questions.exists():
        messages.error(request, "This quiz has no questions yet.")
        return redirect("quiz_detail", pk=pk)
    if not _may_start(request, quiz):
        return redirect("quiz_detail", pk=pk)
    try:
        with transaction.atomic():
            Attempt.objects.get_or_create(user=request.user, quiz=quiz)
    except IntegrityError:
        pass  # double-click: the attempt already exists
    return redirect("quiz_take", pk=pk)


@login_required
def quiz_take(request, pk):
    quiz = _visible_quiz(request, pk)
    attempt = _my_attempt(request, quiz)
    if attempt is None:
        return redirect("quiz_detail", pk=pk)
    if not attempt.is_submitted and timezone.now() > attempt.deadline:
        attempt.finalize()
    if attempt.is_submitted:
        return redirect("quiz_review", pk=pk)

    picked = dict(attempt.answers.values_list("question_id", "choice_id"))
    questions = [
        {"q": q, "choices": list(q.choices.all()), "picked": picked.get(q.id)}
        for q in quiz.questions.prefetch_related("choices")
    ]
    return render(
        request,
        "quiz/take.html",
        {"quiz": quiz, "attempt": attempt, "questions": questions, "n_answered": len(picked)},
    )


def _store_answer(attempt, question_id, choice_id):
    if not (0 < question_id < 2**31 and 0 < choice_id < 2**31):
        return False
    choice = Choice.objects.filter(
        pk=choice_id, question_id=question_id, question__quiz_id=attempt.quiz_id
    ).first()
    if choice is None:
        return False
    Answer.objects.update_or_create(
        attempt=attempt, question_id=question_id, defaults={"choice": choice}
    )
    return True


@require_POST
def quiz_save(request, pk):
    """Autosave one answer while the student is working."""
    if not request.user.is_authenticated:
        # Not a redirect to the login page: the page's script would follow it,
        # get a 200 and tell a logged-out student their answer was saved.
        return JsonResponse({"ok": False, "login": True}, status=401)
    quiz = _visible_quiz(request, pk)
    try:
        data = json.loads(request.body or b"{}")
        pair = (int(data["question"]), int(data["choice"]))
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        pair = None
    with transaction.atomic():
        attempt = _locked_attempt(request, quiz)
        if attempt is None or attempt.is_submitted or timezone.now() > attempt.deadline:
            return JsonResponse({"ok": False, "closed": True}, status=409)
        ok = pair is not None and _store_answer(attempt, *pair)
    return JsonResponse({"ok": ok}, status=200 if ok else 400)


@login_required
def quiz_submit(request, pk):
    quiz = _visible_quiz(request, pk)
    if request.method != "POST":
        # Reached by GET when a student was logged out mid-quiz and logged back
        # in (?next=): back to the quiz, where their autosaved answers are.
        return redirect("quiz_take", pk=pk)
    with transaction.atomic():
        attempt = _locked_attempt(request, quiz)
        if attempt is not None and not attempt.is_submitted:
            grace = timedelta(seconds=settings.SUBMIT_GRACE_SECONDS)
            if timezone.now() <= attempt.deadline + grace:
                for key, value in request.POST.items():
                    if key.startswith("q_"):
                        try:
                            _store_answer(attempt, int(key[2:]), int(value))
                        except ValueError:
                            continue
            attempt.finalize()
    if attempt is None:
        return redirect("quiz_detail", pk=pk)
    return redirect("quiz_review", pk=pk)


def quiz_review(request, pk):
    """Own result straight after submitting; the full answer key for everyone once closed."""
    quiz = _visible_quiz(request, pk)
    closed = quiz.is_closed
    # Once the quiz is closed this page shows the answer key to everyone, so lock every
    # attempt first (no grace): nobody can read the key and still slip in a late submit.
    quiz.finalize_expired(grace=not closed)
    attempt = _my_attempt(request, quiz)
    if attempt and not attempt.is_submitted:
        return redirect("quiz_take", pk=pk)
    revealed = closed or request.user.is_staff
    if not revealed and attempt is None:
        return redirect("quiz_detail", pk=pk)

    rank, rank_tied = None, False
    if attempt:
        rank = _rank_of(attempt)
        rank_tied = rank is not None and _rank_is_tied(attempt)

    questions = []
    if revealed:
        picked = dict(attempt.answers.values_list("question_id", "choice_id")) if attempt else {}
        counts = dict(
            Answer.objects.filter(
                question__quiz=quiz, attempt__submitted_at__isnull=False, attempt__user__is_staff=False
            )
            .values_list("choice_id")
            .annotate(n=Count("id"))
        )
        for q in quiz.questions.prefetch_related("choices"):
            choices = list(q.choices.all())
            total = sum(counts.get(c.id, 0) for c in choices)
            rows = [
                {
                    "c": c,
                    "picked": picked.get(q.id) == c.id,
                    "pct": round(100 * counts.get(c.id, 0) / total) if total else 0,
                }
                for c in choices
            ]
            questions.append(
                {
                    "q": q,
                    "choices": rows,
                    "answered": q.id in picked,
                    "got_it": any(r["picked"] and r["c"].is_correct for r in rows),
                }
            )
    return render(
        request,
        "quiz/review.html",
        {
            "quiz": quiz,
            "attempt": attempt,
            "revealed": revealed,
            "questions": questions,
            "rank": rank,
            "rank_tied": rank_tied,
        },
    )


def quiz_leaderboard(request, pk):
    quiz = _visible_quiz(request, pk)
    quiz.finalize_expired()
    in_progress = _cached(
        in_progress_cache_key(quiz.pk),
        lambda: Attempt.objects.filter(
            quiz=quiz, submitted_at__isnull=True, user__is_staff=False
        ).count(),
    )
    return render(
        request,
        "quiz/leaderboard.html",
        {
            "quiz": quiz,
            "rows": _ranked(quiz),
            "in_progress": in_progress,
            "n_entered": _n_entered(quiz),
        },
    )


def _standings_rows(workshop, quizzes):
    for quiz in quizzes:
        if quiz.status != "upcoming":
            quiz.finalize_expired()
    totals = (
        Attempt.objects.filter(
            quiz__in=[q.id for q in quizzes],
            submitted_at__isnull=False,
            user__is_staff=False,
        )
        .order_by()
        .values("user_id", "user__first_name", "user__username")
        .annotate(
            total_score=Sum("score"),
            total_ms=Sum("duration_ms"),
            n_quizzes=Count("id"),
            last_submit=Max("submitted_at"),
        )
        .order_by("-total_score", "total_ms", "last_submit", "user_id")
    )
    rows = [
        {
            "user_id": t["user_id"],
            "user__first_name": t["user__first_name"],
            "user__username": t["user__username"],
            "name": t["user__first_name"] or t["user__username"].split("@")[0],
            "score": t["total_score"],
            "duration_ms": t["total_ms"],
            "quizzes": t["n_quizzes"],
        }
        for t in totals
    ]
    # Same total score and same total time as shown (tenths of a second): same rank.
    return assign_ranks(
        rows,
        lambda r: (r["score"], display_tenths(r["duration_ms"])),
        lambda r, rank, tied: r.update(rank=rank, tied=tied),
    )


def workshop_standings(workshop):
    """A workshop's standings rows, straight from the database (for exports).

    Dicts with user_id, name, score, duration_ms, quizzes, rank, tied; best first.
    Counts published quizzes only, like the public page.
    """
    quizzes = list(Quiz.objects.filter(workshop=workshop, is_published=True))
    for quiz in quizzes:
        quiz.workshop = workshop
    return _standings_rows(workshop, quizzes)


def _standings(request, workshop):
    """Workshop standings: total score across its quizzes, total time breaks ties."""
    quizzes, rows = [], []
    if workshop is not None:
        quizzes = list(Quiz.objects.filter(workshop=workshop, is_published=True))
        for quiz in quizzes:
            quiz.workshop = workshop
        # This page polls itself too: the auto-finalize sweep and the totals run
        # once per cache period per worker, not once per open tab.
        rows = _cached(
            standings_cache_key(workshop.pk), lambda: _standings_rows(workshop, quizzes)
        )
    # For a "switch workshop" list. The page polls itself, so this is cached too.
    active = _cached("workshops:active", _active_workshops)
    return render(
        request,
        "quiz/overall.html",
        {
            "workshop": workshop,
            "rows": rows,
            "quizzes": quizzes,
            "other_workshops": [w for w in active if workshop is None or w.pk != workshop.pk],
            "multiple_workshops": len(active) > 1,
        },
    )


def overall_leaderboard(request):
    return _standings(request, get_current_workshop(request))


def workshop_leaderboard(request, slug):
    return _standings(request, _visible_workshop(request, slug))


# ---------- staff ----------


@staff_member_required
def import_questions(request, pk):
    quiz = get_object_or_404(Quiz.objects.select_related("workshop"), pk=pk)
    form = ImportQuestionsForm(request.POST or None)
    errors = []
    if request.method == "POST" and form.is_valid():
        parsed, errors = parse_questions(form.cleaned_data["text"])
        if not errors:
            with transaction.atomic():
                if form.cleaned_data["replace"]:
                    quiz.questions.all().delete()
                start = quiz.questions.count()
                for i, item in enumerate(parsed, start=1):
                    question = Question.objects.create(
                        quiz=quiz,
                        text=item["text"],
                        explanation=item["explanation"],
                        order=start + i,
                    )
                    Choice.objects.bulk_create(
                        Choice(question=question, text=text, is_correct=ok)
                        for text, ok in item["choices"]
                    )
                quiz.regrade()
            messages.success(request, f"Imported {len(parsed)} questions into “{quiz.title}”.")
            return redirect("admin:quiz_quiz_change", quiz.pk)
    return render(request, "quiz/import.html", {"quiz": quiz, "form": form, "errors": errors})
