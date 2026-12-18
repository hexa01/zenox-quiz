"""Tests for the workshop quiz site.

Time is controlled without sleeping: quizzes and attempts are created with
`opens_at` / `started_at` relative to the real clock, and `at(...)` patches
`django.utils.timezone.now` when a test needs an exact instant.
"""
import json
from contextlib import contextmanager
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .admin import duplicate_workshop
from .forms import parse_questions
from .models import Answer, Attempt, Choice, Question, Quiz, QuizEntry, Workshop
from .templatetags.quiz_extras import display_name, duration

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


class StatusTests(Base):
    def test_draft(self):
        self.assertEqual(self.make_quiz("draft").status, "draft")

    def test_draft_ignores_time(self):
        quiz = self.make_quiz("closed", is_published=False)
        self.assertEqual(quiz.status, "draft")

    def test_upcoming_live_closed(self):
        self.assertEqual(self.make_quiz("upcoming").status, "upcoming")
        self.assertEqual(self.make_quiz("live").status, "live")
        self.assertEqual(self.make_quiz("closed").status, "closed")

    def test_transitions_at_exact_boundaries(self):
        quiz = self.make_quiz("upcoming", open_minutes=15)
        with at(quiz.opens_at - seconds(1)):
            self.assertEqual(quiz.status, "upcoming")
        with at(quiz.opens_at):
            self.assertEqual(quiz.status, "live")
            self.assertTrue(quiz.is_live)
        with at(quiz.closes_at - seconds(1)):
            self.assertEqual(quiz.status, "live")
        with at(quiz.closes_at):
            self.assertEqual(quiz.status, "closed")
            self.assertTrue(quiz.is_closed)

    def test_closes_at_and_ms(self):
        quiz = self.make_quiz("live", open_minutes=15)
        self.assertEqual(quiz.closes_at, quiz.opens_at + minutes(15))
        self.assertEqual(quiz.closes_ms - quiz.opens_ms, 15 * 60 * 1000)

    def test_deadline_is_own_timer_when_quiz_stays_open(self):
        quiz = self.make_quiz("live", open_minutes=30, time_limit_minutes=10)
        a = self.attempt(self.make_user(), quiz, started=self.now)
        self.assertEqual(a.deadline, self.now + minutes(10))

    def test_deadline_is_capped_by_quiz_close(self):
        quiz = self.make_quiz("live", open_minutes=30, time_limit_minutes=10)
        started = quiz.closes_at - minutes(4)
        a = self.attempt(self.make_user(), quiz, started=started)
        self.assertEqual(a.deadline, quiz.closes_at)

    def test_max_score_sums_points(self):
        quiz = self.make_quiz("live", n_questions=0)
        self.add_question(quiz, points=3)
        self.add_question(quiz, points=2)
        self.assertEqual(quiz.max_score, 5)
        self.assertEqual(self.make_quiz("live", n_questions=0).max_score, 0)

    def test_str_includes_workshop(self):
        quiz = self.make_quiz("live", title="Tokens", day=2)
        self.assertIn(self.workshop.name, str(quiz))
        self.assertIn("Tokens", str(quiz))


# --------------------------------------------------------------------------- auth


class SignupLoginTests(Base):
    def post_signup(self, **over):
        data = {"full_name": "Asha Rai", "email": "asha@example.com", "password": "secret123"}
        data.update(over)
        return self.client.post(reverse("signup"), data)

    def test_signup_creates_account_and_logs_in(self):
        resp = self.post_signup(email="  Asha@Example.COM ", full_name="  Asha   Rai ")
        self.assertRedirects(resp, reverse("home"))
        user = User.objects.get(username="asha@example.com")
        self.assertEqual(user.email, "asha@example.com")
        self.assertEqual(user.first_name, "Asha Rai")
        self.assertFalse(user.is_staff)
        self.assertTrue(user.check_password("secret123"))
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

    def test_duplicate_email_is_rejected_case_insensitively(self):
        self.post_signup()
        self.client.logout()
        resp = self.post_signup(email="ASHA@example.com", full_name="Someone Else")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("email", resp.context["form"].errors)
        self.assertEqual(User.objects.count(), 1)

    def test_duplicate_of_account_stored_with_capitals(self):
        # e.g. an account made by hand in the admin with a mixed-case username
        User.objects.create_user(username="Bob@Example.com", password="secret123")
        resp = self.post_signup(email="bob@example.com")
        self.assertIn("email", resp.context["form"].errors)
        self.assertEqual(User.objects.count(), 1)

    def test_validation_errors(self):
        cases = [
            ({"full_name": ""}, "full_name"),
            ({"full_name": "    "}, "full_name"),
            ({"email": "not-an-email"}, "email"),
            ({"email": ""}, "email"),
            ({"email": "a" * 150 + "@example.com"}, "email"),
            ({"password": "12345"}, "password"),
            ({"password": ""}, "password"),
        ]
        for over, field in cases:
            with self.subTest(over=over):
                resp = self.post_signup(**over)
                self.assertEqual(resp.status_code, 200)
                self.assertIn(field, resp.context["form"].errors)
        self.assertEqual(User.objects.count(), 0)

    def test_signup_page_loads_and_redirects_when_logged_in(self):
        self.assertEqual(self.client.get(reverse("signup")).status_code, 200)
        self.login(self.make_user())
        self.assertRedirects(self.client.get(reverse("signup")), reverse("home"))

    def test_signup_follows_local_next_only(self):
        quiz = self.make_quiz("live")
        target = self.url("quiz_detail", quiz)
        resp = self.post_signup(next=target)
        self.assertRedirects(resp, target)
        self.client.logout()
        resp = self.post_signup(email="b@example.com", next="https://evil.example/phish")
        self.assertRedirects(resp, reverse("home"))

    def test_signup_keeps_next_after_a_validation_error(self):
        resp = self.post_signup(password="1", next="/quiz/1/")
        self.assertEqual(resp.context["next"], "/quiz/1/")

    def test_login_with_email_any_case(self):
        self.make_user("asha@example.com", "Asha")
        resp = self.client.post(
            reverse("login"), {"username": " Asha@Example.com ", "password": "secret123"}
        )
        self.assertRedirects(resp, reverse("home"))
        self.assertIn("_auth_user_id", self.client.session)

    def test_login_wrong_password(self):
        self.make_user("asha@example.com", "Asha")
        resp = self.client.post(
            reverse("login"), {"username": "asha@example.com", "password": "wrong-one"}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertTrue(resp.context["form"].non_field_errors())

    def test_login_page_and_logout(self):
        self.assertEqual(self.client.get(reverse("login")).status_code, 200)
        self.login(self.make_user())
        self.assertRedirects(self.client.post(reverse("logout")), reverse("home"))
        self.assertNotIn("_auth_user_id", self.client.session)


# --------------------------------------------------------------------------- visibility


QUIZ_GET_URLS = ["quiz_detail", "quiz_take", "quiz_review", "quiz_leaderboard"]
QUIZ_POST_URLS = ["quiz_start", "quiz_save", "quiz_submit"]


class DraftVisibilityTests(Base):
    def assert_hidden(self, quiz):
        for name in QUIZ_GET_URLS:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(self.url(name, quiz)).status_code, 404)
        for name in QUIZ_POST_URLS:
            with self.subTest(name=name):
                self.assertEqual(self.client.post(self.url(name, quiz)).status_code, 404)

    def test_draft_is_404_for_students(self):
        quiz = self.make_quiz("draft")
        self.login(self.make_user())
        self.assert_hidden(quiz)

    def test_draft_is_hidden_from_anonymous(self):
        quiz = self.make_quiz("draft")
        for name in ["quiz_detail", "quiz_review", "quiz_leaderboard"]:
            self.assertEqual(self.client.get(self.url(name, quiz)).status_code, 404)

    def test_draft_is_visible_to_staff(self):
        quiz = self.make_quiz("draft")
        self.login(self.make_staff())
        for name in ["quiz_detail", "quiz_review", "quiz_leaderboard"]:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(self.url(name, quiz)).status_code, 200)

    def test_draft_not_listed_on_home(self):
        self.make_quiz("draft", title="Hidden draft quiz")
        self.make_quiz("live", title="Visible live quiz")
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, "Visible live quiz")
        self.assertNotContains(resp, "Hidden draft quiz")

    def test_quiz_in_inactive_workshop_is_hidden_like_a_draft(self):
        old = Workshop.objects.create(name="Old", slug="old", is_active=False)
        quiz = self.make_quiz("live", workshop=old)
        self.login(self.make_user())
        self.assert_hidden(quiz)
        self.login(self.make_staff())
        self.assertEqual(self.client.get(self.url("quiz_detail", quiz)).status_code, 200)

    def test_unknown_quiz_is_404(self):
        self.assertEqual(self.client.get(reverse("quiz_detail", args=[99999])).status_code, 404)


# --------------------------------------------------------------------------- start


class StartTests(Base):
    def setUp(self):
        super().setUp()
        self.user = self.make_user()

    def start(self, quiz):
        return self.client.post(self.url("quiz_start", quiz))

    def test_start_live_quiz_creates_attempt(self):
        quiz = self.make_quiz("live")
        self.login(self.user)
        self.assertRedirects(self.start(quiz), self.url("quiz_take", quiz))
        a = Attempt.objects.get(user=self.user, quiz=quiz)
        self.assertIsNone(a.submitted_at)
        self.assertLess(abs((a.started_at - timezone.now()).total_seconds()), 5)

    def test_start_requires_login(self):
        quiz = self.make_quiz("live")
        resp = self.start(quiz)
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse("login"), resp["Location"])
        self.assertEqual(Attempt.objects.count(), 0)

    def test_start_must_be_post(self):
        # A GET (e.g. ?next= after logging in) goes back to the Start button; it never starts.
        quiz = self.make_quiz("live")
        self.login(self.user)
        resp = self.client.get(self.url("quiz_start", quiz))
        self.assertRedirects(resp, self.url("quiz_detail", quiz))
        self.assertEqual(Attempt.objects.count(), 0)

    def test_cannot_start_draft_upcoming_or_closed(self):
        self.login(self.user)
        draft = self.make_quiz("draft")
        self.assertEqual(self.start(draft).status_code, 404)
        for state in ["upcoming", "closed"]:
            with self.subTest(state=state):
                quiz = self.make_quiz(state)
                self.assertRedirects(self.start(quiz), self.url("quiz_detail", quiz))
        self.assertEqual(Attempt.objects.count(), 0)

    def test_staff_cannot_start_a_draft_either(self):
        quiz = self.make_quiz("draft")
        self.login(self.make_staff())
        self.assertRedirects(self.start(quiz), self.url("quiz_detail", quiz))
        self.assertEqual(Attempt.objects.count(), 0)

    def test_cannot_start_at_the_closing_instant(self):
        quiz = self.make_quiz("live")
        self.login(self.user)
        with at(quiz.closes_at):
            self.start(quiz)
        self.assertEqual(Attempt.objects.count(), 0)

    def test_cannot_start_quiz_without_questions(self):
        quiz = self.make_quiz("live", n_questions=0)
        self.login(self.user)
        self.assertRedirects(self.start(quiz), self.url("quiz_detail", quiz))
        self.assertEqual(Attempt.objects.count(), 0)

    def test_starting_twice_keeps_one_attempt_and_the_first_start_time(self):
        quiz = self.make_quiz("live")
        self.login(self.user)
        self.start(quiz)
        first = Attempt.objects.get(user=self.user, quiz=quiz)
        Attempt.objects.filter(pk=first.pk).update(started_at=self.now - minutes(3))
        self.start(quiz)
        self.assertEqual(Attempt.objects.filter(user=self.user, quiz=quiz).count(), 1)
        first.refresh_from_db()
        self.assertEqual(first.started_at, self.now - minutes(3))

    def test_cannot_retake_after_submitting(self):
        quiz = self.make_quiz("live")
        self.attempt(self.user, quiz, submit_at=self.now)
        self.login(self.user)
        resp = self.start(quiz)
        self.assertRedirects(resp, self.url("quiz_take", quiz), fetch_redirect_response=False)
        self.assertRedirects(
            self.client.get(self.url("quiz_take", quiz)), self.url("quiz_review", quiz)
        )
        a = Attempt.objects.get(user=self.user, quiz=quiz)
        self.assertEqual(a.submitted_at, self.now)

    def test_take_without_attempt_goes_to_detail(self):
        quiz = self.make_quiz("live")
        self.login(self.user)
        self.assertRedirects(
            self.client.get(self.url("quiz_take", quiz)), self.url("quiz_detail", quiz)
        )

    def test_take_page_shows_questions_and_saved_picks(self):
        quiz = self.make_quiz("live")
        q1 = quiz.questions.first()
        self.attempt(self.user, quiz, answers=[self.wrong(q1)])
        self.login(self.user)
        resp = self.client.get(self.url("quiz_take", quiz))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["n_answered"], 1)
        self.assertEqual(len(resp.context["questions"]), 2)
        self.assertEqual(resp.context["questions"][0]["picked"], self.wrong(q1).pk)


# --------------------------------------------------------------------------- autosave


class AutosaveTests(Base):
    def setUp(self):
        super().setUp()
        self.user = self.make_user()
        self.quiz = self.make_quiz("live")
        self.q1, self.q2 = self.quiz.questions.all()
        self.a = self.attempt(self.user, self.quiz)
        self.login(self.user)

    def picked(self, attempt=None):
        return dict((attempt or self.a).answers.values_list("question_id", "choice_id"))

    def test_save_stores_answer(self):
        resp = self.save(self.quiz, self.q1.pk, self.right(self.q1).pk)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"ok": True})
        self.assertEqual(self.picked(), {self.q1.pk: self.right(self.q1).pk})

    def test_save_accepts_ids_as_strings_like_the_page_sends(self):
        resp = self.save(self.quiz, str(self.q1.pk), str(self.right(self.q1).pk))
        self.assertEqual(resp.status_code, 200)

    def test_changing_an_answer_overwrites_it(self):
        self.save(self.quiz, self.q1.pk, self.wrong(self.q1).pk)
        self.save(self.quiz, self.q1.pk, self.right(self.q1).pk)
        self.assertEqual(self.picked(), {self.q1.pk: self.right(self.q1).pk})
        self.assertEqual(Answer.objects.count(), 1)

    def test_choice_from_another_question_is_rejected(self):
        resp = self.save(self.quiz, self.q1.pk, self.right(self.q2).pk)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.picked(), {})

    def test_choice_and_question_from_another_quiz_are_rejected(self):
        other = self.make_quiz("live", title="Other")
        oq = other.questions.first()
        # through this quiz's endpoint
        self.assertEqual(self.save(self.quiz, oq.pk, self.right(oq).pk).status_code, 400)
        # this quiz's question with the other quiz's choice
        self.assertEqual(self.save(self.quiz, self.q1.pk, self.right(oq).pk).status_code, 400)
        self.assertEqual(Answer.objects.count(), 0)

    def test_unknown_ids_are_rejected(self):
        self.assertEqual(self.save(self.quiz, 999999, 999999).status_code, 400)
        self.assertEqual(self.save(self.quiz, 10**30, 10**30).status_code, 400)
        self.assertEqual(self.save(self.quiz, -1, -1).status_code, 400)

    def test_malformed_bodies_are_rejected(self):
        bodies = [
            b"not json",
            b"",
            b"[]",
            b'"text"',
            b"null",
            b'{"question": 1}',
            b'{"question": "x", "choice": "y"}',
            b'{"question": null, "choice": null}',
            b'{"question": Infinity, "choice": 1}',
            b"\xff\xfe",
        ]
        for body in bodies:
            with self.subTest(body=body):
                resp = self.client.post(
                    self.url("quiz_save", self.quiz), data=body, content_type="application/json"
                )
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json(), {"ok": False})
        self.assertEqual(Answer.objects.count(), 0)

    def test_save_at_and_after_deadline(self):
        choice = self.right(self.q1)
        with at(self.a.deadline):
            self.assertEqual(self.save(self.quiz, self.q1.pk, choice.pk).status_code, 200)
        with at(self.a.deadline + seconds(1)):
            resp = self.save(self.quiz, self.q2.pk, self.right(self.q2).pk)
        self.assertEqual(resp.status_code, 409)
        self.assertTrue(resp.json()["closed"])
        self.assertEqual(self.picked(), {self.q1.pk: choice.pk})

    def test_save_after_own_timer_ran_out_while_quiz_still_open(self):
        Attempt.objects.filter(pk=self.a.pk).update(started_at=self.now - minutes(11))
        self.assertTrue(self.quiz.is_live)
        self.assertEqual(self.save(self.quiz, self.q1.pk, self.right(self.q1).pk).status_code, 409)
        self.assertEqual(self.picked(), {})

    def test_save_after_submit_is_rejected(self):
        self.submit(self.quiz, [self.wrong(self.q1)])
        resp = self.save(self.quiz, self.q1.pk, self.right(self.q1).pk)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.picked(), {self.q1.pk: self.wrong(self.q1).pk})
        self.a.refresh_from_db()
        self.assertEqual(self.a.score, 0)

    def test_save_without_an_attempt_is_rejected(self):
        self.login(self.make_user("new@example.com"))
        resp = self.save(self.quiz, self.q1.pk, self.right(self.q1).pk)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(Answer.objects.count(), 0)
        self.assertEqual(Attempt.objects.count(), 1)

    def test_save_only_ever_writes_to_the_callers_own_attempt(self):
        other = self.make_user("other@example.com")
        theirs = self.attempt(other, self.quiz)
        self.save(self.quiz, self.q1.pk, self.right(self.q1).pk)
        self.assertEqual(self.picked(theirs), {})
        self.assertEqual(self.picked(self.a), {self.q1.pk: self.right(self.q1).pk})

    def test_save_requires_login_and_post(self):
        self.assertEqual(self.client.get(self.url("quiz_save", self.quiz)).status_code, 405)
        self.client.logout()
        # 401 JSON, not a redirect to the login page: the script would follow a
        # redirect, get a 200 and show "Saved".
        resp = self.save(self.quiz, self.q1.pk, self.right(self.q1).pk)
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json(), {"ok": False, "login": True})
        self.assertEqual(Answer.objects.count(), 0)

    def test_save_response_does_not_say_whether_the_answer_is_right(self):
        right = self.save(self.quiz, self.q1.pk, self.right(self.q1).pk)
        wrong = self.save(self.quiz, self.q2.pk, self.wrong(self.q2).pk)
        self.assertEqual(right.content, wrong.content)
        self.assertEqual(right.status_code, wrong.status_code)


# --------------------------------------------------------------------------- submit


