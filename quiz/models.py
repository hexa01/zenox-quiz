import base64
import hashlib
import hmac
import random
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, MinValueValidator
from django.db import IntegrityError, models, transaction
from django.urls import NoReverseMatch, reverse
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


# ---------- uploaded pictures (covers and partner logos) ----------
#
# Plain FileFields: Pillow is not a dependency. Raster formats only; an SVG can
# carry script and would run when the file is opened directly.

IMAGE_EXTENSIONS = ["png", "jpg", "jpeg", "webp"]
IMAGE_MAX_BYTES = 2 * 1024 * 1024
validate_image_extension = FileExtensionValidator(
    IMAGE_EXTENSIONS, message="Upload a PNG, JPG or WebP picture."
)


def _looks_like_image(head):
    return (
        head.startswith(b"\x89PNG\r\n\x1a\n")
        or head.startswith(b"\xff\xd8\xff")
        or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
    )


def validate_image_upload(value):
    """A newly uploaded picture: at most 2 MB, and really a PNG, JPG or WebP.

    A file that is already stored is left alone, so saving a record never fails
    (or touches the disk) because of a picture uploaded earlier.
    """
    if getattr(value, "_committed", True):
        return
    if value.size > IMAGE_MAX_BYTES:
        raise ValidationError("This picture is too large. The limit is 2 MB.")
    upload = value.file
    position = upload.tell()
    upload.seek(0)
    head = upload.read(12)
    upload.seek(position)
    if not _looks_like_image(head):
        raise ValidationError("This file is not a PNG, JPG or WebP picture.")


IMAGE_VALIDATORS = [validate_image_extension, validate_image_upload]


# ---------- check-in codes ----------
#
# A changing code ("rotating" mode) is shown for settings.CHECKIN_ROTATE_SECONDS
# and is still accepted for CHECKIN_CODE_TOLERANCE more windows, so a student who
# scans just before the screen changes is not turned away: with the defaults a
# code works for 60 to 120 seconds.

CHECKIN_CODE_TOLERANCE = 1
CHECKIN_STATIC_CODE_LENGTH = 16
CHECKIN_ROTATING_CODE_LENGTH = 10


def checkin_window_seconds():
    """How long one changing code is shown (settings.CHECKIN_ROTATE_SECONDS, at least 10)."""
    return max(10, int(settings.CHECKIN_ROTATE_SECONDS))


def new_checkin_secret():
    return secrets.token_urlsafe(24)


