"""Regression tests from the student-flow bug hunt. Fixtures come from quiz.tests.base.Base."""
import json

from django.contrib.auth import get_user_model
from django.urls import reverse

from ..models import Attempt
from .base import Base, minutes, next_phone

User = get_user_model()


class SignupPasswordTests(Base):
    def test_a_password_with_a_space_at_the_end_still_logs_in(self):
        """Signup used to strip the password, login never did: the account was unusable
        with the password exactly as it was typed (phone keyboards add a trailing space)."""
        typed = "hello123 "
        resp = self.client.post(
            reverse("signup"),
            {"full_name": "Asha", "email": "asha@example.com", "phone": next_phone(), "password": typed},
        )
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertTrue(User.objects.get(username="asha@example.com").check_password(typed))
        self.client.post(reverse("logout"))
        resp = self.client.post(reverse("login"), {"username": "asha@example.com", "password": typed})
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertIn("_auth_user_id", self.client.session)

    def test_a_password_of_only_spaces_is_still_accepted_or_refused_cleanly(self):
        resp = self.client.post(
            reverse("signup"),
            {"full_name": "Asha", "email": "asha@example.com", "phone": next_phone(), "password": "      "},
        )
        self.assertIn(resp.status_code, (200, 302))


class ReviewRankTests(Base):
    def test_review_says_tied_when_the_leaderboard_does(self):
        quiz = self.make_quiz("live")
        me, other = self.make_user(), self.make_user("o@example.com", "Other")
        self.scored(me, quiz, 2, 30_000)
        self.scored(other, quiz, 2, 30_010)  # same tenth of a second: same rank
        self.login(me)
        board = self.client.get(self.url("quiz_leaderboard", quiz))
        self.assertContains(board, "(tied)")
        review = self.client.get(self.url("quiz_review", quiz))
        self.assertContains(review, "#1")
        self.assertContains(review, ", tied")

    def test_review_does_not_say_tied_when_alone_on_a_rank(self):
        quiz = self.make_quiz("live")
        me, other = self.make_user(), self.make_user("o@example.com", "Other")
        self.scored(me, quiz, 2, 30_000)
        self.scored(other, quiz, 1, 30_000)
        self.login(me)
        self.assertNotContains(self.client.get(self.url("quiz_review", quiz)), ", tied")


class OddInputTests(Base):
    def test_a_huge_quiz_id_is_a_404(self):
        self.login(self.make_user())
        for name in ("quiz_detail", "quiz_take", "quiz_review", "quiz_leaderboard"):
            resp = self.client.get(reverse(name, args=[10**30]))
            self.assertEqual(resp.status_code, 404, name)
        for name in ("quiz_enter", "quiz_start", "quiz_submit", "quiz_save"):
            resp = self.client.post(reverse(name, args=[10**30]))
            self.assertEqual(resp.status_code, 404, name)

    def test_deeply_nested_json_is_a_bad_request_not_a_crash(self):
        quiz = self.make_quiz("live")
        user = self.make_user()
        self.login(user)
        Attempt.objects.create(user=user, quiz=quiz)
        resp = self.client.post(
            self.url("quiz_save", quiz), data="[" * 100_000, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400)

    def test_odd_json_bodies(self):
        quiz = self.make_quiz("live")
        user = self.make_user()
        self.login(user)
        Attempt.objects.create(user=user, quiz=quiz)
        q = quiz.questions.first()
        bodies = [
            b"", b"null", b"[]", b'"x"', b"1", b"\xff\xfe", b"{",
            json.dumps({"question": q.pk}).encode(),
            json.dumps({"question": [q.pk], "choice": {}}).encode(),
            json.dumps({"question": 1e400, "choice": 1}).encode(),
            b'{"question": NaN, "choice": Infinity}',
            json.dumps({"question": "9" * 5000, "choice": "1"}).encode(),
            json.dumps({"question": -1, "choice": 2**70}).encode(),
        ]
        for body in bodies:
            resp = self.client.post(self.url("quiz_save", quiz), data=body, content_type="application/json")
            self.assertEqual(resp.status_code, 400, body[:40])


class LoggedOutAfterEnteringTests(Base):
    def test_a_logged_out_visitor_to_a_quiz_whose_entry_is_over_is_offered_log_in(self):
        """Somebody who entered and then opens the quiz logged out (another phone, an
        expired session) was only told "you can't take this one", with no way in."""
        quiz = self.make_quiz("live", entry_opens_at=self.now - minutes(30), entry_minutes=15)
        resp = self.client.get(self.url("quiz_detail", quiz))
        self.assertEqual(resp.context["entry_state"], "missed")
        self.assertContains(resp, f'{reverse("login")}?next={self.url("quiz_detail", quiz)}')
        home = self.client.get(reverse("home"))
        self.assertContains(home, f'{reverse("login")}?next={self.url("quiz_detail", quiz)}')


class AutoSubmitTokenTests(Base):
    def test_the_csrf_cookie_value_is_accepted_as_the_form_token_after_logging_in_again(self):
        """app.js copies the csrftoken cookie into the form before the submits it sends
        itself (timer at zero, autosave answered 409). After a log-out/log-in in another
        tab the token printed in the page is refused; the cookie value must be accepted,
        or the auto-submit bounces and the answers in it are dropped."""
        import re

        from django.test import Client

        quiz = self.make_quiz("live")
        q1 = quiz.questions.first()
        self.make_user()
        phone = Client(enforce_csrf_checks=True)

        def page_token(url):
            html = phone.get(url).content.decode()
            return re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', html).group(1)

        creds = {"username": "s@example.com", "password": "secret123"}
        phone.post(reverse("login"), {**creds, "csrfmiddlewaretoken": page_token(reverse("login"))})
        phone.post(self.url("quiz_start", quiz), {"csrfmiddlewaretoken": page_token(self.url("quiz_detail", quiz))})
        stale = page_token(self.url("quiz_take", quiz))
        phone.post(reverse("logout"), {"csrfmiddlewaretoken": stale})
        phone.post(reverse("login"), {**creds, "csrfmiddlewaretoken": page_token(reverse("login"))})

        answer = {f"q_{q1.pk}": self.right(q1).pk}
        resp = phone.post(self.url("quiz_submit", quiz), {**answer, "csrfmiddlewaretoken": stale})
        self.assertNotEqual(resp["Location"], self.url("quiz_review", quiz))  # refused
        self.assertFalse(Attempt.objects.get().is_submitted)
        cookie = phone.cookies["csrftoken"].value
        resp = phone.post(self.url("quiz_submit", quiz), {**answer, "csrfmiddlewaretoken": cookie})
        self.assertRedirects(resp, self.url("quiz_review", quiz), fetch_redirect_response=False)
        self.assertEqual(Attempt.objects.get().score, 1)