class SubmitTests(Base):
    def setUp(self):
        super().setUp()
        self.user = self.make_user()
        self.quiz = self.make_quiz("live", n_questions=0)
        self.q1 = self.add_question(self.quiz, points=1, order=1)
        self.q2 = self.add_question(self.quiz, points=3, order=2)
        self.q3 = self.add_question(self.quiz, points=5, order=3)
        self.login(self.user)

    def start(self, started=None):
        self.a = self.attempt(self.user, self.quiz, started=started)
        return self.a

    def reload(self):
        self.a.refresh_from_db()
        return self.a

    def test_score_sums_points_of_correct_answers(self):
        self.start()
        resp = self.submit(
            self.quiz, [self.right(self.q1), self.wrong(self.q2), self.right(self.q3)]
        )
        self.assertRedirects(resp, self.url("quiz_review", self.quiz))
        a = self.reload()
        self.assertEqual((a.score, a.max_score), (6, 9))
        self.assertIsNotNone(a.submitted_at)

    def test_all_correct_and_all_wrong(self):
        self.start()
        self.submit(self.quiz, [self.right(q) for q in (self.q1, self.q2, self.q3)])
        self.assertEqual(self.reload().score, 9)
        other = self.make_user("o@example.com")
        self.login(other)
        b = self.attempt(other, self.quiz)
        self.submit(self.quiz, [self.wrong(q) for q in (self.q1, self.q2, self.q3)])
        b.refresh_from_db()
        self.assertEqual(b.score, 0)

    def test_unanswered_questions_score_zero(self):
        self.start()
        self.submit(self.quiz, [self.right(self.q2)])
        a = self.reload()
        self.assertEqual((a.score, a.max_score), (3, 9))
        self.assertEqual(a.answers.count(), 1)

    def test_empty_submit(self):
        self.start()
        self.submit(self.quiz)
        a = self.reload()
        self.assertEqual((a.score, a.max_score), (0, 9))
        self.assertTrue(a.is_submitted)

    def test_autosaved_answers_count_and_posted_ones_override(self):
        self.start()
        self.save(self.quiz, self.q1.pk, self.right(self.q1).pk)
        self.save(self.quiz, self.q3.pk, self.wrong(self.q3).pk)
        self.submit(self.quiz, [self.right(self.q3)])  # q1 only autosaved; q3 changed
        self.assertEqual(self.reload().score, 6)

    def test_bad_posted_values_are_ignored(self):
        self.start()
        other_quiz = self.make_quiz("live", title="Other")
        foreign = self.right(other_quiz.questions.first())
        resp = self.client.post(
            self.url("quiz_submit", self.quiz),
            {
                f"q_{self.q1.pk}": self.right(self.q2).pk,  # choice of another question
                f"q_{self.q2.pk}": "abc",
                f"q_{foreign.question_id}": foreign.pk,  # another quiz entirely
                "q_xyz": "1",
                "q_": "1",
                f"q_{self.q3.pk}": str(10**40),
                "unrelated": "1",
            },
        )
        self.assertEqual(resp.status_code, 302)
        a = self.reload()
        self.assertEqual(a.score, 0)
        self.assertEqual(a.answers.count(), 0)

    def test_duration_is_time_from_start_to_submit(self):
        self.start(started=self.now - minutes(2))
        with at(self.now + seconds(30)):
            self.submit(self.quiz, [self.right(self.q1)])
        a = self.reload()
        self.assertEqual(a.duration_ms, 150_000)
        self.assertEqual(a.submitted_at, self.now + seconds(30))

    def test_submit_within_grace_is_accepted_but_time_is_capped_at_deadline(self):
        a = self.start(started=self.now - minutes(2))
        with at(a.deadline + seconds(GRACE)):
            self.submit(self.quiz, [self.right(self.q3)])
        a = self.reload()
        self.assertEqual(a.score, 5)
        self.assertEqual(a.submitted_at, a.deadline)
        self.assertEqual(a.duration_ms, 10 * 60 * 1000)

    def test_submit_after_grace_keeps_only_autosaved_answers(self):
        a = self.start(started=self.now - minutes(2))
        self.save(self.quiz, self.q1.pk, self.right(self.q1).pk)
        with at(a.deadline + seconds(GRACE + 1)):
            self.submit(self.quiz, [self.right(self.q2), self.right(self.q3)])
        a = self.reload()
        self.assertEqual(a.score, 1)
        self.assertEqual(a.answers.count(), 1)
        self.assertEqual(a.submitted_at, a.deadline)
        self.assertEqual(a.duration_ms, 10 * 60 * 1000)

    def test_duration_is_capped_at_quiz_close(self):
        # Started 4 minutes before the quiz closes: the 10 minute timer is cut to 4.
        started = self.quiz.closes_at - minutes(4)
        a = self.start(started=started)
        with at(self.quiz.closes_at + seconds(5)):
            self.submit(self.quiz, [self.right(self.q1)])
        a = self.reload()
        self.assertEqual(a.score, 1)
        self.assertEqual(a.submitted_at, self.quiz.closes_at)
        self.assertEqual(a.duration_ms, 4 * 60 * 1000)

    def test_double_submit_keeps_first_time_score_and_answers(self):
        self.start(started=self.now - minutes(2))
        with at(self.now):
            self.submit(self.quiz, [self.wrong(self.q3)])
        first = self.reload()
        stamp, ms = first.submitted_at, first.duration_ms
        with at(self.now + seconds(20)):
            resp = self.submit(self.quiz, [self.right(q) for q in (self.q1, self.q2, self.q3)])
        self.assertRedirects(resp, self.url("quiz_review", self.quiz), fetch_redirect_response=False)
        a = self.reload()
        self.assertEqual((a.score, a.submitted_at, a.duration_ms), (0, stamp, ms))
        self.assertEqual(a.answers.get().choice, self.wrong(self.q3))

    def test_finalize_is_idempotent_from_a_stale_copy(self):
        # Two requests that both loaded the attempt before either finalized it.
        a = self.start(started=self.now - minutes(2))
        stale = Attempt.objects.get(pk=a.pk)
        with at(self.now):
            a.finalize()
        with at(self.now + seconds(40)):
            stale.finalize()
        self.assertEqual(self.reload().submitted_at, self.now)
        self.assertEqual(stale.submitted_at, self.now)
        self.assertEqual(stale.duration_ms, 120_000)

    def test_submit_without_attempt_does_not_create_one(self):
        resp = self.submit(self.quiz, [self.right(self.q1)])
        self.assertRedirects(resp, self.url("quiz_detail", self.quiz))
        self.assertEqual(Attempt.objects.count(), 0)

    def test_submit_requires_login_and_post(self):
        self.start()
        # A GET never submits: it goes back to the quiz.
        resp = self.client.get(self.url("quiz_submit", self.quiz))
        self.assertRedirects(resp, self.url("quiz_take", self.quiz))
        self.assertFalse(self.reload().is_submitted)
        self.client.logout()
        self.submit(self.quiz, [self.right(self.q1)])
        self.assertFalse(self.reload().is_submitted)

    def test_submit_only_touches_own_attempt(self):
        self.start()
        other = self.make_user("o@example.com")
        theirs = self.attempt(other, self.quiz)
        self.submit(self.quiz, [self.right(self.q1)])
        theirs.refresh_from_db()
        self.assertFalse(theirs.is_submitted)
        self.assertEqual(theirs.answers.count(), 0)

    def test_take_redirects_to_review_after_submit(self):
        self.start()
        self.submit(self.quiz)
        self.assertRedirects(
            self.client.get(self.url("quiz_take", self.quiz)), self.url("quiz_review", self.quiz)
        )


# --------------------------------------------------------------------------- auto-finalize


class AutoFinalizeTests(Base):
    def setUp(self):
        super().setUp()
        self.user = self.make_user()
        self.quiz = self.make_quiz("live", n_questions=0)
        self.q1 = self.add_question(self.quiz, points=2, order=1)
        self.q2 = self.add_question(self.quiz, points=3, order=2)

    def abandoned(self):
        """Started 12 minutes ago with a 10 minute timer, one answer autosaved, never submitted."""
        return self.attempt(
            self.user, self.quiz, started=self.now - minutes(12), answers=[self.right(self.q2)]
        )

    def assert_finalized(self, a):
        a.refresh_from_db()
        self.assertEqual(a.submitted_at, a.deadline)
        self.assertEqual(a.duration_ms, 10 * 60 * 1000)
        self.assertEqual((a.score, a.max_score), (3, 5))

    def test_pages_finalize_abandoned_attempts(self):
        for name in ["quiz_detail", "quiz_leaderboard", "quiz_review", "overall_leaderboard"]:
            with self.subTest(name=name):
                Attempt.objects.all().delete()
                a = self.abandoned()
                url = reverse(name) if name == "overall_leaderboard" else self.url(name, self.quiz)
                self.client.get(url)  # an anonymous visitor is enough
                self.assert_finalized(a)

    def test_abandoned_attempt_shows_on_leaderboard(self):
        a = self.abandoned()
        resp = self.client.get(self.url("quiz_leaderboard", self.quiz))
        self.assertEqual([r.pk for r in resp.context["rows"]], [a.pk])
        self.assertEqual(resp.context["in_progress"], 0)

    def test_student_reopening_the_quiz_after_time_is_up_gets_finalized(self):
        a = self.abandoned()
        self.login(self.user)
        resp = self.client.get(self.url("quiz_take", self.quiz))
        self.assertRedirects(resp, self.url("quiz_review", self.quiz))
        self.assert_finalized(a)

    def test_running_attempts_are_left_alone(self):
        a = self.attempt(self.user, self.quiz, started=self.now - minutes(3))
        self.client.get(self.url("quiz_leaderboard", self.quiz))
        a.refresh_from_db()
        self.assertFalse(a.is_submitted)

    def test_other_visitors_do_not_cut_short_the_submit_grace_window(self):
        # Deadline passed 5 seconds ago; the student's own auto-submit is still on its way.
        a = self.attempt(self.user, self.quiz, started=self.now - minutes(10) - seconds(5))
        with at(self.now):
            self.client.get(self.url("quiz_leaderboard", self.quiz))
            self.client.get(self.url("quiz_detail", self.quiz))
            self.client.get(reverse("overall_leaderboard"))
            a.refresh_from_db()
            self.assertFalse(a.is_submitted)
            self.login(self.user)
            self.submit(self.quiz, [self.right(self.q1), self.right(self.q2)])
        a.refresh_from_db()
        self.assertEqual(a.score, 5)
        self.assertEqual(a.submitted_at, a.deadline)

    def test_finalized_once_grace_has_passed(self):
        a = self.attempt(self.user, self.quiz, started=self.now - minutes(10) - seconds(GRACE + 1))
        with at(self.now):
            self.client.get(self.url("quiz_leaderboard", self.quiz))
        a.refresh_from_db()
        self.assertTrue(a.is_submitted)
        self.assertEqual(a.submitted_at, a.deadline)

    def test_closed_quiz_finalizes_with_time_capped_at_close(self):
        quiz = self.make_quiz("closed", open_minutes=30, time_limit_minutes=10)
        started = quiz.closes_at - minutes(3)
        a = self.attempt(self.user, quiz, started=started, answers=[self.right(quiz.questions.first())])
        self.client.get(self.url("quiz_leaderboard", quiz))
        a.refresh_from_db()
        self.assertEqual(a.submitted_at, quiz.closes_at)
        self.assertEqual(a.duration_ms, 3 * 60 * 1000)
        self.assertEqual(a.score, 1)

    def test_nobody_can_read_the_answer_key_and_then_submit_in_the_grace_window(self):
        """The key opens at close; a submit is accepted until close + grace. Those must not overlap."""
        quiz = self.quiz
        a = self.attempt(self.user, quiz, started=quiz.closes_at - minutes(5))
        just_closed = quiz.closes_at + seconds(2)
        with at(just_closed):
            # An accomplice (or a second browser, logged out) opens the answer key...
            resp = self.client.get(self.url("quiz_review", quiz))
            self.assertTrue(resp.context["revealed"])
            # ...and the student then posts the correct answers inside the grace window.
            self.login(self.user)
            self.submit(quiz, [self.right(self.q1), self.right(self.q2)])
        a.refresh_from_db()
        self.assertEqual(a.score, 0)
        self.assertEqual(a.answers.count(), 0)
        self.assertEqual(a.submitted_at, quiz.closes_at)

    def test_key_is_locked_even_at_the_exact_closing_instant(self):
        quiz = self.quiz
        a = self.attempt(self.user, quiz, started=quiz.closes_at - minutes(5))
        with at(quiz.closes_at):
            resp = self.client.get(self.url("quiz_review", quiz))
            self.assertTrue(resp.context["revealed"])
            a.refresh_from_db()
            self.assertTrue(a.is_submitted)

    def test_grace_submit_after_close_still_works_if_nobody_has_opened_the_key(self):
        quiz = self.quiz
        a = self.attempt(self.user, quiz, started=quiz.closes_at - minutes(5))
        with at(quiz.closes_at + seconds(2)):
            self.client.get(self.url("quiz_leaderboard", quiz))
            self.login(self.user)
            self.submit(quiz, [self.right(self.q1)])
        a.refresh_from_db()
        self.assertEqual(a.score, 2)
        self.assertEqual(a.submitted_at, quiz.closes_at)


# --------------------------------------------------------------------------- leaderboards


class LeaderboardTests(Base):
    def setUp(self):
        super().setUp()
        self.quiz = self.make_quiz("live")
        self.u = {n: self.make_user(f"{n}@example.com", n.title()) for n in "abcde"}

    def names(self, resp):
        return [r.user.first_name for r in resp.context["rows"]]

    def test_order_score_then_time_then_earlier_submit(self):
        t = self.now - minutes(2)
        self.scored(self.u["a"], self.quiz, 5, 60_000, t)
        self.scored(self.u["b"], self.quiz, 8, 90_000, t)  # best score wins despite slower
        self.scored(self.u["c"], self.quiz, 5, 40_000, t)  # same score as A, faster
        self.scored(self.u["d"], self.quiz, 5, 60_000, t - seconds(30))  # ties A, submitted earlier
        self.scored(self.u["e"], self.quiz, 0, 1_000, t)
        resp = self.client.get(self.url("quiz_leaderboard", self.quiz))
        self.assertEqual(self.names(resp), ["B", "C", "D", "A", "E"])
        self.assertEqual(
            [a.user.first_name for a in Attempt.objects.filter(quiz=self.quiz)],
            ["B", "C", "D", "A", "E"],
        )

    def test_staff_and_unsubmitted_are_excluded(self):
        staff = self.make_staff()
        self.scored(staff, self.quiz, 10, 1_000)
        self.scored(self.u["a"], self.quiz, 3, 50_000)
        self.attempt(self.u["b"], self.quiz)  # still working
        self.attempt(staff, self.make_quiz("live", title="x"))
        resp = self.client.get(self.url("quiz_leaderboard", self.quiz))
        self.assertEqual(self.names(resp), ["A"])
        self.assertEqual(resp.context["in_progress"], 1)
        self.assertNotContains(resp, "Teacher")
        detail = self.client.get(self.url("quiz_detail", self.quiz))
        self.assertEqual([a.user.first_name for a in detail.context["top"]], ["A"])
        overall = self.client.get(reverse("overall_leaderboard"))
        self.assertEqual([r["user__first_name"] for r in overall.context["rows"]], ["A"])

    def test_detail_page_shows_top_five(self):
        for i, n in enumerate("abcde"):
            self.scored(self.u[n], self.quiz, 10 - i, 1_000)
        self.scored(self.make_user("f@example.com", "F"), self.quiz, 1, 1_000)
        resp = self.client.get(self.url("quiz_detail", self.quiz))
        self.assertEqual([a.user.first_name for a in resp.context["top"]], list("ABCDE"))

    def test_rank_on_review_page(self):
        self.scored(self.u["a"], self.quiz, 9, 10_000)
        self.scored(self.u["b"], self.quiz, 7, 10_000)
        self.scored(self.u["c"], self.quiz, 7, 20_000)
        self.scored(self.make_staff(), self.quiz, 10, 1)
        for name, rank in [("a", 1), ("b", 2), ("c", 3)]:
            self.login(self.u[name])
            resp = self.client.get(self.url("quiz_review", self.quiz))
            self.assertEqual(resp.context["rank"], rank)

    def test_staff_attempt_has_no_rank(self):
        staff = self.make_staff()
        self.scored(staff, self.quiz, 10, 1)
        self.login(staff)
        self.assertIsNone(self.client.get(self.url("quiz_review", self.quiz)).context["rank"])

    def test_leaderboard_of_other_quiz_is_separate(self):
        other = self.make_quiz("live", title="Other")
        self.scored(self.u["a"], self.quiz, 5, 1_000)
        self.scored(self.u["b"], other, 5, 1_000)
        self.assertEqual(self.names(self.client.get(self.url("quiz_leaderboard", self.quiz))), ["A"])
        self.assertEqual(self.names(self.client.get(self.url("quiz_leaderboard", other))), ["B"])

    def test_overall_sums_score_and_time_across_published_quizzes(self):
        day2 = self.make_quiz("closed", title="Day 2", day=2)
        draft = self.make_quiz("draft", title="Draft")
        self.scored(self.u["a"], self.quiz, 4, 60_000)
        self.scored(self.u["a"], day2, 3, 30_000)
        self.scored(self.u["a"], draft, 10, 1_000)  # drafts never count
        self.scored(self.u["b"], self.quiz, 7, 100_000)  # ties A on 7, slower in total
        self.scored(self.u["c"], day2, 8, 500_000)
        self.scored(self.u["d"], self.quiz, 2, 10_000)
        self.scored(self.u["d"], day2, 5, 70_000)  # 7 in 80s: beats A (90s) and B (100s)
        resp = self.client.get(reverse("overall_leaderboard"))
        rows = resp.context["rows"]
        self.assertEqual([r["user__first_name"] for r in rows], ["C", "D", "A", "B"])
        a = rows[2]
        self.assertEqual((a["score"], a["duration_ms"], a["quizzes"]), (7, 90_000, 2))
        self.assertEqual(a["user_id"], self.u["a"].pk)
        self.assertEqual(a["user__username"], "a@example.com")
        self.assertEqual({q.pk for q in resp.context["quizzes"]}, {self.quiz.pk, day2.pk})
        self.assertEqual(resp.context["workshop"], self.workshop)

    def test_overall_ignores_unsubmitted_attempts(self):
        self.attempt(self.u["a"], self.quiz)
        resp = self.client.get(reverse("overall_leaderboard"))
        self.assertEqual(resp.context["rows"], [])

    def test_leaderboard_pages_render_for_everyone(self):
        self.scored(self.u["a"], self.quiz, 4, 61_500)
        for user in [None, self.u["a"], self.make_staff()]:
            if user:
                self.login(user)
            self.assertContains(self.client.get(self.url("quiz_leaderboard", self.quiz)), "1m 01.5s")
            self.assertContains(self.client.get(reverse("overall_leaderboard")), "1m 01.5s")


# --------------------------------------------------------------------------- answer key


