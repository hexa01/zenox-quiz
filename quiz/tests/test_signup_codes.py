"""Signup with a phone number, and the email code step (settings.SIGNUP_EMAIL_CODE).

Time: `time.time` is replaced by a clock the test moves by hand, so the resend
wait, the wait between wrong tries, the hourly limits and the life of a code
can all be tested without sleeping. The memory cache reads the same clock, so
its entries expire with it, as they do in Redis on the server.

Tests marked `expectedFailure` describe the intended behaviour where the code
does something else today; each says what happens instead.
"""
import re
import time
import unittest
from unittest import mock

from django.contrib.auth.hashers import check_password
from django.core import mail
from django.core.cache import caches
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from .. import signup_codes
from ..forms import EMAIL_TAKEN, PHONE_TAKEN
from ..models import (
    Attempt, Attendance, SignupSource, StudentProfile, Workshop, normalize_phone,
)
from .base import Base, User, minutes

SIGNUP = "/signup/"
DETAILS = {
    "full_name": "Asha Rai",
    "email": "asha@example.com",
    "phone": "9841234567",
    "password": "secret123",
}
ASK = "Zenox team member"


class Clock:
    """Stands in for time.time(); starts at the real time and only moves when told."""

    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class BrokenCache:
    """A cache whose every call fails, like Redis being down."""

    def __getattr__(self, name):
        def boom(*args, **kwargs):
            raise ConnectionError("redis is down")

        return boom


