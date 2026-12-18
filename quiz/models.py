from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.utils import timezone


def _ms(dt):
    return int(dt.timestamp() * 1000)


def display_tenths(ms):
    """A time in tenths of a second, rounded the way students see it.

    The one place that rounding lives: the `duration` template filter prints this
    number and the leaderboards compare it, so two students who are shown the
    same time always share a rank. Halves round up (1250 ms -> 12.5s -> "1.3s").
    """
    return (int(ms) + 50) // 100


def assign_ranks(rows, key, set_rank):
    """Competition ranking (1, 1, 3) over rows that are already in board order.

    key(row) is what makes two rows equal, (score, display_tenths(time));
    rows with the same key share a rank and the next rank skips.
    set_rank(row, rank, tied) stores the result on the row.
    """
    keys = [key(row) for row in rows]
    rank = 0
    for i, row in enumerate(rows):
        if i == 0 or keys[i] != keys[i - 1]:
            rank = i + 1
        tied = (i > 0 and keys[i - 1] == keys[i]) or (
            i + 1 < len(keys) and keys[i + 1] == keys[i]
        )
        set_rank(row, rank, tied)
    return rows


def leaderboard_cache_key(quiz_id):
    """Cache key of one quiz's ranked leaderboard rows (see views._ranked)."""
    return f"leaderboard:quiz:{quiz_id}"


def in_progress_cache_key(quiz_id):
    return f"leaderboard:quiz:{quiz_id}:in_progress"


def entered_cache_key(quiz_id):
    return f"leaderboard:quiz:{quiz_id}:entered"


def standings_cache_key(workshop_id):
    """Cache key of one workshop's overall standings rows (see views._standings)."""
    return f"leaderboard:workshop:{workshop_id}"


def clear_leaderboard_cache(quiz):
    """Drop the cached leaderboard rows a quiz feeds, after a score changes.

    The cache is per process, so other gunicorn workers catch up when their own
    copy expires (settings.LEADERBOARD_CACHE_SECONDS, a couple of seconds).
    """
    cache.delete_many(
        [
            leaderboard_cache_key(quiz.pk),
            in_progress_cache_key(quiz.pk),
            entered_cache_key(quiz.pk),
            standings_cache_key(quiz.workshop_id),
        ]
    )