class AnswerKeyVisibilityTests(Base):
    """Rows: anonymous / student who hasn't attempted / student who submitted / staff.
    Columns: quiz live / quiz closed."""

    def setUp(self):
        super().setUp()
        self.student = self.make_user()
        self.staff = self.make_staff()

    def review(self, quiz):
        return self.client.get(self.url("quiz_review", quiz))

    def assert_no_key(self, resp):
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context["revealed"])
        self.assertEqual(resp.context["questions"], [])
        body = resp.content.decode()
        self.assertNotIn(SECRET, body)
        for mark in KEY_MARKS:
            self.assertNotIn(mark, body)
        self.assertNotIn("right-", body)

    def assert_key(self, resp, n=2):
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["revealed"])
        self.assertEqual(len(resp.context["questions"]), n)
        self.assertContains(resp, SECRET)
        self.assertContains(resp, "right-")
        for item in resp.context["questions"]:
            self.assertEqual(sum(1 for r in item["choices"] if r["c"].is_correct), 1)

    # ---- live ----
    def test_live_anonymous_gets_no_key(self):
        quiz = self.make_quiz("live")
        self.assertRedirects(self.review(quiz), self.url("quiz_detail", quiz))

    def test_live_student_who_has_not_attempted_gets_no_key(self):
        quiz = self.make_quiz("live")
        self.login(self.student)
        self.assertRedirects(self.review(quiz), self.url("quiz_detail", quiz))

    def test_live_student_still_working_is_sent_back_to_the_quiz(self):
        quiz = self.make_quiz("live")
        self.attempt(self.student, quiz)
        self.login(self.student)
        self.assertRedirects(self.review(quiz), self.url("quiz_take", quiz))

    def test_live_student_who_submitted_sees_only_own_result(self):
        quiz = self.make_quiz("live")
        q1 = quiz.questions.first()
        a = self.attempt(self.student, quiz, answers=[self.right(q1)], submit_at=self.now)
        self.login(self.student)
        resp = self.review(quiz)
        self.assert_no_key(resp)
        self.assertEqual(resp.context["attempt"].pk, a.pk)
        self.assertEqual(resp.context["attempt"].score, 1)
        self.assertEqual(resp.context["rank"], 1)

    def test_live_staff_sees_the_key(self):
        quiz = self.make_quiz("live")
        self.login(self.staff)
        self.assert_key(self.review(quiz))

    def test_upcoming_quiz_reveals_nothing_to_students(self):
        quiz = self.make_quiz("upcoming")
        self.assertRedirects(self.review(quiz), self.url("quiz_detail", quiz))
        self.login(self.student)
        self.assertRedirects(self.review(quiz), self.url("quiz_detail", quiz))

    # ---- closed ----
    def test_closed_everyone_sees_the_key(self):
        quiz = self.make_quiz("closed")
        q1 = quiz.questions.first()
        submitted = self.make_user("done@example.com", "Done")
        self.attempt(
            submitted,
            quiz,
            started=quiz.opens_at + minutes(1),
            answers=[self.wrong(q1)],
            submit_at=quiz.opens_at + minutes(2),
        )
        self.assert_key(self.review(quiz))  # anonymous
        for user in [self.student, submitted, self.staff]:
            with self.subTest(user=user.username):
                self.login(user)
                self.assert_key(self.review(quiz))

    def test_closed_review_marks_own_picks(self):
        quiz = self.make_quiz("closed")
        q1, q2 = quiz.questions.all()
        self.attempt(
            self.student,
            quiz,
            started=quiz.opens_at + minutes(1),
            answers=[self.right(q1)],
            submit_at=quiz.opens_at + minutes(2),
        )
        other = self.make_user("o@example.com")
        self.attempt(
            other,
            quiz,
            started=quiz.opens_at + minutes(1),
            answers=[self.wrong(q1)],
            submit_at=quiz.opens_at + minutes(2),
        )
        self.login(self.student)
        first, second = self.review(quiz).context["questions"]
        self.assertTrue(first["got_it"] and first["answered"])
        self.assertFalse(second["got_it"] or second["answered"])
        by_choice = {r["c"].pk: r for r in first["choices"]}
        self.assertTrue(by_choice[self.right(q1).pk]["picked"])
        self.assertEqual(by_choice[self.right(q1).pk]["pct"], 50)
        self.assertEqual(by_choice[self.wrong(q1).pk]["pct"], 50)
        self.assertEqual(sum(r["pct"] for r in second["choices"]), 0)

    def test_key_opens_exactly_when_the_quiz_closes(self):
        quiz = self.make_quiz("live")
        self.attempt(self.student, quiz, submit_at=self.now)
        self.login(self.student)
        with at(quiz.closes_at - seconds(1)):
            self.assert_no_key(self.review(quiz))
        with at(quiz.closes_at):
            self.assert_key(self.review(quiz))

    # ---- other pages must not leak while live ----
    def test_no_leak_on_other_pages_while_live(self):
        quiz = self.make_quiz("live")
        other = self.make_user("o@example.com")
        self.attempt(other, quiz, answers=[self.right(quiz.questions.first())], submit_at=self.now)
        self.attempt(self.student, quiz)
        self.login(self.student)
        pages = [
            self.url("quiz_take", quiz),
            self.url("quiz_detail", quiz),
            self.url("quiz_leaderboard", quiz),
            reverse("home"),
            reverse("overall_leaderboard"),
            reverse("workshop_detail", args=[self.workshop.slug]),
        ]
        for url in pages:
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                body = resp.content.decode()
                self.assertNotIn(SECRET, body)
                for mark in KEY_MARKS:
                    self.assertNotIn(mark, body)

    def test_take_page_lists_choices_without_marking_the_right_one(self):
        quiz = self.make_quiz("live", n_questions=1)
        q = quiz.questions.get()
        self.attempt(self.student, quiz)
        self.login(self.student)
        body = self.client.get(self.url("quiz_take", quiz)).content.decode()
        for choice in q.choices.all():
            self.assertIn(choice.text, body)
        # Every choice is rendered with identical markup apart from its id and text.
        chunks = body.split('<label class="choice">')[1:]
        self.assertEqual(len(chunks), 3)
        normalised = set()
        for chunk, choice in zip(chunks, q.choices.all()):
            chunk = chunk.split("</label>")[0]
            normalised.add(chunk.replace(choice.text, "TEXT").replace(f'"{choice.pk}"', '"ID"'))
        self.assertEqual(len(normalised), 1)


# --------------------------------------------------------------------------- import


VALID_IMPORT = """
Q: What is a token?
* A chunk of text
- A password
- A sentence
E: Models read tokens.

q: Second question?
- No
* Yes
"""


class ParseQuestionsTests(TestCase):
    def errors(self, text):
        return parse_questions(text)[1]

    def test_valid(self):
        questions, errors = parse_questions(VALID_IMPORT)
        self.assertEqual(errors, [])
        self.assertEqual(len(questions), 2)
        first, second = questions
        self.assertEqual(first["text"], "What is a token?")
        self.assertEqual(
            first["choices"],
            [("A chunk of text", True), ("A password", False), ("A sentence", False)],
        )
        self.assertEqual(first["explanation"], "Models read tokens.")
        self.assertEqual(second["text"], "Second question?")
        self.assertEqual(second["choices"], [("No", False), ("Yes", True)])
        self.assertEqual(second["explanation"], "")

    def test_windows_line_endings_and_indentation(self):
        questions, errors = parse_questions("  Q: A?\r\n\t* yes\r\n  - no\r\n")
        self.assertEqual(errors, [])
        self.assertEqual(questions[0]["choices"], [("yes", True), ("no", False)])

    def test_empty_input(self):
        self.assertEqual(self.errors(""), ["No questions found."])
        self.assertEqual(self.errors("\n  \n"), ["No questions found."])

    def test_content_before_first_question(self):
        errors = self.errors("* stray choice\nQ: A?\n* y\n- n")
        self.assertEqual(len(errors), 1)
        self.assertIn("Line 1", errors[0])
        self.assertIn("Q:", errors[0])

    def test_unrecognised_line(self):
        errors = self.errors("Q: A?\n* y\n- n\nthis line is junk")
        self.assertEqual(len(errors), 1)
        self.assertIn("Line 4", errors[0])

    def test_empty_question_text(self):
        errors = self.errors("Q:\n* y\n- n")
        self.assertEqual(len(errors), 1)
        self.assertIn("question text is empty", errors[0])

    def test_too_few_choices(self):
        errors = self.errors("Q: A?\n* only")
        self.assertEqual(len(errors), 1)
        self.assertIn("at least 2 choices", errors[0])

    def test_no_correct_choice(self):
        errors = self.errors("Q: A?\n- a\n- b")
        self.assertEqual(len(errors), 1)
        self.assertIn("exactly one", errors[0])

    def test_two_correct_choices(self):
        errors = self.errors("Q: A?\n* a\n* b\n- c")
        self.assertEqual(len(errors), 1)
        self.assertIn("exactly one", errors[0])

    def test_empty_choice(self):
        errors = self.errors("Q: A?\n* a\n-\n- c")
        self.assertEqual(len(errors), 1)
        self.assertIn("a choice is empty", errors[0])

    def test_overlong_choice(self):
        errors = self.errors("Q: A?\n* a\n- " + "x" * 501)
        self.assertEqual(len(errors), 1)
        self.assertIn("500", errors[0])

    def test_errors_name_the_line_of_the_question(self):
        errors = self.errors("Q: fine?\n* y\n- n\n\nQ: broken?\n- a\n- b")
        self.assertEqual(len(errors), 1)
        self.assertIn("line 5", errors[0])

    def test_all_problems_are_reported_together(self):
        errors = self.errors("junk\nQ:\n* a")
        self.assertEqual(len(errors), 3)


class ImportViewTests(Base):
    def setUp(self):
        super().setUp()
        self.quiz = self.make_quiz("draft", n_questions=0)
        self.url_ = reverse("import_questions", args=[self.quiz.pk])

    def post(self, text=VALID_IMPORT, **extra):
        return self.client.post(self.url_, {"text": text, **extra})

    def test_anonymous_and_students_are_refused(self):
        for user in [None, self.make_user()]:
            if user:
                self.login(user)
            for resp in [self.client.get(self.url_), self.post()]:
                self.assertEqual(resp.status_code, 302)
                self.assertIn("/admin/login/", resp["Location"])
        self.assertEqual(Question.objects.count(), 0)

    def test_staff_can_open_the_page(self):
        self.login(self.make_staff())
        self.assertEqual(self.client.get(self.url_).status_code, 200)

    def test_valid_import_creates_questions_and_choices(self):
        self.login(self.make_staff())
        resp = self.post()
        self.assertRedirects(
            resp, reverse("admin:quiz_quiz_change", args=[self.quiz.pk]), fetch_redirect_response=False
        )
        first, second = self.quiz.questions.all()
        self.assertEqual(first.text, "What is a token?")
        self.assertEqual(first.explanation, "Models read tokens.")
        self.assertEqual((first.order, second.order), (1, 2))
        self.assertEqual(first.points, 1)
        self.assertEqual(
            list(first.choices.values_list("text", "is_correct")),
            [("A chunk of text", True), ("A password", False), ("A sentence", False)],
        )
        self.assertEqual(self.right(second).text, "Yes")

    def test_import_is_all_or_nothing(self):
        self.login(self.make_staff())
        resp = self.post("Q: fine?\n* y\n- n\n\nQ: broken?\n- a\n- b")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context["errors"]), 1)
        self.assertEqual(Question.objects.count(), 0)
        self.assertEqual(Choice.objects.count(), 0)

    def test_blank_text_is_a_form_error(self):
        self.login(self.make_staff())
        resp = self.post("   ")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text", resp.context["form"].errors)

    def test_import_appends_by_default(self):
        self.add_question(self.quiz, order=1, text="Existing?")
        self.login(self.make_staff())
        self.post()
        self.assertEqual(
            list(self.quiz.questions.values_list("text", "order")),
            [("Existing?", 1), ("What is a token?", 2), ("Second question?", 3)],
        )

    def test_replace_removes_existing_questions(self):
        self.add_question(self.quiz, order=1, text="Existing?")
        self.login(self.make_staff())
        self.post(replace="on")
        self.assertEqual(
            list(self.quiz.questions.values_list("text", flat=True)),
            ["What is a token?", "Second question?"],
        )

    def test_failed_replace_keeps_existing_questions(self):
        self.add_question(self.quiz, order=1, text="Existing?")
        self.login(self.make_staff())
        self.post("Q: broken?\n- a\n- b", replace="on")
        self.assertEqual(list(self.quiz.questions.values_list("text", flat=True)), ["Existing?"])

    def test_import_regrades_existing_attempts(self):
        q = self.add_question(self.quiz, order=1)
        student = self.make_user()
        a = self.attempt(student, self.quiz, answers=[self.right(q)], submit_at=self.now)
        self.assertEqual((a.score, a.max_score), (1, 1))
        self.login(self.make_staff())
        self.post()
        a.refresh_from_db()
        self.assertEqual((a.score, a.max_score), (1, 3))

    def test_unknown_quiz_is_404(self):
        self.login(self.make_staff())
        self.assertEqual(self.client.get(reverse("import_questions", args=[99999])).status_code, 404)


# --------------------------------------------------------------------------- regrade


class RegradeTests(Base):
    def setUp(self):
        super().setUp()
        self.quiz = self.make_quiz("closed", n_questions=0)
        self.q1 = self.add_question(self.quiz, points=2, order=1)
        self.q2 = self.add_question(self.quiz, points=3, order=2)
        self.old_right, self.new_right = self.right(self.q1), self.wrong(self.q1)
        start, end = self.quiz.opens_at + minutes(1), self.quiz.opens_at + minutes(2)
        self.a = self.attempt(
            self.make_user("a@example.com"), self.quiz, start, [self.old_right, self.right(self.q2)], end
        )
        self.b = self.attempt(self.make_user("b@example.com"), self.quiz, start, [self.new_right], end)
        self.pending = self.attempt(self.make_user("c@example.com"), self.quiz, start, [self.new_right])

    def fix_key(self):
        Choice.objects.filter(pk=self.old_right.pk).update(is_correct=False)
        Choice.objects.filter(pk=self.new_right.pk).update(is_correct=True)

    def scores(self):
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        return self.a.score, self.b.score

    def test_scores_before_regrade_are_unchanged_by_editing_the_key(self):
        self.assertEqual(self.scores(), (5, 0))
        self.fix_key()
        self.assertEqual(self.scores(), (5, 0))

    def test_regrade_recomputes_scores(self):
        self.fix_key()
        self.quiz.regrade()
        self.assertEqual(self.scores(), (3, 2))

    def test_regrade_keeps_times_and_skips_unsubmitted(self):
        before = (self.a.submitted_at, self.a.duration_ms)
        self.fix_key()
        self.quiz.regrade()
        self.a.refresh_from_db()
        self.pending.refresh_from_db()
        self.assertEqual((self.a.submitted_at, self.a.duration_ms), before)
        self.assertFalse(self.pending.is_submitted)
        self.assertEqual(self.pending.score, 0)

    def test_regrade_picks_up_changed_points(self):
        Question.objects.filter(pk=self.q2.pk).update(points=10)
        self.quiz.regrade()
        self.a.refresh_from_db()
        self.assertEqual((self.a.score, self.a.max_score), (12, 12))

    def test_admin_regrade_action(self):
        self.fix_key()
        self.login(self.make_staff())
        resp = self.client.post(
            reverse("admin:quiz_quiz_changelist"),
            {"action": "regrade", "_selected_action": [self.quiz.pk]},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.scores(), (3, 2))

    def test_leaderboard_follows_the_regrade(self):
        self.fix_key()
        self.quiz.regrade()
        resp = self.client.get(self.url("quiz_leaderboard", self.quiz))
        self.assertEqual([r.pk for r in resp.context["rows"]][:2], [self.a.pk, self.b.pk])
        self.assertEqual([r.score for r in resp.context["rows"]][:2], [3, 2])


# --------------------------------------------------------------------------- template filters


class FilterTests(TestCase):
    def test_duration(self):
        cases = [
            (0, "0.0s"),
            (999, "1.0s"),
            (1500, "1.5s"),
            (59_940, "59.9s"),
            (60_000, "1m 00.0s"),
            (61_500, "1m 01.5s"),
            (1_234_567, "20m 34.6s"),
            (600_000, "10m 00.0s"),
            ("2500", "2.5s"),
        ]
        for ms, expected in cases:
            with self.subTest(ms=ms):
                self.assertEqual(duration(ms), expected)

    def test_duration_never_shows_sixty_seconds(self):
        # 59.96s must not print as "60.0s", nor 119.96s as "1m 60.0s".
        self.assertEqual(duration(59_960), "1m 00.0s")
        self.assertEqual(duration(119_960), "2m 00.0s")

    def test_duration_bad_input(self):
        self.assertEqual(duration(None), "")
        self.assertEqual(duration("abc"), "")
        self.assertEqual(duration(""), "")

    def test_display_name(self):
        self.assertEqual(display_name(User(first_name="Asha Rai", username="a@x.com")), "Asha Rai")
        self.assertEqual(display_name(User(first_name="", username="asha@x.com")), "asha")


# --------------------------------------------------------------------------- admin