class NoDeleteCache:
    """The real cache, except that deleting fails (Redis went away mid-request)."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        if name in ("delete", "delete_many"):
            def boom(*args, **kwargs):
                raise ConnectionError("redis is down")

            return boom
        return getattr(self._real, name)


class SignupBase(Base):
    def setUp(self):
        super().setUp()
        caches["signup"].clear()
        self.clock = Clock()
        patcher = mock.patch("time.time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ---- requests ----
    def step1(self, client=None, **over):
        data = dict(DETAILS)
        data.update(over)
        extra = {k: data.pop(k) for k in list(data) if k.isupper()}
        return (client or self.client).post(SIGNUP, data, **extra)

    def act(self, action, client=None, **data):
        extra = {k: data.pop(k) for k in list(data) if k.isupper()}
        return (client or self.client).post(SIGNUP, {"action": action, **data}, **extra)

    def verify(self, code, client=None, **data):
        return self.act("verify", client, code=code, **data)

    def resend(self, client=None, **data):
        return self.act("resend", client, **data)

    def edit(self, client=None, **data):
        return self.act("edit", client, **data)

    # ---- reading results ----
    def sent_code(self, index=-1):
        found = re.search(r"\b(\d{6})\b", mail.outbox[index].body)
        self.assertIsNotNone(found, "the mail has no 6-digit code")
        return found.group(1)

    def other_code(self, code):
        return f"{(int(code) + 1) % 10**6:06d}"

    def ctx(self, resp, name, default=None):
        return resp.context.get(name, default) if resp.context is not None else default

    def is_code_page(self, resp):
        return resp.status_code == 200 and bool(self.ctx(resp, "code_step"))

    def is_form_page(self, resp):
        return resp.status_code == 200 and not self.ctx(resp, "code_step")

    def form_errors(self, resp):
        form = self.ctx(resp, "form")
        return [str(e) for e in form.non_field_errors()] if form is not None else []

    def assertNothingCreated(self):
        self.assertEqual(User.objects.count(), 0)
        self.assertEqual(StudentProfile.objects.count(), 0)
        self.assertEqual(SignupSource.objects.count(), 0)

    def assertLoggedIn(self, client, email):
        user = User.objects.get(username=email)
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        return user

    def assertLoggedOut(self, client):
        self.assertNotIn("_auth_user_id", client.session)

    def pending_in_cache(self, email=DETAILS["email"]):
        return caches["signup"].get(signup_codes._keys(email)["pending"])


# =========================================================================== setting off
@override_settings(SIGNUP_EMAIL_CODE=False)
class SignupWithoutCodeTests(SignupBase):
    def test_page_shows_no_code_step(self):
        resp = self.client.get(SIGNUP)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(self.ctx(resp, "code_step"))
        self.assertNotContains(resp, 'name="code"')
        self.assertNotContains(resp, 'name="action"')
        self.assertContains(resp, 'name="phone"')

    def test_signup_creates_the_account_at_once_with_the_phone(self):
        resp = self.step1(phone="+977 984-1234567")
        self.assertRedirects(resp, reverse("home"))
        user = self.assertLoggedIn(self.client, "asha@example.com")
        self.assertEqual(user.profile.phone, "9841234567")
        self.assertTrue(user.check_password("secret123"))
        self.assertEqual(SignupSource.objects.filter(user=user).count(), 1)
        self.assertEqual(mail.outbox, [])
        self.assertIsNone(self.pending_in_cache())

    def test_code_step_fields_are_ignored(self):
        resp = self.step1(action="verify", code="123456")
        self.assertRedirects(resp, reverse("home"))
        self.assertEqual(User.objects.count(), 1)
        self.client.logout()
        resp = self.act("verify", code="123456")  # no details: just an invalid form
        self.assertTrue(self.is_form_page(resp))
        self.assertNotContains(resp, 'name="code"')
        self.assertEqual(User.objects.count(), 1)

    def test_phone_is_required_and_checked_on_the_server(self):
        bad = [
            "", "   ", "984123456", "98412345678", "9541234567", "1234567890", "abcdefghij",
            "+1 984 123 4567 99", "९८४१२३४५६७", "0000000000",
        ]
        for phone in bad:
            with self.subTest(phone=phone):
                resp = self.step1(phone=phone)
                self.assertEqual(resp.status_code, 200)
                self.assertIn("phone", resp.context["form"].errors)
        data = dict(DETAILS)
        del data["phone"]
        resp = self.client.post(SIGNUP, data)
        self.assertIn("phone", resp.context["form"].errors)
        self.assertNothingCreated()

    def test_phone_formats_are_one_number(self):
        for text in [
            "9841234567", "+9779841234567", "+977 984-1234567", "009779841234567",
            "977 9841234567", " 984 123 4567 ", "(984) 123-4567", "+977-98-41-23-45-67",
        ]:
            with self.subTest(text=text):
                self.assertEqual(normalize_phone(text), "9841234567")
        for prefix in ("96", "97", "98"):
            self.assertEqual(normalize_phone(prefix + "12345678"), prefix + "12345678")
        # ten digits that happen to start with the country code are a 97 number
        self.assertEqual(normalize_phone("9779812345"), "9779812345")
        for text in ["", None, "95" + "1" * 8, "9" * 9, "9" * 11, "8841234567"]:
            with self.subTest(text=text):
                self.assertEqual(normalize_phone(text), "")

    def test_a_short_number_with_the_country_code_is_refused(self):
        """ "+977 9841234" (three digits missing) is a short number: the country
        code after a plus sign is never read as part of the number."""
        self.assertEqual(normalize_phone("+977 9841234"), "")
        self.assertEqual(normalize_phone("+1 9841234567"), "")
        self.assertEqual(normalize_phone("+977 9841234567"), "9841234567")

    def test_same_phone_in_another_format_is_a_duplicate(self):
        self.step1()
        self.client.logout()
        for phone in ["+977 9841234567", "984-123-4567", "009779841234567"]:
            with self.subTest(phone=phone):
                resp = self.step1(email="other@example.com", phone=phone)
                self.assertEqual(resp.status_code, 200)
                self.assertIn(PHONE_TAKEN, resp.context["form"].errors["phone"])
        self.assertEqual(User.objects.count(), 1)

    def test_gmail_dots_and_tags_are_one_inbox(self):
        self.step1(email="asha.rai@gmail.com")
        self.client.logout()
        for email in ["asharai@gmail.com", "a.s.h.a.rai+x@gmail.com", "ASHA.RAI@GoogleMail.com"]:
            with self.subTest(email=email):
                resp = self.step1(email=email, phone="9800000001")
                self.assertIn(EMAIL_TAKEN, resp.context["form"].errors["email"])
        # other providers: a dot is another person
        resp = self.step1(email="asharai@example.com", phone="9800000002")
        self.assertRedirects(resp, reverse("home"))
        self.assertEqual(User.objects.count(), 2)

    def test_phone_taken_between_check_and_save_leaves_no_half_account(self):
        self.step1()
        self.client.logout()
        with mock.patch("quiz.forms.phone_taken", return_value=False):  # lost the race
            resp = self.step1(email="other@example.com")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.form_errors(resp), [PHONE_TAKEN])
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(StudentProfile.objects.count(), 1)
        self.assertLoggedOut(self.client)

    def test_email_taken_between_check_and_save_leaves_no_half_account(self):
        self.step1()
        self.client.logout()
        with mock.patch("quiz.forms.email_taken", return_value=False):
            resp = self.step1(phone="9800000001")
        self.assertEqual(resp.status_code, 200)
        # (views.email_taken is the real one, so the message names the email)
        self.assertEqual(self.form_errors(resp), [EMAIL_TAKEN])
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(StudentProfile.objects.count(), 1)

    def test_password_is_kept_exactly_as_typed(self):
        self.step1(password="  spaced pass  ")
        self.client.logout()
        resp = self.client.post(
            reverse("login"), {"username": DETAILS["email"], "password": "  spaced pass  "}
        )
        self.assertRedirects(resp, reverse("home"))


# =========================================================================== phone is optional in the database
class PhoneIsOptionalInTheDatabaseTests(SignupBase):
    def test_user_without_a_profile_can_log_in_and_take_a_quiz(self):
        user = self.make_user("old@example.com", "Old Student")
        self.assertFalse(StudentProfile.objects.filter(user=user).exists())
        quiz = self.make_quiz("live")
        resp = self.client.post(
            reverse("login"), {"username": "old@example.com", "password": "secret123"}
        )
        self.assertRedirects(resp, reverse("home"))
        for name, args in [
            ("home", []), ("overall_leaderboard", []), ("quiz_detail", [quiz.pk]),
            ("workshop_detail", [self.workshop.slug]),
            ("workshop_leaderboard", [self.workshop.slug]),
        ]:
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(name, args=args), follow=True).status_code, 200)
        self.client.post(self.url("quiz_start", quiz))
        attempt = Attempt.objects.get(user=user, quiz=quiz)
        self.assertEqual(self.client.get(self.url("quiz_take", quiz)).status_code, 200)
        q = quiz.questions.first()
        self.submit(quiz, [self.right(q)])
        attempt.refresh_from_db()
        self.assertIsNotNone(attempt.submitted_at)
        self.assertEqual(self.client.get(self.url("quiz_leaderboard", quiz)).status_code, 200)

    def test_createsuperuser_works_without_a_phone(self):
        with mock.patch.dict("os.environ", {"DJANGO_SUPERUSER_PASSWORD": "secret123"}):
            call_command(
                "createsuperuser", interactive=False, username="boss@example.com",
                email="boss@example.com", verbosity=0,
            )
        boss = User.objects.get(username="boss@example.com")
        self.assertTrue(boss.is_superuser)
        self.assertFalse(StudentProfile.objects.filter(user=boss).exists())
        resp = self.client.post(
            reverse("login"), {"username": "boss@example.com", "password": "secret123"}
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.client.get(reverse("home"), follow=True).status_code, 200)

    def test_admin_pages_for_users_without_a_profile(self):
        student = self.make_user("old@example.com", "Old Student")
        self.login(self.make_staff())
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:auth_user_changelist")).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("admin:auth_user_change", args=[student.pk])).status_code, 200
        )
        self.assertEqual(self.client.get(reverse("admin:auth_user_add")).status_code, 200)

    def test_many_profiles_may_have_no_phone_but_a_number_is_unique(self):
        a, b, c = (self.make_user(f"{n}@example.com") for n in "abc")
        StudentProfile.objects.create(user=a, phone=None)
        StudentProfile.objects.create(user=b, phone="")  # stored as "none", not a shared ""
        self.assertIsNone(StudentProfile.objects.get(user=b).phone)
        StudentProfile.objects.create(user=c, phone="9841234567")
        d = self.make_user("d@example.com")
        with self.assertRaises(IntegrityError), transaction.atomic():
            StudentProfile.objects.create(user=d, phone="9841234567")

    def test_profile_clean_normalises_the_number(self):
        profile = StudentProfile(user=self.make_user(), phone="984-123-4567")
        profile.full_clean()
        self.assertEqual(profile.phone, "9841234567")
        with self.assertRaises(ValidationError):
            StudentProfile(user=self.make_user("x@example.com"), phone="12345").full_clean()

    def test_profile_clean_accepts_every_format_the_signup_form_accepts(self):
        # Django checks the length before clean() strips the number down, so the
        # field has to be as long as what the signup form lets a student type.
        for n, text in enumerate(["+977 984-1234567", "+977 984 123 4567", "00977 9841234567"]):
            with self.subTest(text=text):
                profile = StudentProfile(user=self.make_user(f"p{n}@example.com"), phone=text)
                profile.full_clean()
                self.assertEqual(profile.phone, "9841234567")

    @override_settings(SIGNUP_EMAIL_CODE=False)
    def test_phone_never_appears_on_a_public_page(self):
        phone = "9811122233"
        self.step1(phone=phone)
        user = User.objects.get(username=DETAILS["email"])
        self.assertEqual(user.profile.phone, phone)
        closed = self.make_quiz("closed")
        self.scored(user, closed, 9, 61_000)
        live = self.make_quiz("live")
        other = Client()
        other.force_login(self.make_user("peer@example.com", "Peer"))
        pages = [
            reverse("home"), reverse("overall_leaderboard"), reverse("events"), reverse("workshops"),
            reverse("workshop_detail", args=[self.workshop.slug]),
            reverse("workshop_leaderboard", args=[self.workshop.slug]),
            self.url("quiz_detail", closed), self.url("quiz_leaderboard", closed),
            self.url("quiz_leaderboard", live), self.url("quiz_detail", live),
            reverse("login"), SIGNUP,
        ]
        for label, client in [("anonymous", Client()), ("another student", other), ("the student", self.client)]:
            for page in pages:
                with self.subTest(who=label, page=page):
                    resp = client.get(page, follow=True)
                    self.assertEqual(resp.status_code, 200)
                    self.assertNotIn(phone, resp.content.decode())
        # the leaderboard does show this student, so the pages above were not empty
        self.assertContains(Client().get(self.url("quiz_leaderboard", closed)), "Asha Rai")


# =========================================================================== the code step
@override_settings(SIGNUP_EMAIL_CODE=True)
class CodeBase(SignupBase):
    pass


class CodeFlowTests(CodeBase):
    def test_get_shows_the_plain_form(self):
        resp = self.client.get(SIGNUP)
        self.assertTrue(self.is_form_page(resp))
        self.assertNotContains(resp, 'name="code"')
        self.assertContains(resp, 'name="phone"')

    def test_step_one_sends_a_code_and_creates_nothing(self):
        resp = self.step1(email="  Asha@Example.COM ", full_name="  Asha   Rai ", phone="+977 9841234567")
        self.assertTrue(self.is_code_page(resp))
        self.assertNothingCreated()
        self.assertLoggedOut(self.client)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["asha@example.com"])
        self.assertRegex(self.sent_code(), r"^\d{6}$")
        self.assertIn(self.sent_code(), mail.outbox[0].subject)

    def test_code_page_locks_the_details_and_offers_three_actions(self):
        resp = self.step1()
        html = resp.content.decode()
        self.assertEqual(resp.context["email"], "asha@example.com")
        form = resp.context["form"]
        self.assertTrue(all(f.disabled for f in form.fields.values()))
        self.assertRegex(html, r"<fieldset[^>]*\bdisabled\b")
        self.assertIn('value="Asha Rai"', html)
        self.assertIn('value="asha@example.com"', html)
        self.assertIn('value="9841234567"', html)
        self.assertNotIn("secret123", html)
        self.assertIn('name="code"', html)
        for action in ("verify", "resend", "edit"):
            self.assertRegex(html, rf'name="action"\s+value="{action}"')
        self.assertFalse(re.search(r'name="password"[^>]*\bvalue="[^"]', html))

    def test_right_code_creates_the_account_and_logs_in(self):
        self.step1(phone="+977 984-1234567", password="  spaced pass  ")
        resp = self.verify(self.sent_code())
        self.assertRedirects(resp, reverse("home"))
        user = self.assertLoggedIn(self.client, "asha@example.com")
        self.assertEqual(user.email, "asha@example.com")
        self.assertEqual(user.first_name, "Asha Rai")
        self.assertFalse(user.is_staff)
        self.assertEqual(user.profile.phone, "9841234567")
        self.assertEqual(SignupSource.objects.filter(user=user).count(), 1)
        self.assertIsNone(self.pending_in_cache())
        self.assertNotIn(signup_codes.SESSION_KEY, self.client.session)
        # the password typed in step one logs in, exactly as typed
        fresh = Client()
        resp = fresh.post(reverse("login"), {"username": "asha@example.com", "password": "  spaced pass  "})
        self.assertRedirects(resp, reverse("home"))
        resp = Client().post(reverse("login"), {"username": "asha@example.com", "password": "spaced pass"})
        self.assertEqual(resp.status_code, 200)

    def test_code_typed_with_spaces_is_accepted(self):
        self.step1()
        code = self.sent_code()
        resp = self.verify(f" {code[:3]} {code[3:]} ")
        self.assertRedirects(resp, reverse("home"))

    def test_verify_records_the_source_and_follows_next(self):
        event = Workshop.objects.create(name="Stall", slug="stall", kind="event")
        quiz = self.make_quiz("live")
        target = self.url("quiz_detail", quiz)
        resp = self.step1(next=target, **{"from": "stall"})
        self.assertEqual(resp.context["next"], target)
        self.assertEqual(resp.context["source"], "stall")
        self.assertContains(resp, f'name="next" value="{target}"')
        resp = self.verify(self.sent_code(), next=target, **{"from": "stall"})
        self.assertRedirects(resp, target)
        self.assertEqual(SignupSource.objects.get().workshop, event)

    def test_source_comes_from_next_when_there_is_no_from(self):
        quiz = self.make_quiz("live")
        self.step1()
        self.verify(self.sent_code(), next=self.url("quiz_detail", quiz))
        self.assertEqual(SignupSource.objects.get().workshop, self.workshop)

    def test_verify_finishes_a_pending_check_in(self):
        event = Workshop.objects.create(
            name="Stall", slug="stall", kind="event", starts_on=timezone.localdate(), checkin_mode="qr"
        )
        self.client.get(f"/check-in/stall/?c={event.current_code()}")
        self.step1()
        self.assertEqual(Attendance.objects.count(), 0)
        self.verify(self.sent_code())
        self.assertEqual(
            Attendance.objects.filter(user__username="asha@example.com", workshop=event).count(), 1
        )

    def test_get_with_a_pending_signup_shows_the_code_page(self):
        self.step1()
        resp = self.client.get(SIGNUP)
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(resp.context["email"], "asha@example.com")
        self.assertEqual(len(mail.outbox), 1)
        # another browser sees the plain form
        self.assertTrue(self.is_form_page(Client().get(SIGNUP)))

    def test_edit_shows_the_form_filled_in_without_the_password(self):
        self.step1()
        resp = self.edit()
        self.assertTrue(self.is_form_page(resp))
        html = resp.content.decode()
        self.assertIn('value="Asha Rai"', html)
        self.assertIn('value="asha@example.com"', html)
        self.assertIn('value="9841234567"', html)
        self.assertNotIn("secret123", html)
        self.assertNotIn('name="code"', html)
        self.assertFalse(any(f.disabled for f in resp.context["form"].fields.values()))
        self.assertNothingCreated()
        self.assertEqual(len(mail.outbox), 1)

    def test_same_email_again_within_the_wait_keeps_the_code_and_uses_the_new_details(self):
        self.step1()
        code = self.sent_code()
        self.edit()
        self.clock.advance(20)
        resp = self.step1(full_name="Asha B. Rai", phone="9800000009", password="another-pass")
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(len(mail.outbox), 1)  # no second mail
        self.assertContains(resp, 'value="Asha B. Rai"')
        resp = self.verify(code)
        self.assertRedirects(resp, reverse("home"))
        user = self.assertLoggedIn(self.client, "asha@example.com")
        self.assertEqual(user.first_name, "Asha B. Rai")
        self.assertEqual(user.profile.phone, "9800000009")
        self.assertTrue(user.check_password("another-pass"))
        self.assertFalse(user.check_password("secret123"))

    def test_changed_details_are_validated_again(self):
        self.make_user("taken@example.com")
        self.step1()
        self.edit()
        resp = self.step1(phone="12345")
        self.assertTrue(self.is_form_page(resp))
        self.assertIn("phone", resp.context["form"].errors)
        resp = self.step1(email="taken@example.com")
        self.assertIn("email", resp.context["form"].errors)
        # the signup that was waiting still stands, with the details it had
        resp = self.verify(self.sent_code())
        self.assertRedirects(resp, reverse("home"))
        self.assertEqual(User.objects.get(username="asha@example.com").profile.phone, "9841234567")

    def test_keeping_the_code_does_not_make_it_live_longer(self):
        self.step1()
        code = self.sent_code()
        self.clock.advance(30)
        self.edit()
        self.step1(full_name="New Name")
        self.clock.advance(10 * 60 - 30 + 1)
        resp = self.verify(code)
        self.assertTrue(self.is_form_page(resp))
        self.assertEqual(resp.context["error"], signup_codes.EXPIRED)
        self.assertNothingCreated()

    def test_a_different_email_sends_a_new_code(self):
        self.step1()
        first = self.sent_code()
        self.edit()
        resp = self.step1(email="rai@example.com")
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[1].to, ["rai@example.com"])
        self.assertEqual(resp.context["email"], "rai@example.com")
        second = self.sent_code()
        if first != second:
            resp = self.verify(first)  # the code for the first address finishes nothing
            self.assertTrue(self.is_code_page(resp))
            self.assertNothingCreated()
        resp = self.verify(second)
        self.assertRedirects(resp, reverse("home"))
        self.assertEqual([u.username for u in User.objects.all()], ["rai@example.com"])

    def test_resend_replaces_the_code_and_starts_the_tries_again(self):
        self.step1()
        old = self.sent_code()
        wrong = self.other_code(old)
        self.verify(wrong)
        self.verify(wrong)  # the wait starts
        self.clock.advance(61)
        resp = self.resend()
        self.assertTrue(self.is_code_page(resp))
        self.assertIn("new code", resp.context["notice"])
        self.assertEqual(len(mail.outbox), 2)
        new = self.sent_code()
        if new != old:
            resp = self.verify(old)
            self.assertTrue(self.is_code_page(resp))
            self.assertEqual(resp.context["code_error"], signup_codes.WRONG)
            self.assertNothingCreated()
        resp = self.verify(new)
        self.assertRedirects(resp, reverse("home"))
        self.assertLoggedIn(self.client, "asha@example.com")

    def test_resend_too_soon_sends_nothing_and_the_old_code_still_works(self):
        self.step1()
        code = self.sent_code()
        self.clock.advance(59)
        resp = self.resend()
        self.assertTrue(self.is_code_page(resp))
        self.assertIn("A code was just sent", resp.context["code_error"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertRedirects(self.verify(code), reverse("home"))

    def test_code_expires(self):
        self.step1()
        code = self.sent_code()
        self.clock.advance(10 * 60 - 2)
        self.assertTrue(self.is_code_page(self.client.get(SIGNUP)))
        self.clock.advance(3)
        resp = self.verify(code)
        self.assertTrue(self.is_form_page(resp))
        self.assertEqual(resp.context["error"], signup_codes.EXPIRED)
        self.assertNothingCreated()
        self.assertTrue(self.is_form_page(self.client.get(SIGNUP)))

    @override_settings(SIGNUP_CODE_MINUTES=2)
    def test_code_life_follows_the_setting(self):
        self.step1()
        code = self.sent_code()
        self.assertIn("2 minutes", mail.outbox[0].body)
        self.clock.advance(121)
        resp = self.verify(code)
        self.assertEqual(self.ctx(resp, "error"), signup_codes.EXPIRED)
        self.assertNothingCreated()

    def test_code_works_just_before_it_expires(self):
        self.step1()
        code = self.sent_code()
        self.clock.advance(10 * 60 - 2)
        self.assertRedirects(self.verify(code), reverse("home"))

    def test_invalid_details_send_nothing(self):
        self.make_user("taken@example.com")
        for over in [{"phone": "123"}, {"email": "nope"}, {"password": "1"}, {"full_name": " "},
                     {"email": "taken@example.com"}]:
            with self.subTest(over=over):
                resp = self.step1(**over)
                self.assertTrue(self.is_form_page(resp))
                self.assertTrue(resp.context["form"].errors)
        self.assertEqual(mail.outbox, [])
        self.assertEqual(User.objects.count(), 1)
        self.assertNotIn(signup_codes.SESSION_KEY, self.client.session)

    def test_a_used_code_cannot_be_used_again(self):
        self.step1()
        code = self.sent_code()
        self.verify(code)
        self.client.logout()
        resp = self.verify(code)
        self.assertEqual(self.ctx(resp, "error"), signup_codes.EXPIRED)
        resp = self.verify(code, Client())
        self.assertEqual(self.ctx(resp, "error"), signup_codes.EXPIRED)
        self.assertEqual(User.objects.count(), 1)


# =========================================================================== wrong codes
class WrongCodeTests(CodeBase):
    def start(self):
        self.step1()
        code = self.sent_code()
        return code, self.other_code(code)

    def test_first_two_wrong_tries_have_no_wait_then_fifteen_seconds(self):
        code, wrong = self.start()
        for _ in range(2):
            resp = self.verify(wrong)
            self.assertTrue(self.is_code_page(resp))
            self.assertEqual(resp.context["code_error"], signup_codes.WRONG)
        resp = self.verify(wrong)
        # (the page rounds the seconds up, so a full 15 can read as 16)
        self.assertRegex(resp.context["code_error"], r"^Wait 1[56] seconds")
        self.clock.advance(14)
        resp = self.verify(wrong)
        self.assertIn("Wait", resp.context["code_error"])
        self.clock.advance(1)
        resp = self.verify(wrong)  # third counted try
        self.assertEqual(resp.context["code_error"], signup_codes.WRONG)
        resp = self.verify(wrong)  # and the wait is on again after every wrong try now
        self.assertIn("Wait", resp.context["code_error"])
        self.assertNothingCreated()

    def test_second_try_can_be_the_right_code_straight_away(self):
        code, wrong = self.start()
        self.verify(wrong)
        self.assertRedirects(self.verify(code), reverse("home"))

    def test_the_right_code_is_refused_during_the_wait_and_works_after_it(self):
        code, wrong = self.start()
        self.verify(wrong)
        self.verify(wrong)
        for _ in range(30):
            resp = self.verify(code)
            self.assertTrue(self.is_code_page(resp))
            self.assertIn("Wait", resp.context["code_error"])
        self.assertNothingCreated()
        self.clock.advance(15)
        self.assertRedirects(self.verify(code), reverse("home"))

    def test_tries_during_the_wait_do_not_count_as_guesses(self):
        code, wrong = self.start()
        counted = 0
        for _ in range(9):  # nine counted wrong tries, with a burst of refused ones in between
            resp = self.verify(wrong)
            self.assertEqual(resp.context["code_error"], signup_codes.WRONG)
            counted += 1
            if counted >= 2:
                for _ in range(5):
                    self.assertIn("Wait", self.verify(wrong).context["code_error"])
                self.clock.advance(15)
        # the tenth counted try is still allowed, and it is the right code
        self.assertRedirects(self.verify(code), reverse("home"))

    def test_code_is_dead_after_ten_tries(self):
        code, wrong = self.start()
        for n in range(1, 11):
            resp = self.verify(wrong)
            expected = signup_codes.DEAD if n == 10 else signup_codes.WRONG
            self.assertEqual(resp.context["code_error"], expected, f"try {n}")
            self.clock.advance(15)
        for _ in range(3):
            resp = self.verify(code)
            self.assertTrue(self.is_code_page(resp))
            self.assertEqual(resp.context["code_error"], signup_codes.DEAD)
            self.clock.advance(15)
        self.assertNothingCreated()
        self.assertTrue(self.is_code_page(self.client.get(SIGNUP)))
        # only a new code works
        resp = self.resend()
        self.assertEqual(len(mail.outbox), 2)
        self.assertRedirects(self.verify(self.sent_code()), reverse("home"))
        self.assertLoggedIn(self.client, DETAILS["email"])

    def test_wait_cannot_be_skipped_by_edit_and_resubmit(self):
        code, wrong = self.start()
        self.verify(wrong)
        self.verify(wrong)
        self.edit()
        resp = self.step1()  # same email, inside the resend wait: same code, same tries
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Wait", self.verify(code).context["code_error"])
        self.assertNothingCreated()

    def test_wait_cannot_be_skipped_by_reloading_or_asking_for_a_code(self):
        code, wrong = self.start()
        self.verify(wrong)
        self.verify(wrong)
        self.client.get(SIGNUP)
        self.resend()  # refused: inside the 60 seconds
        self.act("nonsense")
        self.assertIn("Wait", self.verify(code).context["code_error"])
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(SIGNUP_CODE_TRY_WAIT_SECONDS=1)
    def test_edit_and_resubmit_gives_no_fresh_tries_without_a_new_code(self):
        code, wrong = self.start()
        for _ in range(9):
            self.assertEqual(self.verify(wrong).context["code_error"], signup_codes.WRONG)
            self.clock.advance(1)
        self.edit()
        resp = self.step1(full_name="Someone Else")
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(len(mail.outbox), 1)
        resp = self.verify(wrong)  # the tenth try, not a first one
        self.assertEqual(resp.context["code_error"], signup_codes.DEAD)
        self.clock.advance(1)
        self.assertEqual(self.verify(code).context["code_error"], signup_codes.DEAD)
        # a dead code is not revived by sending the details again either
        self.edit()
        resp = self.step1()
        self.assertTrue(self.is_form_page(resp))
        self.assertIn("A code was just sent", self.form_errors(resp)[0])
        self.assertEqual(self.verify(code).context["code_error"], signup_codes.DEAD)
        self.assertNothingCreated()

    @override_settings(SIGNUP_CODE_TRY_WAIT_SECONDS=1, SIGNUP_CODES_PER_EMAIL_HOUR=5)
    def test_at_most_ten_guesses_per_code_and_fifty_per_email_an_hour(self):
        """Every route to another guess: waiting, a new code, edit and resubmit, a second browser."""
        self.step1()
        guesses = {}  # mail number -> counted guesses against that code
        other = Client()
        for _ in range(400):
            code = self.sent_code()
            resp = self.verify(self.other_code(code))
            error = self.ctx(resp, "code_error", "")
            if error == signup_codes.WRONG or (
                error == signup_codes.DEAD and guesses.get(len(mail.outbox), 0) < 10
            ):
                guesses[len(mail.outbox)] = guesses.get(len(mail.outbox), 0) + 1
            # everything an attacker could press between guesses
            self.verify(self.other_code(code), other)  # a browser that did not ask: no guess
            self.edit()
            self.step1()
            self.resend()
            self.clock.advance(1)
            if not self.is_code_page(self.client.get(SIGNUP)):
                break
        self.assertTrue(guesses)
        self.assertEqual(set(guesses.values()), {10})  # every code got its ten, never more
        self.assertEqual(len(mail.outbox), 5)
        self.assertEqual(sum(guesses.values()), 50)
        self.assertNothingCreated()

    def test_a_browser_that_did_not_ask_cannot_guess(self):
        code, wrong = self.start()
        stranger = Client()
        for _ in range(20):
            resp = self.verify(code, stranger)  # even the right code
            self.assertTrue(self.is_form_page(resp))
            self.assertEqual(resp.context["error"], signup_codes.EXPIRED)
        self.assertNothingCreated()
        # and it used up none of the real student's tries
        for _ in range(9):
            self.verify(wrong)
            self.clock.advance(15)
        self.assertRedirects(self.verify(code), reverse("home"))

    def test_an_empty_or_short_code_is_not_a_guess(self):
        code, _ = self.start()
        # far more than the ten tries a code allows, with no waiting in between
        for typed in ["", "12", "12345", "abc"] * 5:
            resp = self.verify(typed)
            self.assertTrue(self.is_code_page(resp))
            self.assertEqual(resp.context["code_error"], signup_codes.INCOMPLETE)
        self.assertNothingCreated()
        self.assertRedirects(self.verify(code), reverse("home"))


# =========================================================================== two browsers
class TwoBrowserTests(CodeBase):
    def setUp(self):
        super().setUp()
        self.a, self.b = Client(), Client()

    def test_second_browser_cannot_get_a_code_for_the_same_email_inside_the_wait(self):
        self.step1(self.a)
        resp = self.step1(self.b, phone="9800000002", password="attacker-pass")
        self.assertTrue(self.is_form_page(resp))
        self.assertIn("A code was just sent", self.form_errors(resp)[0])
        self.assertEqual(len(mail.outbox), 1)
        # B has nothing to verify with, even knowing the code
        resp = self.verify(self.sent_code(), self.b)
        self.assertEqual(self.ctx(resp, "error"), signup_codes.EXPIRED)
        self.assertNothingCreated()
        # A is untouched, with A's own details
        self.assertRedirects(self.verify(self.sent_code(), self.a), reverse("home"))
        user = User.objects.get()
        self.assertTrue(user.check_password("secret123"))
        self.assertEqual(user.profile.phone, "9841234567")

    def test_second_browser_after_the_wait_takes_over_and_the_first_is_over(self):
        self.step1(self.a)
        code_a = self.sent_code()
        self.clock.advance(61)
        resp = self.step1(self.b, phone="9800000002", password="other-pass", full_name="B Person")
        self.assertTrue(self.is_code_page(resp))
        code_b = self.sent_code()
        self.assertEqual(len(mail.outbox), 2)
        # A's signup is over: neither code finishes it, so B's details can never be
        # confirmed by A's session nor A's by B's code
        for code in (code_a, code_b):
            resp = self.verify(code, self.a)
            self.assertTrue(self.is_form_page(resp))
            self.assertEqual(resp.context["error"], signup_codes.EXPIRED)
        self.assertNothingCreated()
        if code_a != code_b:
            resp = self.verify(code_a, self.b)
            self.assertEqual(self.ctx(resp, "code_error"), signup_codes.WRONG)
        self.assertRedirects(self.verify(code_b, self.b), reverse("home"))
        user = User.objects.get()
        self.assertEqual(user.first_name, "B Person")
        self.assertTrue(user.check_password("other-pass"))
        self.assertLoggedOut(self.a)

    def test_same_phone_two_emails_first_to_verify_wins(self):
        self.step1(self.a, email="a@example.com")
        code_a = self.sent_code()
        resp = self.step1(self.b, email="b@example.com")
        self.assertTrue(self.is_code_page(resp))  # nobody has the phone yet
        code_b = self.sent_code()
        self.assertRedirects(self.verify(code_a, self.a), reverse("home"))
        resp = self.verify(code_b, self.b)
        self.assertTrue(self.is_form_page(resp))
        self.assertEqual(resp.context["error"], PHONE_TAKEN)
        self.assertEqual([u.username for u in User.objects.all()], ["a@example.com"])
        self.assertEqual(StudentProfile.objects.count(), 1)
        self.assertEqual(SignupSource.objects.count(), 1)
        self.assertLoggedOut(self.b)
        # B's waiting signup is gone; the form is filled in for another go, no password
        self.assertNotIn(signup_codes.SESSION_KEY, self.b.session)
        self.assertIsNone(self.pending_in_cache("b@example.com"))
        self.assertContains(resp, 'value="b@example.com"')
        self.assertNotContains(resp, "secret123")
        resp = self.verify(code_b, self.b)
        self.assertEqual(self.ctx(resp, "error"), signup_codes.EXPIRED)
        self.assertEqual(User.objects.count(), 1)

    def test_email_taken_while_the_code_was_on_its_way(self):
        self.step1(self.a)
        code = self.sent_code()
        self.make_user(DETAILS["email"], "Made By Admin")
        resp = self.verify(code, self.a)
        self.assertTrue(self.is_form_page(resp))
        self.assertEqual(resp.context["error"], EMAIL_TAKEN)
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(User.objects.get().first_name, "Made By Admin")
        self.assertEqual(StudentProfile.objects.count(), 0)
        self.assertLoggedOut(self.a)

    def test_email_taken_with_other_capitals_while_the_code_was_on_its_way(self):
        # FAILS TODAY: verify relies on the database's unique username, which is
        # case-sensitive; it does not run email_taken() again. A second account
        # for the same address is created.
        self.step1(self.a)
        code = self.sent_code()
        User.objects.create_user(username="Asha@Example.com", email="Asha@Example.com", password="x-secret-1")
        resp = self.verify(code, self.a)
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(self.ctx(resp, "error"), EMAIL_TAKEN)

    def test_two_gmail_spellings_of_one_inbox_cannot_both_finish(self):
        # Two spellings are one inbox: they share the wait between codes, and a
        # second code replaces the first signup instead of running beside it.
        self.step1(self.a, email="asha.rai@gmail.com")
        code_a = self.sent_code()
        resp = self.step1(self.b, email="asharai@gmail.com", phone="9800000002")
        self.assertEqual(len(mail.outbox), 1)  # too soon: no second code
        self.assertTrue(self.is_form_page(resp))

        self.clock.advance(61)
        self.step1(self.b, email="asharai@gmail.com", phone="9800000002")
        self.assertEqual(len(mail.outbox), 2)
        code_b = self.sent_code()
        resp = self.verify(code_a, self.a)  # the first browser's signup is over
        self.assertEqual(User.objects.count(), 0)
        self.assertEqual(self.ctx(resp, "error"), signup_codes.EXPIRED)
        self.verify(code_b, self.b)
        self.assertEqual(User.objects.count(), 1)

        # and a third spelling is now refused at step one
        self.client.logout()
        resp = self.step1(email="a.s.h.a.rai+x@googlemail.com", phone="9800000003")
        self.assertIn(EMAIL_TAKEN, resp.context["form"].errors["email"])
        self.assertEqual(User.objects.count(), 1)

    def test_an_account_made_under_another_gmail_spelling_stops_the_code(self):
        self.step1(self.a, email="asha.rai@gmail.com")
        code = self.sent_code()
        User.objects.create_user(username="asharai@gmail.com", email="asharai@gmail.com", password="x-secret-1")
        resp = self.verify(code, self.a)
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(self.ctx(resp, "error"), EMAIL_TAKEN)

    def test_codes_do_not_cross_between_two_signups(self):
        self.step1(self.a, email="a@example.com")
        code_a = self.sent_code()
        self.step1(self.b, email="b@example.com", phone="9800000002")
        code_b = self.sent_code()
        if code_a != code_b:
            self.assertEqual(self.ctx(self.verify(code_b, self.a), "code_error"), signup_codes.WRONG)
            self.assertEqual(self.ctx(self.verify(code_a, self.b), "code_error"), signup_codes.WRONG)
            self.assertNothingCreated()
        self.assertRedirects(self.verify(code_a, self.a), reverse("home"))
        self.assertRedirects(self.verify(code_b, self.b), reverse("home"))
        self.assertEqual(self.assertLoggedIn(self.a, "a@example.com").profile.phone, "9841234567")
        self.assertEqual(self.assertLoggedIn(self.b, "b@example.com").profile.phone, "9800000002")


# =========================================================================== limits
class LimitTests(CodeBase):
    def assertRefused(self, resp, message, mails):
        self.assertTrue(self.is_form_page(resp))
        self.assertEqual(self.form_errors(resp), [message])
        self.assertIn(ASK, message)
        self.assertEqual(len(mail.outbox), mails)

    @override_settings(SIGNUP_CODES_PER_EMAIL_HOUR=5)  # the default is 3
    def test_five_codes_per_email_per_hour_whatever_the_browser_or_capitals(self):
        spellings = ["asha@example.com", "ASHA@EXAMPLE.COM", " Asha@Example.com ", "aSHA@example.COM", "asha@example.com"]
        for n, email in enumerate(spellings, start=1):
            resp = self.step1(Client(), email=email, REMOTE_ADDR=f"10.0.0.{n}")  # no cookies, new network
            self.assertTrue(self.is_code_page(resp), f"code {n}")
            self.clock.advance(61)
        self.assertEqual(len(mail.outbox), 5)
        for _ in range(3):
            resp = self.step1(Client(), email="Asha@example.com", REMOTE_ADDR="10.0.9.9")
            self.assertRefused(resp, signup_codes.TOO_MANY_FOR_EMAIL, 5)
        # another email is not affected
        self.assertTrue(self.is_code_page(self.step1(Client(), email="rai@example.com")))
        # an hour after the first code the count starts again
        self.clock.advance(3600 - 5 * 61 + 1)
        self.assertTrue(self.is_code_page(self.step1(Client())))
        self.assertNothingCreated()

    @override_settings(SIGNUP_CODES_PER_EMAIL_HOUR=5)  # the default is 3
    def test_new_codes_from_the_code_page_count_too(self):
        self.step1()
        for _ in range(4):
            self.clock.advance(61)
            self.assertIn("new code", self.resend().context["notice"])
        self.assertEqual(len(mail.outbox), 5)
        last = self.sent_code()
        self.clock.advance(61)
        resp = self.resend()
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(resp.context["code_error"], signup_codes.TOO_MANY_FOR_EMAIL)
        self.assertIn(ASK, resp.context["code_error"])
        self.assertEqual(len(mail.outbox), 5)
        # the last code sent is still good
        self.assertRedirects(self.verify(last), reverse("home"))

    def test_dropping_cookies_does_not_skip_the_resend_wait(self):
        self.step1()
        resp = self.step1(Client())
        self.assertTrue(self.is_form_page(resp))
        self.assertIn("A code was just sent", self.form_errors(resp)[0])
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(SIGNUP_CODES_PER_NETWORK_HOUR=2)
    def test_per_network_limit(self):
        for n in range(2):
            self.assertTrue(self.is_code_page(self.step1(Client(), email=f"s{n}@example.com")))
        resp = self.step1(Client(), email="s3@example.com")
        self.assertRefused(resp, signup_codes.TOO_MANY, 2)
        # another network still gets codes
        resp = self.step1(Client(), email="s4@example.com", REMOTE_ADDR="10.1.1.1")
        self.assertTrue(self.is_code_page(resp))
        self.clock.advance(3601)
        self.assertTrue(self.is_code_page(self.step1(Client(), email="s5@example.com")))

    @override_settings(SIGNUP_CODES_PER_NETWORK_HOUR=1, TRUST_PROXY=False)
    def test_forged_proxy_headers_do_not_dodge_the_network_limit(self):
        self.assertTrue(self.is_code_page(self.step1(Client(), email="s0@example.com")))
        for n in range(1, 6):
            resp = self.step1(
                Client(), email=f"s{n}@example.com",
                HTTP_X_FORWARDED_FOR=f"9.9.9.{n}", HTTP_CF_CONNECTING_IP=f"8.8.8.{n}",
                HTTP_X_REAL_IP=f"7.7.7.{n}", HTTP_FORWARDED=f"for=6.6.6.{n}",
            )
            self.assertRefused(resp, signup_codes.TOO_MANY, 1)

    @override_settings(SIGNUP_CODES_PER_NETWORK_HOUR=1, TRUST_PROXY=True)
    def test_behind_the_proxy_the_network_is_the_address_it_reports(self):
        # two students behind the same proxy socket but different real addresses
        self.assertTrue(self.is_code_page(self.step1(Client(), email="s0@example.com", HTTP_CF_CONNECTING_IP="1.1.1.1")))
        self.assertTrue(self.is_code_page(self.step1(Client(), email="s1@example.com", HTTP_CF_CONNECTING_IP="2.2.2.2")))
        resp = self.step1(Client(), email="s2@example.com", HTTP_CF_CONNECTING_IP="1.1.1.1")
        self.assertRefused(resp, signup_codes.TOO_MANY, 2)
        # X-Real-IP is used when Cloudflare's header is absent
        self.assertTrue(self.is_code_page(self.step1(Client(), email="s3@example.com", HTTP_X_REAL_IP="3.3.3.3")))
        resp = self.step1(Client(), email="s4@example.com", HTTP_X_REAL_IP="3.3.3.3")
        self.assertRefused(resp, signup_codes.TOO_MANY, 3)
        # X-Forwarded-For, which any client can set, is never read
        self.assertTrue(self.is_code_page(self.step1(Client(), email="s5@example.com", HTTP_X_FORWARDED_FOR="5.5.5.5")))
        resp = self.step1(Client(), email="s6@example.com", HTTP_X_FORWARDED_FOR="6.6.6.6")
        self.assertRefused(resp, signup_codes.TOO_MANY, 4)

    @override_settings(SIGNUP_CODES_PER_NETWORK_HOUR=1, TRUST_PROXY=True, SIGNUP_CODES_PER_DAY=4)
    def test_note_a_forged_header_dodges_the_network_limit_when_the_proxy_is_trusted(self):
        """Not a failure, a note: with DJANGO_TRUST_PROXY=1 the limit trusts
        CF-Connecting-IP. If the app can be reached without Cloudflare setting that
        header (nginx alone, or the port open), a client picks its own "network";
        the daily cap is then the only limit, as client_address's docstring says."""
        for n in range(4):
            resp = self.step1(Client(), email=f"s{n}@example.com", HTTP_CF_CONNECTING_IP=f"66.6.6.{n}")
            self.assertTrue(self.is_code_page(resp))
        resp = self.step1(Client(), email="s9@example.com", HTTP_CF_CONNECTING_IP="66.6.6.9")
        self.assertRefused(resp, signup_codes.TOO_MANY, 4)  # the daily cap

    @override_settings(SIGNUP_CODES_PER_DAY=3)
    def test_per_day_limit_is_site_wide(self):
        for n in range(3):
            resp = self.step1(Client(), email=f"s{n}@example.com", REMOTE_ADDR=f"10.0.0.{n}")
            self.assertTrue(self.is_code_page(resp))
        resp = self.step1(Client(), email="s3@example.com", REMOTE_ADDR="10.0.0.3")
        self.assertRefused(resp, signup_codes.TOO_MANY, 3)
        # a student already on the code page cannot get a new code either, but can finish
        first = Client()
        self.step1(first, email="s9@example.com")  # refused: over the cap
        self.assertEqual(len(mail.outbox), 3)

    @override_settings(SIGNUP_CODES_PER_DAY=3)
    def test_day_limit_blocks_resend_but_not_verify(self):
        clients = []
        for n in range(3):
            c = Client()
            self.step1(c, email=f"s{n}@example.com", phone=f"980000000{n}")
            clients.append((c, self.sent_code()))
        self.clock.advance(61)
        resp = self.resend(clients[0][0])
        self.assertEqual(resp.context["code_error"], signup_codes.TOO_MANY)
        self.assertEqual(len(mail.outbox), 3)
        for c, code in clients:
            self.assertRedirects(self.verify(code, c), reverse("home"))
        self.assertEqual(User.objects.count(), 3)

    @override_settings(SIGNUP_CODES_PER_NETWORK_HOUR=1, SIGNUP_CODES_PER_EMAIL_HOUR=2, SIGNUP_CODES_PER_DAY=4)
    def test_a_refused_request_is_not_counted_against_the_other_limits(self):
        self.step1(Client(), email="first@example.com")  # uses up this network
        for _ in range(10):
            resp = self.step1(Client())  # asha@, refused by the network limit
            self.assertRefused(resp, signup_codes.TOO_MANY, 1)
        # asha@ still has both of its codes, and the day still has three left
        for n in range(2):
            resp = self.step1(Client(), REMOTE_ADDR=f"10.2.0.{n}")
            self.assertTrue(self.is_code_page(resp), f"code {n}")
            self.clock.advance(61)
        resp = self.step1(Client(), REMOTE_ADDR="10.2.0.7")
        self.assertRefused(resp, signup_codes.TOO_MANY_FOR_EMAIL, 3)
        resp = self.step1(Client(), email="last@example.com", REMOTE_ADDR="10.2.0.8")
        self.assertTrue(self.is_code_page(resp))
        resp = self.step1(Client(), email="over@example.com", REMOTE_ADDR="10.2.0.9")
        self.assertRefused(resp, signup_codes.TOO_MANY, 4)

    @override_settings(SIGNUP_CODES_PER_NETWORK_HOUR=2, SIGNUP_CODES_PER_EMAIL_HOUR=2, SIGNUP_CODES_PER_DAY=2)
    def test_a_mail_that_fails_counts_against_no_limit(self):
        with mock.patch("quiz.signup_codes.send_mail", side_effect=OSError("smtp is down")):
            for _ in range(10):
                with self.assertLogs("quiz.signup_codes", level="ERROR"):
                    resp = self.step1(Client())
                self.assertTrue(self.is_form_page(resp))
                self.assertEqual(self.form_errors(resp), [signup_codes.NOT_SENT])
                self.assertIn(ASK, signup_codes.NOT_SENT)
        self.assertEqual(mail.outbox, [])
        self.assertNothingCreated()
        self.assertIsNone(self.pending_in_cache())
        # every limit is still whole, and there is no resend wait to sit out
        self.assertTrue(self.is_code_page(self.step1()))
        self.clock.advance(61)
        self.assertIn("new code", self.resend().context["notice"])
        self.assertEqual(len(mail.outbox), 2)
        self.assertRedirects(self.verify(self.sent_code()), reverse("home"))

    def test_a_failed_resend_keeps_the_code_already_sent(self):
        self.step1()
        code = self.sent_code()
        self.clock.advance(61)
        with mock.patch("quiz.signup_codes.send_mail", side_effect=OSError("smtp is down")):
            with self.assertLogs("quiz.signup_codes", level="ERROR"):
                resp = self.resend()
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(resp.context["code_error"], signup_codes.NOT_SENT)
        self.assertRedirects(self.verify(code), reverse("home"))

    @override_settings(SIGNUP_CODES_PER_EMAIL_HOUR=1)
    def test_gmail_spellings_of_one_inbox_share_the_per_email_limit(self):
        # FAILS TODAY: the limit and the resend wait are keyed on the address as
        # typed, so a.b@gmail.com, ab@gmail.com and ab+1@gmail.com are counted
        # apart although forms.email_taken treats them as one inbox. One Gmail
        # inbox can be sent codes up to the network/day limit.
        for email in ["asharai@gmail.com", "asha.rai@gmail.com", "asharai+1@gmail.com", "a.s.h.a.r.a.i@googlemail.com"]:
            self.step1(Client(), email=email)
        self.assertEqual(len(mail.outbox), 1)


