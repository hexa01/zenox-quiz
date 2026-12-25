"""Forgot password: /password-reset/ (quiz/reset_views.py, quiz/reset_codes.py),
and the cap on code mails to one inbox in a day, which signup and reset share.

The clock and the cache are the ones the signup-code tests use (SignupBase):
`time.time` only moves when a test says so.
"""
import re
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.cache import caches
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from .. import emails, reset_codes, reset_views, signup_codes
from .base import User
from .test_signup_codes import DETAILS, SIGNUP, BrokenCache, NoDeleteCache, SignupBase

RESET = "/password-reset/"
EMAIL = "asha@example.com"
OLD = "old-secret"
NEW = "new-secret-1"
# For tests that are about something else than the per-inbox limits.
ROOMY = {"SIGNUP_CODES_PER_EMAIL_HOUR": 100, "MAIL_CODES_PER_EMAIL_DAY": 100}


class ResetBase(SignupBase):
    def setUp(self):
        super().setUp()
        self.user = self.make_user(EMAIL, "Asha Rai", OLD)

    # ---- requests ----
    def ask(self, email=EMAIL, client=None, **data):
        extra = {k: data.pop(k) for k in list(data) if k.isupper()}
        return (client or self.client).post(RESET, {"email": email, **data}, **extra)

    def act(self, action, client=None, **data):
        extra = {k: data.pop(k) for k in list(data) if k.isupper()}
        return (client or self.client).post(RESET, {"action": action, **data}, **extra)

    def verify(self, code, password=NEW, client=None, **data):
        return self.act("verify", client, code=code, password=password, **data)

    def signup(self, email, client=None, **over):
        return (client or Client()).post(SIGNUP, {**DETAILS, "email": email, **over})

    # ---- reading results ----
    def pending_in_cache(self, email=EMAIL):
        return caches["signup"].get(reset_codes._keys(email)["pending"])

    def assertPassword(self, password, user=None):
        user = user or self.user
        user.refresh_from_db()
        self.assertTrue(user.check_password(password), "the account has another password")

    def assertNoSession(self, client):
        self.assertNotIn("_auth_user_id", client.session)