class AdminTests(Base):
    def setUp(self):
        super().setUp()
        self.staff = self.make_staff()
        self.quiz = self.make_quiz("live")
        self.q1 = self.quiz.questions.first()
        self.student = self.make_user("asha@example.com", "Asha Rai")
        self.done = self.attempt(self.student, self.quiz, answers=[self.right(self.q1)], submit_at=self.now)
        self.login(self.staff)

    def changelist(self, model, **params):
        return self.client.get(reverse(f"admin:{model}_changelist"), params)

    def test_changelists_load(self):
        for model in ["auth_user", "quiz_quiz", "quiz_question", "quiz_attempt", "quiz_workshop"]:
            with self.subTest(model=model):
                self.assertEqual(self.changelist(model).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 200)

    def test_change_and_add_pages_load(self):
        pages = [
            reverse("admin:auth_user_change", args=[self.student.pk]),
            reverse("admin:auth_user_add"),
            reverse("admin:auth_user_delete", args=[self.student.pk]),
            reverse("admin:auth_user_password_change", args=[self.student.pk]),
            reverse("admin:quiz_quiz_change", args=[self.quiz.pk]),
            reverse("admin:quiz_quiz_add"),
            reverse("admin:quiz_question_change", args=[self.q1.pk]),
            reverse("admin:quiz_attempt_change", args=[self.done.pk]),
            reverse("admin:quiz_workshop_change", args=[self.workshop.pk]),
            reverse("admin:quiz_workshop_add"),
        ]
        for url in pages:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_admin_is_staff_only(self):
        self.login(self.student)
        resp = self.changelist("auth_user")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/login/", resp["Location"])

    def test_user_list_shows_name_email_and_totals(self):
        second = self.make_quiz("live", title="Second")
        self.scored(self.student, second, 4, 1_000)
        self.attempt(self.student, self.make_quiz("live", title="Third"))  # unsubmitted: not counted
        resp = self.changelist("auth_user")
        self.assertContains(resp, "Asha Rai")
        self.assertContains(resp, "asha@example.com")
        row = next(u for u in resp.context["cl"].result_list if u.pk == self.student.pk)
        self.assertEqual(row.n_submitted, 2)
        self.assertEqual(row.sum_score, 5)
        admin_row = next(u for u in resp.context["cl"].result_list if u.pk == self.staff.pk)
        self.assertEqual(admin_row.n_submitted, 0)

    def test_user_search_and_staff_filter(self):
        self.make_user("bina@example.com", "Bina Thapa")
        by_name = self.changelist("auth_user", q="bina tha")
        self.assertEqual([u.username for u in by_name.context["cl"].result_list], ["bina@example.com"])
        by_email = self.changelist("auth_user", q="asha@")
        self.assertEqual([u.username for u in by_email.context["cl"].result_list], ["asha@example.com"])
        staff_only = self.changelist("auth_user", is_staff__exact=1)
        self.assertEqual([u.pk for u in staff_only.context["cl"].result_list], [self.staff.pk])
        students = self.changelist("auth_user", is_staff__exact=0)
        self.assertEqual(len(students.context["cl"].result_list), 2)

    def test_user_list_query_count_does_not_grow_with_users(self):
        def count():
            with self.assertNumQueries(FuzzyInt(0, 50)) as ctx:
                self.changelist("auth_user")
            return len(ctx.captured_queries)

        before = count()
        for i in range(15):
            u = self.make_user(f"u{i}@example.com", f"User {i}")
            self.scored(u, self.quiz, i, 1_000)
        self.assertEqual(count(), before)

    def test_quiz_and_attempt_lists_do_not_query_per_row(self):
        def count(model):
            with self.assertNumQueries(FuzzyInt(0, 60)) as ctx:
                self.changelist(model)
            return len(ctx.captured_queries)

        before = {m: count(m) for m in ["quiz_quiz", "quiz_attempt", "quiz_question"]}
        for i in range(6):
            quiz = self.make_quiz("live", title=f"Extra {i}")
            self.scored(self.make_user(f"x{i}@example.com"), quiz, 1, 1)
        for model, n in before.items():
            with self.subTest(model=model):
                self.assertEqual(count(model), n)

    def test_staff_can_delete_a_student(self):
        resp = self.client.post(
            reverse("admin:auth_user_delete", args=[self.student.pk]), {"post": "yes"}
        )
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(User.objects.filter(pk=self.student.pk).exists())
        self.assertFalse(Attempt.objects.filter(pk=self.done.pk).exists())

    def test_staff_can_reset_a_password(self):
        resp = self.client.post(
            reverse("admin:auth_user_password_change", args=[self.student.pk]),
            {"password1": "brand-new-pass-1", "password2": "brand-new-pass-1"},
        )
        self.assertEqual(resp.status_code, 302)
        self.student.refresh_from_db()
        self.assertTrue(self.student.check_password("brand-new-pass-1"))

    def test_reset_attempts_action_only_clears_selected_quizzes(self):
        other = self.make_quiz("live", title="Other")
        kept = self.scored(self.student, other, 1, 1)
        resp = self.client.post(
            reverse("admin:quiz_quiz_changelist"),
            {"action": "reset_attempts", "_selected_action": [self.quiz.pk]},
        )
        # first a confirmation page, and nothing is deleted yet
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Delete all attempts?")
        self.assertTrue(Attempt.objects.filter(quiz=self.quiz).exists())
        resp = self.client.post(
            reverse("admin:quiz_quiz_changelist"),
            {"action": "reset_attempts", "_selected_action": [self.quiz.pk], "confirm": "yes"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(Attempt.objects.filter(quiz=self.quiz).exists())
        self.assertFalse(Answer.objects.filter(attempt__quiz=self.quiz).exists())
        self.assertTrue(Attempt.objects.filter(pk=kept.pk).exists())
        self.assertEqual(self.quiz.questions.count(), 2)
        # the student can now take it again
        self.login(self.student)
        self.client.post(self.url("quiz_start", self.quiz))
        self.assertFalse(Attempt.objects.get(user=self.student, quiz=self.quiz).is_submitted)

    def test_open_now_action(self):
        draft = self.make_quiz("draft", opens_at=self.now + minutes(600))
        self.client.post(
            reverse("admin:quiz_quiz_changelist"),
            {"action": "open_now", "_selected_action": [draft.pk]},
        )
        draft.refresh_from_db()
        self.assertEqual(draft.status, "live")

    def test_quiz_can_be_created_in_admin_with_any_day_number(self):
        resp = self.client.post(
            reverse("admin:quiz_quiz_add"),
            {
                "workshop": self.workshop.pk,
                "title": "Session nine",
                "description": "",
                "day": "9",
                "opens_at_0": "2030-01-01",
                "opens_at_1": "10:00:00",
                "open_minutes": "15",
                "time_limit_minutes": "10",
                "questions-TOTAL_FORMS": "0",
                "questions-INITIAL_FORMS": "0",
                "questions-MIN_NUM_FORMS": "0",
                "questions-MAX_NUM_FORMS": "1000",
            },
        )
        self.assertEqual(resp.status_code, 302, getattr(resp, "context", None) and resp.context["adminform"].errors)
        self.assertEqual(Quiz.objects.get(title="Session nine").day, 9)

    def test_duplicate_workshop_action(self):
        self.q1.points = 4
        self.q1.save()
        resp = self.client.post(
            reverse("admin:quiz_workshop_changelist"),
            {"action": "duplicate", "_selected_action": [self.workshop.pk]},
        )
        self.assertEqual(resp.status_code, 302)
        copy = Workshop.objects.get(slug="genai-workshop-copy")
        self.assertFalse(copy.is_active)
        self.assertEqual(copy.name, f"{self.workshop.name} (copy)")
        new_quiz = copy.quizzes.get()
        self.assertNotEqual(new_quiz.pk, self.quiz.pk)
        self.assertFalse(new_quiz.is_published)
        self.assertEqual(new_quiz.title, self.quiz.title)
        self.assertEqual(new_quiz.time_limit_minutes, self.quiz.time_limit_minutes)
        self.assertEqual(
            list(new_quiz.questions.values_list("text", "points", "order", "explanation")),
            list(self.quiz.questions.values_list("text", "points", "order", "explanation")),
        )
        for old, new in zip(self.quiz.questions.all(), new_quiz.questions.all()):
            self.assertEqual(
                list(old.choices.values_list("text", "is_correct")),
                list(new.choices.values_list("text", "is_correct")),
            )
        self.assertEqual(new_quiz.attempts.count(), 0)
        # the original is untouched
        self.assertEqual(self.workshop.quizzes.count(), 1)
        self.assertEqual(self.quiz.attempts.count(), 1)
        self.assertEqual(self.quiz.questions.count(), 2)

    def test_duplicating_twice_gets_distinct_slugs(self):
        first = duplicate_workshop(self.workshop)
        second = duplicate_workshop(self.workshop)
        self.assertEqual({first.slug, second.slug}, {"genai-workshop-copy", "genai-workshop-copy-2"})


class FuzzyInt(int):
    """assertNumQueries bound that only checks an upper limit (the exact count is compared separately)."""

    def __new__(cls, lowest, highest):
        obj = super().__new__(cls, highest)
        obj.lowest, obj.highest = lowest, highest
        return obj

    def __eq__(self, other):
        return self.lowest <= other <= self.highest

    __hash__ = int.__hash__

    def __repr__(self):
        return f"[{self.lowest}..{self.highest}]"


# --------------------------------------------------------------------------- workshops


class WorkshopTests(Base):
    def setUp(self):
        super().setUp()
        self.other = Workshop.objects.create(
            name="Data Engineering Bootcamp",
            slug="data-eng",
            starts_on=timezone.localdate() - timedelta(days=30),
        )

    # ---- migration + model ----
    def test_migration_created_the_default_workshop(self):
        self.assertEqual(self.workshop.name, "Practical Generative AI Workshop")
        self.assertTrue(self.workshop.is_active)
        self.assertEqual(self.workshop.starts_on, timezone.localdate())

    def test_model_basics(self):
        self.assertEqual(str(self.other), "Data Engineering Bootcamp")
        self.assertEqual(list(Workshop.objects.all()), [self.workshop, self.other])  # newest first
        self.assertFalse(hasattr(Quiz, "DAY_CHOICES"))
        quiz = self.make_quiz("live", day=12)
        quiz.full_clean()
        self.assertEqual(quiz.day, 12)

    def test_deleting_a_workshop_deletes_its_quizzes(self):
        quiz = self.make_quiz("live", workshop=self.other)
        self.other.delete()
        self.assertFalse(Quiz.objects.filter(pk=quiz.pk).exists())

    # ---- current workshop ----
    def test_current_prefers_a_live_quiz(self):
        self.make_quiz("upcoming", workshop=self.workshop)
        self.make_quiz("live", workshop=self.other)
        self.assertEqual(Workshop.current(), self.other)

    def test_current_falls_back_to_nearest_upcoming_quiz(self):
        self.make_quiz("upcoming", workshop=self.workshop, opens_at=self.now + minutes(500))
        self.make_quiz("upcoming", workshop=self.other, opens_at=self.now + minutes(20))
        self.make_quiz("closed", workshop=self.workshop)
        self.assertEqual(Workshop.current(), self.other)

    def test_current_falls_back_to_most_recent_start(self):
        self.make_quiz("closed", workshop=self.other)
        self.assertEqual(Workshop.current(), self.workshop)
        self.workshop.starts_on = timezone.localdate() - timedelta(days=90)
        self.workshop.save()
        self.assertEqual(Workshop.current(), self.other)

    def test_current_ignores_drafts_and_inactive_workshops(self):
        self.make_quiz("draft", workshop=self.other)  # draft, timed as live
        self.assertEqual(Workshop.current(), self.workshop)
        hidden = Workshop.objects.create(name="Hidden", slug="hidden", is_active=False)
        self.make_quiz("live", workshop=hidden)
        self.assertEqual(Workshop.current(), self.workshop)

    def test_current_is_none_without_active_workshops(self):
        Workshop.objects.update(is_active=False)
        self.assertIsNone(Workshop.current())
        Workshop.objects.all().delete()
        self.assertIsNone(Workshop.current())

    # ---- pages ----
    def test_home_shows_the_only_active_workshop(self):
        # With several active workshops "/" is the index: see WorkshopsIndexTests.
        self.make_quiz("live", workshop=self.workshop, title="GenAI quiz title")
        self.make_quiz("live", workshop=self.other, title="Pipelines quiz title")
        self.workshop.is_active = False
        self.workshop.save()
        resp = self.client.get(reverse("home"))
        self.assertTemplateUsed(resp, "quiz/home.html")
        self.assertEqual(resp.context["workshop"], self.other)
        self.assertEqual(resp.context["current_workshop"], self.other)
        self.assertEqual(resp.context["other_workshops"], [])
        self.assertFalse(resp.context["multiple_workshops"])
        self.assertEqual(resp.context["featured"].title, "Pipelines quiz title")
        self.assertContains(resp, "Pipelines quiz title")
        self.assertNotContains(resp, "GenAI quiz title")

    def test_workshop_detail_shows_that_workshop(self):
        self.make_quiz("upcoming", workshop=self.workshop, title="GenAI quiz title")
        self.make_quiz("live", workshop=self.other, title="Pipelines quiz title")
        resp = self.client.get(reverse("workshop_detail", args=["genai-workshop"]))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "quiz/home.html")
        self.assertEqual(resp.context["workshop"], self.workshop)
        self.assertEqual(resp.context["current_workshop"], self.other)
        self.assertEqual(resp.context["other_workshops"], [self.other])
        self.assertTrue(resp.context["multiple_workshops"])
        self.assertEqual(resp.context["featured"].title, "GenAI quiz title")
        self.assertContains(resp, "GenAI quiz title")
        self.assertNotContains(resp, "Pipelines quiz title")
        for key in ["days", "featured_attempt", "any_closed"]:
            self.assertIn(key, resp.context)

    def test_days_come_from_the_quizzes_that_exist(self):
        self.make_quiz("closed", workshop=self.other, day=2, title="two")
        self.make_quiz("live", workshop=self.other, day=7, title="seven-a")
        self.make_quiz("upcoming", workshop=self.other, day=7, title="seven-b")
        self.make_quiz("draft", workshop=self.other, day=9, title="nine (draft)")
        resp = self.client.get(reverse("workshop_detail", args=["data-eng"]))
        days = resp.context["days"]
        self.assertEqual([(d["day"], d["label"]) for d in days], [(2, "Day 2"), (7, "Day 7")])
        self.assertEqual([i["quiz"].title for i in days[1]["items"]], ["seven-a", "seven-b"])
        self.assertTrue(resp.context["any_closed"])
        self.assertEqual(resp.context["featured"].title, "seven-a")
        self.assertEqual(resp.context["featured"].n_questions, 2)

    def test_home_carries_the_students_attempts(self):
        user = self.make_user()
        quiz = self.make_quiz("live")
        a = self.attempt(user, quiz)
        self.attempt(user, self.make_quiz("live", workshop=self.other))  # not this page's
        self.login(user)
        resp = self.client.get(reverse("workshop_detail", args=["genai-workshop"]))
        self.assertEqual(resp.context["featured_attempt"].pk, a.pk)
        self.assertEqual(len(resp.context["days"][0]["items"]), 1)
        self.assertEqual(resp.context["days"][0]["items"][0]["attempt"].pk, a.pk)

    def test_inactive_workshop_pages(self):
        self.other.is_active = False
        self.other.save()
        urls = [
            reverse("workshop_detail", args=["data-eng"]),
            reverse("workshop_leaderboard", args=["data-eng"]),
        ]
        for user, expected in [(None, 404), (self.make_user(), 404), (self.make_staff(), 200)]:
            if user:
                self.login(user)
            for url in urls:
                with self.subTest(url=url, user=user):
                    self.assertEqual(self.client.get(url).status_code, expected)
        self.client.logout()
        resp = self.client.get(reverse("home"))
        self.assertEqual(resp.context["other_workshops"], [])

    def test_unknown_workshop_is_404(self):
        self.assertEqual(self.client.get(reverse("workshop_detail", args=["nope"])).status_code, 404)
        self.assertEqual(self.client.get(reverse("workshop_leaderboard", args=["nope"])).status_code, 404)

    def test_pages_work_with_no_workshops_at_all(self):
        Workshop.objects.all().delete()
        for name in ["home", "overall_leaderboard", "login", "signup"]:
            with self.subTest(name=name):
                resp = self.client.get(reverse(name))
                self.assertEqual(resp.status_code, 200)
                self.assertIsNone(resp.context["current_workshop"])
        resp = self.client.get(reverse("home"))
        self.assertIsNone(resp.context["workshop"])
        self.assertEqual(resp.context["days"], [])
        self.assertIsNone(resp.context["featured"])
        self.assertEqual(self.client.get(reverse("overall_leaderboard")).context["rows"], [])

    def test_current_workshop_is_in_every_page_context_but_not_admin(self):
        quiz = self.make_quiz("live")
        resp = self.client.get(self.url("quiz_detail", quiz))
        self.assertEqual(resp.context["current_workshop"], self.workshop)
        self.assertEqual(resp.context["quiz"].workshop, self.workshop)
        self.login(self.make_staff())
        admin_page = self.client.get(reverse("admin:index"))
        self.assertNotIn("current_workshop", admin_page.context)

    def test_pages_look_up_the_current_workshop_once(self):
        self.make_quiz("live")
        for url in [reverse("home"), reverse("overall_leaderboard"),
                    reverse("workshop_detail", args=["data-eng"])]:
            with mock.patch.object(Workshop, "current", wraps=Workshop.current) as spy:
                self.client.get(url)
                self.assertEqual(spy.call_count, 1, url)

    # ---- standings are per workshop ----
    def test_standings_are_isolated_per_workshop(self):
        asha = self.make_user("asha@example.com", "Asha")
        bina = self.make_user("bina@example.com", "Bina")
        genai = self.make_quiz("live", workshop=self.workshop)
        data = self.make_quiz("closed", workshop=self.other)
        self.scored(asha, genai, 5, 10_000)
        self.scored(asha, data, 2, 10_000)  # same account, both workshops
        self.scored(bina, data, 9, 10_000)

        def rows(resp):
            return [(r["user__first_name"], r["score"], r["quizzes"]) for r in resp.context["rows"]]

        current = self.client.get(reverse("overall_leaderboard"))
        self.assertEqual(current.context["workshop"], self.workshop)
        self.assertEqual(rows(current), [("Asha", 5, 1)])
        self.assertEqual([q.pk for q in current.context["quizzes"]], [genai.pk])

        mine = self.client.get(reverse("workshop_leaderboard", args=["genai-workshop"]))
        self.assertTemplateUsed(mine, "quiz/overall.html")
        self.assertEqual(rows(mine), [("Asha", 5, 1)])

        theirs = self.client.get(reverse("workshop_leaderboard", args=["data-eng"]))
        self.assertEqual(theirs.context["workshop"], self.other)
        self.assertEqual(rows(theirs), [("Bina", 9, 1), ("Asha", 2, 1)])
        self.assertEqual([q.pk for q in theirs.context["quizzes"]], [data.pk])

    def test_quiz_urls_stay_keyed_by_quiz_id_across_workshops(self):
        quiz = self.make_quiz("live", workshop=self.other)
        user = self.make_user()
        self.login(user)
        self.client.post(self.url("quiz_start", quiz))
        q = quiz.questions.first()
        self.submit(quiz, [self.right(q)])
        self.assertEqual(Attempt.objects.get(user=user, quiz=quiz).score, 1)

    # ---- seed command ----
    def test_seed_command_attaches_quizzes_to_the_default_workshop(self):
        elsewhere = self.make_quiz("live", workshop=self.other, title="Keep me")
        call_command("seed_workshop", stdout=mock.Mock())
        self.assertEqual(self.workshop.quizzes.count(), 3)
        self.assertEqual(Workshop.objects.count(), 2)
        for quiz in self.workshop.quizzes.all():
            self.assertGreater(quiz.questions.count(), 0)
            for question in quiz.questions.all():
                self.assertEqual(question.choices.filter(is_correct=True).count(), 1)
        call_command("seed_workshop", stdout=mock.Mock())  # second run is a no-op
        self.assertEqual(self.workshop.quizzes.count(), 3)
        call_command("seed_workshop", "--reset", stdout=mock.Mock())
        self.assertEqual(self.workshop.quizzes.count(), 3)
        self.assertTrue(Quiz.objects.filter(pk=elsewhere.pk).exists())

    def test_seed_command_recreates_a_missing_default_workshop(self):
        Workshop.objects.all().delete()
        call_command("seed_workshop", stdout=mock.Mock())
        self.assertEqual(Workshop.objects.get().slug, "genai-workshop")
        self.assertEqual(Quiz.objects.count(), 3)


# --------------------------------------------------------------------------- shared ranks


def ranks(rows):
    """[(name, rank, tied)] of leaderboard rows (attempts) or standings rows (dicts)."""
    out = []
    for r in rows:
        if isinstance(r, dict):
            out.append((r["name"], r["rank"], r["tied"]))
        else:
            out.append((r.user.first_name, r.rank, r.tied))
    return out


class SharedRankTests(Base):
    """Same score and same time as shown on the board share a rank: 1, 1, 3."""

    def setUp(self):
        super().setUp()
        self.quiz = self.make_quiz("live")
        self.u = {n: self.make_user(f"{n}@example.com", n.title()) for n in "abcde"}

    def board(self):
        return self.client.get(self.url("quiz_leaderboard", self.quiz)).context["rows"]

    def review_rank(self, name):
        self.login(self.u[name])
        return self.client.get(self.url("quiz_review", self.quiz)).context["rank"]

    def test_score_and_time_tie_is_one_one_three(self):
        t = self.now - minutes(2)
        self.scored(self.u["a"], self.quiz, 5, 60_000, t)
        self.scored(self.u["b"], self.quiz, 5, 60_000, t - seconds(30))  # earlier: listed first
        self.scored(self.u["c"], self.quiz, 4, 10_000, t)
        self.assertEqual(self.board() and ranks(self.board()),
                         [("B", 1, True), ("A", 1, True), ("C", 3, False)])

    def test_same_displayed_tenth_shares_a_rank_even_if_ms_differ(self):
        from .views import ranked_attempts

        self.scored(self.u["a"], self.quiz, 5, 41_249)  # 41.2s
        self.scored(self.u["b"], self.quiz, 5, 41_150)  # 41.2s
        self.scored(self.u["c"], self.quiz, 5, 41_250)  # 41.3s
        self.scored(self.u["d"], self.quiz, 5, 41_149)  # 41.1s
        rows = ranked_attempts(self.quiz)
        self.assertEqual(ranks(rows), [("D", 1, False), ("B", 2, True), ("A", 2, True), ("C", 4, False)])
        # What the student reads on the board agrees with the rank they are given.
        shown = {a.user.first_name: duration(a.duration_ms) for a in rows}
        self.assertEqual(shown, {"D": "41.1s", "B": "41.2s", "A": "41.2s", "C": "41.3s"})

    def test_same_score_different_time_do_not_tie(self):
        self.scored(self.u["a"], self.quiz, 5, 60_000)
        self.scored(self.u["b"], self.quiz, 5, 60_100)
        self.assertEqual(ranks(self.board()), [("A", 1, False), ("B", 2, False)])

    def test_same_time_different_score_do_not_tie(self):
        self.scored(self.u["a"], self.quiz, 5, 60_000)
        self.scored(self.u["b"], self.quiz, 4, 60_000)
        self.assertEqual(ranks(self.board()), [("A", 1, False), ("B", 2, False)])

    def test_tie_in_the_middle_is_one_two_two_four(self):
        self.scored(self.u["a"], self.quiz, 9, 10_000)
        self.scored(self.u["b"], self.quiz, 7, 20_000, self.now - minutes(2))
        self.scored(self.u["c"], self.quiz, 7, 20_040, self.now - minutes(1))
        self.scored(self.u["d"], self.quiz, 7, 30_000)
        self.assertEqual(
            ranks(self.board()),
            [("A", 1, False), ("B", 2, True), ("C", 2, True), ("D", 4, False)],
        )

    def test_everyone_tied(self):
        for i, n in enumerate("abcde"):
            self.scored(self.u[n], self.quiz, 3, 30_000, self.now - minutes(10 - i))
        self.assertEqual(ranks(self.board()), [(n.title(), 1, True) for n in "abcde"])

    def test_single_row_and_empty_board(self):
        self.assertEqual(self.board(), [])
        self.scored(self.u["a"], self.quiz, 3, 30_000)
        self.assertEqual(ranks(self.board()), [("A", 1, False)])

    def test_review_page_rank_equals_board_rank(self):
        self.scored(self.u["a"], self.quiz, 9, 10_000)
        self.scored(self.u["b"], self.quiz, 7, 20_049, self.now - minutes(2))
        self.scored(self.u["c"], self.quiz, 7, 19_950, self.now - minutes(1))
        self.scored(self.u["d"], self.quiz, 7, 20_050)
        self.scored(self.u["e"], self.quiz, 0, 0)
        self.scored(self.make_staff(), self.quiz, 10, 1)
        on_board = {name: rank for name, rank, _ in ranks(self.board())}
        self.assertEqual(on_board, {"A": 1, "C": 2, "B": 2, "D": 4, "E": 5})
        for n in "abcde":
            self.assertEqual(self.review_rank(n), on_board[n.title()], n)

    def test_zero_time_tie_at_the_top(self):
        self.scored(self.u["a"], self.quiz, 5, 0)
        self.scored(self.u["b"], self.quiz, 5, 49)
        self.scored(self.u["c"], self.quiz, 5, 50)
        self.assertEqual(ranks(self.board()), [("A", 1, True), ("B", 1, True), ("C", 3, False)])
        self.assertEqual([self.review_rank(n) for n in "abc"], [1, 1, 3])

    def test_top_five_on_the_detail_page_carries_ranks(self):
        for n in "abc":
            self.scored(self.u[n], self.quiz, 5, 10_000)
        self.scored(self.u["d"], self.quiz, 4, 10_000)
        top = self.client.get(self.url("quiz_detail", self.quiz)).context["top"]
        self.assertEqual([a.rank for a in top], [1, 1, 1, 4])

    @override_settings(LEADERBOARD_CACHE_SECONDS=60)
    def test_ranks_survive_the_cache(self):
        self.scored(self.u["a"], self.quiz, 5, 60_000, self.now - minutes(2))
        self.scored(self.u["b"], self.quiz, 5, 60_000)
        self.scored(self.u["c"], self.quiz, 1, 60_000)
        first = ranks(self.board())
        with self.assertNumQueries(3):  # quiz, expiry sweep, nav: the rows come from the cache
            again = self.board()
        self.assertEqual(ranks(again), first)
        self.assertEqual(first, [("A", 1, True), ("B", 1, True), ("C", 3, False)])
        standings = lambda: self.client.get(reverse("overall_leaderboard")).context["rows"]
        self.assertEqual(ranks(standings()), ranks(standings()))

    def test_fresh_rows_skip_the_cache(self):
        from .views import ranked_attempts

        with override_settings(LEADERBOARD_CACHE_SECONDS=60):
            self.scored(self.u["a"], self.quiz, 5, 60_000)
            self.assertEqual(len(ranked_attempts(self.quiz)), 1)
            self.scored(self.u["b"], self.quiz, 5, 60_000)
            self.assertEqual(len(ranked_attempts(self.quiz)), 1)  # cached
            self.assertEqual([a.rank for a in ranked_attempts(self.quiz, fresh=True)], [1, 1])

    def test_standings_ties(self):
        from .views import workshop_standings

        second = self.make_quiz("closed", title="Second")
        # A and B: same total score, same total time shown (different split, different ms).
        self.scored(self.u["a"], self.quiz, 3, 30_000)
        self.scored(self.u["a"], second, 2, 30_020)
        self.scored(self.u["b"], self.quiz, 1, 20_000)
        self.scored(self.u["b"], second, 4, 40_000)
        self.scored(self.u["c"], self.quiz, 5, 99_000)  # same total, slower
        self.scored(self.u["d"], self.quiz, 6, 1_000)
        rows = self.client.get(reverse("overall_leaderboard")).context["rows"]
        got = {name: (rank, tied) for name, rank, tied in ranks(rows)}
        self.assertEqual(got, {"D": (1, False), "A": (2, True), "B": (2, True), "C": (4, False)})
        self.assertEqual([r["name"] for r in rows][0], "D")
        self.assertEqual([r["name"] for r in rows][3], "C")
        self.assertEqual(ranks(workshop_standings(self.workshop)), ranks(rows))

    def test_rounding_is_shared_by_the_filter_and_the_ranking(self):
        from .models import display_tenths

        for ms in list(range(0, 400)) + [59_949, 59_950, 59_960, 119_960, 1_234_567]:
            tenths = display_tenths(ms)
            minutes_, rest = divmod(tenths, 600)
            expected = f"{minutes_}m {rest / 10:04.1f}s" if minutes_ else f"{rest / 10:.1f}s"
            self.assertEqual(duration(ms), expected, ms)
        self.assertEqual([display_tenths(x) for x in (0, 49, 50, 149, 150, 250)], [0, 0, 1, 1, 2, 3])


# --------------------------------------------------------------------------- workshops index


def with_index_template(test):
    """Run with a stand-in quiz/workshops.html, so these tests don't depend on the real one."""
    template = dict(settings.TEMPLATES[0])
    template["APP_DIRS"] = False
    template["OPTIONS"] = {
        **template["OPTIONS"],
        "loaders": [
            (
                "django.template.loaders.locmem.Loader",
                {
                    "quiz/workshops.html": "INDEX {% for c in workshops %}"
                    "[{{ c.workshop.slug }}:{{ c.status }}:{{ c.n_quizzes }}]{% endfor %}"
                    "{% for i in live_quizzes %}<{{ i.quiz.workshop.name }}|{{ i.quiz.title }}>{% endfor %}"
                },
            ),
            "django.template.loaders.app_directories.Loader",
        ],
    }
    return override_settings(TEMPLATES=[template])(test)


@with_index_template
class WorkshopsIndexTests(Base):
    def make_workshop(self, slug, days_ago=0, **kw):
        return Workshop.objects.create(
            name=slug.title(), slug=slug, starts_on=timezone.localdate() - timedelta(days=days_ago), **kw
        )

    def cards(self, resp):
        return [(c["workshop"].slug, c["status"]) for c in resp.context["workshops"]]

    def test_one_active_workshop_keeps_the_workshop_page(self):
        self.make_workshop("hidden", is_active=False)
        quiz = self.make_quiz("live")
        resp = self.client.get(reverse("home"))
        self.assertTemplateUsed(resp, "quiz/home.html")
        self.assertTemplateNotUsed(resp, "quiz/workshops.html")
        self.assertEqual(resp.context["workshop"], self.workshop)
        self.assertEqual(resp.context["featured"], quiz)
        self.assertFalse(resp.context["multiple_workshops"])

    def test_no_active_workshop_keeps_the_empty_page(self):
        Workshop.objects.update(is_active=False)
        resp = self.client.get(reverse("home"))
        self.assertTemplateUsed(resp, "quiz/home.html")
        self.assertIsNone(resp.context["workshop"])

    def test_several_active_workshops_show_the_index(self):
        self.make_workshop("second")
        resp = self.client.get(reverse("home"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "quiz/workshops.html")
        self.assertTemplateNotUsed(resp, "quiz/home.html")
        self.assertEqual(set(resp.context["workshops"][0]), {"workshop", "status", "n_quizzes", "next_quiz"})
        self.assertEqual(resp.context["live_quizzes"], [])
        self.assertIn("current_workshop", resp.context)

    def test_status_next_quiz_and_order(self):
        live_old = self.make_workshop("live-old", days_ago=1)
        live_new = self.make_workshop("live-new", days_ago=9)
        soon = self.make_workshop("soon", days_ago=50)
        later = self.make_workshop("later", days_ago=2)
        done_old = self.make_workshop("done-old", days_ago=40)
        done_new = self.make_workshop("done-new", days_ago=20)
        empty = self.make_workshop("empty", days_ago=3)
        self.make_workshop("hidden", is_active=False)
        self.workshop.delete()

        a1 = self.make_quiz("live", workshop=live_old, opens_at=self.now - minutes(20), title="a1")
        a2 = self.make_quiz("live", workshop=live_old, opens_at=self.now - minutes(10), title="a2")
        self.make_quiz("upcoming", workshop=live_old)
        self.make_quiz("closed", workshop=live_old)
        b1 = self.make_quiz("live", workshop=live_new, opens_at=self.now - minutes(2), title="b1")
        self.make_quiz("upcoming", workshop=soon, opens_at=self.now + minutes(300))
        s1 = self.make_quiz("upcoming", workshop=soon, opens_at=self.now + minutes(30))
        self.make_quiz("closed", workshop=soon)
        l1 = self.make_quiz("upcoming", workshop=later, opens_at=self.now + minutes(90))
        self.make_quiz("closed", workshop=done_old)
        self.make_quiz("closed", workshop=done_new)
        self.make_quiz("closed", workshop=done_new)
        self.make_quiz("draft", workshop=done_new)  # a draft with a live window: not counted
        self.make_quiz("draft", workshop=empty)

        resp = self.client.get(reverse("home"))
        self.assertEqual(
            self.cards(resp),
            [
                ("live-new", "live"), ("live-old", "live"),
                ("soon", "upcoming"), ("later", "upcoming"),
                ("done-new", "finished"), ("done-old", "finished"),
                ("empty", "empty"),
            ],
        )
        by_slug = {c["workshop"].slug: c for c in resp.context["workshops"]}
        self.assertEqual(by_slug["live-old"]["next_quiz"], a2)  # most recently opened live quiz
        self.assertEqual(by_slug["live-new"]["next_quiz"], b1)
        self.assertEqual(by_slug["soon"]["next_quiz"], s1)
        self.assertEqual(by_slug["later"]["next_quiz"], l1)
        self.assertIsNone(by_slug["done-new"]["next_quiz"])
        self.assertIsNone(by_slug["empty"]["next_quiz"])
        self.assertEqual(
            {slug: c["n_quizzes"] for slug, c in by_slug.items()},
            {"live-old": 4, "live-new": 1, "soon": 3, "later": 1, "done-old": 1, "done-new": 2, "empty": 0},
        )
        self.assertEqual([i["quiz"] for i in resp.context["live_quizzes"]], [b1, a2, a1])
        self.assertEqual(resp.context["live_quizzes"][0]["quiz"].workshop, live_new)
        self.assertTrue(all(i["attempt"] is None for i in resp.context["live_quizzes"]))
        self.assertNotContains(resp, "hidden")

    def test_live_quizzes_carry_the_students_own_attempts(self):
        second = self.make_workshop("second")
        mine_q = self.make_quiz("live", workshop=second, title="mine")
        other_q = self.make_quiz("live", title="untouched")
        closed_q = self.make_quiz("closed", workshop=second)
        me, someone = self.make_user(), self.make_user("x@example.com", "X")
        a = self.attempt(me, mine_q)
        self.attempt(someone, other_q)
        self.scored(me, closed_q, 1, 1)
        self.login(me)
        items = {i["quiz"].pk: i["attempt"] for i in self.client.get(reverse("home")).context["live_quizzes"]}
        self.assertEqual(items, {mine_q.pk: a, other_q.pk: None})

    def test_queries_do_not_grow_with_the_number_of_workshops(self):
        def count(logged_in):
            cache.clear()
            from django.db import connection
            from django.test.utils import CaptureQueriesContext

            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.get(reverse("home"))
            self.assertTemplateUsed(resp, "quiz/workshops.html")
            return len(ctx)

        user = self.make_user()
        small = self.make_workshop("w0")
        self.make_quiz("live", workshop=small)
        anon_few = count(False)
        self.login(user)
        auth_few = count(True)
        for i in range(1, 13):
            w = self.make_workshop(f"w{i}", days_ago=i)
            for state in ["live", "upcoming", "closed"]:
                self.attempt(user, self.make_quiz(state, workshop=w, n_questions=1), submit_at=self.now)
        self.assertEqual(count(True), auth_few)
        self.assertLessEqual(auth_few, 6)  # session, user, workshops, quizzes, attempts, nav
        self.client.logout()
        self.assertEqual(count(False), anon_few)
        self.assertLessEqual(anon_few, 3)

    def test_workshop_urls_are_unchanged(self):
        self.make_workshop("second")
        resp = self.client.get(reverse("workshop_detail", args=["second"]))
        self.assertTemplateUsed(resp, "quiz/home.html")
        self.assertTrue(resp.context["multiple_workshops"])
        self.assertEqual(resp.context["other_workshops"], [self.workshop])

    def test_leaderboard_page_offers_the_other_workshops(self):
        second = self.make_workshop("second", days_ago=5)
        self.make_workshop("hidden", is_active=False)
        self.make_quiz("live", workshop=second)
        resp = self.client.get(reverse("overall_leaderboard"))
        self.assertEqual(resp.context["workshop"], second)  # the one with a live quiz
        self.assertEqual(resp.context["other_workshops"], [self.workshop])
        self.assertTrue(resp.context["multiple_workshops"])
        resp = self.client.get(reverse("workshop_leaderboard", args=["genai-workshop"]))
        self.assertEqual(resp.context["other_workshops"], [second])
        second.is_active = False
        second.save()
        resp = self.client.get(reverse("overall_leaderboard"))
        self.assertEqual(resp.context["other_workshops"], [])
        self.assertFalse(resp.context["multiple_workshops"])


class RealIndexTemplateTests(Base):
    def test_home_with_several_workshops_renders_whatever_template_is_installed(self):
        second = Workshop.objects.create(name="Second", slug="second")
        Workshop.objects.create(name="Third", slug="third")
        user = self.make_user()
        self.attempt(user, self.make_quiz("live", workshop=second, title="Live in second"))
        self.make_quiz("upcoming")
        self.make_quiz("closed", workshop=second)
        for who in [None, user, self.make_staff()]:
            if who:
                self.login(who)
            resp = self.client.get(reverse("home"))
            self.assertEqual(resp.status_code, 200)
            self.assertNotContains(resp, "@example.com")


# --------------------------------------------------------------------------- several workshops at once


class MultiWorkshopTests(Base):
    def setUp(self):
        super().setUp()
        self.other = Workshop.objects.create(
            name="Data Engineering Bootcamp", slug="data-eng",
            starts_on=timezone.localdate() - timedelta(days=30),
        )
        self.asha = self.make_user("asha@example.com", "Asha")
        self.bina = self.make_user("bina@example.com", "Bina")

    def standings(self, slug):
        return self.client.get(reverse("workshop_leaderboard", args=[slug])).context["rows"]

    def test_student_in_two_workshops_is_ranked_separately_in_each(self):
        g = self.make_quiz("closed", workshop=self.workshop)
        d = self.make_quiz("closed", workshop=self.other)
        self.scored(self.asha, g, 1, 10_000)
        self.scored(self.bina, g, 9, 10_000)
        self.scored(self.asha, d, 9, 10_000)
        self.scored(self.bina, d, 1, 10_000)
        self.login(self.asha)
        self.assertEqual(ranks(self.standings("genai-workshop")), [("Bina", 1, False), ("Asha", 2, False)])
        self.assertEqual(ranks(self.standings("data-eng")), [("Asha", 1, False), ("Bina", 2, False)])
        # The "You" marker goes by user id, on the right row in both.
        for slug in ["genai-workshop", "data-eng"]:
            resp = self.client.get(reverse("workshop_leaderboard", args=[slug]))
            mine = [r for r in resp.context["rows"] if r["user_id"] == self.asha.pk]
            self.assertEqual(len(mine), 1)
            self.assertEqual(mine[0]["quizzes"], 1)
        # Quiz ranks never look at the other workshop's attempts either.
        self.assertEqual(self.client.get(self.url("quiz_review", g)).context["rank"], 2)
        self.assertEqual(self.client.get(self.url("quiz_review", d)).context["rank"], 1)

    @override_settings(LEADERBOARD_CACHE_SECONDS=60)
    def test_cached_boards_do_not_leak_between_workshops_or_quizzes(self):
        g = self.make_quiz("live", workshop=self.workshop)
        d = self.make_quiz("live", workshop=self.other)
        self.scored(self.asha, g, 5, 10_000)
        self.scored(self.bina, d, 7, 10_000)
        for _ in range(2):  # second pass is served from the cache
            self.assertEqual([r["name"] for r in self.standings("genai-workshop")], ["Asha"])
            self.assertEqual([r["name"] for r in self.standings("data-eng")], ["Bina"])
            for quiz, name in [(g, "Asha"), (d, "Bina")]:
                resp = self.client.get(self.url("quiz_leaderboard", quiz))
                self.assertEqual([a.user.first_name for a in resp.context["rows"]], [name])
                self.assertEqual(resp.context["in_progress"], 0)

    def test_moving_a_quiz_moves_its_scores(self):
        quiz = self.make_quiz("closed", workshop=self.workshop)
        self.scored(self.asha, quiz, 5, 10_000)
        quiz.workshop = self.other
        quiz.save()
        self.assertEqual(self.standings("genai-workshop"), [])
        self.assertEqual([r["name"] for r in self.standings("data-eng")], ["Asha"])
        self.assertEqual(self.client.get(self.url("quiz_detail", quiz)).context["quiz"].workshop, self.other)

    def test_unpublished_quiz_leaves_the_standings_and_comes_back(self):
        keep = self.make_quiz("closed", title="keep")
        drop = self.make_quiz("closed", title="drop")
        self.scored(self.asha, keep, 1, 1_000)
        self.scored(self.asha, drop, 5, 1_000)
        Quiz.objects.filter(pk=drop.pk).update(is_published=False)
        rows = self.standings("genai-workshop")
        self.assertEqual([(r["score"], r["quizzes"]) for r in rows], [(1, 1)])
        Quiz.objects.filter(pk=drop.pk).update(is_published=True)
        self.assertEqual([(r["score"], r["quizzes"]) for r in self.standings("genai-workshop")], [(6, 2)])

    def test_deleting_attempts_or_a_student_updates_the_boards(self):
        quiz = self.make_quiz("closed")
        self.scored(self.asha, quiz, 5, 1_000)
        self.scored(self.bina, quiz, 3, 1_000)
        self.asha.delete()
        self.assertEqual([r["name"] for r in self.standings("genai-workshop")], ["Bina"])
        self.assertEqual(ranks(self.client.get(self.url("quiz_leaderboard", quiz)).context["rows"]),
                         [("Bina", 1, False)])
        Attempt.objects.filter(quiz=quiz).delete()
        self.assertEqual(self.standings("genai-workshop"), [])
        self.assertEqual(self.client.get(self.url("quiz_review", quiz)).status_code, 200)

    def test_deactivating_a_workshop_hides_everything_in_it(self):
        quiz = self.make_quiz("live", workshop=self.other)
        q = quiz.questions.first()
        a = self.attempt(self.asha, quiz)
        self.other.is_active = False
        self.other.save()
        self.login(self.asha)
        for name in QUIZ_GET_URLS:
            self.assertEqual(self.client.get(self.url(name, quiz)).status_code, 404, name)
        self.assertEqual(self.save(quiz, q.pk, self.right(q).pk).status_code, 404)
        self.assertEqual(self.submit(quiz, [self.right(q)]).status_code, 404)
        self.assertEqual(self.client.post(self.url("quiz_start", quiz)).status_code, 404)
        self.assertEqual(self.client.get(reverse("workshop_leaderboard", args=["data-eng"])).status_code, 404)
        a.refresh_from_db()
        self.assertFalse(a.is_submitted)
        self.assertEqual(a.answers.count(), 0)
        home = self.client.get(reverse("home"))
        self.assertEqual(home.context["workshop"], self.workshop)
        self.assertNotContains(home, "Data Engineering")

    def test_draft_with_a_live_window_is_closed_to_every_post(self):
        quiz = self.make_quiz("draft", workshop=self.other)
        q = quiz.questions.first()
        self.login(self.asha)
        self.assertEqual(self.client.post(self.url("quiz_start", quiz)).status_code, 404)
        self.assertEqual(self.save(quiz, q.pk, self.right(q).pk).status_code, 404)
        self.assertEqual(self.submit(quiz, [self.right(q)]).status_code, 404)
        self.assertEqual(Attempt.objects.count(), 0)
        self.assertEqual(self.standings("data-eng"), [])

    def test_expired_attempts_are_finalized_per_workshop(self):
        g = self.make_quiz("closed", workshop=self.workshop)
        d = self.make_quiz("closed", workshop=self.other)
        ag = self.attempt(self.asha, g, started=g.opens_at + minutes(1), answers=[self.right(g.questions.first())])
        ad = self.attempt(self.asha, d, started=d.opens_at + minutes(1))
        rows = self.standings("genai-workshop")
        ag.refresh_from_db()
        ad.refresh_from_db()
        self.assertTrue(ag.is_submitted)
        self.assertEqual(ag.duration_ms, 10 * 60 * 1000)  # capped at the timer
        self.assertFalse(ad.is_submitted)  # the other workshop's page finalizes its own
        self.assertEqual([(r["name"], r["score"]) for r in rows], [("Asha", 1)])
        self.assertEqual([(r["name"], r["score"]) for r in self.standings("data-eng")], [("Asha", 0)])
        ad.refresh_from_db()
        self.assertTrue(ad.is_submitted)

    def test_day_numbers_same_day_gaps_and_large(self):
        for day, title in [(1, "one-a"), (1, "one-b"), (1, "one-c"), (4, "four"), (30000, "far")]:
            self.make_quiz("closed", workshop=self.other, day=day, title=title,
                           opens_at=self.now - minutes(300 - len(title)))
        resp = self.client.get(reverse("workshop_detail", args=["data-eng"]))
        self.assertEqual(resp.status_code, 200)
        days = resp.context["days"]
        self.assertEqual([d["day"] for d in days], [1, 4, 30000])
        self.assertEqual(len(days[0]["items"]), 3)
        self.assertEqual(days[2]["label"], "Day 30000")
        self.assertEqual(self.client.get(reverse("workshop_leaderboard", args=["data-eng"])).status_code, 200)

    def test_duplicated_workshop_stays_invisible_and_empty(self):
        quiz = self.make_quiz("live", workshop=self.other)
        self.scored(self.asha, quiz, 5, 1_000)
        copy = duplicate_workshop(self.other)
        self.assertFalse(copy.is_active)
        self.assertEqual(Attempt.objects.filter(quiz__workshop=copy).count(), 0)
        new_quiz = copy.quizzes.get()
        self.assertFalse(new_quiz.is_published)
        self.login(self.asha)
        self.assertEqual(self.client.get(self.url("quiz_detail", new_quiz)).status_code, 404)
        self.assertEqual(self.client.get(reverse("workshop_detail", args=[copy.slug])).status_code, 404)
        self.assertEqual(Workshop.current(), self.other)
        # Activated and published, it starts with a clean board.
        copy.is_active = True
        copy.save()
        Quiz.objects.filter(pk=new_quiz.pk).update(is_published=True)
        self.assertEqual(self.client.get(reverse("workshop_leaderboard", args=[copy.slug])).context["rows"], [])


# --------------------------------------------------------------------------- edits during a live quiz


class EditedWhileLiveTests(Base):
    def setUp(self):
        super().setUp()
        self.quiz = self.make_quiz("live", n_questions=3)
        self.q1, self.q2, self.q3 = self.quiz.questions.all()
        self.early = self.make_user("early@example.com", "Early")
        self.late = self.make_user("late@example.com", "Late")
        # Early has handed in 3/3; Late is still working with q1 and q2 saved.
        self.done = self.attempt(
            self.early, self.quiz, started=self.now - minutes(4),
            answers=[self.right(q) for q in (self.q1, self.q2, self.q3)], submit_at=self.now - minutes(2),
        )
        self.open = self.attempt(
            self.late, self.quiz, started=self.now - minutes(1),
            answers=[self.right(self.q1), self.right(self.q2)],
        )
        self.login(self.late)

    def pages_ok(self):
        for name in ["quiz_detail", "quiz_leaderboard", "quiz_review"]:
            self.assertIn(self.client.get(self.url(name, self.quiz)).status_code, (200, 302), name)
        self.assertEqual(self.client.get(reverse("overall_leaderboard")).status_code, 200)

    def test_deleting_a_question_regrades_everyone_against_the_same_quiz(self):
        gone_choice = self.right(self.q2)
        with self.captureOnCommitCallbacks(execute=True):
            self.q2.delete()
        self.done.refresh_from_db()
        self.assertEqual((self.done.score, self.done.max_score), (2, 2))
        # Late's open page still has the deleted question: saving it is refused, the rest work.
        self.assertEqual(self.client.get(self.url("quiz_take", self.quiz)).status_code, 200)
        self.assertEqual(self.save(self.quiz, self.q2.pk, gone_choice.pk).status_code, 400)
        resp = self.submit(self.quiz, [self.right(self.q1), self.right(self.q3)],
                           **{f"q_{self.q2.pk}": gone_choice.pk})
        self.assertRedirects(resp, self.url("quiz_review", self.quiz))
        self.open.refresh_from_db()
        self.assertEqual((self.open.score, self.open.max_score), (2, 2))
        self.pages_ok()

    def test_adding_a_question_regrades_everyone_against_the_same_quiz(self):
        with self.captureOnCommitCallbacks(execute=True):
            q4 = self.add_question(self.quiz, order=4, points=2)
        self.done.refresh_from_db()
        self.assertEqual((self.done.score, self.done.max_score), (3, 5))
        # A reload of the take page shows the new question; a stale page just doesn't send it.
        take = self.client.get(self.url("quiz_take", self.quiz))
        self.assertEqual(len(take.context["questions"]), 4)
        self.submit(self.quiz, [self.right(self.q3), self.right(q4)])
        self.open.refresh_from_db()
        self.assertEqual((self.open.score, self.open.max_score), (5, 5))
        self.pages_ok()

    def test_deleting_or_fixing_a_choice_regrades(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.right(self.q1).delete()  # the choice both students picked
        self.done.refresh_from_db()
        self.assertEqual((self.done.score, self.done.max_score), (2, 3))
        self.assertEqual(self.client.get(self.url("quiz_take", self.quiz)).context["n_answered"], 1)
        with self.captureOnCommitCallbacks(execute=True):  # fix the key: the other choice was right
            wrong, right = self.wrong(self.q2), self.right(self.q2)
            wrong.is_correct, right.is_correct = True, False
            wrong.save()
            right.save()
        self.done.refresh_from_db()
        self.assertEqual((self.done.score, self.done.max_score), (1, 3))
        with self.captureOnCommitCallbacks(execute=True):
            self.q3.points = 10
            self.q3.save()
        self.done.refresh_from_db()
        self.assertEqual((self.done.score, self.done.max_score), (10, 12))
        self.submit(self.quiz, [self.right(self.q3)])
        self.open.refresh_from_db()
        self.assertEqual((self.open.score, self.open.max_score), (10, 12))
        self.pages_ok()

    def test_several_edits_in_one_transaction_regrade_once(self):
        with mock.patch.object(Quiz, "regrade", autospec=True, side_effect=Quiz.regrade) as spy:
            with self.captureOnCommitCallbacks(execute=True):
                self.q1.delete()
                self.q2.delete()
                self.add_question(self.quiz, order=9)
            self.assertEqual(spy.call_count, 1)
        self.done.refresh_from_db()
        self.assertEqual((self.done.score, self.done.max_score), (1, 2))

    def test_deleting_a_whole_quiz_or_workshop_does_not_break(self):
        other = Workshop.objects.create(name="Other", slug="other")
        gone = self.make_quiz("live", workshop=other)
        self.scored(self.early, gone, 1, 1)
        with self.captureOnCommitCallbacks(execute=True):
            other.delete()
        with self.captureOnCommitCallbacks(execute=True):
            self.quiz.delete()
        self.assertEqual(Attempt.objects.count(), 0)
        self.assertEqual(self.client.get(reverse("overall_leaderboard")).status_code, 200)

    def test_window_shortened_under_a_student(self):
        Quiz.objects.filter(pk=self.quiz.pk).update(open_minutes=4)  # closed a minute ago
        self.quiz.refresh_from_db()
        self.assertEqual(self.save(self.quiz, self.q3.pk, self.right(self.q3).pk).status_code, 409)
        # The page's own submit lands after the grace: the answers it carries are not taken.
        resp = self.submit(self.quiz, [self.right(self.q3)])
        self.assertRedirects(resp, self.url("quiz_review", self.quiz))
        self.open.refresh_from_db()
        self.assertEqual(self.open.score, 2)  # what was autosaved
        self.assertEqual(self.open.submitted_at, self.quiz.closes_at)
        self.assertEqual(self.open.duration_ms, 0)  # the new close is before this student started
        self.assertLessEqual(self.open.submitted_at, self.quiz.closes_at)
        self.pages_ok()

    def test_window_shortened_to_just_now_keeps_the_grace(self):
        closes = self.now + seconds(1)
        Quiz.objects.filter(pk=self.quiz.pk).update(opens_at=closes - minutes(10), open_minutes=10)
        with at(closes + seconds(GRACE - 1)):
            self.submit(self.quiz, [self.right(self.q3)])
        self.open.refresh_from_db()
        self.assertEqual(self.open.score, 3)
        self.assertEqual(self.open.submitted_at, closes)

    def test_window_and_timer_extended_under_a_student(self):
        with at(self.now + minutes(11)):  # past the original 10-minute timer
            self.assertEqual(self.save(self.quiz, self.q3.pk, self.right(self.q3).pk).status_code, 409)
        Quiz.objects.filter(pk=self.quiz.pk).update(time_limit_minutes=20, open_minutes=60)
        with at(self.now + minutes(11)):
            self.assertEqual(self.save(self.quiz, self.q3.pk, self.right(self.q3).pk).status_code, 200)
            self.submit(self.quiz)
        self.open.refresh_from_db()
        self.assertEqual(self.open.score, 3)
        self.assertEqual(self.open.duration_ms, 12 * 60 * 1000)

    def test_timer_shortened_under_a_student(self):
        Quiz.objects.filter(pk=self.quiz.pk).update(time_limit_minutes=1)
        with at(self.now + seconds(GRACE + 30)):
            self.assertEqual(self.save(self.quiz, self.q3.pk, self.right(self.q3).pk).status_code, 409)
            self.submit(self.quiz, [self.right(self.q3)])
        self.open.refresh_from_db()
        self.assertEqual(self.open.score, 2)
        self.assertEqual(self.open.duration_ms, 60_000)

    def test_unpublished_mid_attempt_then_published_again(self):
        Quiz.objects.filter(pk=self.quiz.pk).update(is_published=False)
        self.assertEqual(self.client.get(self.url("quiz_take", self.quiz)).status_code, 404)
        self.assertEqual(self.save(self.quiz, self.q3.pk, self.right(self.q3).pk).status_code, 404)
        self.assertEqual(self.submit(self.quiz, [self.right(self.q3)]).status_code, 404)
        self.open.refresh_from_db()
        self.assertFalse(self.open.is_submitted)  # frozen, not lost
        self.assertEqual(self.open.answers.count(), 2)
        self.assertEqual(self.client.get(reverse("overall_leaderboard")).context["rows"], [])
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)
        # Published again in time: the student carries on where they were.
        Quiz.objects.filter(pk=self.quiz.pk).update(is_published=True)
        self.assertEqual(self.client.get(self.url("quiz_take", self.quiz)).context["n_answered"], 2)
        # Published again too late: the attempt is handed in with what was autosaved.
        with at(self.now + minutes(60)):
            resp = self.client.get(self.url("quiz_leaderboard", self.quiz))
        self.assertEqual({a.user.first_name: a.score for a in resp.context["rows"]}, {"Early": 3, "Late": 2})
        self.open.refresh_from_db()
        self.assertEqual(self.open.duration_ms, 10 * 60 * 1000)

    def test_reopened_quiz_keeps_old_attempts_and_allows_no_retake(self):
        closed = self.make_quiz("closed", title="Yesterday")
        q = closed.questions.first()
        old = self.attempt(self.late, closed, started=closed.opens_at + minutes(1),
                           answers=[self.right(q)], submit_at=closed.opens_at + minutes(2))
        hung = self.attempt(self.early, closed, started=closed.opens_at + minutes(1))  # never submitted
        self.assertContains(self.client.get(self.url("quiz_review", closed)), SECRET)  # key was out
        # "Publish and open now" in the admin does exactly this update.
        Quiz.objects.filter(pk=closed.pk).update(opens_at=timezone.now(), is_published=True)
        closed.refresh_from_db()
        self.assertTrue(closed.is_live)
        # No retake: Start leads to the old result, and the answers can't be changed.
        resp = self.client.post(self.url("quiz_start", closed), follow=True)
        self.assertEqual(resp.redirect_chain[-1][0], self.url("quiz_review", closed))
        self.assertEqual(self.save(closed, q.pk, self.wrong(q).pk).status_code, 409)
        self.submit(closed, [self.wrong(q)])
        old.refresh_from_db()
        self.assertEqual((old.score, old.duration_ms), (1, 60_000))
        self.assertEqual(Attempt.objects.filter(user=self.late, quiz=closed).count(), 1)
        # The key is hidden again while it is live.
        review = self.client.get(self.url("quiz_review", closed))
        self.assertNotContains(review, SECRET)
        for mark in KEY_MARKS:
            self.assertNotContains(review, mark)
        # Old results stay on the board next to new ones; the hung attempt is handed in, capped.
        newcomer = self.make_user("new@example.com", "New")
        self.attempt(newcomer, closed, started=timezone.now(), answers=[self.right(q)],
                     submit_at=timezone.now() + seconds(30))
        rows = self.client.get(self.url("quiz_leaderboard", closed)).context["rows"]
        self.assertEqual([a.user.first_name for a in rows], ["New", "Late", "Early"])
        hung.refresh_from_db()
        self.assertEqual((hung.score, hung.duration_ms), (0, 10 * 60 * 1000))
        self.assertTrue(all(a.max_score == 2 for a in rows))


# --------------------------------------------------------------------------- tabs, devices, sessions


class TabsDevicesSessionTests(Base):
    def setUp(self):
        super().setUp()
        self.quiz = self.make_quiz("live")
        self.q1, self.q2 = self.quiz.questions.all()
        self.user = self.make_user()

    def device(self, **kw):
        from django.test import Client

        client = Client(**kw)
        data = {"username": "s@example.com", "password": "secret123"}
        if kw.get("enforce_csrf_checks"):
            data["csrfmiddlewaretoken"] = self.csrf_token(client, reverse("login"))
        resp = client.post(reverse("login"), data)
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertIn("_auth_user_id", client.session)
        return client

    def test_same_account_on_two_phones_shares_one_attempt(self):
        one, two = self.device(), self.device()
        one.post(self.url("quiz_start", self.quiz))
        started = Attempt.objects.get().started_at
        self.assertRedirects(two.post(self.url("quiz_start", self.quiz)), self.url("quiz_take", self.quiz))
        self.assertEqual(Attempt.objects.get().started_at, started)  # the timer did not restart
        self.assertEqual(self.save(self.quiz, self.q1.pk, self.right(self.q1).pk, client=one).status_code, 200)
        self.assertEqual(self.save(self.quiz, self.q2.pk, self.wrong(self.q2).pk, client=two).status_code, 200)
        # Each sees the other's answers after a reload; both stay logged in.
        self.assertEqual(one.get(self.url("quiz_take", self.quiz)).context["n_answered"], 2)
        # Two hands it in with a changed answer; One's later save and submit change nothing.
        two.post(self.url("quiz_submit", self.quiz), {f"q_{self.q2.pk}": self.right(self.q2).pk})
        attempt = Attempt.objects.get()
        self.assertEqual(attempt.score, 2)
        self.assertEqual(self.save(self.quiz, self.q1.pk, self.wrong(self.q1).pk, client=one).status_code, 409)
        resp = one.post(self.url("quiz_submit", self.quiz), {f"q_{self.q1.pk}": self.wrong(self.q1).pk})
        self.assertRedirects(resp, self.url("quiz_review", self.quiz))
        again = Attempt.objects.get()
        self.assertEqual((again.score, again.submitted_at, again.duration_ms),
                         (2, attempt.submitted_at, attempt.duration_ms))
        self.assertRedirects(one.get(self.url("quiz_take", self.quiz)), self.url("quiz_review", self.quiz))

    def test_logged_out_mid_quiz_then_back_in(self):
        phone = self.device()
        phone.post(self.url("quiz_start", self.quiz))
        self.save(self.quiz, self.q1.pk, self.right(self.q1).pk, client=phone)
        phone.post(reverse("logout"))
        # Autosave says so in JSON (not a redirect the script would read as success).
        resp = self.save(self.quiz, self.q2.pk, self.right(self.q2).pk, client=phone)
        self.assertEqual((resp.status_code, resp.json()["ok"]), (401, False))
        # Submit asks for a login and comes back to the quiz, not to an error page.
        resp = phone.post(self.url("quiz_submit", self.quiz), {f"q_{self.q2.pk}": self.right(self.q2).pk})
        login_url = f"{reverse('login')}?next={self.url('quiz_submit', self.quiz)}"
        self.assertRedirects(resp, login_url)
        self.assertFalse(Attempt.objects.get().is_submitted)
        resp = phone.post(login_url, {"username": "s@example.com", "password": "secret123"}, follow=True)
        self.assertEqual(resp.redirect_chain[-1][0], self.url("quiz_take", self.quiz))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["n_answered"], 1)  # the autosaved answer is still there
        phone.post(self.url("quiz_submit", self.quiz), {f"q_{self.q2.pk}": self.right(self.q2).pk})
        self.assertEqual(Attempt.objects.get().score, 2)

    def test_never_coming_back_still_counts_what_was_autosaved(self):
        phone = self.device()
        phone.post(self.url("quiz_start", self.quiz))
        self.save(self.quiz, self.q1.pk, self.right(self.q1).pk, client=phone)
        phone.post(reverse("logout"))
        with at(timezone.now() + minutes(10) + seconds(GRACE + 1)):
            self.client.get(self.url("quiz_leaderboard", self.quiz))  # anybody's page view
        attempt = Attempt.objects.get()
        self.assertEqual((attempt.score, attempt.duration_ms), (1, 10 * 60 * 1000))

    def csrf_token(self, client, url):
        import re

        html = client.get(url).content.decode()
        return re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', html).group(1)

    def test_take_page_token_is_good_for_the_whole_window(self):
        # The token lives in a cookie that outlasts any quiz and only changes at login.
        self.assertGreaterEqual(settings.CSRF_COOKIE_AGE, 60 * 60 * 24 * 30)
        self.assertGreaterEqual(settings.SESSION_COOKIE_AGE, 60 * 60 * 24)
        self.assertFalse(settings.CSRF_USE_SESSIONS)
        self.assertFalse(settings.SESSION_EXPIRE_AT_BROWSER_CLOSE)
        phone = self.device(enforce_csrf_checks=True)
        token = self.csrf_token(phone, self.url("quiz_detail", self.quiz))
        phone.post(self.url("quiz_start", self.quiz), {"csrfmiddlewaretoken": token})
        token = self.csrf_token(phone, self.url("quiz_take", self.quiz))
        # Other pages, another device logging in, and time passing don't invalidate it.
        phone.get(reverse("home"))
        phone.get(self.url("quiz_leaderboard", self.quiz))
        self.device(enforce_csrf_checks=False)
        resp = phone.post(
            self.url("quiz_save", self.quiz),
            data=json.dumps({"question": self.q1.pk, "choice": self.right(self.q1).pk}),
            content_type="application/json", headers={"X-CSRFToken": token},
        )
        self.assertEqual(resp.status_code, 200)
        resp = phone.post(self.url("quiz_submit", self.quiz), {"csrfmiddlewaretoken": token})
        self.assertRedirects(resp, self.url("quiz_review", self.quiz), fetch_redirect_response=False)
        self.assertEqual(Attempt.objects.get().score, 1)

    def test_stale_token_sends_the_student_back_to_the_page_with_a_message(self):
        phone = self.device(enforce_csrf_checks=True)
        token = self.csrf_token(phone, self.url("quiz_detail", self.quiz))
        phone.post(self.url("quiz_start", self.quiz), {"csrfmiddlewaretoken": token})
        take = self.url("quiz_take", self.quiz)
        stale = self.csrf_token(phone, take)
        # Logging out and in again in another tab is what changes the token.
        phone.post(reverse("logout"), {"csrfmiddlewaretoken": stale})
        fresh = self.csrf_token(phone, reverse("login"))
        phone.post(reverse("login"), {"username": "s@example.com", "password": "secret123",
                                      "csrfmiddlewaretoken": fresh})
        resp = phone.post(
            self.url("quiz_save", self.quiz),
            data=json.dumps({"question": self.q1.pk, "choice": self.right(self.q1).pk}),
            content_type="application/json", headers={"X-CSRFToken": stale},
        )
        self.assertEqual((resp.status_code, resp.json()), (403, {"ok": False, "reload": True}))
        resp = phone.post(
            self.url("quiz_submit", self.quiz),
            {"csrfmiddlewaretoken": stale, f"q_{self.q1.pk}": self.right(self.q1).pk},
            headers={"Referer": f"http://testserver{take}"},
        )
        self.assertEqual((resp.status_code, resp["Location"]), (302, f"http://testserver{take}"))
        attempt = Attempt.objects.get()
        self.assertFalse(attempt.is_submitted)
        self.assertEqual(attempt.answers.count(), 0)  # nothing from the rejected request is used
        page = phone.get(take)
        self.assertContains(page, "out of date")
        token = self.csrf_token(phone, take)
        phone.post(self.url("quiz_submit", self.quiz),
                   {"csrfmiddlewaretoken": token, f"q_{self.q1.pk}": self.right(self.q1).pk})
        self.assertEqual(Attempt.objects.get().score, 1)

    def test_csrf_failure_never_redirects_off_site_and_admin_keeps_djangos_page(self):
        phone = self.device(enforce_csrf_checks=True)
        resp = phone.post(self.url("quiz_submit", self.quiz), {}, headers={"Referer": "https://evil.example/x"})
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        resp = phone.post(self.url("quiz_submit", self.quiz), {})
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        resp = phone.post("/admin/login/", {"username": "x", "password": "y"})
        self.assertEqual(resp.status_code, 403)


# --------------------------------------------------------------------------- password hashing


class PasswordHasherTests(TestCase):
    """The production hashers (the other tests swap in a fast one)."""

    OLD_SCRYPT = "django.contrib.auth.hashers.ScryptPasswordHasher"  # N=2^14, r=8, p=5

    def test_configured_hashers(self):
        self.assertEqual(
            settings.PASSWORD_HASHERS,
            ["quiz.hashers.QueuedScryptPasswordHasher", "quiz.hashers.QueuedPBKDF2PasswordHasher"],
        )

    def test_new_passwords_use_scrypt_with_the_interactive_parameters(self):
        from django.contrib.auth.hashers import check_password, identify_hasher, make_password

        encoded = make_password("secret123")
        algorithm, n, _salt, r, p, _hash = encoded.split("$")
        self.assertEqual((algorithm, int(n), int(r), int(p)), ("scrypt", 2**14, 8, 1))
        hasher = identify_hasher(encoded)
        self.assertEqual(type(hasher).__name__, "QueuedScryptPasswordHasher")
        self.assertFalse(hasher.must_update(encoded))
        self.assertTrue(check_password("secret123", encoded))
        self.assertFalse(check_password("secret124", encoded))

    def test_old_hashes_still_verify_and_are_upgraded_at_login(self):
        from django.contrib.auth.hashers import make_password

        with override_settings(PASSWORD_HASHERS=[self.OLD_SCRYPT]):
            old_scrypt = make_password("secret123")
        with override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.PBKDF2PasswordHasher"]):
            # Fewer rounds than Django's default, to keep the test quick; same code path.
            old_pbkdf2 = make_password("secret123", hasher="pbkdf2_sha256")
        self.assertTrue(old_scrypt.startswith("scrypt$16384$") and "$8$5$" in old_scrypt)
        self.assertTrue(old_pbkdf2.startswith("pbkdf2_sha256$"))
        for i, old in enumerate([old_scrypt, old_pbkdf2]):
            email = f"old{i}@example.com"
            User.objects.create(username=email, email=email, password=old)
            bad = self.client.post(reverse("login"), {"username": email, "password": "wrong-one"})
            self.assertEqual(bad.status_code, 200)
            self.assertEqual(User.objects.get(username=email).password, old)  # untouched
            ok = self.client.post(reverse("login"), {"username": email, "password": "secret123"})
            self.assertEqual(ok.status_code, 302)
            new = User.objects.get(username=email).password
            self.assertNotEqual(new, old)
            self.assertTrue(new.startswith("scrypt$16384$") and "$8$1$" in new, new)
            self.client.post(reverse("logout"))
            again = self.client.post(reverse("login"), {"username": email, "password": "secret123"})
            self.assertEqual(again.status_code, 302)
            self.assertEqual(User.objects.get(username=email).password, new)  # upgraded once
            self.client.post(reverse("logout"))

    def test_hashes_queue_behind_the_per_process_limit(self):
        import threading

        from . import hashers

        running, peak, lock = [0], [0], threading.Lock()

        def slow_scrypt(*args, **kwargs):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            threading.Event().wait(0.02)
            with lock:
                running[0] -= 1
            return b"x" * 64

        hasher = hashers.QueuedScryptPasswordHasher()
        with mock.patch("django.contrib.auth.hashers.hashlib.scrypt", slow_scrypt):
            threads = [threading.Thread(target=hasher.encode, args=("pw", "salt")) for _ in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(peak[0], hashers._LIMIT)
        self.assertGreaterEqual(hashers._LIMIT, 1)


# --------------------------------------------------------------------------- entry window


class EntryBase(Base):
    def setUp(self):
        super().setUp()
        self.student = self.make_user("in@example.com", "Inside")
        self.staff = self.make_staff()

    def entry_quiz(self, entry, state="live", **kw):
        """entry: none | upcoming | open | closed (the entry window, 15 minutes long)."""
        opens = {
            "none": None,
            "upcoming": self.now + minutes(5),
            "open": self.now - minutes(5),
            "closed": self.now - minutes(40),
        }[entry]
        if state == "upcoming":
            kw.setdefault("opens_at", self.now + minutes(60))
        elif state == "live" and entry == "upcoming":
            kw.setdefault("open_minutes", 120)
        return self.make_quiz(state, entry_opens_at=opens, entry_minutes=15, title=f"{entry}/{state}", **kw)

    def enter(self, quiz, client=None):
        return (client or self.client).post(self.url("quiz_enter", quiz))

    def start(self, quiz):
        return self.client.post(self.url("quiz_start", quiz))

    def entered(self, user, quiz):
        return QuizEntry.objects.filter(user=user, quiz=quiz).exists()

    def messages_of(self, resp):
        return [str(m) for m in resp.context["messages"]]


class EntryModelTests(EntryBase):
    def test_no_entry_window_means_no_requirement(self):
        quiz = self.make_quiz("live")
        self.assertIsNone(quiz.entry_opens_at)
        self.assertEqual(quiz.entry_minutes, 15)
        self.assertFalse(quiz.requires_entry)
        self.assertEqual(quiz.entry_status, "none")
        self.assertIsNone(quiz.entry_closes_at)
        self.assertIsNone(quiz.entry_opens_ms)
        self.assertIsNone(quiz.entry_closes_ms)

    def test_entry_status_follows_the_clock(self):
        quiz = self.make_quiz("upcoming", entry_opens_at=self.now, entry_minutes=10)
        self.assertTrue(quiz.requires_entry)
        self.assertEqual(quiz.entry_closes_at, self.now + minutes(10))
        self.assertEqual(quiz.entry_closes_ms - quiz.entry_opens_ms, 10 * 60 * 1000)
        for moment, expected in [
            (self.now - seconds(1), "upcoming"),
            (self.now, "open"),
            (self.now + minutes(10) - seconds(1), "open"),
            (self.now + minutes(10), "closed"),
        ]:
            with at(moment):
                self.assertEqual(quiz.entry_status, expected, moment)
                self.assertEqual(quiz.status, "upcoming")  # independent of the quiz status

    def test_entry_never_outlasts_the_quiz(self):
        quiz = self.make_quiz("live", open_minutes=30, entry_opens_at=self.now, entry_minutes=600)
        self.assertEqual(quiz.entry_closes_at, quiz.closes_at)
        with at(quiz.closes_at):
            self.assertEqual(quiz.entry_status, "closed")

    def test_entry_state_for(self):
        anonymous = mock.Mock(is_staff=False, is_authenticated=False)
        for entry, not_entered in [("none", "not_required"), ("upcoming", "entry_upcoming"),
                                   ("open", "can_enter"), ("closed", "missed")]:
            quiz = self.entry_quiz(entry)
            self.assertEqual(quiz.entry_state_for(self.student, False), not_entered)
            self.assertEqual(quiz.entry_state_for(anonymous, False), not_entered)
            self.assertEqual(quiz.entry_state_for(self.staff, False), "not_required")
            expected = "not_required" if entry == "none" else "entered"
            self.assertEqual(quiz.entry_state_for(self.student, True), expected)

    def test_clean(self):
        from django.core.exceptions import ValidationError

        quiz = self.make_quiz("upcoming", open_minutes=30)
        quiz.entry_minutes = 0
        quiz.full_clean()  # ignored while no entry time is set
        quiz.entry_opens_at = quiz.opens_at - minutes(120)
        with self.assertRaises(ValidationError) as ctx:
            quiz.full_clean()
        self.assertEqual(list(ctx.exception.message_dict), ["entry_minutes"])
        quiz.entry_minutes = 15
        quiz.full_clean()  # closes long before the quiz starts: fine
        quiz.entry_opens_at = quiz.opens_at + minutes(10)
        quiz.full_clean()  # opens and closes while the quiz is running: fine
        for bad in [quiz.closes_at, quiz.closes_at + minutes(5)]:
            quiz.entry_opens_at = bad
            with self.assertRaises(ValidationError) as ctx:
                quiz.full_clean()
            self.assertEqual(list(ctx.exception.message_dict), ["entry_opens_at"])

    def test_entries_are_unique_and_cascade(self):
        from django.db import IntegrityError, transaction

        from .models import entry_counts

        quiz, other = self.entry_quiz("open"), self.entry_quiz("open")
        QuizEntry.objects.create(user=self.student, quiz=quiz)
        with self.assertRaises(IntegrityError), transaction.atomic():
            QuizEntry.objects.create(user=self.student, quiz=quiz)
        QuizEntry.objects.create(user=self.staff, quiz=quiz)  # staff are not counted
        late = self.make_user("b@example.com", "B")
        QuizEntry.objects.create(user=late, quiz=quiz)
        with self.assertNumQueries(1):
            self.assertEqual(entry_counts([quiz, other]), {quiz.pk: 2, other.pk: 0})
        self.assertEqual(entry_counts([quiz.pk]), {quiz.pk: 2})
        self.assertEqual(entry_counts([]), {})
        late.delete()
        self.assertEqual(quiz.entries.count(), 2)
        call_command("cleanup_loadtest", stdout=mock.Mock())  # unaffected by entries
        quiz.delete()
        self.assertEqual(QuizEntry.objects.count(), 0)

    def test_load_test_users_take_their_entries_with_them(self):
        quiz = self.entry_quiz("open")
        fake = self.make_user("load-abc-001@example.com", "Load abc 001")
        QuizEntry.objects.create(user=fake, quiz=quiz)
        QuizEntry.objects.create(user=self.student, quiz=quiz)
        call_command("cleanup_loadtest", stdout=mock.Mock())
        self.assertEqual([e.user for e in quiz.entries.all()], [self.student])


class EntryEnterTests(EntryBase):
    def test_enter_matrix(self):
        """entry window x who: what POST /enter/ does."""
        expected = {
            # entry:   (student enters?, message)
            "none": (False, None),
            "upcoming": (False, "Entry hasn't opened yet."),
            "open": (True, None),
            "closed": (False, "Entry for this quiz is over."),
        }
        for entry, (enters, message) in expected.items():
            for state in ["upcoming", "live"]:
                quiz = self.entry_quiz(entry, state)
                with self.subTest(entry=entry, state=state, who="anonymous"):
                    self.client.logout()
                    resp = self.enter(quiz)
                    self.assertRedirects(resp, f"{reverse('login')}?next={self.url('quiz_enter', quiz)}")
                    self.assertEqual(quiz.entries.count(), 0)
                with self.subTest(entry=entry, state=state, who="student"):
                    self.login(self.student)
                    resp = self.client.post(self.url("quiz_enter", quiz), follow=True)
                    self.assertEqual(resp.redirect_chain, [(self.url("quiz_detail", quiz), 302)])
                    self.assertEqual(self.entered(self.student, quiz), enters)
                    self.assertEqual(self.messages_of(resp), [message] if message else [])
                    self.assertEqual(resp.context["entered"], enters)
                with self.subTest(entry=entry, state=state, who="staff"):
                    self.login(self.staff)
                    resp = self.client.post(self.url("quiz_enter", quiz), follow=True)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.context["entry_state"], "not_required")
        self.assertEqual(Attempt.objects.count(), 0)  # entering never starts anything

    def test_enter_twice_is_harmless(self):
        quiz = self.entry_quiz("open", "upcoming")
        self.login(self.student)
        for _ in range(3):
            self.assertRedirects(self.enter(quiz), self.url("quiz_detail", quiz))
        self.assertEqual(quiz.entries.count(), 1)
        # Still entered, and no error, when they press it again after entry closed.
        with at(self.now + minutes(30)):
            resp = self.client.post(self.url("quiz_enter", quiz), follow=True)
            self.assertEqual(self.messages_of(resp), [])
            self.assertEqual(resp.context["entry_state"], "entered")

    def test_enter_racing_another_request_does_not_500(self):
        from django.db import IntegrityError

        quiz = self.entry_quiz("open")
        self.login(self.student)
        QuizEntry.objects.create(user=self.student, quiz=quiz)
        # The other request's row appears between this one's lookup and its insert.
        with mock.patch.object(QuizEntry.objects, "get_or_create", side_effect=IntegrityError("dup")):
            self.assertRedirects(self.enter(quiz), self.url("quiz_detail", quiz))
            resp = self.start(quiz)
        self.assertEqual(quiz.entries.count(), 1)
        self.assertRedirects(resp, self.url("quiz_take", quiz))

    def test_get_does_not_enter(self):
        quiz = self.entry_quiz("open")
        self.login(self.student)
        self.assertRedirects(self.client.get(self.url("quiz_enter", quiz)), self.url("quiz_detail", quiz))
        self.assertEqual(quiz.entries.count(), 0)

    def test_enter_is_404_on_a_draft_or_inactive_workshop(self):
        draft = self.make_quiz("draft", entry_opens_at=self.now - minutes(1))
        hidden = Workshop.objects.create(name="Hidden", slug="hidden", is_active=False)
        buried = self.make_quiz("live", workshop=hidden, entry_opens_at=self.now - minutes(1))
        self.login(self.student)
        for quiz in [draft, buried]:
            self.assertEqual(self.enter(quiz).status_code, 404)
            self.assertEqual(self.client.get(self.url("quiz_enter", quiz)).status_code, 404)
        self.assertEqual(self.enter(mock.Mock(pk=99999)).status_code, 404)
        self.assertEqual(QuizEntry.objects.count(), 0)

    def test_entry_stays_private_to_the_student(self):
        quiz = self.entry_quiz("open", "upcoming")
        self.login(self.student)
        self.enter(quiz)
        other = self.make_user("out@example.com", "Outside")
        self.login(other)
        self.assertEqual(self.client.get(self.url("quiz_detail", quiz)).context["entry_state"], "can_enter")
        self.assertFalse(self.entered(other, quiz))


class EntryStartTests(EntryBase):
    def test_start_matrix(self):
        """entry window x (not entered / entered / staff) on a live quiz."""
        cases = {
            # entry:   (not entered starts?, message, entered afterwards?)
            "none": (True, None, False),
            "upcoming": (False, "Entry hasn't opened yet.", False),
            "open": (True, None, True),
            "closed": (False, "Entry for this quiz is over.", False),
        }
        for entry, (starts, message, entered_after) in cases.items():
            quiz = self.entry_quiz(entry)
            with self.subTest(entry=entry, who="anonymous"):
                self.client.logout()
                self.assertIn(reverse("login"), self.start(quiz)["Location"])
            with self.subTest(entry=entry, who="not entered"):
                outsider = self.make_user(f"out-{entry}@example.com", "Outside")
                self.login(outsider)
                resp = self.client.post(self.url("quiz_start", quiz), follow=True)
                target = "quiz_take" if starts else "quiz_detail"
                self.assertEqual(resp.redirect_chain[-1][0], self.url(target, quiz))
                self.assertEqual(Attempt.objects.filter(user=outsider, quiz=quiz).exists(), starts)
                self.assertEqual(self.entered(outsider, quiz), entered_after)
                self.assertEqual(self.messages_of(resp), [message] if message else [])
            with self.subTest(entry=entry, who="entered"):
                QuizEntry.objects.create(user=self.student, quiz=quiz)
                self.login(self.student)
                self.assertRedirects(self.start(quiz), self.url("quiz_take", quiz))
                self.assertEqual(quiz.entries.filter(user=self.student).count(), 1)
            with self.subTest(entry=entry, who="staff"):
                self.login(self.staff)
                self.assertRedirects(self.start(quiz), self.url("quiz_take", quiz))
                self.assertFalse(self.entered(self.staff, quiz))

    def test_entry_closes_before_the_quiz_starts(self):
        opens = self.now + minutes(60)
        quiz = self.make_quiz("upcoming", opens_at=opens, entry_opens_at=self.now - minutes(1), entry_minutes=10)
        self.login(self.student)
        self.enter(quiz)
        with at(opens + minutes(1)):
            self.assertEqual(quiz.entry_status, "closed")
            self.assertRedirects(
                self.start(quiz), self.url("quiz_take", quiz), fetch_redirect_response=False
            )
            self.assertTrue(Attempt.objects.filter(user=self.student, quiz=quiz).exists())
            # Someone who signs up after entry closed gets an account, but not this quiz.
            self.client.logout()
            resp = self.client.post(reverse("signup"), {
                "full_name": "Late Comer", "email": "late@example.com", "password": "secret123"})
            self.assertRedirects(resp, reverse("home"))
            late = User.objects.get(username="late@example.com")
            detail = self.client.get(self.url("quiz_detail", quiz))
            self.assertEqual((detail.context["entry_state"], detail.context["entered"]), ("missed", False))
            resp = self.client.post(self.url("quiz_start", quiz), follow=True)
            self.assertEqual(self.messages_of(resp), ["Entry for this quiz is over."])
            resp = self.client.post(self.url("quiz_enter", quiz), follow=True)
            self.assertEqual(self.messages_of(resp), ["Entry for this quiz is over."])
            self.assertFalse(Attempt.objects.filter(user=late).exists())
            self.assertFalse(self.entered(late, quiz))

    def test_entry_overlapping_the_quiz_start(self):
        quiz = self.make_quiz("live", entry_opens_at=self.now - minutes(10), entry_minutes=15)
        self.assertEqual((quiz.status, quiz.entry_status), ("live", "open"))
        self.login(self.student)
        self.assertRedirects(self.start(quiz), self.url("quiz_take", quiz))  # enters and starts
        self.assertTrue(self.entered(self.student, quiz))
        other = self.make_user("out@example.com", "Outside")
        self.login(other)
        with at(self.now + minutes(6)):  # entry closed a minute ago, the quiz is still live
            self.assertTrue(quiz.is_live)
            self.assertRedirects(self.start(quiz), self.url("quiz_detail", quiz))
        self.assertFalse(Attempt.objects.filter(user=other).exists())

    def test_no_other_path_gives_an_attempt_to_someone_who_missed_entry(self):
        quiz = self.entry_quiz("closed")
        q = quiz.questions.first()
        self.login(self.student)
        self.assertRedirects(self.client.get(self.url("quiz_take", quiz)), self.url("quiz_detail", quiz))
        self.assertEqual(self.save(quiz, q.pk, self.right(q).pk).status_code, 409)
        self.assertRedirects(self.submit(quiz, [self.right(q)]), self.url("quiz_detail", quiz))
        self.assertRedirects(self.client.get(self.url("quiz_start", quiz)), self.url("quiz_detail", quiz))
        self.assertRedirects(self.client.get(self.url("quiz_review", quiz)), self.url("quiz_detail", quiz))
        self.assertEqual(Attempt.objects.count(), 0)
        self.assertEqual(Answer.objects.count(), 0)

    def test_entered_student_keeps_the_normal_rules(self):
        quiz = self.entry_quiz("closed", "closed")
        QuizEntry.objects.create(user=self.student, quiz=quiz)
        self.login(self.student)
        resp = self.client.post(self.url("quiz_start", quiz), follow=True)
        self.assertEqual(self.messages_of(resp), ["This quiz isn't open right now."])
        self.assertEqual(Attempt.objects.count(), 0)

    def test_student_already_working_is_not_locked_out_by_a_new_entry_window(self):
        quiz = self.make_quiz("live")
        self.login(self.student)
        self.start(quiz)
        Quiz.objects.filter(pk=quiz.pk).update(entry_opens_at=self.now - minutes(60), entry_minutes=5)
        quiz.refresh_from_db()
        self.assertRedirects(self.start(quiz), self.url("quiz_take", quiz))
        self.assertEqual(self.client.get(self.url("quiz_take", quiz)).status_code, 200)
        self.assertEqual(self.client.get(self.url("quiz_detail", quiz)).context["entry_state"], "entered")
        q = quiz.questions.first()
        self.assertEqual(self.save(quiz, q.pk, self.right(q).pk).status_code, 200)
        self.submit(quiz)
        self.assertEqual(Attempt.objects.get().score, 1)

    def test_missing_entry_hides_nothing_once_the_quiz_is_closed(self):
        quiz = self.entry_quiz("closed", "closed")
        winner = self.make_user("w@example.com", "Winner")
        self.scored(winner, quiz, 2, 1_000)
        for who in [None, self.student]:
            if who:
                self.login(who)
            self.assertContains(self.client.get(self.url("quiz_review", quiz)), SECRET)
            board = self.client.get(self.url("quiz_leaderboard", quiz))
            self.assertEqual([a.user.first_name for a in board.context["rows"]], ["Winner"])
            self.assertEqual(self.client.get(reverse("overall_leaderboard")).status_code, 200)

    def test_the_key_stays_hidden_from_someone_who_missed_a_live_quiz(self):
        quiz = self.entry_quiz("closed", "live")
        self.login(self.student)
        for name in ["quiz_detail", "quiz_leaderboard"]:
            resp = self.client.get(self.url(name, quiz))
            self.assertNotContains(resp, SECRET)
            for mark in KEY_MARKS:
                self.assertNotContains(resp, mark)


class EntryContextTests(EntryBase):
    def test_detail_context_matrix(self):
        states = {"none": "not_required", "upcoming": "entry_upcoming", "open": "can_enter", "closed": "missed"}
        for entry, not_entered in states.items():
            quiz = self.entry_quiz(entry, "upcoming")
            entrant = self.make_user(f"e-{entry}@example.com", "Entrant")
            if entry != "none":
                QuizEntry.objects.create(user=entrant, quiz=quiz)
                QuizEntry.objects.create(user=self.staff, quiz=quiz)
            for who, state, entered in [
                (None, not_entered, False),
                (self.student, not_entered, False),
                (entrant, "not_required" if entry == "none" else "entered", entry != "none"),
                (self.staff, "not_required", entry != "none"),
            ]:
                with self.subTest(entry=entry, who=who):
                    self.client.logout()
                    if who:
                        self.login(who)
                    ctx = self.client.get(self.url("quiz_detail", quiz)).context
                    self.assertEqual((ctx["entry_state"], ctx["entered"]), (state, entered))
                    self.assertEqual(ctx["n_entered"], 0 if entry == "none" else 1)  # staff not counted
            board = self.client.get(self.url("quiz_leaderboard", quiz))
            self.assertEqual(board.context["n_entered"], 0 if entry == "none" else 1)

    @override_settings(LEADERBOARD_CACHE_SECONDS=60)
    def test_entering_refreshes_the_cached_count(self):
        quiz = self.entry_quiz("open")
        self.assertEqual(self.client.get(self.url("quiz_leaderboard", quiz)).context["n_entered"], 0)
        self.login(self.student)
        self.enter(quiz)
        self.assertEqual(self.client.get(self.url("quiz_leaderboard", quiz)).context["n_entered"], 1)

    def test_workshop_page_items_and_featured_state(self):
        open_q = self.entry_quiz("open", "upcoming", day=1)
        closed_q = self.entry_quiz("closed", "upcoming", day=2, opens_at=self.now + minutes(10))
        plain = self.make_quiz("closed", day=2, title="plain")
        self.login(self.student)
        QuizEntry.objects.create(user=self.student, quiz=open_q)
        with self.assertNumQueries(FuzzyInt(0, 8)):
            resp = self.client.get(reverse("home"))
        items = {i["quiz"].pk: i for d in resp.context["days"] for i in d["items"]}
        self.assertEqual(
            {pk: (i["entered"], i["entry_state"]) for pk, i in items.items()},
            {open_q.pk: (True, "entered"), closed_q.pk: (False, "missed"), plain.pk: (False, "not_required")},
        )
        # Entry open now beats a quiz that opens sooner.
        self.assertEqual(resp.context["featured"], open_q)
        self.assertEqual(resp.context["featured_entry_state"], "entered")
        self.client.logout()
        resp = self.client.get(reverse("home"))
        self.assertEqual(resp.context["featured_entry_state"], "can_enter")

    def test_featured_choice(self):
        def featured():
            return self.client.get(reverse("home")).context["featured"]

        self.assertIsNone(featured())
        self.assertIsNone(self.client.get(reverse("home")).context["featured_entry_state"])
        far = self.make_quiz("upcoming", opens_at=self.now + minutes(300), title="far")
        self.assertEqual(featured(), far)
        # Its entry opens before anything else happens: it is next.
        early_entry = self.make_quiz(
            "upcoming", opens_at=self.now + minutes(400), entry_opens_at=self.now + minutes(30), title="early entry")
        self.assertEqual(featured(), early_entry)
        sooner = self.make_quiz("upcoming", opens_at=self.now + minutes(20), title="sooner")
        self.assertEqual(featured(), sooner)
        # An entry window that already closed doesn't count as the next event.
        self.make_quiz("upcoming", opens_at=self.now + minutes(500),
                       entry_opens_at=self.now - minutes(50), entry_minutes=5, title="entry gone")
        self.assertEqual(featured(), sooner)
        entering = self.make_quiz(
            "upcoming", opens_at=self.now + minutes(600), entry_opens_at=self.now - minutes(1), title="entering")
        self.assertEqual(featured(), entering)
        live = self.make_quiz("live", title="live")
        self.assertEqual(featured(), live)

    def test_query_count_does_not_grow_with_entry_quizzes(self):
        self.login(self.student)

        def count():
            from django.db import connection
            from django.test.utils import CaptureQueriesContext

            with CaptureQueriesContext(connection) as ctx:
                self.client.get(reverse("home"))
            return len(ctx)

        QuizEntry.objects.create(user=self.student, quiz=self.entry_quiz("open", "upcoming"))
        few = count()
        for i in range(12):
            quiz = self.entry_quiz("open", "upcoming", day=i + 2)
            if i % 2:
                QuizEntry.objects.create(user=self.student, quiz=quiz)
        self.assertEqual(count(), few)


@with_index_template
class EntryIndexTests(EntryBase):
    def setUp(self):
        super().setUp()
        self.second = Workshop.objects.create(name="Second", slug="second")
        self.third = Workshop.objects.create(name="Third", slug="third")

    def test_entry_quizzes_and_the_entry_status(self):
        closing_late = self.make_quiz("upcoming", workshop=self.second, title="late",
                                      entry_opens_at=self.now - minutes(1), entry_minutes=30)
        closing_soon = self.make_quiz("upcoming", workshop=self.second, title="soon",
                                      entry_opens_at=self.now - minutes(1), entry_minutes=5)
        live_open = self.make_quiz("live", workshop=self.third, title="live, entry open",
                                   entry_opens_at=self.now - minutes(1))
        self.make_quiz("upcoming", workshop=self.third, entry_opens_at=self.now + minutes(1))  # not yet
        self.make_quiz("upcoming", workshop=self.workshop, opens_at=self.now + minutes(5))
        self.make_quiz("draft", workshop=self.workshop, entry_opens_at=self.now - minutes(1),
                       opens_at=self.now + minutes(50))
        fourth = Workshop.objects.create(name="Fourth", slug="fourth")
        self.make_quiz("upcoming", workshop=fourth, opens_at=self.now + minutes(500),
                       entry_opens_at=self.now + minutes(2))
        QuizEntry.objects.create(user=self.student, quiz=closing_late)
        self.login(self.student)
        ctx = self.client.get(reverse("home")).context
        self.assertEqual(
            [(c["workshop"].slug, c["status"]) for c in ctx["workshops"]],
            # live, then entry open, then upcoming by the next thing to happen
            [("third", "live"), ("second", "entry"), ("fourth", "upcoming"), ("genai-workshop", "upcoming")],
        )
        self.assertEqual(ctx["workshops"][1]["next_quiz"], closing_soon)
        self.assertEqual(
            [(i["quiz"], i["entered"], i["entry_state"]) for i in ctx["entry_quizzes"]],
            [(closing_soon, False, "can_enter"), (closing_late, True, "entered")],
        )
        self.assertEqual(ctx["entry_quizzes"][0]["quiz"].workshop, self.second)
        self.assertEqual(
            [(i["quiz"], i["attempt"], i["entered"], i["entry_state"]) for i in ctx["live_quizzes"]],
            [(live_open, None, False, "can_enter")],
        )
        self.client.logout()
        ctx = self.client.get(reverse("home")).context
        self.assertEqual([i["entry_state"] for i in ctx["entry_quizzes"]], ["can_enter", "can_enter"])

    def test_index_without_entry_windows(self):
        self.make_quiz("live", workshop=self.second)
        ctx = self.client.get(reverse("home")).context
        self.assertEqual(ctx["entry_quizzes"], [])
        self.assertEqual(ctx["live_quizzes"][0]["entry_state"], "not_required")
        self.assertFalse(ctx["live_quizzes"][0]["entered"])

    def test_queries_stay_bounded_with_entry_windows(self):
        self.login(self.student)

        def count():
            from django.db import connection
            from django.test.utils import CaptureQueriesContext

            with CaptureQueriesContext(connection) as ctx:
                self.client.get(reverse("home"))
            return len(ctx)

        self.make_quiz("upcoming", workshop=self.second, entry_opens_at=self.now - minutes(1))
        self.make_quiz("live", workshop=self.second, entry_opens_at=self.now - minutes(1))
        few = count()
        for i in range(10):
            w = Workshop.objects.create(name=f"W{i}", slug=f"w{i}")
            QuizEntry.objects.create(user=self.student, quiz=self.make_quiz(
                "upcoming", workshop=w, entry_opens_at=self.now - minutes(1)))
            self.make_quiz("live", workshop=w, entry_opens_at=self.now - minutes(1))
        self.assertEqual(count(), few)
        self.assertLessEqual(few, 7)


class LoadTestScriptTests(TestCase):
    """scripts/loadtest.py knows the entry step and the two refusal messages."""

    def load(self):
        import importlib.util
        from pathlib import Path

        path = Path(settings.BASE_DIR) / "scripts" / "loadtest.py"
        spec = importlib.util.spec_from_file_location("loadtest_script", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_messages_match_the_site(self):
        from . import views

        script = self.load()
        self.assertEqual(script.ENTRY_OVER, views.ENTRY_OVER)
        self.assertEqual(script.ENTRY_NOT_OPEN, views.ENTRY_NOT_OPEN)