class Workshop(models.Model):
    """A run of sessions with its own quizzes and standings. Student accounts are global."""

    name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=80, unique=True)
    description = models.TextField(blank=True)
    starts_on = models.DateField(default=timezone.localdate)
    is_active = models.BooleanField(
        default=True, help_text="Inactive workshops are hidden from students."
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-starts_on", "-id"]

    def __str__(self):
        return self.name

    @classmethod
    def current(cls):
        """The workshop to show by default.

        The active workshop with a quiz live right now, else the one whose next quiz
        opens soonest, else the most recent active one by start date. None if there
        are no active workshops.
        """
        now = timezone.now()
        quizzes = list(
            Quiz.objects.filter(is_published=True, workshop__is_active=True).select_related(
                "workshop"
            )
        )
        live = [q for q in quizzes if q.opens_at <= now < q.closes_at]
        if live:
            return max(live, key=lambda q: (q.opens_at, q.id)).workshop
        upcoming = [q for q in quizzes if q.opens_at > now]
        if upcoming:
            return min(upcoming, key=lambda q: (q.opens_at, q.id)).workshop
        return cls.objects.filter(is_active=True).first()


class Quiz(models.Model):
    workshop = models.ForeignKey(Workshop, related_name="quizzes", on_delete=models.CASCADE)
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    day = models.PositiveSmallIntegerField(
        "day / session number", default=1, validators=[MinValueValidator(1)]
    )
    opens_at = models.DateTimeField(
        help_text="When the quiz goes live for students (Nepal time)."
    )
    open_minutes = models.PositiveIntegerField(
        "open for (minutes)",
        default=15,
        help_text="How long the quiz stays open after it goes live. It closes automatically after this.",
    )
    time_limit_minutes = models.PositiveIntegerField(
        "time limit per student (minutes)",
        default=10,
        help_text="Each student's timer, counted from when they press Start. "
        "It is cut short if the quiz closes first.",
    )
    is_published = models.BooleanField(
        default=False, help_text="Unpublished quizzes are hidden from students."
    )
    # Entry window: who is in the room at the start of the session. A student has
    # to enter during it to be allowed to start the quiz later. Optional.
    entry_opens_at = models.DateTimeField(
        "entry opens at",
        null=True,
        blank=True,
        help_text="When students can start entering this quiz, usually the start of the "
        "session (Nepal time). Leave empty to let anyone start the quiz while it is open.",
    )
    entry_minutes = models.PositiveIntegerField(
        "entry open for (minutes)",
        default=15,
        help_text="How long entry stays open. After that, students who have not entered "
        "cannot take this quiz. Only used when an entry time is set.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["day", "opens_at"]
        verbose_name_plural = "quizzes"

    def __str__(self):
        return f"{self.workshop.name} · Day {self.day} · {self.title}"

    def clean(self):
        super().clean()
        if self.entry_opens_at is None:
            return
        errors = {}
        if self.entry_minutes is not None and self.entry_minutes < 1:
            errors["entry_minutes"] = "Entry has to stay open for at least 1 minute."
        if (
            self.opens_at is not None
            and self.open_minutes is not None
            and self.entry_opens_at >= self.closes_at
        ):
            errors["entry_opens_at"] = (
                "Entry would open after the quiz has closed, so nobody could take it. "
                "Set it before the quiz closes."
            )
        if errors:
            raise ValidationError(errors)

    @property
    def closes_at(self):
        return self.opens_at + timedelta(minutes=self.open_minutes)

    # ---- entry window ----
    @property
    def requires_entry(self):
        return self.entry_opens_at is not None

    @property
    def entry_closes_at(self):
        """When entry ends: after entry_minutes, or when the quiz itself closes if
        that comes first. None when the quiz has no entry requirement."""
        if self.entry_opens_at is None:
            return None
        return min(self.entry_opens_at + timedelta(minutes=self.entry_minutes), self.closes_at)

    @property
    def entry_status(self):
        """One of: none, upcoming, open, closed. Independent of the quiz status:
        entry may close before the quiz opens, or still be open when it does."""
        if self.entry_opens_at is None:
            return "none"
        now = timezone.now()
        if now < self.entry_opens_at:
            return "upcoming"
        if now < self.entry_closes_at:
            return "open"
        return "closed"

    @property
    def entry_opens_ms(self):
        return _ms(self.entry_opens_at) if self.entry_opens_at else None

    @property
    def entry_closes_ms(self):
        return _ms(self.entry_closes_at) if self.entry_opens_at else None

    def entry_state_for(self, user, entered):
        """What the entry window means for one person. The one place this is decided.

        not_required   no entry window on this quiz, or a staff account (exempt)
        entered        they entered in time (or already have an attempt)
        entry_upcoming entry has not opened yet
        can_enter      entry is open and they have not entered (anonymous included)
        missed         entry is over and they did not enter
        """
        if not self.requires_entry or getattr(user, "is_staff", False):
            return "not_required"
        if entered:
            return "entered"
        return {"upcoming": "entry_upcoming", "open": "can_enter", "closed": "missed"}[
            self.entry_status
        ]

    @property
    def status(self):
        """One of: draft, upcoming, live, closed."""
        if not self.is_published:
            return "draft"
        now = timezone.now()
        if now < self.opens_at:
            return "upcoming"
        if now < self.closes_at:
            return "live"
        return "closed"

    @property
    def is_live(self):
        return self.status == "live"

    @property
    def is_closed(self):
        return self.status == "closed"

    @property
    def opens_ms(self):
        return _ms(self.opens_at)

    @property
    def closes_ms(self):
        return _ms(self.closes_at)

    @property
    def max_score(self):
        return self.questions.aggregate(t=models.Sum("points"))["t"] or 0

    def finalize_expired(self, grace=True):
        """Auto-submit attempts whose timer ran out without a submit (closed tab etc.).

        By default an attempt is left alone until the submit grace window has also
        passed, so somebody else loading a leaderboard can't lock a student out while
        their own auto-submit is still in flight. grace=False finalizes everything
        past its deadline right now (done before the answer key is shown to anyone).
        """
        slack = timedelta(seconds=settings.SUBMIT_GRACE_SECONDS if grace else 0)
        now = timezone.now()
        # This runs on every detail/leaderboard/review request, so let the database
        # do the "has the timer run out" test: normally one indexed query, no rows.
        unsubmitted = self.attempts.filter(submitted_at__isnull=True)
        if now < self.closes_at + slack:
            unsubmitted = unsubmitted.filter(
                started_at__lt=now - slack - timedelta(minutes=self.time_limit_minutes)
            )
        for attempt in unsubmitted:
            attempt.quiz = self
            if now >= attempt.deadline + slack:
                attempt.finalize()

    def regrade(self):
        for attempt in self.attempts.filter(submitted_at__isnull=False):
            attempt.grade()
            attempt.save(update_fields=["score", "max_score"])
        clear_leaderboard_cache(self)


class Question(models.Model):
    quiz = models.ForeignKey(Quiz, related_name="questions", on_delete=models.CASCADE)
    text = models.TextField()
    explanation = models.TextField(
        blank=True, help_text="Shown with the correct answer once the quiz closes."
    )
    points = models.PositiveIntegerField(default=1)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.text[:80]


class Choice(models.Model):
    question = models.ForeignKey(Question, related_name="choices", on_delete=models.CASCADE)
    text = models.CharField(max_length=500)
    is_correct = models.BooleanField(default=False)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.text[:80]


class Attempt(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="attempts", on_delete=models.CASCADE
    )
    quiz = models.ForeignKey(Quiz, related_name="attempts", on_delete=models.CASCADE)
    started_at = models.DateTimeField(default=timezone.now)
    submitted_at = models.DateTimeField(null=True, blank=True)
    duration_ms = models.PositiveIntegerField(default=0)
    score = models.PositiveIntegerField(default=0)
    max_score = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "quiz"], name="one_attempt_per_student")
        ]
        ordering = ["-score", "duration_ms", "submitted_at"]

    # Filled in by views.ranked_attempts() on leaderboard rows.
    rank = None
    tied = False

    def __str__(self):
        return f"{self.user} · {self.quiz}"

    @property
    def deadline(self):
        """The student's own timer, capped by the quiz closing time."""
        return min(
            self.started_at + timedelta(minutes=self.quiz.time_limit_minutes),
            self.quiz.closes_at,
        )

    @property
    def deadline_ms(self):
        return _ms(self.deadline)

    @property
    def is_submitted(self):
        return self.submitted_at is not None

    def grade(self):
        self.max_score = self.quiz.max_score
        self.score = (
            self.answers.filter(choice__is_correct=True).aggregate(
                t=models.Sum("question__points")
            )["t"]
            or 0
        )

    def finalize(self):
        """Grade and lock the attempt. Time is never counted past the deadline."""
        if self.is_submitted:
            return
        # Lock the row and re-check, so two requests racing to finalize the same
        # attempt (double submit, or a submit racing the auto-finalize) can't both
        # write: the first one wins and its time and score stand.
        with transaction.atomic():
            fresh = Attempt.objects.select_for_update().get(pk=self.pk)
            fresh.quiz = self.quiz
            if fresh.submitted_at is None:
                fresh.submitted_at = min(timezone.now(), fresh.deadline)
                fresh.duration_ms = max(
                    0, int((fresh.submitted_at - fresh.started_at).total_seconds() * 1000)
                )
                fresh.grade()
                fresh.save(update_fields=["submitted_at", "duration_ms", "score", "max_score"])
                # Now, and again once the row is visible to other requests.
                clear_leaderboard_cache(self.quiz)
                transaction.on_commit(lambda: clear_leaderboard_cache(self.quiz))
        self.submitted_at = fresh.submitted_at
        self.duration_ms = fresh.duration_ms
        self.score = fresh.score
        self.max_score = fresh.max_score