# =========================================================================== the flow
class ResetFlowTests(ResetBase):
    def test_login_page_links_to_the_reset_and_keeps_next(self):
        resp = self.client.get(reverse("login"))
        self.assertContains(resp, 'href="/password-reset/"')
        self.assertContains(resp, "Forgot your password?")
        resp = self.client.get(reverse("login") + "?next=/leaderboard/")
        self.assertContains(resp, 'href="/password-reset/?next=/leaderboard/"')

    def test_page_asks_for_the_email_only(self):
        resp = self.client.get(RESET)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(self.is_form_page(resp))
        self.assertContains(resp, 'name="email"')
        self.assertContains(resp, "Send code")
        self.assertNotContains(resp, 'name="code"')
        self.assertNotContains(resp, 'name="password"')

    def test_happy_path(self):
        resp = self.ask()
        self.assertTrue(self.is_code_page(resp))
        self.assertContains(resp, reset_views.SENT)
        self.assertContains(resp, 'name="code"')
        self.assertContains(resp, 'autocomplete="one-time-code"')
        self.assertContains(resp, 'autocomplete="new-password"')
        self.assertContains(resp, 'value="asha@example.com" disabled')
        for action in ("verify", "resend", "edit"):
            self.assertContains(resp, f'name="action" value="{action}"')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [EMAIL])
        code = self.sent_code()
        self.assertEqual(mail.outbox[0].subject, f"{code} is your Zenox Academy password reset code")
        self.assertEqual(
            mail.outbox[0].body,
            "Hi Asha,\n\n"
            f"Your code to reset your Zenox Academy password is {code}\n\n"
            "Type it into the reset page and choose a new password. It works for 10 minutes.\n\n"
            "If you did not ask for this, ignore this email: your password stays the same.\n",
        )
        self.assertPassword(OLD)  # nothing changes until the code is right

        resp = self.verify(code)
        self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertPassword(NEW)
        self.assertFalse(self.user.check_password(OLD))
        self.assertLoggedIn(self.client, EMAIL)
        self.assertNotIn(reset_codes.SESSION_KEY, self.client.session)
        self.assertIsNone(self.pending_in_cache())
        resp = self.client.get(reverse("home"), follow=True)
        self.assertContains(resp, reset_views.CHANGED)

    def test_old_password_stops_working_and_the_new_one_logs_in(self):
        self.ask()
        self.verify(self.sent_code())
        fresh = Client()
        resp = fresh.post(reverse("login"), {"username": EMAIL, "password": OLD})
        self.assertEqual(resp.status_code, 200)
        self.assertNoSession(fresh)
        resp = fresh.post(reverse("login"), {"username": EMAIL, "password": NEW})
        self.assertEqual(resp.status_code, 302)
        self.assertLoggedIn(fresh, EMAIL)

    def test_other_sessions_of_the_account_are_logged_out(self):
        other = Client()
        other.post(reverse("login"), {"username": EMAIL, "password": OLD})
        self.assertLoggedIn(other, EMAIL)
        self.ask()
        self.verify(self.sent_code())
        self.assertLoggedIn(self.client, EMAIL)
        resp = other.get(reverse("home"), follow=True)
        self.assertFalse(resp.context["user"].is_authenticated)
        self.assertNoSession(other)
        # and the browser that did the reset stays logged in
        resp = self.client.get(reverse("home"), follow=True)
        self.assertTrue(resp.context["user"].is_authenticated)

    def test_a_code_works_once(self):
        self.ask()
        code = self.sent_code()
        self.verify(code)
        self.client.logout()
        resp = self.verify(code, password="another-pass")
        self.assertTrue(self.is_form_page(resp))
        self.assertEqual(self.ctx(resp, "error"), reset_codes.EXPIRED)
        self.assertPassword(NEW)

    def test_spaces_and_dashes_in_the_code_are_fine(self):
        self.ask()
        code = self.sent_code()
        resp = self.verify(f" {code[:3]}-{code[3:]} ")
        self.assertEqual(resp.status_code, 302)
        self.assertPassword(NEW)

    def test_the_new_password_is_kept_exactly_as_typed(self):
        self.ask()
        self.verify(self.sent_code(), password="  spaced pass  ")
        self.assertPassword("  spaced pass  ")

    def test_get_shows_the_code_page_while_a_reset_waits(self):
        self.ask()
        resp = self.client.get(RESET)
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(len(mail.outbox), 1)
        # another browser sees the first step
        self.assertTrue(self.is_form_page(Client().get(RESET)))

    def test_change_email_goes_back_and_the_same_email_keeps_its_code(self):
        self.ask()
        code = self.sent_code()
        resp = self.act("edit")
        self.assertTrue(self.is_form_page(resp))
        self.assertEqual(self.ctx(resp, "email"), EMAIL)
        resp = self.ask()  # the same email again, straight away
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.verify(code).status_code, 302)

    def test_change_email_to_another_account(self):
        other = self.make_user("binod@example.com", "Binod", "binod-old")
        self.ask()
        first = self.sent_code()
        self.act("edit")
        resp = self.ask("binod@example.com")
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(mail.outbox[1].to, ["binod@example.com"])
        self.assertIn("Hi Binod,", mail.outbox[1].body)
        second = self.sent_code()
        if first != second:
            self.assertTrue(self.is_code_page(self.verify(first)))  # Asha's code is not Binod's
            self.assertPassword("binod-old", other)
        self.clock.advance(20)
        self.assertEqual(self.verify(second).status_code, 302)
        self.assertPassword(NEW, other)
        self.assertPassword(OLD)

    def test_resend_replaces_the_code(self):
        self.ask()
        first = self.sent_code()
        self.clock.advance(61)
        resp = self.act("resend")
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(self.ctx(resp, "notice"), reset_views.NEW_CODE)
        self.assertEqual(len(mail.outbox), 2)
        second = self.sent_code()
        if first != second:
            resp = self.verify(first)
            self.assertEqual(self.ctx(resp, "code_error"), reset_codes.WRONG)
        self.assertEqual(self.verify(second).status_code, 302)
        self.assertPassword(NEW)

    def test_resend_too_soon_sends_nothing_and_the_old_code_still_works(self):
        self.ask()
        code = self.sent_code()
        self.clock.advance(30)
        resp = self.act("resend")
        self.assertTrue(self.is_code_page(resp))
        self.assertIn("A code was just sent", self.ctx(resp, "code_error"))
        self.assertIn("30 seconds", self.ctx(resp, "code_error"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.verify(code).status_code, 302)

    def test_expired_code(self):
        self.ask()
        code = self.sent_code()
        self.clock.advance(10 * 60 + 1)
        resp = self.verify(code)
        self.assertTrue(self.is_form_page(resp))
        self.assertEqual(self.ctx(resp, "error"), reset_codes.EXPIRED)
        self.assertPassword(OLD)
        self.assertNoSession(self.client)

    @override_settings(SIGNUP_CODE_MINUTES=2)
    def test_code_life_follows_the_setting(self):
        self.ask()
        self.assertIn("2 minutes", mail.outbox[0].body)
        code = self.sent_code()
        self.clock.advance(121)
        self.assertTrue(self.is_form_page(self.verify(code)))
        self.assertPassword(OLD)

    def test_another_browser_asking_ends_this_ones_reset(self):
        self.ask()
        code = self.sent_code()
        self.clock.advance(61)
        self.ask(client=Client())
        resp = self.verify(code)
        self.assertEqual(self.ctx(resp, "error"), reset_codes.EXPIRED)
        self.assertPassword(OLD)

    def test_logged_in_visitor_is_sent_home(self):
        self.login(self.user)
        for resp in (self.client.get(RESET), self.ask(), self.verify("123456")):
            self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)
        self.assertEqual(mail.outbox, [])
        self.assertPassword(OLD)

    def test_works_with_the_signup_code_on_or_off(self):
        for on in (True, False):
            with self.subTest(signup_code=on), override_settings(SIGNUP_EMAIL_CODE=on):
                caches["signup"].clear()
                mail.outbox.clear()
                client = Client()
                password = f"pass-for-{on}"
                self.assertTrue(self.is_code_page(self.ask(client=client)))
                self.assertEqual(self.verify(self.sent_code(), password, client).status_code, 302)
                self.assertPassword(password)

    def test_first_name_in_the_mail(self):
        for name, greeting in [("", "Hi there,"), ("   ", "Hi there,"), ("Sita  Kumari Rai", "Hi Sita,"),
                               ("Evil\nSubject: x", "Hi Evil,")]:
            with self.subTest(name=name):
                mail.outbox.clear()
                emails.send_reset_code("x@example.com", name, "123456")
                self.assertTrue(mail.outbox[0].body.startswith(greeting + "\n\n"))
                self.assertNotIn("Subject: x", mail.outbox[0].body)


# =========================================================================== next
class NextTests(ResetBase):
    def test_next_is_followed_after_the_reset(self):
        resp = self.client.get(RESET + "?next=/leaderboard/")
        self.assertContains(resp, 'name="next" value="/leaderboard/"')
        self.assertContains(resp, "/login/?next=/leaderboard/")
        resp = self.ask(next="/leaderboard/")
        self.assertContains(resp, 'name="next" value="/leaderboard/"')
        resp = self.verify(self.sent_code(), next="/leaderboard/")
        self.assertRedirects(resp, "/leaderboard/", fetch_redirect_response=False)

    def test_off_site_or_junk_next_goes_home(self):
        for junk in ["https://evil.example/", "//evil.example/x", "javascript:alert(1)", "home",
                     "\x00", "/\\evil.example", "x" * 5000]:
            with self.subTest(next=junk[:30]):
                caches["signup"].clear()
                mail.outbox.clear()
                client = Client()
                resp = self.ask(client=client, next=junk)
                self.assertTrue(self.is_code_page(resp))
                self.assertEqual(self.ctx(resp, "next"), "")
                resp = self.verify(self.sent_code(), client=client, next=junk)
                self.assertRedirects(resp, reverse("home"), fetch_redirect_response=False)


