"""Shared helpers for the tests: the Base fixtures and the clock helpers.

Time is controlled without sleeping: quizzes and attempts are created with
`opens_at` / `started_at` relative to the real clock, and `at(...)` patches
`django.utils.timezone.now` when a test needs an exact instant.
"""
import json
from contextlib import contextmanager
from datetime import timedelta
from itertools import count
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ..models import Answer, Attempt, Choice, Question, Quiz, Workshop

User = get_user_model()
GRACE = settings.SUBMIT_GRACE_SECONDS
SECRET = "EXPLANATION-ONLY-AFTER-CLOSE"
# Markup/wording the review template uses for the answer key; none of it may appear early.
KEY_MARKS = ["key-choice", "✓ Correct", "is_correct", "data-correct", 'class="explain"']


@contextmanager
def at(moment):
    """Freeze timezone.now() at `moment`."""
    with mock.patch("django.utils.timezone.now", return_value=moment):
        yield


_phones = count(1)


def next_phone():
    """A valid Nepal mobile number nobody else in the test run has: signup needs one."""
    return f"98{next(_phones):08d}"


def minutes(n):
    return timedelta(minutes=n)


def seconds(n):
    return timedelta(seconds=n)


# Fast hashing: the production hasher costs ~0.5s per account by design.
@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.now = timezone.now()
        # The data migration creates the default workshop.
        self.workshop = Workshop.objects.get(slug="genai-workshop")

    # ---- builders ----
    def make_user(self, email="s@example.com", name="Student", password="secret123", **extra):
        return User.objects.create_user(
            username=email, email=email, password=password, first_name=name, **extra
        )

    def make_staff(self, email="staff@example.com", name="Teacher"):
        return self.make_user(email, name, is_staff=True, is_superuser=True)

    def login(self, user):
        self.client.force_login(user)

    def make_quiz(self, state="live", workshop=None, n_questions=2, **kw):
        """state: draft | upcoming | live | closed."""
        defaults = {"title": f"Quiz {state}", "day": 1, "open_minutes": 30, "time_limit_minutes": 10}
        if state == "upcoming":
            defaults["opens_at"] = self.now + minutes(60)
        elif state == "closed":
            defaults["opens_at"] = self.now - minutes(120)
        else:
            defaults["opens_at"] = self.now - minutes(5)
        defaults["is_published"] = state != "draft"
        defaults.update(kw)
        quiz = Quiz.objects.create(workshop=workshop or self.workshop, **defaults)
        for i in range(n_questions):
            self.add_question(quiz, order=i + 1)
        return quiz

    def add_question(self, quiz, points=1, order=1, n_wrong=2, text=None):
        q = Question.objects.create(
            quiz=quiz, text=text or f"Question {order}?", points=points, order=order, explanation=SECRET
        )
        Choice.objects.create(question=q, text=f"right-{q.pk}", is_correct=True)
        for i in range(n_wrong):
            Choice.objects.create(question=q, text=f"wrong-{q.pk}-{i}", is_correct=False)
        return q

    def right(self, question):
        return question.choices.get(is_correct=True)

    def wrong(self, question):
        return question.choices.filter(is_correct=False).first()

    def attempt(self, user, quiz, started=None, answers=(), submit_at=None):
        """Create an attempt directly; answers = iterable of choices; submit_at finalizes at that instant."""
        a = Attempt.objects.create(user=user, quiz=quiz, started_at=started or self.now - minutes(1))
        for choice in answers:
            Answer.objects.create(attempt=a, question=choice.question, choice=choice)
        if submit_at is not None:
            with at(submit_at):
                a.finalize()
        return a

    def scored(self, user, quiz, score, duration_ms, submitted_at=None):
        return Attempt.objects.create(
            user=user,
            quiz=quiz,
            started_at=self.now - minutes(3),
            submitted_at=submitted_at or self.now - minutes(1),
            score=score,
            max_score=10,
            duration_ms=duration_ms,
        )

    # ---- requests ----
    def url(self, name, quiz):
        return reverse(name, args=[quiz.pk])

    def save(self, quiz, question_id, choice_id, client=None):
        return (client or self.client).post(
            self.url("quiz_save", quiz),
            data=json.dumps({"question": question_id, "choice": choice_id}),
            content_type="application/json",
        )

    def submit(self, quiz, answers=(), **raw):
        data = {f"q_{c.question_id}": c.pk for c in answers}
        data.update(raw)
        return self.client.post(self.url("quiz_submit", quiz), data)


# --------------------------------------------------------------------------- status