class Workshop(models.Model):
    """A programme with its own quizzes and standings: a workshop or an event.

    An event is a workshop with kind="event": it adds a venue, a cover picture,
    partners and a text about the partnership, and has its own pages under
    /events/. Everything else (quizzes, entry, attempts, leaderboards) is shared.
    Student accounts are global.
    """

    WORKSHOP = "workshop"
    EVENT = "event"
    KINDS = [(WORKSHOP, "Workshop"), (EVENT, "Event")]

    CHECKIN_OFF = "off"
    CHECKIN_OPEN = "open"
    CHECKIN_QR = "qr"
    CHECKIN_ROTATING = "rotating"
    CHECKIN_MODES = [
        (CHECKIN_OFF, "Off"),
        (CHECKIN_OPEN, "Open: any logged-in student on the day"),
        (CHECKIN_QR, "Printed QR code"),
        (CHECKIN_ROTATING, "Changing QR code on a screen"),
    ]

    name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=80, unique=True)
    kind = models.CharField(max_length=10, choices=KINDS, default=WORKSHOP)
    description = models.TextField(blank=True)
    starts_on = models.DateField(default=timezone.localdate)
    ends_on = models.DateField(
        null=True, blank=True, help_text="The last day. Leave empty when it is a single day."
    )
    venue = models.CharField(max_length=200, blank=True)
    website = models.URLField(blank=True, help_text="The official site of the event.")
    cover = models.FileField(
        upload_to="covers/",
        blank=True,
        validators=IMAGE_VALIDATORS,
        help_text="Picture for the event card and the top of the event page. "
        "PNG, JPG or WebP, at most 2 MB. A wide picture (16:9) fits best.",
    )
    partnership = models.TextField(
        blank=True, help_text="Shown on the event page under “About our partnership”."
    )
    is_active = models.BooleanField(
        default=True, help_text="Inactive workshops are hidden from students."
    )
    is_featured = models.BooleanField(
        default=False,
        help_text="Show this at the top of the home page. Only one can be featured.",
    )
    checkin_mode = models.CharField(
        "check-in", max_length=10, choices=CHECKIN_MODES, default=CHECKIN_OFF
    )
    # What the check-in codes are made from. Never shown to students, never exported.
    checkin_secret = models.CharField(max_length=43, blank=True, default="", editable=False)
    activities_need_checkin = models.BooleanField(
        "Activities need check-in",
        default=False,
        help_text="Students must check in today before they can start a quiz in this "
        "event. Everyone can still see the page and the leaderboard.",
    )
    one_activity_per_student = models.BooleanField(
        "One activity per student",
        default=False,
        help_text="A student who has started one activity here (a quiz, for now) cannot start another one. "
        "Use it when each activity has its own prize and a student has to choose one.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-starts_on", "-id"]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.ends_on and self.starts_on and self.ends_on < self.starts_on:
            raise ValidationError({"ends_on": "The last day cannot be before the first day."})
        if self.activities_need_checkin and self.checkin_mode not in (
            self.CHECKIN_OPEN, self.CHECKIN_QR, self.CHECKIN_ROTATING
        ):
            # Nobody could check in, so nobody could ever start a quiz.
            raise ValidationError({"activities_need_checkin": "Choose a check-in mode first."})

    def save(self, *args, **kwargs):
        """Featuring one programme takes the others off the home page."""
        if not self.checkin_secret:
            self.checkin_secret = new_checkin_secret()
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = {*kwargs["update_fields"], "checkin_secret"}
        with transaction.atomic():
            super().save(*args, **kwargs)
            if self.is_featured:
                Workshop.objects.filter(is_featured=True).exclude(pk=self.pk).update(
                    is_featured=False
                )

    @property
    def is_event(self):
        return self.kind == self.EVENT

    @property
    def last_day(self):
        """The last day: ends_on, or the first day when no (later) end is set."""
        if self.ends_on and self.ends_on > self.starts_on:
            return self.ends_on
        return self.starts_on

    @property
    def is_multi_day(self):
        return self.last_day > self.starts_on

    @property
    def date_label(self):
        """"Sat 26 Dec 2026", or "26 to 28 Dec 2026" for several days."""
        first, last = self.starts_on, self.last_day
        if first == last:
            return f"{first:%a} {first.day} {first:%b %Y}"
        if (first.year, first.month) == (last.year, last.month):
            return f"{first.day} to {last.day} {last:%b %Y}"
        if first.year == last.year:
            return f"{first.day} {first:%b} to {last.day} {last:%b %Y}"
        return f"{first.day} {first:%b %Y} to {last.day} {last:%b %Y}"

    @property
    def phase(self):
        """upcoming, today or finished, by the calendar (Nepal time)."""
        today = timezone.localdate()
        if today < self.starts_on:
            return "upcoming"
        if today > self.last_day:
            return "finished"
        return "today"

    def day_date(self, day):
        """The calendar date of "Day N"."""
        return self.starts_on + timedelta(days=day - 1)

    # ---- check-in ----
    @property
    def checkin_needs_code(self):
        """True when a student has to scan a QR code before they can check in."""
        return self.checkin_mode in (self.CHECKIN_QR, self.CHECKIN_ROTATING)

    @property
    def checkin_open_today(self):
        """Students can check in right now: it is switched on, and today is one of the days."""
        return (
            self.is_active
            and self.checkin_mode != self.CHECKIN_OFF
            and self.starts_on <= timezone.localdate() <= self.last_day
        )

    def is_locked_for(self, user, attended_today=None):
        """True when this user may not start or enter a quiz here right now.

        Only with "Activities need check-in": then a student needs an Attendance
        row for today (yesterday's does not count). Staff are never locked;
        a visitor who is not logged in always is. Pass `attended_today` when the
        caller already knows, to save the query. Seeing the pages is never locked.
        """
        if not self.activities_need_checkin:
            return False
        if not getattr(user, "is_authenticated", False):
            return True
        if user.is_staff:
            return False
        if attended_today is None:
            attended_today = Attendance.objects.filter(
                user=user, workshop=self, day=timezone.localdate()
            ).exists()
        return not attended_today

    def _checkin_code(self, message, length):
        digest = hmac.new(
            self.checkin_secret.encode(), message.encode(), hashlib.sha256
        ).digest()
        return base64.urlsafe_b64encode(digest).decode()[:length]

    def _checkin_window(self, now=None):
        return int((now or timezone.now()).timestamp() // checkin_window_seconds())

    def checkin_seconds_left(self, now=None):
        """Seconds until the changing code changes again."""
        stamp, window = (now or timezone.now()).timestamp(), checkin_window_seconds()
        return max(1, int(window - stamp % window))

    def current_code(self, now=None):
        """The code the QR carries right now; "" when the mode needs none."""
        if not self.checkin_secret:
            return ""
        if self.checkin_mode == self.CHECKIN_QR:
            return self._checkin_code("static", CHECKIN_STATIC_CODE_LENGTH)
        if self.checkin_mode == self.CHECKIN_ROTATING:
            return self._checkin_code(
                str(self._checkin_window(now)), CHECKIN_ROTATING_CODE_LENGTH
            )
        return ""

    def code_is_valid(self, code, now=None):
        """Whether a scanned code lets a student check in. "Open" mode needs no code."""
        if self.checkin_mode == self.CHECKIN_OPEN:
            return True
        if not self.checkin_needs_code or not self.checkin_secret or not isinstance(code, str):
            return False
        given = code.encode("utf-8", "ignore")
        if self.checkin_mode == self.CHECKIN_QR:
            return hmac.compare_digest(given, self.current_code().encode())
        window = self._checkin_window(now)
        ok = False
        for back in range(CHECKIN_CODE_TOLERANCE + 1):  # no early exit: constant time
            expected = self._checkin_code(str(window - back), CHECKIN_ROTATING_CODE_LENGTH)
            ok = hmac.compare_digest(given, expected.encode()) or ok
        return ok

    def renew_checkin_secret(self):
        """A new secret: every code made so far, printed posters included, stops working."""
        self.checkin_secret = new_checkin_secret()
        self.save(update_fields=["checkin_secret"])

    def get_absolute_url(self):
        name = "event_detail" if self.is_event else "workshop_detail"
        try:
            return reverse(name, args=[self.slug])
        except NoReverseMatch:  # a slug that is not valid in a URL (old or imported data)
            return f"/{'events' if self.is_event else 'w'}/{self.slug}/"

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


class Partner(models.Model):
    """An organisation shown on event pages: organiser, sponsor, community partner."""

    name = models.CharField(max_length=200, unique=True)
    logo = models.FileField(
        upload_to="partners/",
        blank=True,
        validators=IMAGE_VALIDATORS,
        help_text="PNG, JPG or WebP, at most 2 MB. It is shown on a white background.",
    )
    url = models.URLField("website", blank=True)
    description = models.TextField(
        blank=True, help_text="One or two sentences, shown beside the logo on event pages."
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class WorkshopPartner(models.Model):
    """A partner of one event (or workshop), with its role there."""

    workshop = models.ForeignKey(Workshop, related_name="partner_links", on_delete=models.CASCADE)
    # PROTECT: deleting a partner must not silently take its logo off live event
    # pages. The admin says which events still use it; remove it from those first.
    partner = models.ForeignKey(Partner, related_name="links", on_delete=models.PROTECT)
    role = models.CharField(
        max_length=60, blank=True, help_text="For example: Organiser, Sponsor, Community partner."
    )
    order = models.PositiveIntegerField(default=0, help_text="Lower numbers come first.")

    class Meta:
        ordering = ["order", "id"]
        constraints = [
            models.UniqueConstraint(fields=["workshop", "partner"], name="one_link_per_partner")
        ]
        verbose_name = "partner"
        verbose_name_plural = "partners"

    def __str__(self):
        return f"{self.partner} · {self.workshop}"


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
    # Question sets: who gets which questions, in which order. Both are off by
    # default, so everyone gets every question in the order they were written.
    shuffle = models.BooleanField(
        "shuffle questions and choices",
        default=False,
        help_text="Each student gets the questions, and the choices inside them, in their "
        "own order. Useful when students sit side by side or play one after another.",
    )
    questions_per_student = models.PositiveIntegerField(
        "questions per student",
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        help_text="Leave empty to give every student all the questions. With a number, each "
        "student gets that many, picked at random when they press Start: add more "
        "questions than this to make a pool.",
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

    # ---- question sets ----
    @property
    def has_question_sets(self):
        """True when students do not all get the same questions in the same order."""
        return self.shuffle or self.questions_per_student is not None

    def questions_each(self, total):
        """How many questions one student answers, given how many the quiz holds."""
        if self.questions_per_student is None:
            return total
        return min(total, self.questions_per_student)

    def draw_question_ids(self):
        """The questions for one new attempt, in the order that student will see them.

        Empty when the quiz has no question sets: the attempt then follows the
        quiz as it is, which is how every quiz worked before this setting.
        """
        if not self.has_question_sets:
            return []
        ids = list(self.questions.values_list("id", flat=True))  # the written order
        rng = random.SystemRandom()
        if self.questions_per_student is not None and self.questions_per_student < len(ids):
            keep = set(rng.sample(ids, self.questions_per_student))
            ids = [i for i in ids if i in keep]
        if self.shuffle:
            rng.shuffle(ids)
        return ids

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
    # The student's own questions, in their order, fixed when they press Start
    # (Quiz.draw_question_ids). Empty: all of the quiz's questions, as written.
    question_ids = models.JSONField(default=list, blank=True, editable=False)
    # Whether this student's choices are shuffled: the quiz's setting at Start, so
    # changing the setting later never rearranges a quiz somebody is answering.
    choices_shuffled = models.BooleanField(default=False, editable=False)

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

    @property
    def has_own_questions(self):
        return bool(self.question_ids)

    def may_answer(self, question_id):
        """False for a question that is not in this student's set."""
        return not self.question_ids or question_id in self.question_ids

    def questions(self):
        """This student's questions, in their order, with choices prefetched.

        A question deleted since they started simply drops out.
        """
        questions = self.quiz.questions.prefetch_related("choices")
        if not self.question_ids:
            return list(questions)
        by_id = {q.pk: q for q in questions.filter(pk__in=self.question_ids)}
        return [by_id[i] for i in self.question_ids if i in by_id]

    def choices_of(self, question):
        """A question's choices in this student's order: the same on every load.

        The order is worked out from the attempt and the question, not stored, so
        a choice added or removed later still has a place.
        """
        choices = list(question.choices.all())
        if self.choices_shuffled:
            random.Random(f"{self.pk}:{question.pk}").shuffle(choices)
        return choices

    def grade(self):
        """Score and maximum, counted over this student's own questions."""
        # Only this quiz's questions count, so one moved to another quiz since then
        # cannot leave a score above the maximum.
        answers = self.answers.filter(choice__is_correct=True, question__quiz_id=self.quiz_id)
        if self.question_ids:
            mine = self.quiz.questions.filter(pk__in=self.question_ids)
            self.max_score = mine.aggregate(t=models.Sum("points"))["t"] or 0
            answers = answers.filter(question_id__in=self.question_ids)
        else:
            self.max_score = self.quiz.max_score
        self.score = answers.aggregate(t=models.Sum("question__points"))["t"] or 0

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


class SignupSource(models.Model):
    """Which event or workshop a student signed up from, recorded once at signup.

    `workshop` is empty when the student signed up from a page that belongs to no
    programme (the home page, the Sign up link on a list page), or when the
    programme was deleted later.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, related_name="signup_source", on_delete=models.CASCADE
    )
    workshop = models.ForeignKey(
        Workshop, related_name="signups", null=True, blank=True, on_delete=models.SET_NULL
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.user} signed up from {self.workshop or 'the site'}"


def normalize_phone(value):
    """A Nepal mobile number as its 10 digits, or "" when the text is not one.

    Spaces, dashes and brackets are dropped, and so is the country code, so
    "+977 98XX-XXXXXX" and "98XXXXXXXX" are the same number.
    """
    text = str(value or "").strip()
    digits = "".join(ch for ch in text if ch in "0123456789")
    if text.startswith("+"):
        # Written with a country code: it has to be Nepal's, and it is not part of
        # the number ("+977 9841234" is a short number, not 9779841234).
        if not digits.startswith("977"):
            return ""
        digits = digits[3:]
    elif digits.startswith("00977"):
        digits = digits[5:]
    elif digits.startswith("977") and len(digits) == 13:
        digits = digits[3:]
    if len(digits) == 10 and digits[0] == "9" and digits[1] in "678":
        return digits
    return ""


class StudentProfile(models.Model):
    """What we know about a student beyond Django's user: for now, their phone.

    Django's user table cannot take new columns without replacing the user
    model, so the phone lives here, one row per student. Asked for at signup;
    students from before that, and accounts made in the admin, may have none.
    Never shown on a public page.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, related_name="profile", on_delete=models.CASCADE
    )
    phone = models.CharField(
        max_length=20,  # as typed ("+977 98XX-XXXXXX"); stored as its 10 digits
        null=True,
        blank=True,
        unique=True,
        help_text="Mobile number, 10 digits. One account per number.",
    )

    def __str__(self):
        return self.phone or "No phone"

    def clean(self):
        super().clean()
        if self.phone:
            phone = normalize_phone(self.phone)
            if not phone:
                raise ValidationError({"phone": "Enter a 10-digit mobile number."})
            self.phone = phone

    def save(self, *args, **kwargs):
        self.phone = self.phone or None  # empty is "none", never a shared "" value
        super().save(*args, **kwargs)


class Attendance(models.Model):
    """A student was at a programme on one day.

    Recorded when they check in at the stall, when they enter or start one of its
    quizzes, or by an organiser. One row per student, programme and day.
    """

    CHECKIN = "checkin"
    QUIZ = "quiz"
    STAFF = "staff"
    SOURCES = [
        (CHECKIN, "Checked in"),
        (QUIZ, "Took part in a quiz"),
        (STAFF, "Added by an organiser"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="attendances", on_delete=models.CASCADE
    )
    workshop = models.ForeignKey(Workshop, related_name="attendances", on_delete=models.CASCADE)
    day = models.DateField(default=timezone.localdate)
    source = models.CharField(max_length=10, choices=SOURCES, default=CHECKIN)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "workshop", "day"], name="one_attendance_per_day"
            )
        ]
        ordering = ["-created_at"]
        verbose_name_plural = "attendance"

    def __str__(self):
        return f"{self.user} at {self.workshop} on {self.day}"