class QuizEntry(models.Model):
    """A student entered a quiz during its entry window, so they may start it."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="quiz_entries", on_delete=models.CASCADE
    )
    quiz = models.ForeignKey(Quiz, related_name="entries", on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "quiz"], name="one_entry_per_student")
        ]
        ordering = ["created_at", "id"]
        verbose_name_plural = "quiz entries"

    def __str__(self):
        return f"{self.user} entered {self.quiz}"


def entry_counts(quizzes):
    """{quiz id: number of students who entered} for quizzes or quiz ids, in one query.

    Staff accounts are not counted. Quizzes nobody entered are present with 0.
    """
    ids = [getattr(q, "pk", q) for q in quizzes]
    counts = dict.fromkeys(ids, 0)
    rows = (
        QuizEntry.objects.filter(quiz__in=ids, user__is_staff=False)
        .order_by()
        .values_list("quiz_id")
        .annotate(n=models.Count("id"))
    )
    counts.update(dict(rows))
    return counts


class Answer(models.Model):
    attempt = models.ForeignKey(Attempt, related_name="answers", on_delete=models.CASCADE)
    question = models.ForeignKey(Question, on_delete=models.CASCADE)
    choice = models.ForeignKey(Choice, on_delete=models.CASCADE)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["attempt", "question"], name="one_answer_per_question"
            )
        ]


# ---------- keeping scores in step with the questions ----------
#
# A submitted attempt stores its score and max score. If an organiser then edits
# the quiz (deletes or adds a question, changes points, fixes which choice is
# correct), those stored numbers would describe a different quiz from the one
# later students are graded on, and the leaderboard would compare the two.
# So any such edit regrades the quiz's submitted attempts, once, when the edit
# commits. In-progress attempts need nothing: they are graded when they finish.

_pending_regrades = set()


def _regrade_after_commit(quiz_id):
    if quiz_id is None:
        return
    key = (transaction.get_connection().alias, quiz_id)
    _pending_regrades.add(key)

    def run():
        # Several edits in one transaction (an admin page with inlines) regrade once.
        if key not in _pending_regrades:
            return
        _pending_regrades.discard(key)
        quiz = Quiz.objects.filter(pk=quiz_id).first()
        if quiz is not None:  # gone when the whole quiz was deleted
            quiz.regrade()

    transaction.on_commit(run)


def _question_changed(sender, instance, raw=False, **kwargs):
    if not raw:
        _regrade_after_commit(instance.quiz_id)


def _choice_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    question = instance._state.fields_cache.get("question")
    if question is not None:
        quiz_id = question.quiz_id
    else:
        quiz_id = (
            Question.objects.filter(pk=instance.question_id)
            .values_list("quiz_id", flat=True)
            .first()
        )
    _regrade_after_commit(quiz_id)


models.signals.post_save.connect(_question_changed, sender=Question)
models.signals.post_delete.connect(_question_changed, sender=Question)
models.signals.post_save.connect(_choice_changed, sender=Choice)
models.signals.post_delete.connect(_choice_changed, sender=Choice)