# =========================================================================== nobody learns who has an account
class NoEnumerationTests(ResetBase):
    def page(self, resp):
        """The page without what differs between any two requests: the CSRF token
        and the server time the countdowns use."""
        html = re.sub(r'name="csrfmiddlewaretoken" value="[^"]+"', "", resp.content.decode())
        return re.sub(r'data-now="\d+"', "", html)

    def same_pages(self, a, b, a_email, b_email):
        self.assertEqual(a.status_code, b.status_code)
        self.assertEqual(a.templates[0].name, b.templates[0].name)
        keys = ("code_step", "sent", "code_error", "password_error", "notice", "resend_in",
                "minutes", "next", "error", "email_error")
        for key in keys:
            self.assertEqual(self.ctx(a, key), self.ctx(b, key), key)
        self.assertEqual(self.page(a).replace(a_email, "E"), self.page(b).replace(b_email, "E"))

    def test_unknown_email_looks_like_a_known_one_at_every_step(self):
        known, unknown = Client(), Client()
        nobody = "nobody@example.com"

        def both(do):
            a, b = do(known, EMAIL), do(unknown, nobody)
            self.same_pages(a, b, EMAIL, nobody)
            return a

        resp = both(lambda c, e: self.ask(e, client=c))
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(len(mail.outbox), 1)  # only the real account got a mail
        self.assertEqual(mail.outbox[0].to, [EMAIL])
        wrong = self.other_code(self.sent_code())

        both(lambda c, e: c.get(RESET))
        both(lambda c, e: self.verify("12", client=c))  # incomplete
        both(lambda c, e: self.verify(wrong, "short", client=c))  # bad password
        resp = both(lambda c, e: self.verify(wrong, client=c))
        self.assertEqual(self.ctx(resp, "code_error"), reset_codes.WRONG)
        both(lambda c, e: self.verify(wrong, client=c))
        resp = both(lambda c, e: self.verify(wrong, client=c))  # now waiting
        self.assertIn("Wait 15 seconds", self.ctx(resp, "code_error"))
        resp = both(lambda c, e: self.act("resend", client=c))  # too soon
        self.assertIn("A code was just sent", self.ctx(resp, "code_error"))
        both(lambda c, e: self.act("edit", client=c))
        both(lambda c, e: self.ask(e, client=c))
        self.clock.advance(61)
        resp = both(lambda c, e: self.act("resend", client=c))
        self.assertEqual(self.ctx(resp, "notice"), reset_views.NEW_CODE)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual({m.to[0] for m in mail.outbox}, {EMAIL})
        wrong = self.other_code(self.sent_code())
        for _ in range(11):
            resp = both(lambda c, e: self.verify(wrong, client=c))
            self.clock.advance(15)
        self.assertEqual(self.ctx(resp, "code_error"), reset_codes.DEAD)
        self.assertEqual(User.objects.count(), 1)
        self.assertPassword(OLD)

    def test_unknown_email_stores_a_marker_and_no_code_can_match_it(self):
        resp = self.ask("nobody@example.com")
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(mail.outbox, [])
        pending = self.pending_in_cache("nobody@example.com")
        self.assertIsNone(pending["user_id"])
        self.assertEqual(set(self.client.session[reset_codes.SESSION_KEY]), {"email", "token"})
        # even a "code" that would hash to what is stored is refused
        with mock.patch("quiz.reset_codes._code_hash", return_value=pending["code"]):
            resp = self.verify("123456")
        self.assertEqual(self.ctx(resp, "code_error"), reset_codes.WRONG)
        self.assertEqual(User.objects.count(), 1)
        self.assertNoSession(self.client)

    @override_settings(SIGNUP_CODES_PER_EMAIL_HOUR=3, MAIL_CODES_PER_EMAIL_DAY=5)
    def test_limits_count_the_same_for_unknown_emails(self):
        results = {}
        for email in (EMAIL, "nobody@example.com"):
            seen = []
            for n in range(8):
                resp = self.ask(email, client=Client())
                seen.append((self.is_code_page(resp), self.ctx(resp, "error")))
                self.clock.advance(3601 if n == 3 else 61)
            results[email] = seen
        self.assertEqual(results[EMAIL], results["nobody@example.com"])
        self.assertEqual(
            results[EMAIL],
            [(True, None)] * 3 + [(False, reset_codes.TOO_MANY_FOR_EMAIL)] + [(True, None)] * 2
            + [(False, reset_codes.TOO_MANY_FOR_EMAIL_TODAY)] * 2,
        )
        self.assertEqual(len(mail.outbox), 5)

    def test_accounts_that_may_not_be_reset_get_no_mail(self):
        staff = self.make_user("teacher@example.com", "Teacher", "staff-pass", is_staff=True)
        root = self.make_user("root@example.com", "Root", "root-pass", is_superuser=True)
        off = self.make_user("off@example.com", "Off", "off-pass", is_active=False)
        bot = User.objects.create_user(username="agent-bot", email="bot@example.com", first_name="Bot")
        self.assertFalse(bot.has_usable_password())
        before = {u.pk: u.password for u in (staff, root, off, bot)}
        for email in ("teacher@example.com", "root@example.com", "off@example.com", "bot@example.com"):
            with self.subTest(email=email):
                client = Client()
                resp = self.ask(email, client=client)
                self.assertTrue(self.is_code_page(resp))
                self.assertContains(resp, reset_views.SENT)
                self.assertIsNone(self.pending_in_cache(email)["user_id"])
                resp = self.verify("123456", client=client)
                self.assertEqual(self.ctx(resp, "code_error"), reset_codes.WRONG)
                self.assertNoSession(client)
        self.assertEqual(mail.outbox, [])
        for user in (staff, root, off, bot):
            user.refresh_from_db()
            self.assertEqual(user.password, before[user.pk])

    def test_account_made_staff_while_the_code_was_on_its_way(self):
        self.ask()
        code = self.sent_code()
        User.objects.filter(pk=self.user.pk).update(is_staff=True)
        resp = self.verify(code)
        self.assertTrue(self.is_form_page(resp))
        self.assertEqual(self.ctx(resp, "error"), reset_codes.EXPIRED)
        self.assertPassword(OLD)
        self.assertNoSession(self.client)
        self.assertIsNone(self.pending_in_cache())

    def test_failed_mail_looks_like_a_sent_one(self):
        with mock.patch("quiz.emails.send_mail", side_effect=OSError("smtp is down")):
            with self.assertLogs("quiz.reset_codes", level="ERROR"):
                resp = self.ask()
        self.assertTrue(self.is_code_page(resp))
        self.assertContains(resp, reset_views.SENT)
        self.assertIsNone(self.ctx(resp, "error"))
        self.assertEqual(mail.outbox, [])
        # a minute later a new code can be asked for, and that one arrives
        self.clock.advance(61)
        self.act("resend")
        self.assertEqual(self.verify(self.sent_code()).status_code, 302)