# =========================================================================== junk input
class JunkInputTests(CodeBase):
    def test_actions_without_a_pending_signup(self):
        for action in ("verify", "resend", "edit"):
            with self.subTest(action=action):
                resp = self.act(action, code="123456")
                self.assertTrue(self.is_form_page(resp))
                self.assertEqual(resp.context["error"], signup_codes.EXPIRED)
                # even with a full set of details posted alongside
                resp = self.step1(action=action, code="123456")
                self.assertTrue(self.is_form_page(resp))
        self.assertEqual(mail.outbox, [])
        self.assertNothingCreated()

    def test_missing_or_unknown_action_with_a_pending_signup(self):
        self.step1()
        code = self.sent_code()
        for data in [{}, {"action": ""}, {"action": "delete"}, {"action": "VERIFY"}, {"code": code},
                     {"action": "verify\x00"}, {"action": "é" * 5000}]:
            with self.subTest(data=data):
                resp = self.client.post(SIGNUP, data)
                self.assertEqual(resp.status_code, 200)
                self.assertNothingCreated()
        self.assertEqual(len(mail.outbox), 1)
        # none of that used a try or lost the signup
        self.assertRedirects(self.verify(code), reverse("home"))

    def test_junk_codes(self):
        self.step1()
        code = self.sent_code()
        fullwidth = code.translate({ord(str(d)): 0xFF10 + d for d in range(10)})
        junk = [None, "", " ", "abcdef", "12345", code + "0", "0" + code, "9" * 5000, "١٢٣٤٥٦",
                "²³¹", "<script>", "' OR 1=1 --", "\x00\x00", "🙂" * 50, fullwidth[:3]]
        seen = 0
        for typed in junk:
            with self.subTest(typed=typed):
                data = {"action": "verify"}
                if typed is not None:
                    data["code"] = typed
                resp = self.client.post(SIGNUP, data)
                self.assertTrue(self.is_code_page(resp))
                self.assertIn(
                    resp.context["code_error"].split()[0], ("That", "Wait", "Too", "Type")
                )
                seen += 1
                self.clock.advance(15)
                if resp.context["code_error"] == signup_codes.DEAD:
                    self.clock.advance(61)
                    self.resend()
                    code = self.sent_code()
        self.assertEqual(seen, len(junk))
        self.assertNothingCreated()

    def test_two_code_values_in_one_post(self):
        self.step1()
        code = self.sent_code()
        resp = self.client.post(SIGNUP, {"action": "verify", "code": [self.other_code(code), "x"]})
        self.assertTrue(self.is_code_page(resp))
        self.assertNothingCreated()

    def test_logged_in_user_is_sent_home(self):
        self.step1()
        code = self.sent_code()
        self.client.force_login(self.make_user("someone@example.com"))
        for resp in [self.client.get(SIGNUP), self.verify(code), self.resend(), self.edit(),
                     self.step1(email="new@example.com", phone="9800000005")]:
            self.assertRedirects(resp, reverse("home"))
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_junk_next_is_ignored(self):
        for n, junk in enumerate(["https://evil.example/phish", "//evil.example", "javascript:alert(1)",
                                  "home", "\\\\evil.example", "/\\evil.example", "é" * 3000, "\x00"]):
            with self.subTest(next=junk):
                client = Client()
                email = f"n{n}@example.com"
                resp = self.step1(client, email=email, phone=f"980000001{n}", next=junk)
                self.assertTrue(self.is_code_page(resp))
                self.assertEqual(resp.context["next"], "")
                resp = self.verify(self.sent_code(), client, next=junk)
                self.assertRedirects(resp, reverse("home"))
                self.assertLoggedIn(client, email)

    def test_junk_from_does_not_block_the_signup(self):
        self.step1(**{"from": "no-such-programme" + "x" * 500})
        resp = self.verify(self.sent_code(), **{"from": "<b>" * 200})
        self.assertRedirects(resp, reverse("home"))
        self.assertIsNone(SignupSource.objects.get().workshop)

    def test_get_with_junk_query(self):
        self.step1()
        resp = self.client.get(SIGNUP, {"action": "verify", "code": self.sent_code(), "next": "x"})
        self.assertTrue(self.is_code_page(resp))
        self.assertNothingCreated()

    def test_tampered_session_entry_is_ignored(self):
        for junk in ["text", 5, [], {"email": "asha@example.com"}, {"token": "t"},
                     {"email": "asha@example.com", "token": "made-up"}, {"email": 5, "token": 6}]:
            with self.subTest(junk=junk):
                session = self.client.session
                session[signup_codes.SESSION_KEY] = junk
                session.save()
                self.assertTrue(self.is_form_page(self.client.get(SIGNUP)))
                resp = self.verify("123456")
                self.assertTrue(self.is_form_page(resp))
        self.assertNothingCreated()