def mark_attended(user, workshop, source, day=None):
    """Record that a student was at a programme on a day (today by default).

    Safe to call twice or from two requests at once: the first row stands and is
    returned. Staff accounts are never counted, like on the leaderboards: None.
    """
    if not getattr(user, "is_authenticated", False) or user.is_staff:
        return None
    day = day or timezone.localdate()
    try:
        with transaction.atomic():
            row, _ = Attendance.objects.get_or_create(
                user=user, workshop=workshop, day=day, defaults={"source": source}
            )
    except IntegrityError:  # the other request created it
        row = Attendance.objects.filter(user=user, workshop=workshop, day=day).first()
    return row


def attended_today_ids(user, workshops):
    """Ids of those of `workshops` (or workshop ids) this user attended today: one query.

    Empty for a visitor who is not logged in, and when `workshops` is empty.
    """
    ids = [getattr(w, "pk", w) for w in workshops]
    if not ids or not getattr(user, "is_authenticated", False):
        return set()
    return set(
        Attendance.objects.filter(
            user=user, workshop__in=ids, day=timezone.localdate()
        ).values_list("workshop_id", flat=True)
    )


def checked_in_counts(workshops, day=None):
    """{workshop id: students recorded on that day (today by default)}, in one query.

    Staff accounts are not counted. Programmes nobody attended are present with 0.
    """
    ids = [getattr(w, "pk", w) for w in workshops]
    counts = dict.fromkeys(ids, 0)
    rows = (
        Attendance.objects.filter(
            workshop__in=ids, day=day or timezone.localdate(), user__is_staff=False
        )
        .order_by()
        .values_list("workshop_id")
        .annotate(n=models.Count("id"))
    )
    counts.update(dict(rows))
    return counts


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