# =========================================================================== which account, which address
class LookupTests(ResetBase):
    def test_email_is_matched_in_any_case_and_with_spaces(self):
        resp = self.ask("  ASHA@Example.COM ")
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(mail.outbox[0].to, [EMAIL])
        self.verify(self.sent_code())
        self.assertPassword(NEW)

    def test_gmail_variant_sends_to_the_stored_address(self):
        owner = self.make_user("asha.rai@gmail.com", "Asha", OLD)
        for n, typed in enumerate(["asharai@gmail.com", "A.S.H.A.rai+quiz@gmail.com",
                                   "asha.rai@googlemail.com"]):
            with self.subTest(typed=typed):
                caches["signup"].clear()
                mail.outbox.clear()
                client = Client()
                resp = self.ask(typed, client=client)
                self.assertTrue(self.is_code_page(resp))
                self.assertEqual(len(mail.outbox), 1)
                self.assertEqual(mail.outbox[0].to, ["asha.rai@gmail.com"])
                self.assertNotIn(typed.lower(), mail.outbox[0].body.lower())
                # the page shows what was typed, never the stored spelling
                self.assertNotContains(resp, "asha.rai@gmail.com")
                self.assertEqual(self.verify(self.sent_code(), f"gmail-pass-{n}", client).status_code, 302)
                self.assertPassword(f"gmail-pass-{n}", owner)
        self.assertPassword(OLD)  # the other Asha was never touched

    def test_gmail_variants_share_the_resend_wait(self):
        self.make_user("asha.rai@gmail.com", "Asha", OLD)
        self.ask("asha.rai@gmail.com")
        resp = self.ask("asharai+x@gmail.com", client=Client())
        self.assertTrue(self.is_form_page(resp))
        self.assertIn("A code was just sent", self.ctx(resp, "error"))
        self.assertEqual(len(mail.outbox), 1)

    def test_dots_are_another_person_elsewhere(self):
        resp = self.ask("as.ha@example.com")
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(mail.outbox, [])

    def test_account_from_the_admin_is_found_by_its_email(self):
        other = User.objects.create_user(username="binod", email="Binod@Example.com", password=OLD)
        self.ask("binod@example.com")
        self.assertEqual(mail.outbox[0].to, ["Binod@example.com"])  # as stored, not as typed
        self.assertIn("Hi there,", mail.outbox[0].body)
        self.verify(self.sent_code())
        self.assertPassword(NEW, other)

    def test_an_email_on_two_accounts_resets_neither(self):
        User.objects.create_user(username="twin1", email="twin@example.com", password=OLD)
        User.objects.create_user(username="twin2", email="twin@example.com", password=OLD)
        resp = self.ask("twin@example.com")
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(mail.outbox, [])

    def test_account_without_an_address_gets_no_mail(self):
        User.objects.create_user(username="walkin", password=OLD)
        resp = self.ask("walkin@example.com")
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(mail.outbox, [])


# =========================================================================== wrong codes
class WrongCodeTests(ResetBase):
    def test_two_free_tries_then_a_wait_the_server_enforces(self):
        self.ask()
        code = self.sent_code()
        wrong = self.other_code(code)
        for _ in range(2):
            resp = self.verify(wrong)
            self.assertEqual(self.ctx(resp, "code_error"), reset_codes.WRONG)
        resp = self.verify(code)  # right, but too soon
        self.assertTrue(self.is_code_page(resp))
        self.assertIn("Wait 15 seconds", self.ctx(resp, "code_error"))
        self.assertPassword(OLD)
        self.clock.advance(14)
        self.assertIn("Wait 1 seconds", self.ctx(self.verify(code), "code_error"))
        self.clock.advance(1)
        self.assertEqual(self.verify(code).status_code, 302)
        self.assertPassword(NEW)

    def test_ten_tries_kill_the_code(self):
        self.ask()
        code = self.sent_code()
        wrong = self.other_code(code)
        for n in range(10):
            resp = self.verify(wrong)
            self.clock.advance(15)
        self.assertEqual(self.ctx(resp, "code_error"), reset_codes.DEAD)
        resp = self.verify(code)  # the right code is dead too
        self.assertEqual(self.ctx(resp, "code_error"), reset_codes.DEAD)
        self.assertPassword(OLD)
        self.assertNoSession(self.client)
        # a new code works
        self.clock.advance(61)
        self.act("resend")
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(self.verify(self.sent_code()).status_code, 302)
        self.assertPassword(NEW)

    def test_incomplete_code_is_not_a_try(self):
        self.ask()
        code = self.sent_code()
        for typed in ["", "12345", "1234567", "abcdef", "12 34", "١٢٣٤٥٦", "x" * 10000]:
            with self.subTest(typed=typed[:20]):
                resp = self.verify(typed)
                self.assertEqual(self.ctx(resp, "code_error"), reset_codes.INCOMPLETE)
        resp = self.client.post(RESET, {"action": "verify", "password": NEW})  # no code at all
        self.assertEqual(self.ctx(resp, "code_error"), reset_codes.INCOMPLETE)
        self.assertEqual(self.verify(code).status_code, 302)  # no wait was started

    def test_bad_new_password_is_not_a_try(self):
        self.ask()
        code = self.sent_code()
        for password in ["", "12345", "a\x00bcdefg"]:
            with self.subTest(password=password):
                for _ in range(4):
                    resp = self.verify(self.other_code(code), password)
                    self.assertTrue(self.is_code_page(resp))
                    self.assertTrue(self.ctx(resp, "password_error"))
                    self.assertEqual(self.ctx(resp, "code_error"), "")
        resp = self.client.post(RESET, {"action": "verify", "code": code})  # no password at all
        self.assertEqual(self.ctx(resp, "password_error"), "Choose a password.")
        resp = self.verify(code, "12345")
        self.assertEqual(self.ctx(resp, "password_error"), "Use at least 6 characters.")
        self.assertPassword(OLD)
        self.assertEqual(self.verify(code).status_code, 302)  # the code was never used up
        self.assertPassword(NEW)

    def test_nothing_typed_is_shown_again(self):
        self.ask()
        code = self.sent_code()
        wrong = self.other_code(code)
        for resp in (self.verify(wrong, "echo-me-not-1"), self.verify(wrong, "tiny"),
                     self.verify("98", "echo-me-not-2")):
            html = resp.content.decode()
            for typed in ("echo-me-not", "tiny", wrong):
                self.assertNotIn(typed, html)