# =========================================================================== the cache is down
class CacheDownTests(CodeBase):
    def broken(self):
        return mock.patch("quiz.signup_codes._cache", return_value=BrokenCache())

    def assertSaysUnavailable(self, resp):
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.ctx(resp, "error"), signup_codes.UNAVAILABLE)
        self.assertIn(ASK, signup_codes.UNAVAILABLE)
        self.assertContains(resp, "can&#x27;t send codes")

    def test_step_one_says_codes_cannot_be_sent(self):
        with self.broken(), self.assertLogs("quiz.signup_codes", level="ERROR"):
            resp = self.step1()
        self.assertSaysUnavailable(resp)
        self.assertNotContains(resp, "secret123")
        self.assertContains(resp, 'value="asha@example.com"')  # what they typed is kept
        self.assertEqual(mail.outbox, [])
        self.assertNothingCreated()

    def test_plain_get_still_shows_the_form(self):
        with self.broken():
            resp = self.client.get(SIGNUP)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'name="email"')

    def test_every_step_with_a_pending_signup(self):
        self.step1()
        code = self.sent_code()
        steps = {
            "get": lambda: self.client.get(SIGNUP),
            "verify": lambda: self.verify(code),
            "resend": lambda: self.resend(),
            "edit": lambda: self.edit(),
            "form again": lambda: self.step1(full_name="New Name"),
            "unknown": lambda: self.act("whatever"),
        }
        for name, step in steps.items():
            with self.subTest(step=name):
                with self.broken(), self.assertLogs("quiz.signup_codes", level="ERROR"):
                    resp = step()
                self.assertSaysUnavailable(resp)
                self.assertNotIn(code, resp.content.decode())
        self.assertNothingCreated()
        self.assertEqual(len(mail.outbox), 1)
        # the cache comes back: the signup carries on where it was
        self.assertRedirects(self.verify(code), reverse("home"))

    def test_the_rest_of_the_site_does_not_notice(self):
        user = self.make_user("old@example.com")
        quiz = self.make_quiz("live")
        with self.broken():
            for url in [reverse("home"), reverse("login"), reverse("overall_leaderboard"),
                        self.url("quiz_detail", quiz), self.url("quiz_leaderboard", quiz)]:
                with self.subTest(url=url):
                    self.assertEqual(self.client.get(url, follow=True).status_code, 200)
            resp = self.client.post(reverse("login"), {"username": "old@example.com", "password": "secret123"})
            self.assertRedirects(resp, reverse("home"))
            self.client.post(self.url("quiz_start", quiz))
            self.assertTrue(Attempt.objects.filter(user=user, quiz=quiz).exists())

    def test_cache_failing_after_the_mail_went_out(self):
        """The mail is sent before the code is stored. If storing fails, the page
        still answers (no 500) and nothing is created; the code in the inbox is
        simply useless."""
        real = caches["signup"]

        class NoSet(NoDeleteCache):
            def __getattr__(self, name):
                if name == "set":
                    def boom(*a, **k):
                        raise ConnectionError("redis is down")
                    return boom
                return getattr(self._real, name)

        with mock.patch("quiz.signup_codes._cache", return_value=NoSet(real)):
            with self.assertLogs("quiz.signup_codes", level="ERROR"):
                resp = self.step1()
        self.assertSaysUnavailable(resp)
        self.assertNothingCreated()

    def test_cache_failing_right_after_the_account_was_made(self):
        # FAILS TODAY: views._signup_with_code calls signup_codes.clear() after
        # create_student(); when that raises Unavailable the view shows "We can't
        # send codes right now" although the account now exists: not logged in,
        # no SignupSource, pending check-in not finished.
        self.step1()
        code = self.sent_code()
        flaky = NoDeleteCache(caches["signup"])
        with mock.patch("quiz.signup_codes._cache", return_value=flaky):
            with self.assertLogs("quiz.signup_codes", level="ERROR"):
                resp = self.verify(code)
        self.assertEqual(User.objects.count(), 1)  # this much is true today
        self.assertEqual(resp.status_code, 302)
        self.assertLoggedIn(self.client, DETAILS["email"])
        self.assertEqual(SignupSource.objects.count(), 1)

    def test_cache_failing_right_after_the_account_was_made_leaves_a_usable_account(self):
        """What does hold in that case: one whole account, which can log in."""
        self.step1()
        code = self.sent_code()
        with mock.patch("quiz.signup_codes._cache", return_value=NoDeleteCache(caches["signup"])):
            with self.assertLogs("quiz.signup_codes", level="ERROR"):
                resp = self.verify(code)
        self.assertIn(resp.status_code, (200, 302))
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(StudentProfile.objects.get().phone, DETAILS["phone"])
        resp = Client().post(reverse("login"), {"username": DETAILS["email"], "password": DETAILS["password"]})
        self.assertRedirects(resp, reverse("home"))


