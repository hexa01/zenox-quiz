import json
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView, redirect_to_login
from django.db import IntegrityError, transaction
from django.core.cache import cache
from django.db.models import Count, Max, Q, Sum
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from .context_processors import get_current_workshop
from . import signup_codes
from .forms import (
    EMAIL_TAKEN, PHONE_TAKEN, EmailLoginForm, ImportQuestionsForm, SignupForm, create_student,
    email_taken, parse_questions, phone_taken,
)
from .models import (
    Answer,
    Attempt,
    Attendance,
    attended_today_ids,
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
    mark_attended,
    standings_cache_key,
    SignupSource,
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
CHECKIN_REQUIRED = "Check in at the Zenox stall to play."
ONE_ACTIVITY = "You have already played “{title}”. Each student can play one activity here."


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


def _took_part(user, quiz):
    """Entering or starting a quiz counts as attending its programme that day.

    Called after the entry or the attempt is safely stored, in its own savepoint,
    and it swallows every error: attendance must never stop a student taking a quiz.

    Not when the programme's activities need check-in: there the scan at the stall
    is the attendance, and a quiz (e.g. an attempt carried over midnight, or one
    started before the setting was switched on) must not stand in for it.
    """
    if quiz.workshop.activities_need_checkin:
        return
    try:
        with transaction.atomic():
            mark_attended(user, quiz.workshop, Attendance.QUIZ)
    except Exception:  # noqa: BLE001
        pass


def _enter(user, quiz):
    """Record that the user entered the quiz. Safe to call twice or from two requests."""
    created = False
    try:
        with transaction.atomic():
            _, created = QuizEntry.objects.get_or_create(user=user, quiz=quiz)
    except IntegrityError:
        pass  # the other request created it
    cache.delete(entered_cache_key(quiz.pk))
    if created:
        _took_part(user, quiz)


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

    def form_valid(self, form):
        response = super().form_valid(form)
        _finish_pending_checkins(self.request)
        return response


def _signup_workshop(source, next_url):
    """The event or workshop a signup came from, or None.

    `source` is the slug the Sign up link carried (?from=). Without it, the page
    the student is headed back to (?next=) tells us: a quiz, or a programme page.
    """
    if source:
        return Workshop.objects.filter(slug=source[:80], is_active=True).first()
    if not next_url:
        return None
    try:
        match = resolve(next_url.split("?")[0].split("#")[0])
    except Resolver404:
        return None
    if "slug" in match.kwargs:
        return Workshop.objects.filter(slug=match.kwargs["slug"], is_active=True).first()
    if match.url_name and match.url_name.startswith("quiz_") and "pk" in match.kwargs:
        quiz = Quiz.objects.filter(pk=match.kwargs["pk"]).select_related("workshop").first()
        return quiz.workshop if quiz else None
    return None


def _finish_signup(request, user, source, next_url):
    """A new account exists: note where it came from, log it in, go on."""
    # Which event or workshop brought this student in. Never blocks the signup.
    try:
        SignupSource.objects.create(user=user, workshop=_signup_workshop(source, next_url))
    except Exception:  # noqa: BLE001
        pass
    login(request, user)
    _finish_pending_checkins(request)
    return redirect(next_url or "home")


def _taken_message(data):
    return EMAIL_TAKEN if email_taken(data["email"]) else PHONE_TAKEN


def signup(request):
    if request.user.is_authenticated:
        return redirect("home")
    data = request.POST if request.method == "POST" else request.GET
    next_url = _safe_next(request, data.get("next")) or ""
    source = (data.get("from") or "").strip()
    if settings.SIGNUP_EMAIL_CODE:
        try:
            return _signup_with_code(request, source, next_url)
        except signup_codes.Unavailable:
            # Only step one posts the details; the code page's buttons post none.
            details = request.method == "POST" and not request.POST.get("action")
            form = SignupForm(request.POST if details else None)
            return _signup_page(request, form, source, next_url, error=signup_codes.UNAVAILABLE)
    form = SignupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            user = form.save()
        except IntegrityError:
            form.add_error(None, _taken_message(form.cleaned_data))
        else:
            return _finish_signup(request, user, source, next_url)
    return _signup_page(request, form, source, next_url)


def _signup_page(request, form, source, next_url, **extra):
    return render(
        request, "registration/signup.html", {"form": form, "next": next_url, "source": source, **extra}
    )


def _details_form(pending):
    """The signup form filled in again from a waiting signup (never the password)."""
    return SignupForm(initial={name: pending.get(name) for name in ("full_name", "email", "phone")})


def _code_page(request, pending, source, next_url, code_error="", notice=""):
    """The second step: the details, locked, and the field for the code."""
    form = _details_form(pending)
    for field in form.fields.values():
        field.disabled = True
        field.help_text = ""
    form.fields["password"].widget.attrs["placeholder"] = "••••••••"
    return _signup_page(
        request, form, source, next_url,
        code_step=True, email=pending["email"], code_error=code_error, notice=notice,
        resend_in=pending.get("resend_in", 0), minutes=settings.SIGNUP_CODE_MINUTES,
    )


def _forget_signup(request):
    """Drop the waiting signup. The account's fate is already decided when this runs,
    so a cache that fails here must not turn a finished signup into an error page."""
    try:
        signup_codes.clear(request)
    except signup_codes.Unavailable:
        request.session.pop(signup_codes.SESSION_KEY, None)


def _signup_with_code(request, source, next_url):
    """Signup with an email code: the account is created only once the code is right.

    Step one is the usual form. When it is valid a code is emailed and the page
    shows the details locked with a field for the code. The buttons on that page
    post an `action`: verify, resend, or edit (go back and change the details).
    """
    pending = signup_codes.waiting(request)
    if request.method != "POST":
        if pending:
            return _code_page(request, pending, source, next_url)
        return _signup_page(request, SignupForm(), source, next_url)

    action = request.POST.get("action", "")
    if action in ("verify", "resend", "edit") and pending is None:
        return _signup_page(request, SignupForm(), source, next_url, error=signup_codes.EXPIRED)

    if action == "edit":
        return _signup_page(request, _details_form(pending), source, next_url)

    if action == "resend":
        error = signup_codes.start(request, pending, resend=True)
        pending = signup_codes.waiting(request) or pending
        if error:
            return _code_page(request, pending, source, next_url, code_error=error)
        return _code_page(request, pending, source, next_url, notice="We sent a new code. The old one no longer works.")

    if action == "verify":
        result, detail = signup_codes.check(request, request.POST.get("code", ""))
        if result == signup_codes.GONE:
            return _signup_page(request, SignupForm(), source, next_url, error=detail)
        if result != signup_codes.OK:
            pending = signup_codes.waiting(request) or pending
            return _code_page(request, pending, source, next_url, code_error=detail)
        # Somebody else may have taken the email (in any spelling) or the phone while
        # this code was on its way: check again, then let the database have the last word.
        user = None
        if not email_taken(detail["email"]) and not phone_taken(detail["phone"]):
            try:
                user = create_student(detail)
            except IntegrityError:
                pass
        _forget_signup(request)
        if user is None:
            return _signup_page(
                request, _details_form(detail), source, next_url, error=_taken_message(detail)
            )
        return _finish_signup(request, user, source, next_url)

    # Step one: the details.
    form = SignupForm(request.POST)
    if form.is_valid():
        error = signup_codes.start(request, form.pending_data())
        if error is None:
            return _code_page(request, signup_codes.waiting(request), source, next_url)
        form.add_error(None, error)
    return _signup_page(request, form, source, next_url)


def csrf_failure(request, reason=""):
    """A form was sent with an out-of-date security token (settings.CSRF_FAILURE_VIEW).

    The token only changes when somebody logs in, so this means the page was
    opened before a log-out/log-in in another tab. Nothing from the request is
    used. Instead of Django's bare "403 Forbidden" page, send the student back
    to the page they came from, which reloads it with a fresh token (answers
    that were autosaved are still there), and say what happened.
    """
    if request.path.startswith("/admin/"):
        # Same cause in the admin (most often "Log out" on a page opened before a
        # log-in in another tab): reload the page they were on and say so.
        back = _safe_next(request, request.META.get("HTTP_REFERER")) or ""
        if not urlsplit(back).path.startswith("/admin/"):
            back = reverse("admin:index")
        messages.error(
            request, "This page was out of date, so that wasn't done. Please try again."
        )
        return redirect(back)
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
    """Every active programme: workshops and events."""
    return list(Workshop.objects.filter(is_active=True))


def _home_is_hub(active):
    """True when "/" is the hub (events and workshops) rather than one workshop's page.

    One active workshop and nothing else keeps its page as the home page; so
    does an empty site. Anything more, or an event, gets the hub.
    """
    return len(active) > 1 or any(w.is_event for w in active)


def _still_running(workshops):
    """Those of `workshops` that are not over: their dates have not passed, or a
    published quiz is still open or yet to open. One query."""
    if not workshops:
        return []
    now = timezone.now()
    open_ids = {
        q.workshop_id
        for q in Quiz.objects.filter(workshop__in=workshops, is_published=True)
        if q.closes_at > now
    }
    return [w for w in workshops if w.pk in open_ids or w.phase != "finished"]


def _workshop_page(request, workshop, active=None):
    """Home page for one workshop or event (None when no workshop exists yet)."""
    quizzes = []
    if workshop is not None:
        quizzes = list(
            Quiz.objects.filter(workshop=workshop, is_published=True).annotate(
                n_questions=Count("questions")
            )
        )
        for q in quizzes:
            q.workshop = workshop
            q.n_questions = q.questions_each(q.n_questions)  # what one student answers
    mine = {}
    if request.user.is_authenticated and quizzes:
        mine = {
            a.quiz_id: a
            for a in Attempt.objects.filter(user=request.user, quiz__in=[q.id for q in quizzes])
        }
    entered_ids = _entered_ids(request.user, quizzes, mine.values())
    entry = {q.id: _entry_info(request.user, q, entered_ids) for q in quizzes}
    is_event = workshop is not None and workshop.is_event
    day_numbers = sorted({q.day for q in quizzes})
    # A single-day event has one group of activities: "Day 1" would say nothing.
    show_day_labels = not is_event or workshop.is_multi_day or day_numbers != [1]
    days = [
        {
            "day": day,
            "label": f"Day {day}",
            "show_label": show_day_labels,
            # Events: the calendar date of this day. Workshops keep showing the
            # date of the day's first quiz (the template reads it from the quiz).
            "date": workshop.day_date(day) if is_event else None,
            "items": [
                {"quiz": q, "attempt": mine.get(q.id), **entry[q.id]}
                for q in quizzes
                if q.day == day
            ],
        }
        for day in day_numbers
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
    # Back from logging in or signing up after a scan: that scan is the check-in.
    _finish_checkin(request, workshop)
    # After that, so a check-in finished by this very request unlocks the page.
    checkin_state = _checkin_state(request, workshop)
    locked = _locked_for(request, workshop, checkin_state)
    # "One activity per student": the first quiz this student started here closes the rest.
    chosen = None
    if workshop is not None and workshop.one_activity_per_student and mine and not request.user.is_staff:
        first = min(mine.values(), key=lambda a: (a.started_at, a.id))
        chosen = next(q for q in quizzes if q.id == first.quiz_id)
        if featured is not None and featured.id not in mine and chosen.status == "live":
            featured = chosen  # put their own quiz front and centre, not one they cannot play
    for group in days:
        for item in group["items"]:
            item["locked"] = locked
            item["played_other"] = chosen if chosen and not item["attempt"] else None
    # The panels at the top. Usually one. With "one activity per student" and no
    # choice made yet, every quiz that is equally "next" gets a panel, so the page
    # does not push the student towards the first of them.
    featured_quizzes = [featured] if featured is not None else []
    if featured is not None and chosen is None and workshop is not None and workshop.one_activity_per_student:
        if featured in live_open:
            featured_quizzes = live_open
        elif featured in upcoming and featured not in entering:
            featured_quizzes = [q for q in upcoming if _next_event(q) == _next_event(featured)]
    featured_items = [
        {
            "quiz": q,
            "attempt": mine.get(q.id),
            "entry_state": entry[q.id]["entry_state"],
            "played_other": chosen if chosen and q.id not in mine else None,
        }
        for q in featured_quizzes
    ]
    partners = []
    if is_event:
        partners = list(workshop.partner_links.select_related("partner"))
    return render(
        request,
        "quiz/home.html",
        {
            "workshop": workshop,
            # Only what is still to come: finished ones are on the Events and
            # Workshops lists, not under every other programme's page.
            "other_workshops": _still_running(
                [w for w in active if workshop is None or w.pk != workshop.pk]
            ),
            # True when "/" is the hub rather than this page.
            "multiple_workshops": _home_is_hub(active),
            "days": days,
            "featured": featured,
            # One dict per navy panel: {quiz, attempt, entry_state, played_other}.
            "featured_items": featured_items,
            "featured_attempt": mine.get(featured.id) if featured else None,
            "featured_entry_state": entry[featured.id]["entry_state"] if featured else None,
            "any_closed": any(q.status == "closed" for q in quizzes),
            # Events only: the WorkshopPartner links, each with its partner loaded.
            "partners": partners,
            # The check-in block: {"state": hidden | not_today | scan | login | ready
            # | done | staff, ...}. See _checkin_state().
            "checkin": checkin_state,
            # "Activities need check-in" and this visitor is not checked in today:
            # they can look, but quiz_start and quiz_enter will refuse. The same
            # value is on every item of days[].items as "locked".
            "locked": locked,
            "featured_locked": locked and featured is not None,
            "featured_played_other": (
                chosen if chosen and featured is not None and featured.id not in mine else None
            ),
        },
    )


# ---------- check-in ----------

CHECKIN_PASS_SECONDS = 15 * 60  # how long a scan stays good, e.g. while signing up
CHECKIN_SESSION_KEY = "checkin"
CHECKIN_EXPIRED = "That check-in code has expired. Scan the code at the stall again."
CHECKIN_SCAN_FIRST = "Scan the QR code at the Zenox stall to check in."
CHECKIN_STAFF = "Staff accounts are not counted, so nothing was recorded."


def _checkin_passes(request):
    """{slug: expiry} of the scans in this browser session that are still good."""
    passes = request.session.get(CHECKIN_SESSION_KEY)
    if not isinstance(passes, dict):
        return {}
    now = timezone.now().timestamp()
    return {
        slug: expiry
        for slug, expiry in passes.items()
        if isinstance(expiry, (int, float)) and expiry > now
    }


def _has_checkin_pass(request, workshop):
    return workshop.slug in _checkin_passes(request)


def _set_checkin_pass(request, workshop, granted):
    passes = _checkin_passes(request)  # drops the ones that ran out
    if granted:
        passes[workshop.slug] = int(timezone.now().timestamp()) + CHECKIN_PASS_SECONDS
    else:
        passes.pop(workshop.slug, None)
    if passes:
        request.session[CHECKIN_SESSION_KEY] = passes
    elif CHECKIN_SESSION_KEY in request.session:
        del request.session[CHECKIN_SESSION_KEY]


def _checkin_state(request, workshop):
    """What the check-in block on a programme page shows to this visitor.

    hidden     check-in is off, the programme is hidden or over, or there is none
    not_today  it has not started: carries `opens_on`, the first day
    staff      a staff account: never counted, so there is nothing to press
    done       already recorded today (by a check-in, a quiz or an organiser): `at`
    scan       a QR code is needed and has not been scanned (scanning checks in)
    login      logged out, and either scanned the code or no code is needed:
               logging in or signing up finishes it
    ready      "open" mode only: may press "Check in"

    Counted per day: yesterday's check-in says nothing about today.
    """
    hidden = {"state": "hidden"}
    if workshop is None or not workshop.is_active or workshop.checkin_mode == Workshop.CHECKIN_OFF:
        return hidden
    today = timezone.localdate()
    if today > workshop.last_day:
        return hidden
    if today < workshop.starts_on:
        return {"state": "not_today", "opens_on": workshop.starts_on}
    user = request.user
    if user.is_authenticated:
        if user.is_staff:
            return {"state": "staff"}
        row = Attendance.objects.filter(user=user, workshop=workshop, day=today).first()
        if row is not None:
            return {"state": "done", "at": row.created_at}
    if workshop.checkin_needs_code:
        # A logged-in student with a pass was checked in by _finish_checkin already.
        waiting = not user.is_authenticated and _has_checkin_pass(request, workshop)
        return {"state": "login" if waiting else "scan"}
    return {"state": "ready" if user.is_authenticated else "login"}


def _locked_for(request, workshop, checkin_state=None):
    """Workshop.is_locked_for() for this visitor; False when there is no workshop.

    `checkin_state` is _checkin_state()'s answer when the caller has it: it
    already says whether the student is recorded today, which saves the query.
    """
    if workshop is None:
        return False
    attended = None
    state = (checkin_state or {}).get("state")
    if state == "done":
        attended = True
    elif state in ("scan", "login", "ready"):
        attended = False
    return workshop.is_locked_for(request.user, attended)


def _checkin_refusal(request, quiz):
    """The check-in lock on starting and entering: None, or the redirect that refuses.

    With "Activities need check-in" a student needs today's check-in before they
    can enter or start a quiz of that programme. This is an extra refusal only:
    whoever passes still has to pass the entry rules. An attempt that already
    exists is never locked out (take, autosave, submit and review do not ask).
    """
    workshop = quiz.workshop
    if not workshop.is_locked_for(request.user):
        return None
    messages.error(request, CHECKIN_REQUIRED)
    return redirect(workshop.get_absolute_url())


def _record_checkin(request, workshop):
    """Record today's check-in for the logged-in student and say so. Uses up the pass."""
    today = timezone.localdate()
    already = Attendance.objects.filter(user=request.user, workshop=workshop, day=today).exists()
    if not already:
        mark_attended(request.user, workshop, Attendance.CHECKIN, today)
    _set_checkin_pass(request, workshop, False)
    if already:
        messages.info(request, "You're already checked in.")
    else:
        messages.success(request, "You're checked in.")


def _finish_checkin(request, workshop):
    """A student who scanned before logging in is checked in when they come back.

    Called by the programme page: logging in or signing up returns there (?next=),
    and the scan's pass is still in the session. Does nothing for anyone else.
    """
    user = request.user
    if (
        workshop is None
        or not user.is_authenticated
        or user.is_staff
        or not workshop.checkin_needs_code
        or not _has_checkin_pass(request, workshop)
        or not workshop.checkin_open_today
    ):
        return
    _record_checkin(request, workshop)


def _finish_pending_checkins(request):
    """Right after logging in or signing up: finish any check-in the visitor
    scanned for beforehand, whichever link they used to get to the form (the
    navbar's Log in does not lead back to the event page)."""
    try:
        slugs = list(request.session.get(CHECKIN_SESSION_KEY) or {})
        for workshop in Workshop.objects.filter(slug__in=slugs, is_active=True):
            _finish_checkin(request, workshop)
    except Exception:  # noqa: BLE001 - never let attendance block a login
        pass


def checkin(request, slug):
    """The address in the QR code (GET, ?c=<code>) and the "Check in" button (POST).

    Scanning is the check-in. A logged-in student who opens the address with a
    code that is good right now is recorded there and then. This is a GET that
    stores something, on purpose: the code is the permission, the result is the
    same however often it is repeated, and it only ever helps the person whose
    session it is. Link previews and prefetchers carry no login, so they record
    nothing.

    A visitor who is not logged in gets a pass in the session instead, good for
    CHECKIN_PASS_SECONDS. It survives logging in or signing up, and the programme
    page finishes the check-in when they come back (_finish_checkin). Either way
    the visitor lands on the programme page with the code gone from the address.
    """
    workshop = _visible_workshop(request, slug)
    page = workshop.get_absolute_url()
    if request.method == "POST":
        return _checkin_post(request, workshop, page)
    if not workshop.checkin_open_today:
        if workshop.checkin_mode != Workshop.CHECKIN_OFF and workshop.is_active:
            if timezone.localdate() < workshop.starts_on:
                first = workshop.starts_on
                messages.info(request, f"Check-in opens on {first:%a} {first.day} {first:%b}.")
            else:
                messages.info(request, "Check-in for this event is over.")
        else:
            messages.info(request, "Check-in is not open here.")
        return redirect(page)
    if not workshop.checkin_needs_code:
        return redirect(page)  # open mode: the page has the button
    code = request.GET.get("c")
    if code is None:
        return redirect(page)  # the bare address: the page says to scan the code
    if not workshop.code_is_valid(code):
        messages.error(request, CHECKIN_EXPIRED)
        return redirect(page)
    user = request.user
    if not user.is_authenticated:
        _set_checkin_pass(request, workshop, True)
    elif user.is_staff:
        messages.info(request, CHECKIN_STAFF)
    else:
        _record_checkin(request, workshop)
    return redirect(page)


def _checkin_post(request, workshop, page):
    user = request.user
    if not user.is_authenticated:
        return redirect_to_login(page)
    if not workshop.checkin_open_today:
        messages.error(request, "Check-in is not open right now.")
        return redirect(page)
    if user.is_staff:
        messages.info(request, CHECKIN_STAFF)
        return redirect(page)
    today = timezone.localdate()
    attended = Attendance.objects.filter(user=user, workshop=workshop, day=today).exists()
    if not attended and workshop.checkin_needs_code and not _has_checkin_pass(request, workshop):
        messages.error(request, CHECKIN_SCAN_FIRST)
        return redirect(page)
    _record_checkin(request, workshop)
    return redirect(page)


_STATUS_ORDER = {"live": 0, "entry": 1, "upcoming": 2, "finished": 3, "empty": 4}
_PHASE_ORDER = {"today": 0, "upcoming": 1, "finished": 2}


def _event_order(card):
    """Events: on today first, then upcoming soonest first, then finished most recent first."""
    workshop = card["workshop"]
    phase = workshop.phase
    day = workshop.starts_on.toordinal()
    if phase == "finished":
        return (_PHASE_ORDER[phase], -workshop.last_day.toordinal(), -day, -workshop.pk)
    return (_PHASE_ORDER[phase], day, workshop.pk)


def _workshops_context(request, active):
    """Context of the hub: every active workshop and event, and what is open now.

    `workshops` are the workshops only and `events` the events, as dicts of
    {workshop, status, n_quizzes, next_quiz}; `featured_programme` is the dict of
    the one marked "featured" in the admin, or None.
    A fixed number of queries however many programmes and quizzes there are.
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

    featured = [c for c in cards if c["workshop"].is_featured]
    events = sorted((c for c in cards if c["workshop"].is_event), key=_event_order)
    cards = sorted((c for c in cards if not c["workshop"].is_event), key=order)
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
    # "Activities need check-in": which of these quizzes this visitor cannot start
    # or enter yet. One query for all of them, and none when nothing needs it.
    user = request.user
    gated = {
        q.workshop_id
        for q in live_quizzes + entry_quizzes
        if q.workshop.activities_need_checkin
    }
    attended = set()
    if gated and user.is_authenticated and not user.is_staff:
        attended = attended_today_ids(user, gated)

    def locked(quiz):
        return quiz.workshop.is_locked_for(user, quiz.workshop_id in attended)

    # "One activity per student": the quiz this student already chose in each such
    # programme. One query, and none when no programme here has the setting.
    chosen = {}
    single = {
        q.workshop_id for q in live_quizzes + entry_quizzes if q.workshop.one_activity_per_student
    }
    if single and user.is_authenticated and not user.is_staff:
        for a in (
            Attempt.objects.filter(
                user=user, quiz__workshop_id__in=single, quiz__is_published=True
            )
            .select_related("quiz")
            .order_by("-started_at", "-id")
        ):
            chosen[a.quiz.workshop_id] = a.quiz  # ends on the first one started

    def played_other(quiz):
        other = chosen.get(quiz.workshop_id)
        return other if other is not None and other.id != quiz.id and quiz.id not in mine else None

    items = []
    for quiz in live_quizzes:
        attempt = mine.get(quiz.id)
        if attempt:
            attempt.quiz, attempt.user = quiz, request.user
        items.append(
            {
                "quiz": quiz,
                "attempt": attempt,
                "locked": locked(quiz),
                "played_other": played_other(quiz),
                **_entry_info(request.user, quiz, entered_ids),
            }
        )
    return {
        "workshops": cards,
        "events": events,
        "featured_programme": (
            {k: featured[0][k] for k in ("workshop", "status", "next_quiz")} if featured else None
        ),
        "live_quizzes": items,
        "entry_quizzes": [
            {
                "quiz": quiz,
                "locked": locked(quiz),
                "played_other": played_other(quiz),
                **_entry_info(request.user, quiz, entered_ids),
            }
            for quiz in entry_quizzes
        ],
    }


def home(request):
    """One active workshop: its page. Several, or any event: the hub."""
    active = _active_workshops()
    if _home_is_hub(active):
        return render(request, "quiz/workshops.html", _workshops_context(request, active))
    return _workshop_page(request, active[0] if active else None, active)


def events(request):
    """Every active event: on today, then coming up, then finished."""
    active = [w for w in _active_workshops() if w.is_event]
    context = _workshops_context(request, active)
    return render(request, "quiz/events.html", {"events": context["events"]})


def workshops(request):
    """Every active workshop (events have their own list)."""
    active = [w for w in _active_workshops() if not w.is_event]
    context = _workshops_context(request, active)
    return render(request, "quiz/workshop_list.html", {"workshops": context["workshops"]})


def workshop_detail(request, slug):
    workshop = _visible_workshop(request, slug)
    if workshop.is_event:
        return redirect("event_detail", slug=workshop.slug)
    return _workshop_page(request, workshop)


def event_detail(request, slug):
    workshop = _visible_workshop(request, slug)
    if not workshop.is_event:
        return redirect("workshop_detail", slug=workshop.slug)
    return _workshop_page(request, workshop)


def quiz_detail(request, pk):
    quiz = _visible_quiz(request, pk)
    quiz.finalize_expired()
    attempt = _my_attempt(request, quiz)
    entered_ids = _entered_ids(request.user, [quiz], [attempt] if attempt else [])
    checkin_state = _checkin_state(request, quiz.workshop)
    return render(
        request,
        "quiz/quiz_detail.html",
        {
            "quiz": quiz,
            "attempt": attempt,
            **_entry_info(request.user, quiz, entered_ids),
            "n_entered": _n_entered(quiz),
            "n_questions": quiz.questions_each(quiz.questions.count()),
            "top": _ranked(quiz, limit=5),
            # The same two as on the programme page: whether starting and entering
            # are locked for this visitor, and how they can check in.
            "locked": _locked_for(request, quiz.workshop, checkin_state),
            "checkin": checkin_state,
            # "One activity per student": the quiz this student chose instead of this one.
            "played_other": None if attempt else _played_other(request.user, quiz),
        },
    )


@login_required
def quiz_enter(request, pk):
    """Enter a quiz during its entry window. Entering is what lets a student start it later."""
    quiz = _visible_quiz(request, pk)
    if request.method == "POST" and quiz.requires_entry:
        refusal = _checkin_refusal(request, quiz) or _one_quiz_refusal(request, quiz)
        if refusal is not None:
            return refusal
        status = quiz.entry_status
        if status == "open":
            _enter(request.user, quiz)
        elif not QuizEntry.objects.filter(user=request.user, quiz=quiz).exists():
            messages.error(request, ENTRY_NOT_OPEN if status == "upcoming" else ENTRY_OVER)
    return redirect("quiz_detail", pk=pk)


def _played_other(user, quiz):
    """With "One activity per student": the other quiz of this programme the student has
    already started, or None. Staff are exempt; an attempt that exists is never asked."""
    if not quiz.workshop.one_activity_per_student or not user.is_authenticated or user.is_staff:
        return None
    # Published quizzes only: a rehearsal quiz taken back to draft does not use up
    # the student's one quiz, and its title is never shown.
    other = (
        Attempt.objects.filter(
            user=user, quiz__workshop_id=quiz.workshop_id, quiz__is_published=True
        )
        .exclude(quiz=quiz)
        .select_related("quiz")
        .order_by("started_at", "id")
        .first()
    )
    return other.quiz if other else None


def _one_quiz_refusal(request, quiz):
    other = _played_other(request.user, quiz)
    if other is None:
        return None
    messages.error(request, ONE_ACTIVITY.format(title=other.title))
    return redirect("quiz_detail", pk=quiz.pk)


def _start_refusal(request, quiz):
    """The gate for starting: None, or a redirect after leaving a message.

    The only way to get an Attempt is quiz_start, so this is the one gate:
    take, autosave and submit all need an attempt that already exists.
    First the check-in lock, then the entry rules; passing the first never
    lets anyone past the second.
    """
    if Attempt.objects.filter(user=request.user, quiz=quiz).exists():
        return None  # already started: never locked out, by check-in or by entry
    refusal = _checkin_refusal(request, quiz) or _one_quiz_refusal(request, quiz)
    if refusal is not None:
        return refusal
    if _may_start(request, quiz):
        return None
    return redirect("quiz_detail", pk=quiz.pk)


def _may_start(request, quiz):
    """Entry check for starting: True, or False after leaving a message."""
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
    refusal = _start_refusal(request, quiz)
    if refusal is not None:
        return refusal
    created = False
    try:
        with transaction.atomic():
            if quiz.workshop.one_activity_per_student and not request.user.is_staff:
                # Two Start presses on two quizzes at the same moment: they queue on
                # the student's own row, and the second one sees the first's attempt.
                User.objects.select_for_update().get(pk=request.user.pk)
                if not Attempt.objects.filter(user=request.user, quiz=quiz).exists():
                    refusal = _one_quiz_refusal(request, quiz)
                    if refusal is not None:
                        return refusal
            # The student's question set is drawn here, once, and never again.
            _, created = Attempt.objects.get_or_create(
                user=request.user, quiz=quiz,
                defaults={
                    "question_ids": quiz.draw_question_ids(),
                    "choices_shuffled": quiz.shuffle,
                },
            )
    except IntegrityError:
        pass  # double-click: the attempt already exists
    if created:
        _took_part(request.user, quiz)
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
        {"q": q, "choices": attempt.choices_of(q), "picked": picked.get(q.id)}
        for q in attempt.questions()
    ]
    n_answered = sum(1 for item in questions if item["picked"])
    return render(
        request,
        "quiz/take.html",
        {"quiz": quiz, "attempt": attempt, "questions": questions, "n_answered": n_answered},
    )


def _store_answer(attempt, question_id, choice_id):
    if not (0 < question_id < 2**31 and 0 < choice_id < 2**31):
        return False
    if not attempt.may_answer(question_id):
        return False  # not one of this student's questions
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
        # A student with their own set reviews that set, in the order they had it;
        # everyone else (staff, visitors after the close) sees the whole quiz.
        own = attempt is not None and attempt.has_own_questions
        for q in attempt.questions() if own else quiz.questions.prefetch_related("choices"):
            choices = attempt.choices_of(q) if own else list(q.choices.all())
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
            "multiple_workshops": _home_is_hub(active),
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