# =========================================================================== limits
class LimitTests(ResetBase):
    def test_three_codes_an_hour_per_inbox_by_default(self):
        for n in range(3):
            self.assertTrue(self.is_code_page(self.ask(client=Client())))
            self.clock.advance(61)
        resp = self.ask(client=Client())
        self.assertTrue(self.is_form_page(resp))
        self.assertEqual(self.ctx(resp, "error"), reset_codes.TOO_MANY_FOR_EMAIL)
        self.assertEqual(len(mail.outbox), 3)
        # other emails are not affected, and the hour passes
        self.make_user("binod@example.com")
        self.assertTrue(self.is_code_page(self.ask("binod@example.com", client=Client())))
        self.clock.advance(3600)
        self.assertTrue(self.is_code_page(self.ask(client=Client())))
        self.assertEqual(len(mail.outbox), 5)

    @override_settings(SIGNUP_CODES_PER_EMAIL_HOUR=1)
    def test_resend_past_the_hourly_limit_keeps_the_code_page(self):
        self.ask()
        code = self.sent_code()
        self.clock.advance(61)
        resp = self.act("resend")
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(self.ctx(resp, "code_error"), reset_codes.TOO_MANY_FOR_EMAIL)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.verify(code).status_code, 302)

    @override_settings(SIGNUP_EMAIL_CODE=True)
    def test_the_hourly_limit_and_resend_wait_are_not_signups(self):
        self.assertTrue(self.is_code_page(self.ask("new@example.com")))  # no account: no mail
        resp = self.signup("new@example.com")  # straight after: no resend wait from the reset
        self.assertTrue(self.ctx(resp, "code_step"))
        self.assertEqual(len(mail.outbox), 1)
        cache = caches["signup"]
        for codes in (reset_codes, signup_codes):
            self.assertEqual(cache.get(codes._keys("new@example.com")["per_email"]), 1)
        self.assertNotEqual(
            reset_codes._keys("new@example.com")["per_email"],
            signup_codes._keys("new@example.com")["per_email"],
        )

    @override_settings(SIGNUP_EMAIL_CODE=True, SIGNUP_CODES_PER_DAY=3)
    def test_the_day_counter_is_shared_with_signup(self):
        self.assertTrue(self.is_code_page(self.ask(client=Client())))
        self.assertTrue(self.ctx(self.signup("new1@example.com"), "code_step"))
        self.make_user("binod@example.com")
        self.assertTrue(self.is_code_page(self.ask("binod@example.com", client=Client())))
        self.assertEqual(len(mail.outbox), 3)
        # the day is used up, for both
        self.make_user("chandra@example.com")
        resp = self.ask("chandra@example.com", client=Client())
        self.assertTrue(self.is_form_page(resp))
        self.assertEqual(self.ctx(resp, "error"), reset_codes.TOO_MANY)
        resp = self.signup("new2@example.com", phone="9800000009")
        self.assertFalse(self.ctx(resp, "code_step"))
        self.assertEqual(self.form_errors(resp), [signup_codes.TOO_MANY])
        self.assertEqual(len(mail.outbox), 3)
        # a refusal used nothing up
        cache = caches["signup"]
        self.assertFalse(cache.get(reset_codes._keys("chandra@example.com")["per_email"]))
        self.assertFalse(cache.get(signup_codes.inbox_day_key("chandra@example.com")))

    @override_settings(SIGNUP_EMAIL_CODE=True, SIGNUP_CODES_PER_NETWORK_HOUR=2)
    def test_the_network_counter_is_shared_with_signup(self):
        self.assertTrue(self.is_code_page(self.ask(client=Client())))
        self.assertTrue(self.ctx(self.signup("new1@example.com"), "code_step"))
        resp = self.ask("nobody@example.com", client=Client())
        self.assertEqual(self.ctx(resp, "error"), reset_codes.TOO_MANY)
        # another network is fine
        resp = self.ask("nobody@example.com", client=Client(), REMOTE_ADDR="10.9.9.9")
        self.assertTrue(self.is_code_page(resp))