# =========================================================================== nothing leaks
class NothingLeaksTests(CodeBase):
    CODE = "730518"

    def setUp(self):
        super().setUp()
        patcher = mock.patch("quiz.signup_codes.secrets.randbelow", return_value=int(self.CODE))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_code_is_in_the_mail_and_nowhere_else(self):
        seen = []

        def keep(resp):
            seen.append(resp)
            return resp

        with self.assertNoLogs("quiz", level="DEBUG"):
            keep(self.step1(next="/leaderboard/", **{"from": "x"}))
            self.assertEqual(self.sent_code(), self.CODE)
            keep(self.client.get(SIGNUP))
            keep(self.verify("111111"))
            keep(self.verify("222222"))
            keep(self.verify(self.CODE))  # refused: waiting
            keep(self.edit())
            keep(self.step1(full_name="Other Name"))
            self.clock.advance(61)
            keep(self.resend())
            keep(self.act("unknown"))
            for _ in range(11):
                keep(self.verify("333333"))
                self.clock.advance(15)
            keep(self.client.get(SIGNUP))
            for name in ("home", "login"):
                keep(self.client.get(reverse(name), follow=True))
        self.assertEqual(len(mail.outbox), 2)
        for resp in seen:
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn(self.CODE, resp.content.decode())
            self.assertNotIn(self.CODE, str(resp.headers))
            self.assertNotIn(self.CODE, str(resp.cookies))
        self.assertNotIn(self.CODE, repr(dict(self.client.session.items())))
        self.assertNotIn(self.CODE, repr(self.pending_in_cache()))
        self.assertNothingCreated()

    def test_session_holds_only_a_pointer_and_the_cache_only_hashes(self):
        self.step1(password="very-secret-pass")
        session = dict(self.client.session.items())
        self.assertEqual(set(session[signup_codes.SESSION_KEY]), {"email", "token"})
        self.assertNotIn("very-secret-pass", repr(session))
        self.assertNotIn(self.CODE, repr(session))
        self.assertNotIn(DETAILS["phone"], repr(session))
        pending = self.pending_in_cache()
        self.assertNotIn("very-secret-pass", repr(pending))
        self.assertNotIn(self.CODE, repr(pending))
        self.assertNotIn("password", [k for k in pending if k != "password_hash"])
        self.assertTrue(check_password("very-secret-pass", pending["password_hash"]))
        self.assertNotEqual(pending["password_hash"], "very-secret-pass")
        self.assertRegex(pending["code"], r"^[0-9a-f]{64}$")
        # the stored code is tied to the token: the same code for another signup hashes differently
        self.assertNotEqual(pending["code"], signup_codes._code_hash(self.CODE, "another-token"))
        # the session's token is not what the browser is given
        self.assertNotIn(session[signup_codes.SESSION_KEY]["token"], self.client.get(SIGNUP).content.decode())
        # cache keys do not contain the address
        keys = signup_codes._keys(DETAILS["email"], "tok")
        self.assertFalse(any("asha" in k or "@" in k for k in keys.values()))

    def test_logs_of_a_failed_mail_do_not_hold_the_code(self):
        with mock.patch("quiz.signup_codes.send_mail", side_effect=OSError("smtp refused")):
            with self.assertLogs("quiz.signup_codes", level="DEBUG") as logs:
                resp = self.step1()
        self.assertNotIn(self.CODE, "\n".join(logs.output))
        self.assertNotIn("secret123", "\n".join(logs.output))
        self.assertNotIn(self.CODE, resp.content.decode())

    def test_logs_of_a_cache_failure_do_not_hold_the_code(self):
        self.step1()
        with mock.patch("quiz.signup_codes._cache", return_value=BrokenCache()):
            with self.assertLogs("quiz.signup_codes", level="DEBUG") as logs:
                resp = self.verify(self.CODE)
        self.assertNotIn(self.CODE, "\n".join(logs.output))
        self.assertNotIn(self.CODE, resp.content.decode())

    def test_pending_signup_shows_on_no_other_page(self):
        self.step1(full_name="Zebra Quokka", phone="9811122233")
        quiz = self.make_quiz("closed")
        for client in (self.client, Client()):
            for url in [reverse("home"), reverse("overall_leaderboard"), reverse("login"),
                        self.url("quiz_leaderboard", quiz)]:
                with self.subTest(url=url):
                    html = client.get(url, follow=True).content.decode()
                    for secret in ("9811122233", "Zebra Quokka", "asha@example.com", self.CODE):
                        self.assertNotIn(secret, html)
        # and another browser's signup page shows nothing of it
        html = Client().get(SIGNUP).content.decode()
        for secret in ("9811122233", "Zebra Quokka", "asha@example.com"):
            self.assertNotIn(secret, html)


# =========================================================================== notes: what an outsider can learn
class EnumerationNotes(CodeBase):
    """These pass. They record what the "already exists" messages tell a stranger,
    so that a change to it is a decision and not an accident."""

    def test_note_signup_says_whether_an_email_or_a_phone_has_an_account(self):
        owner = self.make_user("known@example.com")
        StudentProfile.objects.create(user=owner, phone="9812345678")
        # No code is sent and no limit is counted for an invalid form, so a
        # stranger can ask about any number of emails and phone numbers.
        for n in range(30):
            resp = self.step1(Client(), email="known@example.com", phone=f"98000000{n:02d}")
            self.assertIn(EMAIL_TAKEN, resp.context["form"].errors["email"])
            resp = self.step1(Client(), email=f"probe{n}@example.com", phone="+977 981-2345678")
            self.assertIn(PHONE_TAKEN, resp.context["form"].errors["phone"])
        self.assertEqual(mail.outbox, [])
        # Both at once: each field says so.
        resp = self.step1(Client(), email="known@example.com", phone="9812345678")
        self.assertEqual(set(resp.context["form"].errors), {"email", "phone"})

    def test_note_signup_says_when_somebody_is_mid_signup_with_an_email(self):
        self.step1()
        resp = self.step1(Client(), phone="9800000002")
        self.assertIn("A code was just sent", self.form_errors(resp)[0])

    def test_note_anyone_can_end_another_browsers_waiting_signup_after_a_minute(self):
        """A stranger who knows the email can ask for a code for it once the
        resend wait is over. The student's own code then stops working ("expired")
        and each such request uses one of that email's five codes an hour."""
        self.step1()
        code = self.sent_code()
        self.clock.advance(61)
        self.step1(Client(), phone="9800000002", password="strangers-pass")
        resp = self.verify(code)
        self.assertEqual(self.ctx(resp, "error"), signup_codes.EXPIRED)
        self.assertNothingCreated()


class GmailTagStoredTests(CodeBase):
    """An account whose stored address carries a +tag is still that Gmail inbox."""

    def test_plain_spelling_is_taken_when_the_account_was_stored_with_a_tag(self):
        from ..forms import email_taken, user_for_email

        user = User.objects.create_user(
            username="Asha.Rai+quiz@gmail.com", email="Asha.Rai+quiz@gmail.com", password="x-secret-1"
        )
        for typed in ["asharai@gmail.com", "asha.rai@googlemail.com", "a.sharai+other@gmail.com"]:
            with self.subTest(typed=typed):
                self.assertTrue(email_taken(typed))
                self.assertEqual(user_for_email(typed), user)
        for typed in ["asharaix@gmail.com", "asha@gmail.com", "asharai@outlook.com"]:
            with self.subTest(typed=typed):
                self.assertFalse(email_taken(typed))
                self.assertIsNone(user_for_email(typed))