# =========================================================================== one inbox, one day
@override_settings(SIGNUP_EMAIL_CODE=True, SIGNUP_CODES_PER_EMAIL_HOUR=100)
class InboxDayCapTests(ResetBase):
    """MAIL_CODES_PER_EMAIL_DAY: signup and reset mails to one inbox, counted together."""

    NEW_EMAIL = "new@example.com"

    def signup_refused(self, resp):
        return not self.ctx(resp, "code_step") and self.form_errors(resp) == [
            signup_codes.TOO_MANY_FOR_EMAIL_TODAY
        ]

    def reset_refused(self, resp):
        return self.is_form_page(resp) and self.ctx(resp, "error") == reset_codes.TOO_MANY_FOR_EMAIL_TODAY

    def test_the_default_is_six_and_three_an_hour(self):
        from django.conf import settings

        with override_settings():
            pass
        self.assertEqual(settings.MAIL_CODES_PER_EMAIL_DAY, 6)
        self.assertIs(reset_codes.TOO_MANY_FOR_EMAIL_TODAY, signup_codes.TOO_MANY_FOR_EMAIL_TODAY)
        self.assertIn("Zenox team member", signup_codes.TOO_MANY_FOR_EMAIL_TODAY)

    def test_signup_alone_hits_the_cap(self):
        for n in range(6):
            self.assertTrue(self.ctx(self.signup(self.NEW_EMAIL), "code_step"), f"code {n + 1}")
            self.clock.advance(61)
        for _ in range(3):
            self.assertTrue(self.signup_refused(self.signup(self.NEW_EMAIL)))
        self.assertEqual(len(mail.outbox), 6)
        # a new code from the code page is refused too, and the last code still works
        client = Client()
        with override_settings(MAIL_CODES_PER_EMAIL_DAY=1):
            self.signup("other@example.com", client, phone="9800000008")
            code = self.sent_code()
            self.clock.advance(61)
            resp = client.post(SIGNUP, {"action": "resend"})
            self.assertEqual(self.ctx(resp, "code_error"), signup_codes.TOO_MANY_FOR_EMAIL_TODAY)
            self.assertEqual(client.post(SIGNUP, {"action": "verify", "code": code}).status_code, 302)

    def test_reset_alone_hits_the_cap_also_for_an_unknown_email(self):
        for email, mails in ((EMAIL, 6), ("nobody@example.com", 0)):
            with self.subTest(email=email):
                mail.outbox.clear()
                for n in range(6):
                    self.assertTrue(self.is_code_page(self.ask(email, client=Client())), f"code {n + 1}")
                    self.clock.advance(61)
                for _ in range(3):
                    self.assertTrue(self.reset_refused(self.ask(email, client=Client())))
                self.assertEqual(len(mail.outbox), mails)

    def test_three_signup_and_three_reset_mails_then_the_seventh_of_either_is_refused(self):
        client = Client()
        for _ in range(3):
            self.assertTrue(self.ctx(self.signup(self.NEW_EMAIL, client), "code_step"))
            code = self.sent_code()
            self.clock.advance(61)
        self.assertEqual(client.post(SIGNUP, {"action": "verify", "code": code}).status_code, 302)
        account = User.objects.get(username=self.NEW_EMAIL)
        for _ in range(3):
            self.assertTrue(self.is_code_page(self.ask(self.NEW_EMAIL, client=Client())))
            self.clock.advance(61)
        self.assertEqual([m.to for m in mail.outbox], [[self.NEW_EMAIL]] * 6)
        self.assertTrue(self.reset_refused(self.ask(self.NEW_EMAIL, client=Client())))
        account.delete()  # so that a signup for the address gets as far as the limits
        self.assertTrue(self.signup_refused(self.signup(self.NEW_EMAIL)))
        self.assertEqual(len(mail.outbox), 6)

    @override_settings(MAIL_CODES_PER_EMAIL_DAY=2)
    def test_gmail_spellings_share_the_cap_and_another_inbox_does_not(self):
        self.assertTrue(self.ctx(self.signup("asha.rai@gmail.com"), "code_step"))
        self.clock.advance(61)
        self.assertTrue(self.is_code_page(self.ask("asharai+quiz@gmail.com", client=Client())))
        self.clock.advance(61)
        self.assertTrue(self.signup_refused(self.signup("a.s.h.a.rai@googlemail.com")))
        self.assertTrue(self.reset_refused(self.ask("AshaRai@gmail.com", client=Client())))
        # another inbox, and the same name at another provider
        self.assertTrue(self.ctx(self.signup("asha.rai2@gmail.com"), "code_step"))
        self.assertTrue(self.ctx(self.signup("asharai@example.com"), "code_step"))
        self.assertTrue(self.is_code_page(self.ask(client=Client())))
        self.assertEqual(len(mail.outbox), 4)

    @override_settings(MAIL_CODES_PER_EMAIL_DAY=1)
    def test_a_failed_send_does_not_count(self):
        with mock.patch("quiz.signup_codes.send_mail", side_effect=OSError("smtp is down")):
            for _ in range(3):
                with self.assertLogs("quiz.signup_codes", level="ERROR"):
                    resp = self.signup(self.NEW_EMAIL)
                self.assertEqual(self.form_errors(resp), [signup_codes.NOT_SENT])
        self.assertFalse(caches["signup"].get(signup_codes.inbox_day_key(self.NEW_EMAIL)))
        self.assertTrue(self.ctx(self.signup(self.NEW_EMAIL), "code_step"))

        with mock.patch("quiz.emails.send_mail", side_effect=OSError("smtp is down")):
            for _ in range(3):
                with self.assertLogs("quiz.reset_codes", level="ERROR"):
                    self.assertTrue(self.is_code_page(self.ask(client=Client())))
                self.clock.advance(61)
        cache = caches["signup"]
        self.assertFalse(cache.get(signup_codes.inbox_day_key(EMAIL)))
        self.assertFalse(cache.get(reset_codes._keys(EMAIL)["per_email"]))
        self.assertTrue(self.is_code_page(self.ask()))
        self.assertEqual([m.to for m in mail.outbox], [[self.NEW_EMAIL], [EMAIL]])
        self.assertEqual(self.verify(self.sent_code()).status_code, 302)

    @override_settings(MAIL_CODES_PER_EMAIL_DAY=1)
    def test_a_refusal_by_the_cap_is_not_counted_against_the_other_limits(self):
        self.ask(client=Client())
        self.clock.advance(61)
        for _ in range(5):
            self.assertTrue(self.reset_refused(self.ask(client=Client())))
        cache = caches["signup"]
        self.assertEqual(cache.get(reset_codes._keys(EMAIL)["per_email"]), 1)
        self.assertEqual(cache.get(signup_codes.inbox_day_key(EMAIL)), 1)
        self.assertEqual(cache.get(f"count:day:{timezone.localdate():%Y%m%d}"), 1)

    @override_settings(MAIL_CODES_PER_EMAIL_DAY=2)
    def test_the_cap_starts_again_the_next_day(self):
        self.ask(client=Client())
        self.clock.advance(61)
        self.assertTrue(self.ctx(self.signup(self.NEW_EMAIL), "code_step"))
        self.clock.advance(61)
        self.assertTrue(self.ctx(self.signup(self.NEW_EMAIL), "code_step"))
        self.clock.advance(61)
        self.ask(client=Client())
        self.clock.advance(61)
        self.assertTrue(self.reset_refused(self.ask(client=Client())))
        self.assertTrue(self.signup_refused(self.signup(self.NEW_EMAIL)))
        self.assertEqual(len(mail.outbox), 4)
        tomorrow = timezone.localdate() + timedelta(days=1)
        with mock.patch("django.utils.timezone.localdate", return_value=tomorrow):
            self.assertTrue(self.is_code_page(self.ask(client=Client())))
            self.assertTrue(self.ctx(self.signup(self.NEW_EMAIL), "code_step"))
        self.assertEqual(len(mail.outbox), 6)


# =========================================================================== reset and signup stay apart
@override_settings(SIGNUP_EMAIL_CODE=True)
class NotASignupTests(ResetBase):
    def test_a_reset_code_cannot_finish_a_signup(self):
        self.ask()
        code = self.sent_code()
        # no waiting signup in this browser: the signup page has nothing to verify
        resp = self.client.post(SIGNUP, {"action": "verify", "code": code})
        self.assertFalse(self.ctx(resp, "code_step"))
        self.assertEqual(User.objects.count(), 1)
        # with a signup waiting too, the reset's code is just a wrong code there
        self.signup("new@example.com", self.client)
        signup_code = self.sent_code()
        if signup_code != code:
            resp = self.client.post(SIGNUP, {"action": "verify", "code": code})
            self.assertEqual(self.ctx(resp, "code_error"), signup_codes.WRONG)
        self.assertEqual(User.objects.count(), 1)

    def test_a_signup_code_cannot_reset_a_password(self):
        self.signup("new@example.com", self.client)
        signup_code = self.sent_code()
        # no reset waiting: nothing to verify
        resp = self.verify(signup_code)
        self.assertTrue(self.is_form_page(resp))
        self.assertEqual(self.ctx(resp, "error"), reset_codes.EXPIRED)
        # with a reset waiting, the signup's code is a wrong code
        self.ask()
        reset_code = self.sent_code()
        if reset_code != signup_code:
            resp = self.verify(signup_code)
            self.assertEqual(self.ctx(resp, "code_error"), reset_codes.WRONG)
        self.assertPassword(OLD)
        self.assertNoSession(self.client)

    def test_the_same_digits_hash_differently_and_live_under_other_keys(self):
        with mock.patch("secrets.randbelow", return_value=424242):
            self.ask()
            self.signup("new@example.com", self.client)
        self.assertEqual([self.sent_code(0), self.sent_code(1)], ["424242", "424242"])
        reset = self.pending_in_cache()
        signup = caches["signup"].get(signup_codes._keys("new@example.com")["pending"])
        self.assertNotEqual(reset["code"], signup["code"])
        self.assertNotEqual(reset["token"], signup["token"])
        self.assertFalse(
            set(reset_codes._keys(EMAIL, "t").values()) & set(signup_codes._keys(EMAIL, "t").values())
        )
        self.assertNotEqual(reset_codes.SESSION_KEY, signup_codes.SESSION_KEY)
        # a session pointed at the signup's waiting details resets nothing
        session = self.client.session
        session[reset_codes.SESSION_KEY] = dict(session[signup_codes.SESSION_KEY])
        session.save()
        resp = self.verify("424242")
        self.assertEqual(self.ctx(resp, "error"), reset_codes.EXPIRED)
        self.assertPassword(OLD)
        self.assertEqual(User.objects.count(), 1)


# =========================================================================== junk
class JunkInputTests(ResetBase):
    def test_bad_emails_send_nothing_and_count_nothing(self):
        for email in ["", "   ", "not-an-email", "a@b", "x" * 5000 + "@example.com", "a\x00b@example.com",
                      "asha@example.com\nbcc: x@example.com"]:
            with self.subTest(email=email[:30]):
                resp = self.ask(email)
                self.assertTrue(self.is_form_page(resp))
                self.assertTrue(self.ctx(resp, "email_error"))
        resp = self.client.post(RESET, {})
        self.assertEqual(self.ctx(resp, "email_error"), "Enter your email.")
        self.assertEqual(mail.outbox, [])
        self.assertNotIn(reset_codes.SESSION_KEY, self.client.session)
        self.assertFalse(caches["signup"].get(signup_codes.inbox_day_key("not-an-email")))
        self.assertTrue(self.is_code_page(self.ask()))

    def test_unknown_or_missing_action(self):
        self.ask()
        for data in [{"action": "delete"}, {"action": "x" * 5000}, {"action": "\x00"}, {},
                     {"action": "verify\x00", "code": self.sent_code(), "password": NEW}]:
            with self.subTest(data=str(data)[:40]):
                resp = self.client.post(RESET, data)
                self.assertEqual(resp.status_code, 200)
        self.assertPassword(OLD)
        self.assertEqual(len(mail.outbox), 1)

    def test_actions_with_nothing_waiting(self):
        for action in ("verify", "resend", "edit"):
            with self.subTest(action=action):
                resp = self.act(action, code="123456", password=NEW)
                self.assertTrue(self.is_form_page(resp))
                self.assertEqual(self.ctx(resp, "error"), reset_codes.EXPIRED)
        self.assertEqual(mail.outbox, [])

    def test_huge_and_odd_values(self):
        self.ask()
        code = self.sent_code()
        resp = self.verify("9" * 100000, "p" * 100000)
        self.assertEqual(self.ctx(resp, "code_error"), reset_codes.INCOMPLETE)
        resp = self.client.post(RESET, {"action": "verify", "code": ["1", "22"], "password": NEW,
                                        "email": "evil@example.com"})
        self.assertEqual(resp.status_code, 200)
        self.assertPassword(OLD)
        self.assertEqual(self.verify(code).status_code, 302)
        self.assertPassword(NEW)

    @override_settings(**ROOMY)
    def test_forged_session_values(self):
        for junk in ["text", 7, [], {"email": EMAIL}, {"email": 1, "token": 2},
                     {"email": EMAIL, "token": "not-the-token"}]:
            with self.subTest(junk=junk):
                self.ask(client=Client())  # a reset is waiting for the email, elsewhere
                self.clock.advance(61)
                session = self.client.session
                session[reset_codes.SESSION_KEY] = junk
                session.save()
                resp = self.verify("123456")
                self.assertTrue(self.is_form_page(resp))
                self.assertEqual(self.ctx(resp, "error"), reset_codes.EXPIRED)
        self.assertPassword(OLD)

    def test_get_and_head_change_nothing(self):
        self.ask()
        code = self.sent_code()
        resp = self.client.get(RESET, {"action": "verify", "code": code, "password": NEW})
        self.assertTrue(self.is_code_page(resp))
        self.assertEqual(self.client.head(RESET).status_code, 200)
        self.assertPassword(OLD)

    def test_csrf_is_checked(self):
        client = Client(enforce_csrf_checks=True)
        resp = client.post(RESET, {"email": EMAIL})
        self.assertNotEqual(resp.status_code, 200)
        self.assertEqual(mail.outbox, [])


# =========================================================================== cache down
class CacheDownTests(ResetBase):
    def down(self):
        return mock.patch("quiz.signup_codes._cache", return_value=BrokenCache())

    def test_every_request_gets_a_message_not_a_500(self):
        self.ask()
        code = self.sent_code()
        with self.down(), self.assertLogs("quiz.signup_codes", level="ERROR"):
            for resp in (self.client.get(RESET), self.ask(), self.verify(code), self.act("resend"),
                         self.act("edit"), self.ask("nobody@example.com", client=Client())):
                self.assertEqual(resp.status_code, 200)
                self.assertTrue(self.is_form_page(resp))
                self.assertEqual(self.ctx(resp, "error"), reset_codes.UNAVAILABLE)
        self.assertEqual(len(mail.outbox), 1)
        self.assertPassword(OLD)
        # back up: the same code still works
        self.assertEqual(self.verify(code).status_code, 302)
        self.assertPassword(NEW)

    def test_cache_failing_after_the_code_was_right_still_finishes(self):
        self.ask()
        code = self.sent_code()
        flaky = NoDeleteCache(caches["signup"])
        with mock.patch("quiz.signup_codes._cache", return_value=flaky):
            with self.assertLogs("quiz.signup_codes", level="ERROR"):
                resp = self.verify(code)
        self.assertEqual(resp.status_code, 302)
        self.assertPassword(NEW)
        self.assertLoggedIn(self.client, EMAIL)
        self.assertNotIn(reset_codes.SESSION_KEY, self.client.session)


# =========================================================================== nothing leaks
class NothingLeaksTests(ResetBase):
    CODE = "730518"

    def setUp(self):
        super().setUp()
        patcher = mock.patch("quiz.reset_codes.secrets.randbelow", return_value=int(self.CODE))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_code_is_in_the_mail_and_nowhere_else(self):
        seen = []

        def keep(resp):
            seen.append(resp)
            return resp

        with self.assertNoLogs("quiz", level="DEBUG"):
            keep(self.ask(next="/leaderboard/"))
            self.assertEqual(self.sent_code(), self.CODE)
            keep(self.client.get(RESET))
            keep(self.verify("111111"))
            keep(self.verify("222222"))
            keep(self.verify(self.CODE))  # refused: waiting
            keep(self.verify(self.CODE, "short"))
            keep(self.act("edit"))
            keep(self.ask())
            self.clock.advance(61)
            keep(self.act("resend"))
            keep(self.act("unknown"))
            for _ in range(11):
                keep(self.verify("333333"))
                self.clock.advance(15)
            keep(self.client.get(RESET))
            for name in ("home", "login", "signup"):
                keep(self.client.get(reverse(name), follow=True))
        self.assertEqual(len(mail.outbox), 2)
        for resp in seen:
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn(self.CODE, resp.content.decode())
            self.assertNotIn(self.CODE, str(resp.headers))
            self.assertNotIn(self.CODE, str(resp.cookies))
        self.assertNotIn(self.CODE, repr(dict(self.client.session.items())))
        self.assertNotIn(self.CODE, repr(self.pending_in_cache()))
        self.assertPassword(OLD)

    def test_session_holds_only_a_pointer_and_the_cache_only_a_hash(self):
        resp = self.ask()
        session = dict(self.client.session.items())
        self.assertEqual(set(session[reset_codes.SESSION_KEY]), {"email", "token"})
        self.assertNotIn(self.CODE, repr(session))
        pending = self.pending_in_cache()
        self.assertEqual(set(pending), {"email", "user_id", "token", "code", "expires"})
        self.assertRegex(pending["code"], r"^[0-9a-f]{64}$")
        self.assertNotIn(self.CODE, repr(pending))
        self.assertNotIn(session[reset_codes.SESSION_KEY]["token"], resp.content.decode())
        keys = reset_codes._keys(EMAIL, "tok")
        self.assertFalse(any("asha" in k or "@" in k for k in keys.values()))
        self.assertNotIn("asha", signup_codes.inbox_day_key(EMAIL))
        # the new password is never kept anywhere but as the account's hash
        self.verify(self.CODE, "very-secret-pass")
        self.assertNotIn("very-secret-pass", repr(dict(self.client.session.items())))
        self.user.refresh_from_db()
        self.assertNotIn("very-secret-pass", self.user.password)

    def test_logs_of_a_failed_mail_or_cache_do_not_hold_the_code(self):
        with mock.patch("quiz.emails.send_mail", side_effect=OSError("smtp refused")):
            with self.assertLogs("quiz.reset_codes", level="DEBUG") as logs:
                resp = self.ask()
        self.assertNotIn(self.CODE, "\n".join(logs.output))
        self.assertNotIn(self.CODE, resp.content.decode())
        with mock.patch("quiz.signup_codes._cache", return_value=BrokenCache()):
            with self.assertLogs("quiz.signup_codes", level="DEBUG") as logs:
                resp = self.verify(self.CODE, "very-secret-pass")
        self.assertNotIn(self.CODE, "\n".join(logs.output))
        self.assertNotIn("very-secret-pass", "\n".join(logs.output))
        self.assertNotIn(self.CODE, resp.content.decode())

    def test_waiting_reset_shows_on_no_other_page(self):
        self.ask()
        for client in (self.client, Client()):
            for url in [reverse("home"), reverse("overall_leaderboard"), reverse("login"), SIGNUP]:
                with self.subTest(url=url):
                    html = client.get(url, follow=True).content.decode()
                    for secret in (EMAIL, self.CODE):
                        self.assertNotIn(secret, html)
        self.assertNotIn(EMAIL, Client().get(RESET).content.decode())


# =========================================================================== the signup mail did not change
@override_settings(SIGNUP_EMAIL_CODE=True)
class SignupMailTests(SignupBase):
    def test_signup_mail_wording_is_unchanged(self):
        self.client.post(SIGNUP, DETAILS)
        code = self.sent_code()
        self.assertEqual(mail.outbox[0].subject, f"{code} is your Zenox Academy code")
        self.assertEqual(
            mail.outbox[0].body,
            f"Your Zenox Academy sign-up code is {code}\n\n"
            "Type it into the sign-up page. It works for 10 minutes.\n\n"
            "If you did not try to sign up, you can ignore this email.\n",
        )
